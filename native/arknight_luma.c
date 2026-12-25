/* Portable generic x86-64 in-process H.264 luma decoder for standard 16:9 inputs.
 * Compiled with -O3 -march=x86-64 -fno-fast-math against LGPL FFmpeg 7.1 static libs.
 * Strictly fails closed (LUMA_ERR_UNSUPPORTED) on any non-whitelisted input so Python
 * falls back cleanly to the external ffmpeg.exe path. */
#include <emmintrin.h>
#include <errno.h>
#include <limits.h>
#include <math.h>
#include <stdarg.h>
#include <stdatomic.h>
#include <stdint.h>
#include <string.h>

#include <libavcodec/avcodec.h>
#include <libavformat/avformat.h>
#include <libavutil/buffer.h>
#include <libavutil/display.h>
#include <libavutil/imgutils.h>
#include <libavutil/log.h>
#include <libavutil/mathematics.h>
#include <libavutil/opt.h>
#include <libswscale/swscale.h>

#define API __declspec(dllexport)
#define LUMA_ABI_VERSION 1
#define LUMA_W 400
#define LUMA_H 225
#define LUMA_WH (LUMA_W * LUMA_H)

#define LUMA_ERR_UNSUPPORTED (-1001)
#define LUMA_ERR_CORRUPT     (-1002)
#define LUMA_ERR_INVALID     (-1004)

typedef struct {
    AVFormatContext *fmt;
    AVCodecContext *codec;
    AVPacket *pkt;
    AVFrame *frame;
    struct SwsContext *sws;
    int idx;
    int eof;
    int finished;
    int has_first;
    int w;
    int h;
    int64_t tb_num;
    int64_t tb_den;
    _Atomic int log_error;
} LumaDecoder;

static _Thread_local LumaDecoder *g_tls_dec = NULL;
static _Atomic int g_log_state = 0;

static void luma_log_cb(void *avcl, int level, const char *fmt, va_list vl) {
    (void)fmt;
    (void)vl;
    if (level > AV_LOG_ERROR) return;
    LumaDecoder *d = g_tls_dec;
    if (!d && avcl) {
        const AVClass *cls = *(const AVClass *const *)avcl;
        if (cls == avformat_get_class()) {
            d = (LumaDecoder *)((const AVFormatContext *)avcl)->opaque;
        } else if (cls == avcodec_get_class()) {
            d = (LumaDecoder *)((const AVCodecContext *)avcl)->opaque;
        }
    }
    if (d) {
        atomic_store_explicit(&d->log_error, 1, memory_order_release);
    }
}

static void ensure_log_callback(void) {
    int expected = 0;
    if (atomic_compare_exchange_strong(&g_log_state, &expected, 1)) {
        av_log_set_callback(luma_log_cb);
        av_log_set_level(AV_LOG_ERROR);
        atomic_store_explicit(&g_log_state, 2, memory_order_release);
    } else {
        while (atomic_load_explicit(&g_log_state, memory_order_acquire) != 2) {
        }
    }
}

typedef struct {
    AVBufferRef *buffer;
    const uint8_t *pixels;
    int pitch;
    int packed;
    int64_t index;
    int64_t tick;
    uint64_t witness;
} LumaHeld;

typedef struct {
    int x;
    int y;
    int w;
    int h;
    int copy_mode;
    int64_t next;
    _Atomic int live[2];
    _Atomic int peak[2];
    _Atomic int64_t copies;
    size_t native_size;
} LumaStore;

API int luma_abi_version(void) { return LUMA_ABI_VERSION; }
API int luma_held_size(void) { return (int)sizeof(LumaHeld); }

static int is_non_identity_matrix(const uint8_t *data, size_t size) {
    if (!data || size < (size_t)(9 * sizeof(int32_t))) {
        return 1;
    }
    int32_t m[9];
    memcpy(m, data, sizeof(m));
    double rot = av_display_rotation_get(m);
    if (isnan(rot) || fabs(rot) > 1e-3) {
        return 1;
    }
    /* Reject mirrored, inverted, or sheared matrices even when rotation angle is 0. */
    if (m[0] <= 0 || m[4] <= 0 || m[1] != 0 || m[3] != 0) {
        return 1;
    }
    return 0;
}

