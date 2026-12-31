/* aastream: native Android Auto transport, TLS 1.2 (mbedTLS 3.6 LTS), and H.264/audio data plane.
 *
 * Replaces Python on the hot path and brings TLS 1.2 (the head unit ships OpenSSL 1.0.0c only,
 * which Android phones reject). Supports both real Android phones over USB (AOA 2.0 via Linux usbfs,
 * no libusb) and mock phones over TCP (--tcp HOST:PORT) for host tests and emulator E2E.
 *
 *   aastream (--usb [--port 1-1] [--vid HEX]... [--no-reset] | --tcp HOST:PORT)
 *            --cert PATH --key PATH
 *            [--video-fifo PATH] [--stats PATH] [--max-queue N] [--aud 0|1]
 *            [--media-port N] [--speech-port N] [--system-port N] [--mic-port N]
 *            [--save-video PATH --save-max BYTES] [--die-with-parent] [--version]
 *
 * Control plane on stdin/stdout (single ASCII lines, flushed):
 *   aastream -> Python:
 *     USB <event...>
 *     VER <major> <minor>
 *     TLS <version> <cipher>
 *     VIDEO
 *     IDR at frame <n>
 *     MSG <ch> <flags> <mid_dec> <base64_body>
 *     EOF <video_frames>
 *     END <reason>          (ok | unplugged | eof | need_replug | error | quit)
 *   Python -> aastream:
 *     SEND  <ch> <flags> <mid_dec> <base64_body>
 *     SENDP <ch> <flags> <mid_dec> <base64_body>   (unencrypted, e.g. AUTH_COMPLETE)
 *     MIC <0|1>
 *     STOP
 *     QUIT
 *
 * Video (CH_VIDEO=3), media audio (CH_MEDIA=4), speech audio (CH_SPEECH=5), system audio (CH_SYSTEM=6),
 * and microphone silence/PCM (CH_MIC=7) are handled directly in C with immediate AV_MEDIA_ACK so
 * phone streams never stall on Python.
 *
 * SIGUSR1 drops queued P-frames and waits for the next IDR (replaying cached SPS/PPS first),
 * matching cpstream's contract for safe decoder restarts on a persistent FIFO.
 */
#define _GNU_SOURCE
#include <arpa/inet.h>
#include <errno.h>
#include <fcntl.h>
#include <netdb.h>
#include <netinet/in.h>
#include <netinet/tcp.h>
#include <poll.h>
#include <pthread.h>
#include <signal.h>
#include <stdarg.h>
#include <stdint.h>
#include <stdio.h>
#include <stdlib.h>
#include <string.h>
#include <sys/socket.h>
#include <sys/stat.h>
#ifdef __linux__
#include <sys/syscall.h>
#endif
#include <time.h>
#include <unistd.h>

#include "mbedtls/ctr_drbg.h"
#include "mbedtls/entropy.h"
#include "mbedtls/error.h"
#include "mbedtls/pk.h"
#include "mbedtls/ssl.h"
#include "mbedtls/x509_crt.h"

#include "aa_aoa.h"

#define VERSION_STR "0.1.0"
#define CLOCK_BASE  1000000000.0

/* Framing constants */
#define F_FIRST   1
#define F_LAST    2
#define F_CONTROL 4
#define F_ENC     8
#define MAX_FRAME 0x4000u
#define VQ_SLACK  60   /* room above --max-queue; the phone's unacked window (~12) paces it */
#define MAX_MSG   (4u << 20)
#define MAX_CH    16

/* Message IDs */
#define VERSION_REQUEST  1
#define VERSION_RESPONSE 2
#define SSL_HANDSHAKE    3
#define AV_MEDIA_TS      0x0000
#define AV_MEDIA         0x0001
#define AV_START         0x8001
#define AV_ACK           0x8004

/* Fixed channel numbering (must match aa_wire.py) */
#define CH_CONTROL 0
#define CH_VIDEO   3
#define CH_MEDIA   4
#define CH_SPEECH  5
#define CH_SYSTEM  6
#define CH_MIC     7

/* ------------------------------------------------------------------ monotonic clock */
static void mono_ts(struct timespec *ts)
{
#ifdef __linux__
    syscall(SYS_clock_gettime, CLOCK_MONOTONIC, ts);
#else
    clock_gettime(CLOCK_MONOTONIC, ts);
#endif
}

static void real_ts(struct timespec *ts)
{
#ifdef __linux__
    syscall(SYS_clock_gettime, CLOCK_REALTIME, ts);
#else
    clock_gettime(CLOCK_REALTIME, ts);
#endif
}

static double now_s(void)
{
    struct timespec ts;
    mono_ts(&ts);
    return CLOCK_BASE + ts.tv_sec + ts.tv_nsec / 1e9;
}

static uint64_t mono_us(void)
{
    struct timespec ts;
    mono_ts(&ts);
    return (uint64_t)ts.tv_sec * 1000000ULL + (uint64_t)(ts.tv_nsec / 1000);
}

/* ------------------------------------------------------------------ stdout lines */
static pthread_mutex_t g_say_mu = PTHREAD_MUTEX_INITIALIZER;
static void say(const char *fmt, ...) __attribute__((format(printf, 1, 2)));
static void say(const char *fmt, ...)
{
    va_list ap;
    pthread_mutex_lock(&g_say_mu);
    va_start(ap, fmt);
    vfprintf(stdout, fmt, ap);
    va_end(ap);
    fputc('\n', stdout);
    fflush(stdout);
    pthread_mutex_unlock(&g_say_mu);
}

/* ------------------------------------------------------------------ dynamic byte buffer */
typedef struct {
    uint8_t *data;
    size_t len;
    size_t cap;
} buf_t;

static void buf_free(buf_t *b)
{
    free(b->data);
    b->data = NULL;
    b->len = 0;
    b->cap = 0;
}

static int buf_reserve(buf_t *b, size_t need)
{
    size_t ncap;
    uint8_t *p;
    if (need <= b->cap)
        return 0;
    ncap = b->cap ? b->cap : 4096;
    while (ncap < need) {
        if (ncap > (MAX_MSG * 2))
            return -1;
        ncap *= 2;
    }
    p = (uint8_t *)realloc(b->data, ncap);
    if (!p)
        return -1;
    b->data = p;
    b->cap = ncap;
    return 0;
}

static int buf_append(buf_t *b, const uint8_t *src, size_t n)
{
    if (n == 0)
        return 0;
    if (b->len + n > MAX_MSG)
        return -1;
    if (buf_reserve(b, b->len + n) < 0)
        return -1;
    memcpy(b->data + b->len, src, n);
    b->len += n;
    return 0;
}

static void buf_consume(buf_t *b, size_t n)
{
    if (n >= b->len) {
        b->len = 0;
        return;
    }
    memmove(b->data, b->data + n, b->len - n);
    b->len -= n;
}

/* ------------------------------------------------------------------ base64 (small, zero-dep) */
static const char B64_TAB[] = "ABCDEFGHIJKLMNOPQRSTUVWXYZabcdefghijklmnopqrstuvwxyz0123456789+/";

static char *b64_encode(const uint8_t *src, size_t len)
{
    size_t olen = ((len + 2) / 3) * 4;
    char *out = (char *)malloc(olen + 1);
    size_t i = 0, o = 0;
    if (!out)
        return NULL;
    while (i + 3 <= len) {
        uint32_t v = ((uint32_t)src[i] << 16) | ((uint32_t)src[i + 1] << 8) | src[i + 2];
        out[o++] = B64_TAB[(v >> 18) & 63];
        out[o++] = B64_TAB[(v >> 12) & 63];
        out[o++] = B64_TAB[(v >> 6) & 63];
        out[o++] = B64_TAB[v & 63];
        i += 3;
    }
    if (i < len) {
        uint32_t v = (uint32_t)src[i] << 16;
        if (i + 1 < len)
            v |= (uint32_t)src[i + 1] << 8;
        out[o++] = B64_TAB[(v >> 18) & 63];
        out[o++] = B64_TAB[(v >> 12) & 63];
        out[o++] = (i + 1 < len) ? B64_TAB[(v >> 6) & 63] : '=';
        out[o++] = '=';
    }
    out[o] = '\0';
    return out;
}

