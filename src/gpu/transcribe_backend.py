"""transcribe.cpp helper for gnome-voice-typing.

The library vendors its own ggml. Loading it in the dictation process would clash with
whisper.cpp / parakeet.cpp, which already map libggml. This module keeps the model in a
child process and talks to it over a short unix-socket frame protocol.

    import transcribe_backend
    m = transcribe_backend.load('/path/model.gguf', device='gpu')  # or 'cpu'
    print(m.transcribe(float32_16khz))
    m.close()

`python3 transcribe_backend.py --probe` only checks that the built library initializes.
"""
import ctypes, json, os, socket, struct, subprocess, sys, time
import numpy as np

G = os.path.dirname(os.path.abspath(__file__))
SHIM = os.path.join(G, 'libtranscribeshim.so')
LIBDIR = os.path.join(G, 'transcribe')
OK = 0
TRUNCATED = 18
OP_RUN = 1
OP_CLOSE = 2


def _readn(conn, n):
    buf = b''
    while len(buf) < n:
        b = conn.recv(n - len(buf))
        if not b: raise EOFError('transcribe helper closed the connection')
        buf += b
    return buf


def _frame(status, body):
    data = body if isinstance(body, (bytes, bytearray)) else body.encode('utf-8')
    return struct.pack('<iI', int(status), len(data)) + data


def _read_frame(conn):
    status, n = struct.unpack('<iI', _readn(conn, 8))
    return status, (_readn(conn, n) if n else b'')


class _Native:
    def __init__(self, path, device, threads):
        if not os.path.exists(SHIM):
            raise RuntimeError('Transcribe engine is not built (missing libtranscribeshim.so). Build it from Settings > Setup & uninstall.')
        if not os.path.exists(path):
            raise RuntimeError('model file is missing: %s' % path)
        # This process must not see whisper.cpp's libggml. The shim's RPATH points at LIBDIR;
        # LD_LIBRARY_PATH is narrowed to the same directory so a parent path cannot win.
        os.environ['LD_LIBRARY_PATH'] = LIBDIR
        os.environ.pop('GGML_BACKEND_PATH', None)
        self.lib = ctypes_lib()
        rc = self.lib.tc_init(LIBDIR.encode())
        if rc != 0: raise RuntimeError(self._err() or 'transcribe engine failed to initialize (%d)' % rc)
        self.ctx = self.lib.tc_load(os.fspath(path).encode(), 1 if device == 'gpu' else 0, int(threads or 0))
        if not self.ctx: raise RuntimeError(self._err() or 'model failed to load')
        self.backend = self.lib.tc_backend_name(self.ctx).decode() or device
        self.gpu = self.lib.tc_gpu_of(self.ctx).decode()
        self.run(np.zeros(16000, dtype=np.float32))

    def _err(self):
        try: return self.lib.tc_last_error().decode('utf-8', 'replace')
        except Exception: return ''

    def run(self, pcm):
        a = np.ascontiguousarray(pcm, dtype='<f4')
        out = ctypes.c_char_p()
        st = self.lib.tc_run(self.ctx, a.ctypes.data_as(ctypes.POINTER(ctypes.c_float)), len(a), ctypes.byref(out))
        text = out.value.decode('utf-8', 'replace') if out.value else ''
        if st not in (OK, TRUNCATED): raise RuntimeError(self._err() or text or 'transcription failed (%d)' % st)
        return text.strip()

    def close(self):
        if self.ctx:
            self.lib.tc_free(self.ctx)
            self.ctx = None