static int has_frame_cropping(const AVStream *s) {
    const AVPacketSideData *crop = av_packet_side_data_get(
        s->codecpar->coded_side_data,
        s->codecpar->nb_coded_side_data,
        AV_PKT_DATA_FRAME_CROPPING);
    if (!crop) return 0;
    if (!crop->data || crop->size < (size_t)(4 * sizeof(uint32_t))) return 1;
    uint32_t c[4];
    memcpy(c, crop->data, sizeof(c));
    return (c[0] || c[1] || c[2] || c[3]) ? 1 : 0;
}

static int has_non_identity_rotation(const AVStream *s) {
    const AVPacketSideData *sd = av_packet_side_data_get(
        s->codecpar->coded_side_data,
        s->codecpar->nb_coded_side_data,
        AV_PKT_DATA_DISPLAYMATRIX);
    if (sd && is_non_identity_matrix(sd->data, sd->size)) {
        return 1;
    }
    const AVDictionaryEntry *rot = av_dict_get(s->metadata, "rotate", NULL, 0);
    if (rot && rot->value && strcmp(rot->value, "0") != 0 && strcmp(rot->value, "360") != 0) {
        return 1;
    }
    return 0;
}

static int is_supported_container(const AVFormatContext *fmt) {
    if (!fmt || !fmt->iformat || !fmt->iformat->name) {
        return 0;
    }
    const char *name = fmt->iformat->name;
    return strstr(name, "mov") != NULL || strstr(name, "matroska") != NULL;
}

static int validate_frame(const LumaDecoder *d, const AVFrame *f) {
    if (!f || f->width != d->w || f->height != d->h) return -1;
    if (f->format != AV_PIX_FMT_YUV420P) return -1;
    if (f->color_range == AVCOL_RANGE_JPEG) return -1;
    if (f->crop_top || f->crop_bottom || f->crop_left || f->crop_right) return -1;
    if (f->best_effort_timestamp == AV_NOPTS_VALUE) return -1;
    if ((f->flags & AV_FRAME_FLAG_CORRUPT) || f->decode_error_flags) return -1;
    const AVFrameSideData *fsd = av_frame_get_side_data(f, AV_FRAME_DATA_DISPLAYMATRIX);
    if (fsd && is_non_identity_matrix(fsd->data, fsd->size)) return -1;
    if (f->linesize[0] < d->w || !f->data[0]) return -1;
    if (d->tb_num > 1 && (f->best_effort_timestamp > INT64_MAX / d->tb_num ||
                          f->best_effort_timestamp < INT64_MIN / d->tb_num ||
                          (f->duration > 0 && f->duration > INT64_MAX / d->tb_num))) {
        return -1;
    }
    return 0;
}

static int next_frame(LumaDecoder *d) {
    LumaDecoder *prev_tls = g_tls_dec;
    g_tls_dec = d;
    int ret = 0;
    while (!d->finished) {
        int r = avcodec_receive_frame(d->codec, d->frame);
        if (r == 0) {
            if (atomic_load_explicit(&d->log_error, memory_order_acquire)) {
                av_frame_unref(d->frame);
                ret = LUMA_ERR_CORRUPT;
                break;
            }
            ret = 1;
            break;
        }
        if (r == AVERROR_EOF) {
            d->finished = 1;
            if ((d->fmt->pb && d->fmt->pb->error < 0) ||
                atomic_load_explicit(&d->log_error, memory_order_acquire)) {
                ret = LUMA_ERR_CORRUPT;
            } else {
                ret = 0;
            }
            break;
        }
        if (r != AVERROR(EAGAIN)) {
            ret = r;
            break;
        }
        if (d->eof) {
            ret = AVERROR_INVALIDDATA;
            break;
        }
        do {
            av_packet_unref(d->pkt);
            r = av_read_frame(d->fmt, d->pkt);
            if (atomic_load_explicit(&d->log_error, memory_order_acquire)) {
                av_packet_unref(d->pkt);
                ret = LUMA_ERR_CORRUPT;
                goto out;
            }
        } while (r >= 0 && d->pkt->stream_index != d->idx);
        if (r == AVERROR_EOF) {
            if (d->fmt->pb && d->fmt->pb->error < 0) {
                ret = LUMA_ERR_CORRUPT;
                break;
            }
            d->eof = 1;
        } else if (r < 0) {
            ret = r;
            break;
        } else if (d->pkt->flags & AV_PKT_FLAG_CORRUPT) {
            av_packet_unref(d->pkt);
            ret = LUMA_ERR_CORRUPT;
            break;
        }
        r = avcodec_send_packet(d->codec, d->eof ? NULL : d->pkt);
        av_packet_unref(d->pkt);
        if (r < 0) {
            ret = r;
            break;
        }
        if (atomic_load_explicit(&d->log_error, memory_order_acquire)) {
            ret = LUMA_ERR_CORRUPT;
            break;
        }
    }
out:
    g_tls_dec = prev_tls;
    return ret;
}