static int b64_val(unsigned char c)
{
    if (c >= 'A' && c <= 'Z') return c - 'A';
    if (c >= 'a' && c <= 'z') return c - 'a' + 26;
    if (c >= '0' && c <= '9') return c - '0' + 52;
    if (c == '+') return 62;
    if (c == '/') return 63;
    return -1;
}

static int b64_decode(const char *s, uint8_t **out_buf, size_t *out_len)
{
    size_t slen = strlen(s);
    uint8_t *out;
    size_t i = 0, o = 0;
    if (slen == 0 || (slen == 1 && s[0] == '-')) {
        *out_buf = NULL;
        *out_len = 0;
        return 0;
    }
    if (slen % 4 != 0)
        return -1;
    out = (uint8_t *)malloc((slen / 4) * 3 + 1);
    if (!out)
        return -1;
    while (i < slen) {
        int a = b64_val((unsigned char)s[i]);
        int b = b64_val((unsigned char)s[i + 1]);
        int c = (s[i + 2] == '=') ? -2 : b64_val((unsigned char)s[i + 2]);
        int d = (s[i + 3] == '=') ? -2 : b64_val((unsigned char)s[i + 3]);
        if (a < 0 || b < 0 || c == -1 || d == -1) {
            free(out);
            return -1;
        }
        out[o++] = (uint8_t)((a << 2) | (b >> 4));
        if (c >= 0) {
            out[o++] = (uint8_t)(((b & 15) << 4) | (c >> 2));
            if (d >= 0)
                out[o++] = (uint8_t)(((c & 3) << 6) | d);
        }
        i += 4;
    }
    *out_buf = out;
    *out_len = o;
    return 0;
}

/* ------------------------------------------------------------------ protobuf micro helpers */
static int pb_read_varint(const uint8_t *buf, size_t len, size_t *pos, uint64_t *val)
{
    uint64_t v = 0;
    int shift = 0;
    while (*pos < len) {
        uint8_t b = buf[(*pos)++];
        v |= (uint64_t)(b & 0x7f) << shift;
        if (!(b & 0x80)) {
            *val = v;
            return 0;
        }
        shift += 7;
        if (shift > 63)
            return -1;
    }
    return -1;
}

static size_t pb_put_varint(uint8_t *out, uint64_t v)
{
    size_t n = 0;
    do {
        uint8_t b = (uint8_t)(v & 0x7f);
        v >>= 7;
        if (v)
            b |= 0x80;
        out[n++] = b;
    } while (v);
    return n;
}

/* Extract field 1 (int64 session) from AVChannelStartIndication. */
static int64_t pb_parse_av_session(const uint8_t *buf, size_t len)
{
    size_t pos = 0;
    while (pos < len) {
        uint64_t key = 0, val = 0;
        if (pb_read_varint(buf, len, &pos, &key) < 0)
            break;
        uint64_t fno = key >> 3, wt = key & 7;
        if (wt == 0) {
            if (pb_read_varint(buf, len, &pos, &val) < 0)
                break;
            if (fno == 1)
                return (int64_t)val;
        } else if (wt == 2) {
            if (pb_read_varint(buf, len, &pos, &val) < 0 || pos + val > len)
                break;
            pos += (size_t)val;
        } else if (wt == 1 && pos + 8 <= len) {
            pos += 8;
        } else if (wt == 5 && pos + 4 <= len) {
            pos += 4;
        } else {
            break;
        }
    }
    return 0;
}

static size_t pb_encode_ack(uint8_t out[32], int64_t session_id, uint32_t ack_count)
{
    size_t n = 0;
    out[n++] = 0x08;
    n += pb_put_varint(out + n, (uint64_t)session_id);
    out[n++] = 0x10;
    n += pb_put_varint(out + n, (uint64_t)ack_count);
    return n;
}

/* ------------------------------------------------------------------ H.264 Annex-B helpers */
static const uint8_t AUD_NAL[6] = { 0x00, 0x00, 0x00, 0x01, 0x09, 0xF0 };

static void scan_h264(const uint8_t *data, size_t len, int *has_sps_pps, int *has_idr,
                      int *has_slice, int *ends_aud, buf_t *sps_pps_cache)
{
    size_t i = 0;
    int last_type = -1;
    *has_sps_pps = 0;
    *has_idr = 0;
    *has_slice = 0;
    *ends_aud = 0;

    while (i + 3 < len) {
        size_t sc = 0;
        size_t sc_len = 0;
        while (i + 2 < len) {
            if (data[i] == 0 && data[i + 1] == 0 && data[i + 2] == 1) {
                if (i > 0 && data[i - 1] == 0) {
                    sc = i - 1;
                    sc_len = 4;
                } else {
                    sc = i;
                    sc_len = 3;
                }
                break;
            }
            i++;
        }
        if (sc_len == 0)
            break;
        size_t nal_start = sc + sc_len;
        if (nal_start >= len)
            break;
        int ntype = data[nal_start] & 0x1f;
        /* find next start code */
        size_t j = nal_start + 1;
        size_t next_sc = len;
        while (j + 2 < len) {
            if (data[j] == 0 && data[j + 1] == 0 && data[j + 2] == 1) {
                next_sc = (j > nal_start && data[j - 1] == 0) ? j - 1 : j;
                break;
            }
            j++;
        }
        if (ntype == 7 || ntype == 8) {
            *has_sps_pps = 1;
            if (sps_pps_cache && next_sc - sc < 4096) {
                if (ntype == 7)
                    sps_pps_cache->len = 0;
                buf_append(sps_pps_cache, data + sc, next_sc - sc);
            }
        } else if (ntype == 5) {
            *has_idr = 1;
        } else if (ntype == 1) {
            *has_slice = 1;
        }
        last_type = ntype;
        i = next_sc;
    }
    if (last_type == 9)
        *ends_aud = 1;
}

/* ------------------------------------------------------------------ global state */
static volatile sig_atomic_t g_stop = 0;
static volatile sig_atomic_t g_usr1 = 0;
static volatile sig_atomic_t g_exit_code = 0;
static const char *g_end_reason = "ok";

static void on_sigterm(int sig)
{
    (void)sig;
    g_stop = 1;
    g_end_reason = "quit";
}

static void on_sigusr1(int sig)
{
    (void)sig;
    g_usr1 = 1;
}

typedef struct {
    uint8_t *data;
    size_t len;
    int is_idr;
    int is_cfg;
    int gen;                          /* video stream (AV_START) the frame belongs to */
} vitem_t;

typedef struct {
    /* mode */
    int use_usb;
    aa_usb_opts_t usb_opts;
    aa_usb_t usb;
    int no_reset;
    char tcp_host[128];
    int tcp_port;
    int tcp_fd;
    const char *cert_path;
    const char *key_path;
    const char *fifo_path;
    const char *stats_path;
    const char *save_path;
    size_t save_max;
    size_t saved_bytes;
    int save_fd;
    int max_queue;
    int add_aud;
    int die_with_parent;
    pid_t orig_ppid;

    /* audio UDP targets */
    int aud_fd[3];                    /* 0=media(4), 1=speech(5), 2=system(6) */
    struct sockaddr_in aud_dst[3];
    int mic_fd;
    int mic_port;
    volatile int mic_open;
    double mic_last_real;
    double mic_last_sent;

    /* TLS state (protected by ssl_mu) */
    pthread_mutex_t ssl_mu;
    mbedtls_entropy_context entropy;
    mbedtls_ctr_drbg_context ctr_drbg;
    mbedtls_x509_crt cert;
    mbedtls_pk_context pkey;
    mbedtls_ssl_context ssl;
    mbedtls_ssl_config conf;
    buf_t tls_in;
    buf_t tls_out;
    int tls_up;
    int vq_gen;                       /* bumped on every video AV_START (vq_mu) */
    int acks_owed;                    /* video frames written or dropped, not yet acked (vq_mu) */
    int auth_sent;                    /* AUTH_COMPLETE went out (cmd reader only) */

    /* transport write mutex */
    pthread_mutex_t tx_mu;
    /* raw rx buffer (owned by main loop) */
    buf_t rx_buf;
    buf_t parts[MAX_CH];
    int parts_active[MAX_CH];

    /* AV sessions */
    int64_t av_session[MAX_CH];
    pthread_mutex_t sess_mu;

    /* video queue + writer thread */
    pthread_mutex_t vq_mu;
    pthread_cond_t vq_cv;
    vitem_t *vq;
    int vq_cap;
    int vq_rd, vq_wr, vq_len;
    int vq_wait_idr;
    int vq_stop;
    buf_t sps_pps;
    int video_seen;
    uint64_t video_frames;
    uint64_t video_bytes;
    uint64_t video_dropped;
    double last_frame_t;
    double write_start_t;
    uint64_t audio_bytes[3];
    uint64_t mic_sent;
    pthread_t video_thr;
    int video_thr_started;
    pthread_t rx_cmd_thr;
    int rx_cmd_thr_started;
    pthread_t mic_thr;
    int mic_thr_started;
    pthread_t stats_thr;
    int stats_thr_started;
    volatile int end_requested;
} app_t;

