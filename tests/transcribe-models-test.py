#!/usr/bin/env python3
"""Catalog, checksum pins, and the transcribe.cpp helper protocol (no model download, no GPU)."""
import json, os, sys
sys.path.insert(0, os.path.join(os.path.dirname(__file__), '..', 'src', 'gpu'))
ROOT = os.path.join(os.path.dirname(__file__), '..')
REG = json.load(open(ROOT + '/src/data/models-registry.json'))['models']
CAT = json.load(open(ROOT + '/src/data/models.json'))

PINS = {
    'cohere-transcribe-2-nano': ('e964315c3683c5c767418452ccce0819f455ac11', 'cohere-transcribe-2.0-nano-Q8_0.gguf',
                                 '2afb16bce03e75f2c25aefc3dbc0eaba8734a98a6ddb3bba50147d6b6fcbcd89', 527797280),
    'cohere-transcribe-2': ('c5ee570b152bafdede71a08da15a10526d889209', 'cohere-transcribe-2.0-Q5_K_M.gguf',
                            'dc4636fdfaee6f073eedc9f596277571b0d8ae978d5cb350aea1b68f9b1d6c72', 1660023168),
    'parakeet-ultra': ('a1539be1b849ea7463b88343e5277b373d0c4ea9', 'parakeet-ultra-Q8_0.gguf',
                       '007a59761e9258779f189df396b50d12b83bb5b79e66df4b955c230d2f2a0a59', 740363168),
    'granite-speech-5-turboctc': ('0cf5be9f4bcd479989e6a24d142094d34d552daa', 'granite-speech-5.0-470m-turboctc-Q8_0.gguf',
                                  '0408fe0b33be19af5be423d8ba6b43768608b6f065e1ac97b78c84b55c140738', 505606496),
}
# Existing default GPU model must stay exactly the pinned ggml-org file.
PARAKEET = ('35156454d1a39de06863303dd209fd2bed6ee079',
            '833bffc9513b2cae867ee9e51633cfd11e4d51aaa5597c8ac02159385a2b426f', 1255897319)

def check(ok, msg):
    if not ok: raise SystemExit('FAIL ' + msg)
    print('PASS ' + msg)

ids = [e['id'] for e in CAT]
check(ids == list(dict.fromkeys(ids)), 'catalog ids are unique')
check(set(ids) == set(REG), 'catalog and registry list the same models')
old = REG['parakeet-gpu']['files'][0]
check(PARAKEET[0] in old['url'] and old['sha256'] == PARAKEET[1] and old['size'] == PARAKEET[2], 'parakeet-gpu pin is unchanged')
check(REG['parakeet-gpu']['needs'] == 'vulkan' and REG['parakeet']['engine'] == 'sherpa-onnx', 'existing engines are unchanged')
for mid, (commit, name, sha, size) in PINS.items():
    ent = next(e for e in CAT if e['id'] == mid)
    reg = REG[mid]
    f = reg['files'][0]
    check(ent['backend'] == 'tc' and ent.get('devices') == ['gpu', 'cpu'], mid + ' is selectable on Vulkan and CPU')
    check(reg['engine'] == 'transcribe.cpp' and reg['needs'] == 'transcribe', mid + ' uses the transcribe engine')
    check(commit in f['url'] and f['url'].endswith('/' + name), mid + ' URL is pinned to the file we checked')
    check(f['sha256'] == sha and f['size'] == size and f['dest'].endswith('/' + name), mid + ' checksum and size match the Hugging Face pin')
    check('Test' in ent['label'] and ent['name'], mid + ' is labeled as a test model')

import numpy as np
import transcribe_backend
os.environ['GVT_TRANSCRIBE_FAKE'] = '1'
m = transcribe_backend.load('/tmp/does-not-need-to-exist.gguf', 'cpu')
try:
    check(m.backend == 'fake', 'helper reports the fake backend')
    check(m.transcribe(np.zeros(100, np.float32)) == 'fake transcript', 'short audio is padded and transcribed')
    check(m.transcribe(np.zeros(32000, np.float32)) == 'fake transcript', 'a second pass uses the same helper')
finally:
    m.close()
check(m.proc.poll() is not None, 'helper process exits on close')
print('all transcribe model checks passed')