static int take_next_frame(LumaDecoder *d) {
    if (d->has_first) {
        d->has_first = 0;
        return 1;
    }
    return next_frame(d);
}

API void luma_close(LumaDecoder *d) {
    if (!d) return;
    av_frame_free(&d->frame);
    av_packet_free(&d->pkt);
    sws_freeContext(d->sws);
    avcodec_free_context(&d->codec);
    avformat_close_input(&d->fmt);
    av_free(d);
}

API int luma_open(LumaDecoder **dst, const char *file, int threads, int gray, int *meta) {
    int ret = 0;
    if (!dst || !file || !meta) return LUMA_ERR_INVALID;
    *dst = NULL;
    LumaDecoder *d = av_mallocz(sizeof(*d));
    if (!d) return AVERROR(ENOMEM);
    ensure_log_callback();
    LumaDecoder *prev_tls = g_tls_dec;
    g_tls_dec = d;

    d->fmt = avformat_alloc_context();
    if (!d->fmt) {
        ret = AVERROR(ENOMEM);
        goto error;
    }
    d->fmt->opaque = d;
    d->fmt->error_recognition |= AV_EF_EXPLODE;

    if ((ret = avformat_open_input(&d->fmt, file, NULL, NULL)) < 0) {
        ret = LUMA_ERR_UNSUPPORTED;
        goto error;
    }
    if (!is_supported_container(d->fmt)) {
        ret = LUMA_ERR_UNSUPPORTED;
        goto error;
    }
    if ((ret = avformat_find_stream_info(d->fmt, NULL)) < 0 ||
        atomic_load_explicit(&d->log_error, memory_order_acquire)) {
        ret = LUMA_ERR_UNSUPPORTED;
        goto error;
    }
    for (d->idx = 0; d->idx < (int)d->fmt->nb_streams; d->idx++) {
        if (d->fmt->streams[d->idx]->codecpar->codec_type == AVMEDIA_TYPE_VIDEO) break;
    }
    if (d->idx == (int)d->fmt->nb_streams) {
        ret = LUMA_ERR_UNSUPPORTED;
        goto error;
    }
    AVStream *s = d->fmt->streams[d->idx];
    if ((s->disposition & AV_DISPOSITION_ATTACHED_PIC) ||
        has_non_identity_rotation(s) ||
        has_frame_cropping(s)) {
        ret = LUMA_ERR_UNSUPPORTED;
        goto error;
    }
    if (s->time_base.num <= 0 || s->time_base.den <= 0) {
        ret = LUMA_ERR_UNSUPPORTED;
        goto error;
    }
    int64_t g = av_gcd(s->time_base.num, s->time_base.den);
    d->tb_num = s->time_base.num / g;
    d->tb_den = s->time_base.den / g;
    if (d->tb_num <= 0 || d->tb_den <= 0 || d->tb_num > INT32_MAX || d->tb_den > INT32_MAX) {
        ret = LUMA_ERR_UNSUPPORTED;
        goto error;
    }
    const AVCodec *codec = avcodec_find_decoder_by_name("h264");
    if (!codec || s->codecpar->codec_id != AV_CODEC_ID_H264 ||
        s->codecpar->color_range == AVCOL_RANGE_JPEG ||
        s->codecpar->format == AV_PIX_FMT_YUVJ420P) {
        ret = LUMA_ERR_UNSUPPORTED;
        goto error;
    }
    d->codec = avcodec_alloc_context3(codec);
    d->pkt = av_packet_alloc();
    d->frame = av_frame_alloc();
    if (!d->codec || !d->frame || !d->pkt) {
        ret = AVERROR(ENOMEM);
        goto error;
    }
    if ((ret = avcodec_parameters_to_context(d->codec, s->codecpar)) < 0) {
        ret = LUMA_ERR_UNSUPPORTED;
        goto error;
    }
    d->codec->opaque = d;
    d->codec->pkt_timebase = s->time_base;
    d->codec->thread_count = threads > 0 ? threads : 0;
    d->codec->err_recognition |= AV_EF_EXPLODE;
    if (gray) d->codec->flags |= AV_CODEC_FLAG_GRAY;
    if ((ret = avcodec_open2(d->codec, codec, NULL)) < 0) {
        ret = LUMA_ERR_UNSUPPORTED;
        goto error;
    }
    d->w = d->codec->width;
    d->h = d->codec->height;
    if (d->codec->pix_fmt != AV_PIX_FMT_YUV420P ||
        d->codec->color_range == AVCOL_RANGE_JPEG ||
        d->w < LUMA_W || d->h < LUMA_H ||
        (int64_t)d->w * 9 != (int64_t)d->h * 16) {
        ret = LUMA_ERR_UNSUPPORTED;
        goto error;
    }
    d->sws = sws_alloc_context();
    if (!d->sws) {
        ret = AVERROR(ENOMEM);
        goto error;
    }
    #define SET_OPT(k, v) if ((ret = av_opt_set_int(d->sws, (k), (v), 0)) < 0) goto error
    SET_OPT("srcw", d->w);
    SET_OPT("srch", d->h);
    SET_OPT("src_format", AV_PIX_FMT_YUV420P);
    SET_OPT("dstw", LUMA_W);
    SET_OPT("dsth", LUMA_H);
    SET_OPT("dst_format", AV_PIX_FMT_GRAY8);
    SET_OPT("src_range", 0);
    SET_OPT("dst_range", 1);
    SET_OPT("sws_flags", SWS_AREA);
    #undef SET_OPT
    if ((ret = sws_init_context(d->sws, NULL, NULL)) < 0) goto error;
    const int *cs = sws_getCoefficients(SWS_CS_ITU709);
    if ((ret = sws_setColorspaceDetails(d->sws, cs, 0, cs, 1, 0, 1 << 16, 1 << 16)) < 0) goto error;

    /* Decode and validate frame 0 up-front so SPS-only full-range/10-bit/corrupt
     * streams fall back cleanly before committing to the native path. */
    int first = next_frame(d);
    if (first <= 0 ||
        atomic_load_explicit(&d->log_error, memory_order_acquire) ||
        validate_frame(d, d->frame) < 0 ||
        !av_frame_get_plane_buffer(d->frame, 0)) {
        ret = LUMA_ERR_UNSUPPORTED;
        goto error;
    }
    d->has_first = 1;
    g_tls_dec = prev_tls;

    meta[0] = d->w;
    meta[1] = d->h;
    meta[2] = (int)d->tb_den;
    meta[3] = d->codec->thread_count;
    meta[4] = (int)d->tb_num;
    meta[5] = 0;
    *dst = d;
    return 0;

error:
    g_tls_dec = prev_tls;
    luma_close(d);
    return ret;
}