/* ------------------------------------------------------------------ transport I/O */
static int tcp_connect(const char *host, int port, char *errbuf, size_t errlen)
{
    struct addrinfo hints, *res = NULL, *rp;
    char pstr[16];
    int fd = -1, rc;
    memset(&hints, 0, sizeof(hints));
    hints.ai_family = AF_UNSPEC;
    hints.ai_socktype = SOCK_STREAM;
    snprintf(pstr, sizeof(pstr), "%d", port);
    rc = getaddrinfo(host, pstr, &hints, &res);
    if (rc != 0) {
        snprintf(errbuf, errlen, "resolve %s:%d failed: %s", host, port, gai_strerror(rc));
        return -1;
    }
    for (rp = res; rp; rp = rp->ai_next) {
        int one = 1;
        fd = socket(rp->ai_family, rp->ai_socktype, rp->ai_protocol);
        if (fd < 0)
            continue;
        setsockopt(fd, IPPROTO_TCP, TCP_NODELAY, &one, sizeof(one));
        if (connect(fd, rp->ai_addr, rp->ai_addrlen) == 0)
            break;
        close(fd);
        fd = -1;
    }
    freeaddrinfo(res);
    if (fd < 0)
        snprintf(errbuf, errlen, "connect %s:%d failed: %s", host, port, strerror(errno));
    return fd;
}

static int tp_read(app_t *a, uint8_t *buf, size_t cap, int timeout_ms)
{
    if (a->use_usb)
        return aa_usb_read(&a->usb, buf, cap, timeout_ms);
    struct pollfd pfd;
    int pr;
    ssize_t n;
    pfd.fd = a->tcp_fd;
    pfd.events = POLLIN;
    pfd.revents = 0;
    pr = poll(&pfd, 1, timeout_ms);
    if (pr == 0)
        return 0;
    if (pr < 0)
        return (errno == EINTR) ? 0 : -1;
    n = recv(a->tcp_fd, buf, cap, 0);
    if (n <= 0)
        return -1;
    return (int)n;
}

static int tp_write_raw_locked(app_t *a, const uint8_t *buf, size_t len)
{
    int rc = 0;
    if (a->use_usb) {
        rc = aa_usb_write(&a->usb, buf, len, 5000);
    } else {
        size_t off = 0;
        while (off < len) {
            ssize_t w = send(a->tcp_fd, buf + off, len - off, MSG_NOSIGNAL);
            if (w < 0) {
                if (errno == EINTR)
                    continue;
                rc = -1;
                break;
            }
            if (w == 0) {
                rc = -1;
                break;
            }
            off += (size_t)w;
        }
    }
    return rc;
}

/* ------------------------------------------------------------------ mbedTLS memory BIOs */
static int bio_send(void *ctx, const unsigned char *buf, size_t len)
{
    app_t *a = (app_t *)ctx;
    if (buf_append(&a->tls_out, buf, len) < 0)
        return MBEDTLS_ERR_SSL_ALLOC_FAILED;
    return (int)len;
}

static int bio_recv(void *ctx, unsigned char *buf, size_t len)
{
    app_t *a = (app_t *)ctx;
    size_t n;
    if (a->tls_in.len == 0)
        return MBEDTLS_ERR_SSL_WANT_READ;
    n = a->tls_in.len < len ? a->tls_in.len : len;
    memcpy(buf, a->tls_in.data, n);
    buf_consume(&a->tls_in, n);
    return (int)n;
}

static int tls_init(app_t *a, char *errbuf, size_t errlen)
{
    int r;
    const char *pers = "g80aa";
    mbedtls_entropy_init(&a->entropy);
    mbedtls_ctr_drbg_init(&a->ctr_drbg);
    mbedtls_x509_crt_init(&a->cert);
    mbedtls_pk_init(&a->pkey);
    mbedtls_ssl_init(&a->ssl);
    mbedtls_ssl_config_init(&a->conf);

    r = mbedtls_ctr_drbg_seed(&a->ctr_drbg, mbedtls_entropy_func, &a->entropy,
                              (const unsigned char *)pers, strlen(pers));
    if (r != 0)
        goto fail;
    r = mbedtls_x509_crt_parse_file(&a->cert, a->cert_path);
    if (r != 0) {
        snprintf(errbuf, errlen, "cert load %s failed: -0x%04x", a->cert_path, (unsigned)(-r));
        return -1;
    }
    r = mbedtls_pk_parse_keyfile(&a->pkey, a->key_path, NULL, mbedtls_ctr_drbg_random, &a->ctr_drbg);
    if (r != 0) {
        snprintf(errbuf, errlen, "key load %s failed: -0x%04x", a->key_path, (unsigned)(-r));
        return -1;
    }
    r = mbedtls_ssl_config_defaults(&a->conf, MBEDTLS_SSL_IS_CLIENT,
                                    MBEDTLS_SSL_TRANSPORT_STREAM, MBEDTLS_SSL_PRESET_DEFAULT);
    if (r != 0)
        goto fail;
    /* Android Auto requires TLS 1.2 (docs/14 section 4.1). */
    mbedtls_ssl_conf_min_tls_version(&a->conf, MBEDTLS_SSL_VERSION_TLS1_2);
    mbedtls_ssl_conf_max_tls_version(&a->conf, MBEDTLS_SSL_VERSION_TLS1_2);
    /* Phone presents a dynamic certificate; match aasdk / aa_session.py. */
    mbedtls_ssl_conf_authmode(&a->conf, MBEDTLS_SSL_VERIFY_NONE);
    mbedtls_ssl_conf_rng(&a->conf, mbedtls_ctr_drbg_random, &a->ctr_drbg);
    r = mbedtls_ssl_conf_own_cert(&a->conf, &a->cert, &a->pkey);
    if (r != 0)
        goto fail;
    r = mbedtls_ssl_setup(&a->ssl, &a->conf);
    if (r != 0)
        goto fail;
    mbedtls_ssl_set_bio(&a->ssl, a, bio_send, bio_recv, NULL);
    return 0;

fail:
    {
        char m[128];
        mbedtls_strerror(r, m, sizeof(m));
        snprintf(errbuf, errlen, "TLS init failed: -0x%04x (%s)", (unsigned)(-r), m);
    }
    return -1;
}

static void tls_free(app_t *a)
{
    mbedtls_ssl_free(&a->ssl);
    mbedtls_ssl_config_free(&a->conf);
    mbedtls_x509_crt_free(&a->cert);
    mbedtls_pk_free(&a->pkey);
    mbedtls_ctr_drbg_free(&a->ctr_drbg);
    mbedtls_entropy_free(&a->entropy);
    buf_free(&a->tls_in);
    buf_free(&a->tls_out);
}