def ctypes_lib():
    lib = ctypes.CDLL(SHIM)
    lib.tc_last_error.restype = ctypes.c_char_p
    lib.tc_init.argtypes = [ctypes.c_char_p]
    lib.tc_init.restype = ctypes.c_int
    lib.tc_gpu_name.restype = ctypes.c_char_p
    lib.tc_load.argtypes = [ctypes.c_char_p, ctypes.c_int, ctypes.c_int]
    lib.tc_load.restype = ctypes.c_void_p
    lib.tc_backend_name.argtypes = [ctypes.c_void_p]
    lib.tc_backend_name.restype = ctypes.c_char_p
    lib.tc_gpu_of.argtypes = [ctypes.c_void_p]
    lib.tc_gpu_of.restype = ctypes.c_char_p
    lib.tc_run.argtypes = [ctypes.c_void_p, ctypes.POINTER(ctypes.c_float), ctypes.c_int, ctypes.POINTER(ctypes.c_char_p)]
    lib.tc_run.restype = ctypes.c_int
    lib.tc_free.argtypes = [ctypes.c_void_p]
    return lib


class _Fake:
    """In-process stand-in used by tests. Speaks the same frames as the real helper."""
    backend = 'fake'
    gpu = ''
    def run(self, pcm):
        n = len(np.ascontiguousarray(pcm, dtype='<f4'))
        if n < 16000: raise RuntimeError('audio shorter than 1 s reached the helper')
        return 'fake transcript'
    def close(self): pass


def serve(path, device, sock_path, threads):
    ppid = os.getppid()
    engine = _Fake() if os.environ.get('GVT_TRANSCRIBE_FAKE') == '1' else _Native(path, device, threads)
    if os.path.exists(sock_path): os.unlink(sock_path)
    srv = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
    try:
        srv.bind(sock_path); os.chmod(sock_path, 0o600); srv.listen(1); srv.settimeout(1.0)
        hello = _frame(0, json.dumps({'ok': True, 'backend': engine.backend, 'gpu': engine.gpu}))
        conn = None
        while conn is None:
            if os.getppid() != ppid: return 0
            try: conn, _ = srv.accept()
            except (socket.timeout, TimeoutError): continue
        conn.sendall(hello)
        conn.settimeout(1.0)
        while True:
            if os.getppid() != ppid: break
            try: hdr = _readn(conn, 8)
            except (socket.timeout, TimeoutError): continue
            except EOFError: break
            op, n = struct.unpack('<II', hdr)
            if op == OP_CLOSE: break
            if op != OP_RUN:
                conn.sendall(_frame(1, 'unknown request'))
                continue
            try:
                conn.settimeout(180)
                if n > 16000 * 60 * 30: raise RuntimeError('audio is longer than 30 minutes')
                raw = _readn(conn, n * 4) if n else b''
                pcm = np.frombuffer(raw, dtype='<f4') if raw else np.zeros(0, dtype='<f4')
                text = engine.run(pcm)
                conn.sendall(_frame(0, text))
            except Exception as e:
                try: conn.sendall(_frame(1, str(e)))
                except Exception: break
            finally:
                try: conn.settimeout(1.0)
                except Exception: pass
    finally:
        engine.close()
        try: srv.close()
        except Exception: pass
        try: os.unlink(sock_path)
        except OSError: pass
    return 0