static void inc_ref(LumaStore *s, int type) {
    int n = atomic_fetch_add(&s->live[type], 1) + 1;
    int prev = atomic_load(&s->peak[type]);
    while (n > prev && !atomic_compare_exchange_weak(&s->peak[type], &prev, n)) {
    }
}

static inline uint64_t compute_witness(const LumaHeld *a, const LumaStore *s) {
    uint64_t v = 0;
    uint64_t idx = (uint64_t)(a->index >= 0 ? a->index : 0);
    for (int i = 0; i < 8; ++i) {
        int x = i < 2 ? i * (s->w - 1) : (int)((idx * 379ULL + (uint64_t)i * 547ULL) % (uint64_t)s->w);
        int y = i < 2 ? i * (s->h - 1) : (int)((idx * 197ULL + (uint64_t)i * 337ULL) % (uint64_t)s->h);
        v = (v << 8) | a->pixels[(size_t)y * (size_t)a->pitch + (size_t)x];
    }
    return v;
}

API LumaStore *luma_store_new(int x, int y, int w, int h, int copy_mode) {
    if (x < 0 || y < 0 || w <= 0 || h <= 0) return NULL;
    if ((int64_t)x + (int64_t)w > INT32_MAX || (int64_t)y + (int64_t)h > INT32_MAX) return NULL;
    if ((size_t)w > SIZE_MAX / (size_t)h) return NULL;
    LumaStore *s = av_mallocz(sizeof(*s));
    if (!s) return NULL;
    s->x = x;
    s->y = y;
    s->w = w;
    s->h = h;
    s->copy_mode = copy_mode ? 1 : 0;
    return s;
}