/* ------------------------------------------------------------------ AA framing */
static int send_msg(app_t *a, uint8_t ch, uint16_t mid, const uint8_t *body, size_t body_len,
                    int control, int plain)
{
    size_t total = 2 + body_len;
    uint8_t *full = (uint8_t *)malloc(total);
    size_t off = 0;
    int rc = 0;
    if (!full)
        return -1;
    full[0] = (uint8_t)(mid >> 8);
    full[1] = (uint8_t)(mid & 0xff);
    if (body_len > 0 && body)
        memcpy(full + 2, body, body_len);

    buf_t wire;
    memset(&wire, 0, sizeof(wire));

    /* Hold tx_mu across encrypt + wire write so TLS record sequence numbers
     * always arrive on the wire in strict order (prevents BAD_RECORD_MAC when
     * cmd_reader_thr and AV_MEDIA_ACK / mic_thr send concurrently).
     * Lock order is always tx_mu -> ssl_mu. */
    pthread_mutex_lock(&a->tx_mu);
    pthread_mutex_lock(&a->ssl_mu);
    while (off < total || total == 0) {
        size_t chunk_len = total - off;
        uint8_t flags = control ? F_CONTROL : 0;
        const uint8_t *payload = full + off;
        size_t payload_len;

        if (chunk_len > MAX_FRAME)
            chunk_len = MAX_FRAME;
        if (off == 0)
            flags |= F_FIRST;
        if (off + chunk_len >= total)
            flags |= F_LAST;

        if (!plain) {
            size_t written = 0;
            a->tls_out.len = 0;
            while (written < chunk_len) {
                int r = mbedtls_ssl_write(&a->ssl, payload + written, chunk_len - written);
                if (r < 0) {
                    rc = -1;
                    break;
                }
                written += (size_t)r;
            }
            if (rc < 0)
                break;
            payload = a->tls_out.data;
            payload_len = a->tls_out.len;
            flags |= F_ENC;
        } else {
            payload_len = chunk_len;
        }

        uint8_t hdr[8];
        size_t hlen = 4;
        hdr[0] = ch;
        hdr[1] = flags;
        hdr[2] = (uint8_t)(payload_len >> 8);
        hdr[3] = (uint8_t)(payload_len & 0xff);
        if ((flags & 3) == F_FIRST) {
            uint32_t t32 = (uint32_t)total;
            hdr[4] = (uint8_t)(t32 >> 24);
            hdr[5] = (uint8_t)(t32 >> 16);
            hdr[6] = (uint8_t)(t32 >> 8);
            hdr[7] = (uint8_t)(t32 & 0xff);
            hlen = 8;
        }
        if (buf_append(&wire, hdr, hlen) < 0 || buf_append(&wire, payload, payload_len) < 0) {
            rc = -1;
            break;
        }
        off += chunk_len;
        if (total == 0)
            break;
    }
    a->tls_out.len = 0;
    pthread_mutex_unlock(&a->ssl_mu);

    free(full);
    if (rc == 0 && wire.len > 0)
        rc = tp_write_raw_locked(a, wire.data, wire.len);
    pthread_mutex_unlock(&a->tx_mu);
    buf_free(&wire);
    return rc;
}

static int recv_msg(app_t *a, int timeout_ms, uint8_t *out_ch, uint8_t *out_flags,
                    uint8_t **out_data, size_t *out_len)
{
    double deadline = now_s() + timeout_ms / 1000.0;
    uint8_t tmp[32768];

    *out_data = NULL;
    *out_len = 0;
    while (!g_stop && !a->end_requested) {
        while (a->rx_buf.len >= 4) {
            uint8_t ch = a->rx_buf.data[0];
            uint8_t flags = a->rx_buf.data[1];
            size_t ln = ((size_t)a->rx_buf.data[2] << 8) | a->rx_buf.data[3];
            uint8_t kind = flags & 3;
            size_t hdr = (kind == F_FIRST) ? 8 : 4;
            if (a->rx_buf.len < hdr + ln)
                break;

            uint8_t *frame = (uint8_t *)malloc(ln > 0 ? ln : 1);
            if (!frame)
                return -1;
            if (ln > 0)
                memcpy(frame, a->rx_buf.data + hdr, ln);
            buf_consume(&a->rx_buf, hdr + ln);

            buf_t dec;
            memset(&dec, 0, sizeof(dec));
            const uint8_t *pay = frame;
            size_t pay_len = ln;

            if (flags & F_ENC) {
                int tls_err = 0;
                pthread_mutex_lock(&a->ssl_mu);
                if (!a->tls_up) {
                    pthread_mutex_unlock(&a->ssl_mu);
                    free(frame);
                    return -1;
                }
                if (buf_append(&a->tls_in, frame, ln) < 0) {
                    pthread_mutex_unlock(&a->ssl_mu);
                    free(frame);
                    return -1;
                }
                /* Drain ALL TLS records carried by this single frame (docs/14 section 4.2). */
                for (;;) {
                    uint8_t pt[16384];
                    int r = mbedtls_ssl_read(&a->ssl, pt, sizeof(pt));
                    if (r > 0) {
                        if (buf_append(&dec, pt, (size_t)r) < 0) {
                            tls_err = -1;
                            break;
                        }
                    } else if (r == MBEDTLS_ERR_SSL_WANT_READ || r == MBEDTLS_ERR_SSL_WANT_WRITE) {
                        break;
                    } else if (r == 0 || r == MBEDTLS_ERR_SSL_PEER_CLOSE_NOTIFY) {
                        tls_err = -2;
                        break;
                    } else {
                        char em[128];
                        mbedtls_strerror(r, em, sizeof(em));
                        say("ERR tls_read -0x%04x %s", (unsigned)(-r), em);
                        tls_err = -1;
                        break;
                    }
                }
                pthread_mutex_unlock(&a->ssl_mu);
                free(frame);
                if (tls_err < 0) {
                    buf_free(&dec);
                    return (tls_err == -2) ? -2 : -1;
                }
                pay = dec.data;
                pay_len = dec.len;
            }

            if (ch >= MAX_CH) {
                if (flags & F_ENC) buf_free(&dec); else free(frame);
                continue;
            }

            if (kind == (F_FIRST | F_LAST)) {
                *out_ch = ch;
                *out_flags = flags;
                if (flags & F_ENC) {
                    *out_data = dec.data;
                    *out_len = dec.len;
                } else {
                    *out_data = frame;
                    *out_len = ln;
                }
                return 1;
            }
            if (kind == F_FIRST) {
                a->parts[ch].len = 0;
                a->parts_active[ch] = 1;
                if (buf_append(&a->parts[ch], pay, pay_len) < 0) {
                    if (flags & F_ENC) buf_free(&dec); else free(frame);
                    return -1;
                }
            } else if (a->parts_active[ch]) {
                if (buf_append(&a->parts[ch], pay, pay_len) < 0) {
                    if (flags & F_ENC) buf_free(&dec); else free(frame);
                    return -1;
                }
                if (kind == F_LAST) {
                    uint8_t *done = (uint8_t *)malloc(a->parts[ch].len > 0 ? a->parts[ch].len : 1);
                    size_t dlen = a->parts[ch].len;
                    if (done && dlen > 0)
                        memcpy(done, a->parts[ch].data, dlen);
                    a->parts[ch].len = 0;
                    a->parts_active[ch] = 0;
                    if (flags & F_ENC) buf_free(&dec); else free(frame);
                    if (!done)
                        return -1;
                    *out_ch = ch;
                    *out_flags = flags;
                    *out_data = done;
                    *out_len = dlen;
                    return 1;
                }
            }
            if (flags & F_ENC) buf_free(&dec); else free(frame);
        }

        double left = (deadline - now_s()) * 1000.0;
        if (left <= 0)
            return 0;
        int wait_ms = (left > 100.0) ? 100 : (int)left;
        if (wait_ms < 1)
            wait_ms = 1;
        int n = tp_read(a, tmp, sizeof(tmp), wait_ms);
        if (n < 0)
            return -2;
        if (n > 0) {
            if (buf_append(&a->rx_buf, tmp, (size_t)n) < 0)
                return -1;
        }
    }
    return 0;
}

