// Stable C ABI over transcribe.cpp (handy-computer). Linked only into libtranscribeshim.so
// and loaded in a helper process, so its ggml copy never shares the whisper.cpp process.
#include "transcribe.h"
#include <cstring>
#include <strings.h>
#include <string>

extern "C" {

struct TcCtx {
    transcribe_model * model;
    transcribe_session * session;
    std::string text;
    std::string backend;
    std::string gpu;
};

static thread_local std::string g_err;
static void quiet(transcribe_log_level, const char *, void *) {}

static void set_err(const char * msg) { g_err = msg ? msg : ""; }
const char * tc_last_error(void) { return g_err.c_str(); }

static std::string vulkan_gpu_name() {
    int n = transcribe_device_count();
    for (int i = 0; i < n; i++) {
        transcribe_device_t d = transcribe_device_get(i);
        transcribe_device_info info;
        transcribe_device_info_init(&info);
        if (transcribe_device_get_info(d, &info) != TRANSCRIBE_OK) continue;
        if (info.device_type != TRANSCRIBE_DEVICE_TYPE_GPU && info.device_type != TRANSCRIBE_DEVICE_TYPE_IGPU) continue;
        if (!info.kind || std::strcmp(info.kind, "vulkan") != 0) continue;
        const char * desc = info.description ? info.description : "";
        if (std::strstr(desc, "llvmpipe")) continue;
        return std::string(desc);
    }
    return std::string();
}

int tc_init(const char * dir) {
    g_err.clear();
    transcribe_log_set(quiet, nullptr);
    transcribe_backend_init_params p;
    transcribe_backend_init_params_init(&p);
    p.artifact_dir = dir;
    transcribe_status st = transcribe_init_backends_ex(&p);
    if (st != TRANSCRIBE_OK) {
        const char * s = transcribe_status_string((int)st);
        set_err(s && s[0] ? s : "transcribe_init_backends failed");
        return (int)st;
    }
    return 0;
}

const char * tc_gpu_name(void) {
    static std::string name;
    name = vulkan_gpu_name();
    return name.c_str();
}

void * tc_load(const char * path, int use_gpu, int threads) {
    g_err.clear();
    std::string gpu;
    if (use_gpu) {
        gpu = vulkan_gpu_name();
        if (gpu.empty() || !transcribe_backend_available(TRANSCRIBE_BACKEND_VULKAN)) {
            set_err("no usable Vulkan device (software rendering is not used)");
            return nullptr;
        }
    }
    transcribe_model_load_params lp;
    transcribe_model_load_params_init(&lp);
    lp.backend = use_gpu ? TRANSCRIBE_BACKEND_VULKAN : TRANSCRIBE_BACKEND_CPU;
    transcribe_model * model = nullptr;
    transcribe_status st = transcribe_model_load_file(path, &lp, &model);
    if (st != TRANSCRIBE_OK || !model) {
        const char * s = transcribe_status_string((int)st);
        set_err(s && s[0] ? s : "model load failed");
        if (model) transcribe_model_free(model);
        return nullptr;
    }
    const char * be = transcribe_model_backend(model);
    if (use_gpu && (!be || strncasecmp(be, "vulkan", 6) != 0)) {   // ggml names the device "Vulkan0"
        set_err(be && be[0] ? "model did not stay on Vulkan" : "Vulkan backend did not bind");
        transcribe_model_free(model);
        return nullptr;
    }
    transcribe_session_params sp;
    transcribe_session_params_init(&sp);
    if (threads > 0) sp.n_threads = threads;
    transcribe_session * session = nullptr;
    st = transcribe_session_init(model, &sp, &session);
    if (st != TRANSCRIBE_OK || !session) {
        const char * s = transcribe_status_string((int)st);
        set_err(s && s[0] ? s : "session init failed");
        transcribe_model_free(model);
        return nullptr;
    }
    TcCtx * ctx = new TcCtx();
    ctx->model = model;
    ctx->session = session;
    ctx->backend = be ? be : "";
    ctx->gpu = gpu;
    return ctx;
}

const char * tc_backend_name(void * p) { return p ? static_cast<TcCtx *>(p)->backend.c_str() : ""; }
const char * tc_gpu_of(void * p) { return p ? static_cast<TcCtx *>(p)->gpu.c_str() : ""; }

int tc_run(void * p, const float * pcm, int n, const char ** out) {
    TcCtx * ctx = static_cast<TcCtx *>(p);
    if (out) *out = "";
    if (!ctx || !pcm || n <= 0) { set_err("empty audio"); return (int)TRANSCRIBE_ERR_INVALID_ARG; }
    transcribe_run_params rp;
    transcribe_run_params_init(&rp);
    rp.timestamps = TRANSCRIBE_TIMESTAMPS_NONE;   // dictation wants text; word times are slower
    rp.language = nullptr;                        // autodetect: these models are multilingual
    transcribe_status st = transcribe_run(ctx->session, pcm, n, &rp);
    const char * text = transcribe_full_text(ctx->session);
    ctx->text = text ? text : "";
    if (out) *out = ctx->text.c_str();
    if (st == TRANSCRIBE_OK || st == TRANSCRIBE_ERR_OUTPUT_TRUNCATED) return (int)st;
    const char * s = transcribe_status_string((int)st);
    set_err(s && s[0] ? s : "transcribe_run failed");
    return (int)st;
}

void tc_free(void * p) {
    if (!p) return;
    TcCtx * ctx = static_cast<TcCtx *>(p);
    transcribe_session_free(ctx->session);
    transcribe_model_free(ctx->model);
    delete ctx;
}

}