API void luma_store_info(LumaStore *s, int64_t *o) {
    if (!s || !o) return;
    o[0] = s->next;
    o[1] = atomic_load(&s->copies);
    o[2] = atomic_load(&s->live[0]);
    o[3] = atomic_load(&s->live[1]);
    o[4] = atomic_load(&s->peak[0]);
    o[5] = atomic_load(&s->peak[1]);
    o[6] = (int64_t)s->native_size;
}

API int luma_store_close(LumaStore *s) {
    if (!s) return 0;
    if (atomic_load(&s->live[0]) || atomic_load(&s->live[1])) return -1;
    av_free(s);
    return 0;
}

API void luma_drop_many(LumaStore *s, LumaHeld *a, int n) {
    if (!s || !a || n <= 0) return;
    for (int i = 0; i < n; ++i) {
        if (a[i].buffer) {
            int kind = a[i].packed ? 1 : 0;
            atomic_fetch_sub(&s->live[kind], 1);
            av_buffer_unref(&a[i].buffer);
            a[i].pixels = NULL;
        }
    }
}

API int luma_pack_one(LumaStore *s, LumaHeld *a) {
    if (!s || !a || !a->pixels || a->pitch < s->w) return LUMA_ERR_INVALID;
    if (a->packed) return 0;
    /* Direct av_buffer_alloc returns compact ROI bytes to the OS on unref
     * instead of accumulating permanently in an unbounded AVBufferPool. */
    AVBufferRef *compact = av_buffer_alloc((size_t)s->w * (size_t)s->h);
    if (!compact) return AVERROR(ENOMEM);
    av_image_copy_plane(compact->data, s->w, a->pixels, a->pitch, s->w, s->h);
    if (a->buffer) luma_drop_many(s, a, 1);
    a->buffer = compact;
    a->pixels = compact->data;
    a->pitch = s->w;
    a->packed = 1;
    inc_ref(s, 1);
    atomic_fetch_add(&s->copies, 1);
    return 0;
}

API int luma_check_one(LumaStore *s, LumaHeld *a) {
    return (s && a && a->buffer && a->pixels && a->pitch >= s->w &&
            compute_witness(a, s) == a->witness) ? 1 : 0;
}

static int store_frame(LumaStore *s, LumaHeld *a, AVFrame *f, int64_t tick) {
    const int step = f->linesize[0];
    if (a->buffer || step < f->width ||
        (int64_t)s->x + (int64_t)s->w > (int64_t)f->width ||
        (int64_t)s->y + (int64_t)s->h > (int64_t)f->height) {
        return AVERROR_INVALIDDATA;
    }
    AVBufferRef *owner = av_frame_get_plane_buffer(f, 0);
    a->pixels = f->data[0] + (size_t)s->y * (size_t)step + (size_t)s->x;
    if (!owner || a->pixels < owner->data ||
        (size_t)(a->pixels - owner->data) + (size_t)(s->h - 1) * (size_t)step + (size_t)s->w > owner->size) {
        a->pixels = NULL;
        return AVERROR_INVALIDDATA;
    }
    a->pitch = step;
    a->packed = 0;
    a->index = s->next++;
    a->tick = tick;
    a->witness = compute_witness(a, s);
    if (!s->native_size) s->native_size = owner->size;
    if (s->copy_mode) {
        int prc = luma_pack_one(s, a);
        if (prc < 0) a->pixels = NULL;
        return prc;
    }
    a->buffer = av_buffer_ref(owner);
    if (!a->buffer) {
        a->pixels = NULL;
        return AVERROR(ENOMEM);
    }
    inc_ref(s, 0);
    return 0;
}