static int run_handshake(app_t *a)
{
    uint8_t ver_body[4] = { 0, 1, 0, 1 };
    uint8_t ch = 0, flags = 0;
    uint8_t *data = NULL;
    size_t dlen = 0;
    int r;

    if (send_msg(a, CH_CONTROL, VERSION_REQUEST, ver_body, 4, 0, 1) < 0) {
        say("ERR send_ver failed");
        g_end_reason = "unplugged";
        return -1;
    }
    r = recv_msg(a, 5000, &ch, &flags, &data, &dlen);
    if (r <= 0) {
        say("ERR recv_ver r=%d", r);
        free(data);
        g_end_reason = (r == -2) ? "unplugged" : "need_replug";
        return -1;
    }
    if (ch != CH_CONTROL || dlen < 6) {
        free(data);
        g_end_reason = "error";
        return -1;
    }
    uint16_t mid = (uint16_t)((data[0] << 8) | data[1]);
    uint16_t major = (uint16_t)((data[2] << 8) | data[3]);
    uint16_t minor = (uint16_t)((data[4] << 8) | data[5]);
    uint16_t status = (dlen >= 8) ? (uint16_t)((data[6] << 8) | data[7]) : 0;
    free(data);
    if (mid != VERSION_RESPONSE || status != 0) {
        say("ERR version_mismatch id=%u status=%u", mid, status);
        g_end_reason = "error";
        return -1;
    }
    say("VER %u %u", major, minor);

    double deadline = now_s() + 10.0;
    for (;;) {
        int hs;
        buf_t out_hs;
        memset(&out_hs, 0, sizeof(out_hs));

        pthread_mutex_lock(&a->ssl_mu);
        hs = mbedtls_ssl_handshake(&a->ssl);
        if (a->tls_out.len > 0) {
            buf_append(&out_hs, a->tls_out.data, a->tls_out.len);
            a->tls_out.len = 0;
        }
        pthread_mutex_unlock(&a->ssl_mu);

        if (out_hs.len > 0) {
            int sr = send_msg(a, CH_CONTROL, SSL_HANDSHAKE, out_hs.data, out_hs.len, 0, 1);
            buf_free(&out_hs);
            if (sr < 0) {
                say("ERR send_tls failed");
                g_end_reason = "unplugged";
                return -1;
            }
        }
        if (hs == 0) {
            pthread_mutex_lock(&a->ssl_mu);
            a->tls_up = 1;
            say("TLS %s %s", mbedtls_ssl_get_version(&a->ssl), mbedtls_ssl_get_ciphersuite(&a->ssl));
            pthread_mutex_unlock(&a->ssl_mu);
            return 0;
        }
        if (hs != MBEDTLS_ERR_SSL_WANT_READ && hs != MBEDTLS_ERR_SSL_WANT_WRITE) {
            char em[128];
            mbedtls_strerror(hs, em, sizeof(em));
            say("ERR tls_handshake -0x%04x %s", (unsigned)(-hs), em);
            g_end_reason = "error";
            return -1;
        }

        double left = (deadline - now_s()) * 1000.0;
        if (left <= 0) {
            g_end_reason = "need_replug";
            return -1;
        }
        r = recv_msg(a, (int)left, &ch, &flags, &data, &dlen);
        if (r <= 0) {
            free(data);
            g_end_reason = (r == -2) ? "unplugged" : "need_replug";
            return -1;
        }
        if (ch != CH_CONTROL || dlen < 2 || ((data[0] << 8) | data[1]) != SSL_HANDSHAKE) {
            free(data);
            say("ERR unexpected_during_tls ch=%u", ch);
            g_end_reason = "error";
            return -1;
        }
        pthread_mutex_lock(&a->ssl_mu);
        buf_append(&a->tls_in, data + 2, dlen - 2);
        pthread_mutex_unlock(&a->ssl_mu);
        free(data);
    }
}

/* ------------------------------------------------------------------ video queue + FIFO writer */
static void send_av_ack(app_t *a, uint8_t ch);

static void vq_drop_non_idr_locked(app_t *a, const char *why)
{
    int i;
    for (i = 0; i < a->vq_len; i++) {
        int idx = (a->vq_rd + i) % a->vq_cap;
        free(a->vq[idx].data);
        a->vq[idx].data = NULL;
    }
    a->video_dropped += (uint64_t)a->vq_len;
    for (i = 0; i < a->vq_len; i++)
        a->acks_owed += (a->vq[(a->vq_rd + i) % a->vq_cap].gen == a->vq_gen);
    a->vq_rd = a->vq_wr = a->vq_len = 0;
    a->vq_wait_idr = 1;
    /* The phone sends no IDR on its own; the engine has to ask for one. */
    say("NEED_IDR %s", why);
}

static void video_push(app_t *a, const uint8_t *data, size_t len, int is_ts)
{
    int has_sps_pps = 0, has_idr = 0, has_slice = 0, ends_aud = 0;
    int need_aud;
    uint8_t *copy;
    size_t clen;

    pthread_mutex_lock(&a->vq_mu);
    scan_h264(data, len, &has_sps_pps, &has_idr, &has_slice, &ends_aud, &a->sps_pps);
    need_aud = (a->add_aud && (has_idr || has_slice) && !ends_aud);
    clen = len + (need_aud ? sizeof(AUD_NAL) : 0);

    if (a->save_fd >= 0 && a->saved_bytes + clen <= a->save_max) {
        ssize_t w = write(a->save_fd, data, len);
        if (w > 0) a->saved_bytes += (size_t)w;
        if (need_aud) {
            w = write(a->save_fd, AUD_NAL, sizeof(AUD_NAL));
            if (w > 0) a->saved_bytes += (size_t)w;
        }
    }

    if (is_ts || has_idr || has_slice) {
        a->video_frames++;
        a->video_bytes += len;
        a->last_frame_t = now_s();
        if (!a->video_seen) {
            a->video_seen = 1;
            say("VIDEO");
        }
        if (has_idr)
            say("IDR at frame %llu", (unsigned long long)a->video_frames);
    }

    if (!a->fifo_path) {
        a->acks_owed++;
        pthread_mutex_unlock(&a->vq_mu);
        return;
    }

    if (g_usr1) {
        g_usr1 = 0;
        vq_drop_non_idr_locked(a, "restart");
    }

    if (!has_idr && has_slice && a->vq_wait_idr) {
        a->video_dropped++;
        a->acks_owed++;
        pthread_mutex_unlock(&a->vq_mu);
        return;
    }

    /* Drop queued P-frames when full (keeping SPS/PPS cache). */
    if (has_slice && !has_idr && a->vq_len >= a->max_queue + VQ_SLACK) {
        a->video_dropped++;
        a->acks_owed++;
        vq_drop_non_idr_locked(a, "full");
        pthread_mutex_unlock(&a->vq_mu);
        return;
    }

    if (has_idr && a->vq_wait_idr) {
        /* Prepend cached SPS/PPS if the IDR chunk does not already carry them. */
        size_t pre = (!has_sps_pps && a->sps_pps.len > 0) ? a->sps_pps.len : 0;
        copy = (uint8_t *)malloc(pre + clen);
        if (!copy) {
            a->acks_owed++;
            pthread_mutex_unlock(&a->vq_mu);
            return;
        }
        if (pre > 0)
            memcpy(copy, a->sps_pps.data, pre);
        memcpy(copy + pre, data, len);
        if (need_aud)
            memcpy(copy + pre + len, AUD_NAL, sizeof(AUD_NAL));
        clen += pre;
        a->vq_wait_idr = 0;
    } else {
        copy = (uint8_t *)malloc(clen);
        if (!copy) {
            a->acks_owed++;
            pthread_mutex_unlock(&a->vq_mu);
            return;
        }
        memcpy(copy, data, len);
        if (need_aud)
            memcpy(copy + len, AUD_NAL, sizeof(AUD_NAL));
    }

    if (a->vq_len >= a->vq_cap) {
        free(a->vq[a->vq_rd].data);
        a->vq_rd = (a->vq_rd + 1) % a->vq_cap;
        a->vq_len--;
        a->video_dropped++;
        a->acks_owed++;
    }
    a->vq[a->vq_wr].data = copy;
    a->vq[a->vq_wr].len = clen;
    a->vq[a->vq_wr].is_idr = has_idr;
    a->vq[a->vq_wr].gen = a->vq_gen;
    a->vq[a->vq_wr].is_cfg = (!has_idr && !has_slice && has_sps_pps);
    a->vq_wr = (a->vq_wr + 1) % a->vq_cap;
    a->vq_len++;
    pthread_cond_signal(&a->vq_cv);
    pthread_mutex_unlock(&a->vq_mu);
}

/* The phone keeps at most max_unacked frames in flight. Acking a frame only once it has left the
 * queue makes a slow decoder slow the phone down instead of overflowing the queue. */