class Model:
    def __init__(self, path, device='gpu', threads=0):
        self.path, self.device = path, device
        rt = os.environ.get('XDG_RUNTIME_DIR') or ('/tmp/gnome-voice-typing-%d' % os.getuid())
        os.makedirs(rt, mode=0o700, exist_ok=True)
        self.sock_path = os.path.join(rt, 'gvt%d-%d.sock' % (os.getpid(), time.time_ns() % 1000000000))
        err_path = self.sock_path + '.log'
        self._err = open(err_path, 'w')
        cmd = [sys.executable, os.path.abspath(__file__), '--serve', os.fspath(path), device, self.sock_path, str(int(threads or 0))]
        env = os.environ.copy()
        env['LD_LIBRARY_PATH'] = LIBDIR
        env.pop('GGML_BACKEND_PATH', None)
        self.proc = subprocess.Popen(cmd, stdin=subprocess.DEVNULL, stdout=self._err, stderr=subprocess.STDOUT, env=env)
        self.conn = None
        self.info = {}
        deadline = time.time() + 180
        last = ''
        while time.time() < deadline:
            if self.proc.poll() is not None:
                raise RuntimeError(self._tail() or 'transcribe helper exited before it was ready')
            if os.path.exists(self.sock_path):
                try:
                    c = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
                    c.connect(self.sock_path)
                    c.settimeout(180)
                    self.conn = c
                    break
                except (ConnectionRefusedError, FileNotFoundError):
                    time.sleep(0.05)
            else:
                time.sleep(0.05)
        if self.conn is None:
            msg = self._tail()
            self.close()
            raise RuntimeError(msg or 'transcribe helper did not become ready')
        status, body = _read_frame(self.conn)
        if status != 0: raise RuntimeError(body.decode('utf-8', 'replace') or 'helper failed to start')
        self.info = json.loads(body.decode() or '{}')
        self.backend = self.info.get('backend') or device
        self.gpu = self.info.get('gpu') or ''

    def _tail(self):
        try:
            self._err.flush()
            with open(self._err.name, errors='replace') as f: return f.read()[-800:].strip()
        except Exception: return ''

    def transcribe(self, audio):
        if self.conn is None: raise RuntimeError('transcribe helper is not running')
        if isinstance(audio, (str, os.PathLike)):
            import wave
            with wave.open(str(audio)) as w:
                if w.getframerate() != 16000: raise ValueError('need 16 kHz wav')
                audio = np.frombuffer(w.readframes(w.getnframes()), dtype=np.int16).astype(np.float32) / 32768.0
                if w.getnchannels() > 1: audio = audio.reshape(-1, w.getnchannels()).mean(1)
        a = np.ascontiguousarray(audio, dtype='<f4')
        if len(a) < 16000: a = np.concatenate([a, np.zeros(16000 - len(a), dtype='<f4')])
        self.conn.sendall(struct.pack('<II', OP_RUN, len(a)) + a.tobytes())
        status, body = _read_frame(self.conn)
        text = body.decode('utf-8', 'replace')
        if status != 0: raise RuntimeError(text or 'transcription failed')
        return text.strip()

    def close(self):
        if self.conn is not None:
            try: self.conn.sendall(struct.pack('<II', OP_CLOSE, 0))
            except Exception: pass
            try: self.conn.close()
            except Exception: pass
            self.conn = None
        if getattr(self, 'proc', None) is not None and self.proc.poll() is None:
            self.proc.terminate()
            try: self.proc.wait(timeout=5)
            except subprocess.TimeoutExpired: self.proc.kill()
        if getattr(self, '_err', None) is not None:
            try: self._err.close()
            except Exception: pass
            try: os.unlink(self._err.name)
            except OSError: pass


def load(path, device='gpu', threads=0):
    return Model(path, device, threads)


def probe():
    if os.environ.get('GVT_TRANSCRIBE_FAKE') == '1':
        print('fake'); return 0
    if not os.path.exists(SHIM):
        print('missing %s' % SHIM, file=sys.stderr); return 1
    os.environ['LD_LIBRARY_PATH'] = LIBDIR
    os.environ.pop('GGML_BACKEND_PATH', None)
    lib = ctypes_lib()
    rc = lib.tc_init(LIBDIR.encode())
    if rc != 0:
        print(lib.tc_last_error().decode('utf-8', 'replace'), file=sys.stderr); return rc or 1
    gpu = lib.tc_gpu_name().decode('utf-8', 'replace')
    print(gpu or 'cpu')
    return 0


if __name__ == '__main__':
    if len(sys.argv) >= 2 and sys.argv[1] == '--probe':
        sys.exit(probe())
    if len(sys.argv) >= 6 and sys.argv[1] == '--serve':
        sys.exit(serve(sys.argv[2], sys.argv[3], sys.argv[4], int(sys.argv[5])))
    sys.exit('usage: transcribe_backend.py --probe | --serve MODEL gpu|cpu SOCK THREADS')