static int read_impl(LumaDecoder *d, LumaStore *s, LumaHeld *a,
                     uint8_t *dst, int64_t *pts, int64_t *dur, int n) {
    if (n <= 0) return 0;
    if (!d || !dst || !pts || !dur || (s && !a)) return LUMA_ERR_INVALID;
    int stride[4] = {LUMA_W, 0, 0, 0};
    for (int i = 0; i < n; i++) {
        int r = take_next_frame(d);
        if (r <= 0) {
            if (r < 0) {
                if (s) luma_drop_many(s, a, i);
                return r;
            }
            return i;
        }
        AVFrame *f = d->frame;
        if (validate_frame(d, f) < 0) {
            av_frame_unref(f);
            if (s) luma_drop_many(s, a, i);
            return LUMA_ERR_CORRUPT;
        }
        pts[i] = f->best_effort_timestamp * d->tb_num;
        dur[i] = f->duration > 0 ? (f->duration * d->tb_num) : 0;
        uint8_t *out[4] = {dst + (size_t)i * (size_t)LUMA_WH, NULL, NULL, NULL};
        r = sws_scale(d->sws, (const uint8_t *const *)f->data, f->linesize,
                      0, f->height, out, stride);
        if (r != LUMA_H) {
            av_frame_unref(f);
            if (s) luma_drop_many(s, a, i);
            return r < 0 ? r : LUMA_ERR_CORRUPT;
        }
        if (s) {
            int z = store_frame(s, a + i, f, pts[i]);
            if (z < 0) {
                av_frame_unref(f);
                luma_drop_many(s, a, i);
                return z;
            }
        }
        av_frame_unref(f);
    }
    return n;
}

API int luma_read(LumaDecoder *d, uint8_t *dst, int64_t *pts, int64_t *dur, int n) {
    return read_impl(d, NULL, NULL, dst, pts, dur, n);
}

API int luma_read_keep(LumaDecoder *d, LumaStore *s, LumaHeld *a,
                       uint8_t *dst, int64_t *pts, int64_t *dur, int n) {
    return read_impl(d, s, a, dst, pts, dur, n);
}

/* Portable baseline x86-64 SSE2 frame-diff kernel (90,000 * 255 < 2^31).
 * Exact integer reduction followed by double division matches batch_diffs. */
API void luma_diff(const uint8_t *batch, const uint8_t *prev, double *out, int n) {
    if (!batch || !out || n <= 0) return;
    for (int i = 0; i < n; i++) {
        const uint8_t *x = batch + (size_t)i * (size_t)LUMA_WH;
        const uint8_t *y = i ? (x - LUMA_WH) : prev;
        if (!y) {
            out[i] = 0.0;
            continue;
        }
        __m128i total = _mm_setzero_si128();
        int j = 0;
        for (; j + 16 <= LUMA_WH; j += 16) {
            __m128i a = _mm_loadu_si128((const __m128i *)(x + j));
            __m128i b = _mm_loadu_si128((const __m128i *)(y + j));
            total = _mm_add_epi64(total, _mm_sad_epu8(a, b));
        }
        uint64_t partial[2];
        _mm_storeu_si128((__m128i *)partial, total);
        uint64_t sum = partial[0] + partial[1];
        for (; j < LUMA_WH; j++) {
            int diff = (int)x[j] - (int)y[j];
            sum += (uint64_t)(diff < 0 ? -diff : diff);
        }
        out[i] = (double)sum / (double)LUMA_WH;
    }
}