static void send_owed_acks(app_t *a)
{
    int n;
    pthread_mutex_lock(&a->vq_mu);
    n = a->acks_owed;
    a->acks_owed = 0;
    pthread_mutex_unlock(&a->vq_mu);
    while (n-- > 0)
        send_av_ack(a, CH_VIDEO);
}

static int write_fifo_all(app_t *a, int fd, const uint8_t *p, size_t n)
{
    while (n > 0 && !g_stop && !a->vq_stop) {
        struct pollfd pfd;
        int pr;
        if (g_usr1)
            return -2;
        pfd.fd = fd;
        pfd.events = POLLOUT;
        pfd.revents = 0;
        pr = poll(&pfd, 1, 100);
        if (pr == 0)
            continue;
        if (pr < 0) {
            if (errno == EINTR) {
                if (g_usr1)
                    return -2;
                continue;
            }
            return -1;
        }
        if (pfd.revents & (POLLERR | POLLHUP | POLLNVAL))
            return -1;
        ssize_t w = write(fd, p, n);
        if (w < 0) {
            if (errno == EINTR) {
                if (g_usr1)
                    return -2;
                continue;
            }
            if (errno == EAGAIN)
                continue;
            return -1;
        }
        p += w;
        n -= (size_t)w;
    }
    return (n == 0) ? 0 : -1;
}

static void *video_writer_thr(void *arg)
{
    app_t *a = (app_t *)arg;
    int fd = -1;

    while (!g_stop && !a->vq_stop) {
        if (fd < 0) {
            fd = open(a->fifo_path, O_WRONLY | O_NONBLOCK);
            if (fd < 0) {
                usleep(25000);
                continue;
            }
            /* Keep fd O_NONBLOCK so poll() in write_fifo_all lets stop/SIGUSR1 exit immediately. */
        }

        pthread_mutex_lock(&a->vq_mu);
        while (a->vq_len == 0 && !g_stop && !a->vq_stop) {
            struct timespec ts;
            real_ts(&ts);
            ts.tv_nsec += 50000000L;
            if (ts.tv_nsec >= 1000000000L) {
                ts.tv_sec += 1;
                ts.tv_nsec -= 1000000000L;
            }
            pthread_cond_timedwait(&a->vq_cv, &a->vq_mu, &ts);
        }
        if (g_usr1) {
            g_usr1 = 0;
            vq_drop_non_idr_locked(a, "restart");
        }
        if (a->vq_len == 0) {
            pthread_mutex_unlock(&a->vq_mu);
            continue;
        }
        vitem_t it = a->vq[a->vq_rd];
        a->vq[a->vq_rd].data = NULL;
        a->vq_rd = (a->vq_rd + 1) % a->vq_cap;
        a->vq_len--;
        a->write_start_t = now_s();
        pthread_mutex_unlock(&a->vq_mu);

        int wr = write_fifo_all(a, fd, it.data, it.len);
        free(it.data);

        pthread_mutex_lock(&a->vq_mu);
        a->write_start_t = 0.0;
        a->acks_owed += (it.gen == a->vq_gen);
        if (wr == -1) {
            close(fd);
            fd = -1;
            vq_drop_non_idr_locked(a, "decoder gone");
        }
        pthread_mutex_unlock(&a->vq_mu);
        send_owed_acks(a);
    }
    if (fd >= 0)
        close(fd);
    return NULL;
}

/* ------------------------------------------------------------------ audio / mic / ack */
static void send_av_ack(app_t *a, uint8_t ch)
{
    int64_t sid;
    uint8_t body[32];
    size_t blen;
    pthread_mutex_lock(&a->sess_mu);
    sid = a->av_session[ch];
    pthread_mutex_unlock(&a->sess_mu);
    blen = pb_encode_ack(body, sid, 1);
    (void)send_msg(a, ch, AV_ACK, body, blen, 0, 0);
}

static void forward_audio_udp(app_t *a, int idx, const uint8_t *pcm, size_t len)
{
    size_t off = 0;
    a->audio_bytes[idx] += len;
    if (a->aud_fd[idx] < 0)
        return;
    while (off < len) {
        size_t chunk = len - off;
        if (chunk > 8192)
            chunk = 8192;
        (void)sendto(a->aud_fd[idx], pcm + off, chunk, MSG_DONTWAIT,
                     (struct sockaddr *)&a->aud_dst[idx], sizeof(a->aud_dst[idx]));
        off += chunk;
    }
}

static void *mic_thread(void *arg)
{
    app_t *a = (app_t *)arg;
    uint8_t pkt[8192 + 8];
    uint8_t silence[3200 + 8];
    memset(silence, 0, sizeof(silence));

    while (!g_stop && !a->end_requested) {
        if (a->mic_fd >= 0) {
            struct pollfd pfd;
            pfd.fd = a->mic_fd;
            pfd.events = POLLIN;
            pfd.revents = 0;
            if (poll(&pfd, 1, 50) > 0 && (pfd.revents & POLLIN)) {
                ssize_t n = recv(a->mic_fd, pkt + 8, 8192, 0);
                if (n > 0 && a->mic_open) {
                    uint64_t ts = mono_us();
                    int i;
                    for (i = 0; i < 8; i++)
                        pkt[i] = (uint8_t)(ts >> (56 - i * 8));
                    a->mic_last_real = now_s();
                    a->mic_last_sent = a->mic_last_real;
                    a->mic_sent += (uint64_t)n;
                    (void)send_msg(a, CH_MIC, AV_MEDIA_TS, pkt, 8 + (size_t)n, 0, 0);
                }
            }
        } else {
            usleep(50000);
        }
        /* Keep the mic stream alive with 100 ms silence while open and no capture packet arrived. */
        if (a->mic_open) {
            double t = now_s();
            if (t - a->mic_last_real >= 0.25 && t - a->mic_last_sent >= 0.1) {
                uint64_t ts = mono_us();
                int i;
                for (i = 0; i < 8; i++)
                    silence[i] = (uint8_t)(ts >> (56 - i * 8));
                a->mic_last_sent = t;
                a->mic_sent += 3200;
                (void)send_msg(a, CH_MIC, AV_MEDIA_TS, silence, sizeof(silence), 0, 0);
            }
        }
    }
    return NULL;
}

/* ------------------------------------------------------------------ stdin command reader */
static void *cmd_reader_thr(void *arg)
{
    app_t *a = (app_t *)arg;
    buf_t inb;
    uint8_t tmp[4096];
    memset(&inb, 0, sizeof(inb));

    while (!g_stop && !a->end_requested) {
        struct pollfd pfd;
        int pr;
        pfd.fd = STDIN_FILENO;
        pfd.events = POLLIN;
        pfd.revents = 0;
        pr = poll(&pfd, 1, 100);
        if (pr == 0)
            continue;
        if (pr < 0) {
            if (errno == EINTR)
                continue;
            break;
        }
        ssize_t n = read(STDIN_FILENO, tmp, sizeof(tmp));
        if (n <= 0) {
            g_end_reason = "eof";
            a->end_requested = 1;
            break;
        }
        if (buf_append(&inb, tmp, (size_t)n) < 0) {
            inb.len = 0;
            continue;
        }
        for (;;) {
            uint8_t *nl = (uint8_t *)memchr(inb.data, '\n', inb.len);
            if (!nl)
                break;
            size_t llen = (size_t)(nl - inb.data);
            char *line = (char *)malloc(llen + 1);
            if (line) {
                memcpy(line, inb.data, llen);
                line[llen] = '\0';
                while (llen > 0 && line[llen - 1] == '\r')
                    line[--llen] = '\0';
                if (strcmp(line, "QUIT") == 0 || strcmp(line, "STOP") == 0) {
                    free(line);
                    g_end_reason = "quit";
                    a->end_requested = 1;
                    break;
                } else if (strncmp(line, "MIC ", 4) == 0) {
                    a->mic_open = (line[4] == '1') ? 1 : 0;
                } else if (strncmp(line, "SEND ", 5) == 0 || strncmp(line, "SENDP ", 6) == 0) {
                    int is_plain = (line[4] == 'P');
                    char *p = line + (is_plain ? 6 : 5);
                    char *sp1 = strchr(p, ' ');
                    char *sp2 = sp1 ? strchr(sp1 + 1, ' ') : NULL;
                    char *sp3 = sp2 ? strchr(sp2 + 1, ' ') : NULL;
                    if (sp1 && sp2 && sp3) {
                        *sp1++ = '\0';
                        *sp2++ = '\0';
                        *sp3++ = '\0';
                        unsigned ch = (unsigned)strtoul(p, NULL, 10);
                        unsigned flags = (unsigned)strtoul(sp1, NULL, 10);
                        unsigned mid = (unsigned)strtoul(sp2, NULL, 10);
                        uint8_t *body = NULL;
                        size_t blen = 0;
                        if (!is_plain && !a->auth_sent) {
                            /* The phone drops an encrypted record that arrives before
                             * AUTH_COMPLETE, so its record counter falls behind ours and
                             * the next one fails with BAD_RECORD_MAC. Never send it. */
                            say("ERR early_send ch=%u mid=%u dropped", ch, mid);
                        } else if (b64_decode(sp3, &body, &blen) == 0) {
                            if (is_plain)
                                a->auth_sent = 1;
                            int sr = send_msg(a, (uint8_t)ch, (uint16_t)mid, body, blen,
                                              (flags & F_CONTROL) != 0, is_plain);
                            free(body);
                            if (sr < 0) {
                                free(line);
                                g_end_reason = "unplugged";
                                a->end_requested = 1;
                                break;
                            }
                        }
                    }
                }
                free(line);
            }
            buf_consume(&inb, (size_t)(nl - inb.data) + 1);
        }
    }
    buf_free(&inb);
    return NULL;
}

/* ------------------------------------------------------------------ stats writer */
static void write_stats(app_t *a)
{
    char tmp[320];
    FILE *f;
    double now = now_s();
    double busy = 0.0;
    uint64_t vf, vb, vd, am, as, ay, ms;
    int qlen;
    double last_f;

    if (!a->stats_path)
        return;
    pthread_mutex_lock(&a->vq_mu);
    vf = a->video_frames;
    vb = a->video_bytes;
    vd = a->video_dropped;
    qlen = a->vq_len;
    last_f = a->last_frame_t;
    if (a->write_start_t > 0.0)
        busy = now - a->write_start_t;
    pthread_mutex_unlock(&a->vq_mu);
    am = a->audio_bytes[0];
    as = a->audio_bytes[1];
    ay = a->audio_bytes[2];
    ms = a->mic_sent;

    snprintf(tmp, sizeof(tmp), "%s.tmp", a->stats_path);
    f = fopen(tmp, "w");
    if (!f)
        return;
    fprintf(f, "video_frames=%llu\nvideo_bytes=%llu\ndropped=%llu\nqueue=%d\n"
               "write_busy=%.2f\nlast_frame=%.3f\naudio_media=%llu\naudio_speech=%llu\n"
               "audio_system=%llu\nmic_sent=%llu\ntls_ok=%d\n",
            (unsigned long long)vf, (unsigned long long)vb, (unsigned long long)vd, qlen,
            busy, last_f, (unsigned long long)am, (unsigned long long)as,
            (unsigned long long)ay, (unsigned long long)ms, a->tls_up);
    fclose(f);
    rename(tmp, a->stats_path);
}

static void *stats_thread(void *arg)
{
    app_t *a = (app_t *)arg;
    while (!g_stop && !a->end_requested) {
        if (a->die_with_parent && getppid() != a->orig_ppid) {
            g_end_reason = "parent_gone";
            a->end_requested = 1;
            break;
        }
        write_stats(a);
        usleep(500000);
    }
    write_stats(a);
    return NULL;
}

/* ------------------------------------------------------------------ UDP socket helpers */
static int open_udp_sender(int port, struct sockaddr_in *dst)
{
    int fd;
    if (port <= 0)
        return -1;
    fd = socket(AF_INET, SOCK_DGRAM, 0);
    if (fd < 0)
        return -1;
    memset(dst, 0, sizeof(*dst));
    dst->sin_family = AF_INET;
    dst->sin_port = htons((uint16_t)port);
    dst->sin_addr.s_addr = htonl(INADDR_LOOPBACK);
    return fd;
}

static int open_udp_listener(int port)
{
    int fd, one = 1;
    struct sockaddr_in sin;
    if (port <= 0)
        return -1;
    fd = socket(AF_INET, SOCK_DGRAM, 0);
    if (fd < 0)
        return -1;
    setsockopt(fd, SOL_SOCKET, SO_REUSEADDR, &one, sizeof(one));
    memset(&sin, 0, sizeof(sin));
    sin.sin_family = AF_INET;
    sin.sin_port = htons((uint16_t)port);
    sin.sin_addr.s_addr = htonl(INADDR_LOOPBACK);
    if (bind(fd, (struct sockaddr *)&sin, sizeof(sin)) < 0) {
        close(fd);
        return -1;
    }
    return fd;
}

/* ------------------------------------------------------------------ main */
int main(int argc, char **argv)
{
    app_t a;
    int i;
    char errbuf[256];
    int arg_tcp = 0;

    memset(&a, 0, sizeof(a));
    a.tcp_fd = -1;
    a.usb.fd = -1;
    a.save_fd = -1;
    a.aud_fd[0] = a.aud_fd[1] = a.aud_fd[2] = -1;
    a.mic_fd = -1;
    a.max_queue = 4;
    a.add_aud = 1;
    a.usb_opts.reset_stale = 1;
    a.usb_opts.wait_timeout_s = 15;
    a.usb_opts.stop_flag = &g_stop;
    a.orig_ppid = getppid();
    pthread_mutex_init(&a.ssl_mu, NULL);
    pthread_mutex_init(&a.tx_mu, NULL);
    pthread_mutex_init(&a.sess_mu, NULL);
    pthread_mutex_init(&a.vq_mu, NULL);
    pthread_cond_init(&a.vq_cv, NULL);

    for (i = 1; i < argc; i++) {
        const char *k = argv[i];
        if (strcmp(k, "--version") == 0) {
            printf("aastream %s (mbedTLS 3.6 LTS)\n", VERSION_STR);
            return 0;
        } else if (strcmp(k, "--usb") == 0) {
            a.use_usb = 1;
        } else if (strcmp(k, "--no-reset") == 0) {
            a.no_reset = 1;
        } else if (strcmp(k, "--no-reset-stale") == 0) {
            a.usb_opts.reset_stale = 0;
        } else if (strcmp(k, "--die-with-parent") == 0) {
            a.die_with_parent = 1;
        } else if (strcmp(k, "--port") == 0 && i + 1 < argc) {
            a.usb_opts.port_filter = argv[++i];
        } else if (strcmp(k, "--vid") == 0 && i + 1 < argc) {
            if (a.usb_opts.n_extra_vids < AA_MAX_EXTRA_VIDS)
                a.usb_opts.extra_vids[a.usb_opts.n_extra_vids++] = (uint16_t)strtoul(argv[++i], NULL, 16);
            else
                i++;
        } else if (strcmp(k, "--tcp") == 0 && i + 1 < argc) {
            const char *hp = argv[++i];
            const char *col = strrchr(hp, ':');
            if (!col) {
                fprintf(stderr, "invalid --tcp HOST:PORT\n");
                return 2;
            }
            size_t hl = (size_t)(col - hp);
            if (hl >= sizeof(a.tcp_host)) hl = sizeof(a.tcp_host) - 1;
            memcpy(a.tcp_host, hp, hl);
            a.tcp_host[hl] = '\0';
            a.tcp_port = atoi(col + 1);
            arg_tcp = 1;
        } else if (strcmp(k, "--cert") == 0 && i + 1 < argc) {
            a.cert_path = argv[++i];
        } else if (strcmp(k, "--key") == 0 && i + 1 < argc) {
            a.key_path = argv[++i];
        } else if (strcmp(k, "--video-fifo") == 0 && i + 1 < argc) {
            a.fifo_path = argv[++i];
        } else if (strcmp(k, "--stats") == 0 && i + 1 < argc) {
            a.stats_path = argv[++i];
        } else if (strcmp(k, "--save-video") == 0 && i + 1 < argc) {
            a.save_path = argv[++i];
        } else if (strcmp(k, "--save-max") == 0 && i + 1 < argc) {
            a.save_max = (size_t)strtoull(argv[++i], NULL, 10);
        } else if (strcmp(k, "--max-queue") == 0 && i + 1 < argc) {
            a.max_queue = atoi(argv[++i]);
            if (a.max_queue < 1) a.max_queue = 1;
            if (a.max_queue > 300) a.max_queue = 300;
        } else if (strcmp(k, "--aud") == 0 && i + 1 < argc) {
            a.add_aud = atoi(argv[++i]) ? 1 : 0;
        } else if (strcmp(k, "--media-port") == 0 && i + 1 < argc) {
            a.aud_fd[0] = open_udp_sender(atoi(argv[++i]), &a.aud_dst[0]);
        } else if (strcmp(k, "--speech-port") == 0 && i + 1 < argc) {
            a.aud_fd[1] = open_udp_sender(atoi(argv[++i]), &a.aud_dst[1]);
        } else if (strcmp(k, "--system-port") == 0 && i + 1 < argc) {
            a.aud_fd[2] = open_udp_sender(atoi(argv[++i]), &a.aud_dst[2]);
        } else if (strcmp(k, "--mic-port") == 0 && i + 1 < argc) {
            a.mic_port = atoi(argv[++i]);
            a.mic_fd = open_udp_listener(a.mic_port);
        } else {
            fprintf(stderr, "unknown argument: %s\n", k);
            return 2;
        }
    }

    if ((!a.use_usb && !arg_tcp) || !a.cert_path || !a.key_path) {
        fprintf(stderr, "usage: aastream (--usb | --tcp HOST:PORT) --cert PEM --key PEM [opts]\n");
        return 2;
    }

    signal(SIGPIPE, SIG_IGN);
    signal(SIGTERM, on_sigterm);
    signal(SIGINT, on_sigterm);
    signal(SIGUSR1, on_sigusr1);

    a.vq_cap = a.max_queue + VQ_SLACK + 8;
    a.vq = (vitem_t *)calloc((size_t)a.vq_cap, sizeof(vitem_t));
    if (!a.vq) {
        say("ERR oom");
        say("END error");
        return 1;
    }

    if (a.save_path && a.save_max > 0)
        a.save_fd = open(a.save_path, O_WRONLY | O_CREAT | O_TRUNC, 0644);

    if (tls_init(&a, errbuf, sizeof(errbuf)) < 0) {
        say("ERR %s", errbuf);
        say("END error");
        return 1;
    }

    if (a.use_usb) {
        if (aa_usb_open_accessory(&a.usb, &a.usb_opts, errbuf, sizeof(errbuf)) < 0) {
            say("ERR %s", errbuf);
            say("END error");
            tls_free(&a);
            return 1;
        }
    } else {
        a.tcp_fd = tcp_connect(a.tcp_host, a.tcp_port, errbuf, sizeof(errbuf));
        if (a.tcp_fd < 0) {
            say("ERR %s", errbuf);
            say("END error");
            tls_free(&a);
            return 1;
        }
    }

    if (run_handshake(&a) < 0) {
        say("END %s", g_end_reason);
        g_exit_code = (strcmp(g_end_reason, "need_replug") == 0) ? 2 : 1;
        goto cleanup;
    }

    if (a.fifo_path) {
        if (pthread_create(&a.video_thr, NULL, video_writer_thr, &a) == 0)
            a.video_thr_started = 1;
    }
    if (pthread_create(&a.rx_cmd_thr, NULL, cmd_reader_thr, &a) == 0)
        a.rx_cmd_thr_started = 1;
    if (pthread_create(&a.mic_thr, NULL, mic_thread, &a) == 0)
        a.mic_thr_started = 1;
    if (pthread_create(&a.stats_thr, NULL, stats_thread, &a) == 0)
        a.stats_thr_started = 1;

    while (!g_stop && !a.end_requested) {
        uint8_t ch = 0, flags = 0;
        uint8_t *data = NULL;
        size_t dlen = 0;
        send_owed_acks(&a);
        int r = recv_msg(&a, 200, &ch, &flags, &data, &dlen);
        if (r == 0)
            continue;
        if (r < 0) {
            say("ERR recv_msg r=%d", r);
            g_end_reason = (r == -2) ? "unplugged" : "error";
            free(data);
            break;
        }
        if (dlen < 2) {
            free(data);
            continue;
        }
        uint16_t mid = (uint16_t)((data[0] << 8) | data[1]);
        const uint8_t *body = data + 2;
        size_t blen = dlen - 2;

        if (ch == CH_VIDEO && (mid == AV_MEDIA_TS || mid == AV_MEDIA)) {
            if (mid == AV_MEDIA_TS && blen >= 8)
                video_push(&a, body + 8, blen - 8, 1);
            else if (mid == AV_MEDIA)
                video_push(&a, body, blen, 0);
            send_owed_acks(&a);
            free(data);
            continue;
        }
        if ((ch == CH_MEDIA || ch == CH_SPEECH || ch == CH_SYSTEM) &&
            (mid == AV_MEDIA_TS || mid == AV_MEDIA)) {
            int idx = (int)(ch - CH_MEDIA);
            if (mid == AV_MEDIA_TS && blen >= 8)
                forward_audio_udp(&a, idx, body + 8, blen - 8);
            else if (mid == AV_MEDIA)
                forward_audio_udp(&a, idx, body, blen);
            send_av_ack(&a, ch);
            free(data);
            continue;
        }
        if (ch == CH_MIC && mid == AV_ACK) {
            free(data);
            continue;
        }
        if ((ch == CH_VIDEO || ch == CH_MEDIA || ch == CH_SPEECH || ch == CH_SYSTEM) &&
            mid == AV_START) {
            int64_t sid = pb_parse_av_session(body, blen);
            pthread_mutex_lock(&a.sess_mu);
            a.av_session[ch] = sid;
            pthread_mutex_unlock(&a.sess_mu);
            if (ch == CH_VIDEO) {
                /* Acks for the previous stream would widen the new stream's window. */
                pthread_mutex_lock(&a.vq_mu);
                a.vq_gen++;
                a.acks_owed = 0;
                pthread_mutex_unlock(&a.vq_mu);
            }
        }

        /* Forward control / setup / input / sensor / nav / media_info / bluetooth to Python. */
        if (blen > 0) {
            char *b64 = b64_encode(body, blen);
            if (b64) {
                say("MSG %u %u %u %s", ch, flags, mid, b64);
                free(b64);
            }
        } else {
            say("MSG %u %u %u -", ch, flags, mid);
        }
        free(data);
    }

    say("EOF %llu", (unsigned long long)a.video_frames);
    say("END %s", g_end_reason);

cleanup:
    a.end_requested = 1;
    pthread_mutex_lock(&a.vq_mu);
    a.vq_stop = 1;
    pthread_cond_broadcast(&a.vq_cv);
    pthread_mutex_unlock(&a.vq_mu);
    if (a.use_usb)
        aa_usb_abort(&a.usb);
    if (a.stats_thr_started)
        pthread_join(a.stats_thr, NULL);
    if (a.mic_thr_started)
        pthread_join(a.mic_thr, NULL);
    if (a.video_thr_started)
        pthread_join(a.video_thr, NULL);
    if (a.rx_cmd_thr_started)
        pthread_join(a.rx_cmd_thr, NULL);
    if (a.use_usb)
        aa_usb_close(&a.usb, !a.no_reset);
    if (a.tcp_fd >= 0)
        close(a.tcp_fd);
    for (i = 0; i < 3; i++)
        if (a.aud_fd[i] >= 0) close(a.aud_fd[i]);
    if (a.mic_fd >= 0)
        close(a.mic_fd);
    if (a.save_fd >= 0)
        close(a.save_fd);
    for (i = 0; i < a.vq_cap; i++)
        free(a.vq[i].data);
    free(a.vq);
    buf_free(&a.sps_pps);
    buf_free(&a.rx_buf);
    for (i = 0; i < MAX_CH; i++)
        buf_free(&a.parts[i]);
    tls_free(&a);
    return (int)g_exit_code;
}
