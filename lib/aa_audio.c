/* aaaudio: Android Auto PCM audio mixer + optional cabin mic forwarder (G80 head unit).
 *
 * Accepts raw S16_LE PCM datagrams on three loopback UDP ports printed at startup:
 *   media  48 kHz stereo (from Android Auto CH_MEDIA=4)
 *   speech 16 kHz mono   (from Android Auto CH_SPEECH=5, upsampled 3x to 48 kHz stereo)
 *   system 16 kHz mono   (from Android Auto CH_SYSTEM=6, upsampled 3x to 48 kHz stereo)
 *
 * Mixes speech/system over media (ducking media by -14 dB while speech is audible) and writes
 * S16_LE 48 kHz stereo to --player (aplay -D hw:0,1), or routes speech/system alone to
 * --voice-player (aplay -D plughw:0,0) when play=2 (directions over the car's own radio/SiriusXM).
 *
 * When --mic-rec and --mic-port are provided, "mic 1" starts capturing from the cabin mic
 * (hw:1,0,3 stereo 16 kHz, left channel, matching the factory AppVR contract) and sends 20 ms
 * S16_LE mono packets to aastream's loopback --mic-port.
 *
 * stdin commands (EOF = quit):
 *   play 0|1|2
 *   vmute 0|1
 *   level DB        (speech/system volume, -12..12 dB)
 *   vlevel DB       (assistant mic gain, -12..12 dB)
 *   mic 0|1
 *   quit
 * stdout events:
 *   port media N | port speech N | port system N
 *   audible media | quiet media | audible voice | quiet voice
 *   player start | player ready | player end RC
 *   mic start | mic stop
 *   st media_pkts=.. speech_pkts=.. system_pkts=.. mic_pkts=.. under=.. over=..
 */
#define _GNU_SOURCE
#include <arpa/inet.h>
#include <errno.h>
#include <fcntl.h>
#include <netinet/in.h>
#include <poll.h>
#include <pthread.h>
#include <signal.h>
#include <stdarg.h>
#include <stdint.h>
#include <stdio.h>
#include <stdlib.h>
#include <string.h>
#include <sys/socket.h>
#ifdef __linux__
#include <sys/syscall.h>
#endif
#include <sys/wait.h>
#include <time.h>
#include <unistd.h>

#include "cperr.h"
#include "cplevel.h"

#define RATE          48000
#define BLOCK         480               /* 10 ms at 48 kHz */
#define RING          (3 * RATE)        /* 3 s per lane */
#define AUDIBLE_PEAK  48
#define VOICE_QUIET   700               /* ms */
#define MEDIA_QUIET   1500              /* ms */
#define PIPE_BYTES    4096

#ifndef F_SETPIPE_SZ
#define F_SETPIPE_SZ 1031
#endif

enum { L_MEDIA = 0, L_SPEECH = 1, L_SYSTEM = 2 };

typedef struct {
    const char *name;
    int fd;
    int port;
    int is_mono_16k;
    int16_t *ring;
    unsigned rd, fill;
    int64_t heard_ms;
    int told;
    unsigned long pkts, over;
} lane_t;

static lane_t L[3] = {
    { .name = "media",  .fd = -1, .is_mono_16k = 0 },
    { .name = "speech", .fd = -1, .is_mono_16k = 1 },
    { .name = "system", .fd = -1, .is_mono_16k = 1 },
};

static pthread_mutex_t g_mu = PTHREAD_MUTEX_INITIALIZER;
static pthread_mutex_t g_say_mu = PTHREAD_MUTEX_INITIALIZER;
static volatile int g_stop = 0;
static volatile int g_play_mode = 0;    /* 0=off, 1=main(hw:0,1), 2=voice-only(plughw:0,0) */
static volatile int g_vmute = 0;
static volatile float g_voice_gain = 1.0f;
static volatile float g_mic_gain = 1.0f;
static volatile int g_mic_on = 0;
static const char *g_player_cmd = NULL;
static const char *g_voice_cmd = NULL;
static const char *g_mic_cmd = NULL;
static int g_mic_port = 0;
static unsigned long g_under = 0;
static unsigned long g_mic_pkts = 0;
static int g_voice_told = 0;
static int64_t g_voice_heard_ms = 0;
static int16_t g_last_16k[2] = { 0, 0 };

static int64_t mono_ms(void)
{
    struct timespec ts;
#ifdef __linux__
    syscall(SYS_clock_gettime, CLOCK_MONOTONIC, &ts);
#else
    clock_gettime(CLOCK_MONOTONIC, &ts);
#endif
    return (int64_t)ts.tv_sec * 1000 + ts.tv_nsec / 1000000;
}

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

static int open_udp_any(int *out_port)
{
    int fd = socket(AF_INET, SOCK_DGRAM, 0);
    struct sockaddr_in sin;
    socklen_t sl = sizeof(sin);
    if (fd < 0)
        return -1;
    memset(&sin, 0, sizeof(sin));
    sin.sin_family = AF_INET;
    sin.sin_addr.s_addr = htonl(INADDR_LOOPBACK);
    sin.sin_port = 0;
    if (bind(fd, (struct sockaddr *)&sin, sizeof(sin)) < 0) {
        close(fd);
        return -1;
    }
    if (getsockname(fd, (struct sockaddr *)&sin, &sl) < 0) {
        close(fd);
        return -1;
    }
    *out_port = (int)ntohs(sin.sin_port);
    return fd;
}

static void ring_push_stereo(lane_t *ln, const int16_t *pcm, unsigned frames)
{
    unsigned i;
    for (i = 0; i < frames; i++) {
        unsigned wr;
        if (ln->fill >= RING) {
            ln->rd = (ln->rd + 1) % RING;
            ln->fill--;
            ln->over++;
        }
        wr = (ln->rd + ln->fill) % RING;
        ln->ring[wr * 2] = pcm[i * 2];
        ln->ring[wr * 2 + 1] = pcm[i * 2 + 1];
        ln->fill++;
    }
}

static void ring_push_mono16k(lane_t *ln, int idx, const int16_t *s, unsigned n)
{
    int16_t prev = g_last_16k[idx - 1];
    unsigned i;
    for (i = 0; i < n; i++) {
        int16_t cur = s[i];
        int16_t s0 = (int16_t)((prev * 2 + cur) / 3);
        int16_t s1 = (int16_t)((prev + cur * 2) / 3);
        int16_t tri[6] = { s0, s0, s1, s1, cur, cur };
        ring_push_stereo(ln, tri, 3);
        prev = cur;
    }
    g_last_16k[idx - 1] = prev;
}

static void *rx_thread(void *arg)
{
    int idx = (int)(intptr_t)arg;
    lane_t *ln = &L[idx];
    uint8_t buf[8192];

    while (!g_stop) {
        struct pollfd pfd;
        int pr;
        ssize_t n;
        int16_t peak = 0;
        unsigned i;
        int64_t now;

        pfd.fd = ln->fd;
        pfd.events = POLLIN;
        pfd.revents = 0;
        pr = poll(&pfd, 1, 100);
        if (pr <= 0 || !(pfd.revents & POLLIN))
            continue;
        n = recv(ln->fd, buf, sizeof(buf), 0);
        if (n < 2)
            continue;

        now = mono_ms();
        const int16_t *samples = (const int16_t *)buf;
        unsigned ns = (unsigned)(n / 2);
        for (i = 0; i < ns; i++) {
            int16_t a = samples[i] < 0 ? (int16_t)(-samples[i]) : samples[i];
            if (samples[i] == -32768) a = 32767;
            if (a > peak) peak = a;
        }

        pthread_mutex_lock(&g_mu);
        ln->pkts++;
        if (ln->is_mono_16k) {
            if (!g_vmute)
                ring_push_mono16k(ln, idx, samples, ns);
            if (!g_vmute && peak >= AUDIBLE_PEAK) {
                g_voice_heard_ms = now;
                if (!g_voice_told) {
                    g_voice_told = 1;
                    say("audible voice");
                }
            }
        } else {
            ring_push_stereo(ln, samples, ns / 2);
            if (peak >= AUDIBLE_PEAK) {
                ln->heard_ms = now;
                if (!ln->told) {
                    ln->told = 1;
                    say("audible media");
                }
            }
        }
        pthread_mutex_unlock(&g_mu);
    }
    return NULL;
}

static pid_t spawn_child_pipe(const char *cmd, int is_write, int *out_fd)
{
    int p[2];
    int errfd;
    pid_t pid;
    if (!cmd || !cmd[0])
        return -1;
    if (pipe(p) < 0)
        return -1;
#ifdef F_SETPIPE_SZ
    fcntl(p[is_write ? 1 : 0], F_SETPIPE_SZ, PIPE_BYTES);
#endif
    errfd = aaerr_open();
    pid = fork();
    if (pid < 0) {
        close(p[0]);
        close(p[1]);
        if (errfd >= 0) close(errfd);
        return -1;
    }
    if (pid == 0) {
        setpgid(0, 0);
        if (is_write) {
            dup2(p[0], STDIN_FILENO);
            close(p[0]);
            close(p[1]);
            int devn = open("/dev/null", O_WRONLY);
            if (devn >= 0) { dup2(devn, STDOUT_FILENO); close(devn); }
        } else {
            dup2(p[1], STDOUT_FILENO);
            close(p[0]);
            close(p[1]);
            int devn = open("/dev/null", O_RDONLY);
            if (devn >= 0) { dup2(devn, STDIN_FILENO); close(devn); }
        }
        if (errfd >= 0) {
            dup2(errfd, STDERR_FILENO);
            close(errfd);
        }
        execl("/bin/sh", "sh", "-c", cmd, (char *)NULL);
        _exit(127);
    }
    if (is_write) {
        close(p[0]);
        *out_fd = p[1];
    } else {
        close(p[1]);
        *out_fd = p[0];
    }
    if (errfd >= 0)
        close(errfd);
    return pid;
}

static void stop_child(pid_t *pid, int *fd)
{
    int st = 0, tries = 0;
    if (*fd >= 0) {
        close(*fd);
        *fd = -1;
    }
    if (*pid <= 0)
        return;
    kill(-(*pid), SIGTERM);
    while (tries++ < 15) {
        if (waitpid(*pid, &st, WNOHANG) == *pid) {
            *pid = -1;
            return;
        }
        usleep(20000);
    }
    kill(-(*pid), SIGKILL);
    (void)waitpid(*pid, &st, WNOHANG);
    *pid = -1;
}

static void pop_stereo(lane_t *ln, int16_t *out, unsigned frames)
{
    unsigned i;
    for (i = 0; i < frames; i++) {
        if (ln->fill > 0) {
            out[i * 2] = ln->ring[ln->rd * 2];
            out[i * 2 + 1] = ln->ring[ln->rd * 2 + 1];
            ln->rd = (ln->rd + 1) % RING;
            ln->fill--;
        } else {
            out[i * 2] = 0;
            out[i * 2 + 1] = 0;
        }
    }
}

static void *mixer_thread(void *arg)
{
    (void)arg;
    int cur_mode = 0;
    pid_t pid = -1;
    int pfd = -1;
    int16_t mblk[BLOCK * 2], sblk[BLOCK * 2], yblk[BLOCK * 2], oblock[BLOCK * 2];
    int64_t last_st = mono_ms();
    float duck = 1.0f;

    while (!g_stop) {
        int want = g_play_mode;
        int64_t now = mono_ms();

        /* Check silence timeouts */
        pthread_mutex_lock(&g_mu);
        if (L[L_MEDIA].told && now - L[L_MEDIA].heard_ms >= MEDIA_QUIET) {
            L[L_MEDIA].told = 0;
            say("quiet media");
        }
        if (g_voice_told && now - g_voice_heard_ms >= VOICE_QUIET) {
            g_voice_told = 0;
            say("quiet voice");
        }
        if (now - last_st >= 1000) {
            last_st = now;
            say("st media_pkts=%lu speech_pkts=%lu system_pkts=%lu mic_pkts=%lu under=%lu over=%lu",
                L[L_MEDIA].pkts, L[L_SPEECH].pkts, L[L_SYSTEM].pkts, g_mic_pkts, g_under,
                L[L_MEDIA].over + L[L_SPEECH].over + L[L_SYSTEM].over);
        }
        pthread_mutex_unlock(&g_mu);

        if (want != cur_mode) {
            stop_child(&pid, &pfd);
            cur_mode = 0;
            if (want == 1 || want == 2) {
                const char *cmd = (want == 2 && g_voice_cmd) ? g_voice_cmd : g_player_cmd;
                if (cmd && cmd[0]) {
                    say("player start");
                    pid = spawn_child_pipe(cmd, 1, &pfd);
                    if (pid > 0) {
                        cur_mode = want;
                        say("player ready");
                    } else {
                        say("player end -1");
                        g_play_mode = 0;
                    }
                }
            }
        }

        if (cur_mode == 0 || pfd < 0) {
            usleep(20000);
            continue;
        }

        int have_data = 0;
        pthread_mutex_lock(&g_mu);
        if (cur_mode == 1) {
            if (L[L_MEDIA].fill > 0 || L[L_SPEECH].fill > 0 || L[L_SYSTEM].fill > 0)
                have_data = 1;
            pop_stereo(&L[L_MEDIA], mblk, BLOCK);
            pop_stereo(&L[L_SPEECH], sblk, BLOCK);
            pop_stereo(&L[L_SYSTEM], yblk, BLOCK);
        } else {
            if (L[L_SPEECH].fill > 0 || L[L_SYSTEM].fill > 0)
                have_data = 1;
            memset(mblk, 0, sizeof(mblk));
            pop_stereo(&L[L_SPEECH], sblk, BLOCK);
            pop_stereo(&L[L_SYSTEM], yblk, BLOCK);
        }
        int voice_active = g_voice_told;
        float vg = g_voice_gain;
        pthread_mutex_unlock(&g_mu);

        if (!have_data) {
            g_under++;
            memset(oblock, 0, sizeof(oblock));
        } else {
            float target_duck = (cur_mode == 1 && voice_active) ? 0.2f : 1.0f;
            int i;
            for (i = 0; i < BLOCK; i++) {
                duck += (target_duck - duck) * (target_duck < duck ? 0.004f : 0.0008f);
                int c;
                for (c = 0; c < 2; c++) {
                    int k = i * 2 + c;
                    int32_t v = (int32_t)sblk[k] + (int32_t)yblk[k];
                    if (v > 32767) v = 32767;
                    if (v < -32768) v = -32768;
                    int16_t vs = aa_level_one((int16_t)v, vg);
                    int32_t mix = (int32_t)(mblk[k] * duck) + (int32_t)vs;
                    if (mix > 32767) mix = 32767;
                    if (mix < -32768) mix = -32768;
                    oblock[k] = (int16_t)mix;
                }
            }
        }

        const uint8_t *p = (const uint8_t *)oblock;
        size_t rem = sizeof(oblock);
        while (rem > 0 && !g_stop && g_play_mode == cur_mode) {
            ssize_t w = write(pfd, p, rem);
            if (w < 0) {
                if (errno == EINTR)
                    continue;
                say("player end %d", errno);
                stop_child(&pid, &pfd);
                cur_mode = 0;
                break;
            }
            p += w;
            rem -= (size_t)w;
        }
    }
    stop_child(&pid, &pfd);
    return NULL;
}

static void *mic_capture_thread(void *arg)
{
    (void)arg;
    pid_t pid = -1;
    int rfd = -1;
    int ufd = -1;
    struct sockaddr_in dst;
    int16_t stereo[640];   /* 320 frames = 20 ms at 16 kHz stereo */
    int16_t mono[320];
    int skip_reads = 0;

    if (!g_mic_cmd || !g_mic_cmd[0] || g_mic_port <= 0)
        return NULL;
    ufd = socket(AF_INET, SOCK_DGRAM, 0);
    if (ufd < 0)
        return NULL;
    memset(&dst, 0, sizeof(dst));
    dst.sin_family = AF_INET;
    dst.sin_port = htons((uint16_t)g_mic_port);
    dst.sin_addr.s_addr = htonl(INADDR_LOOPBACK);

    while (!g_stop) {
        if (g_mic_on && pid <= 0) {
            pid = spawn_child_pipe(g_mic_cmd, 0, &rfd);
            skip_reads = 3;   /* discard first 3 startup buffers (AppVR contract) */
            if (pid > 0)
                say("mic start");
        } else if (!g_mic_on && pid > 0) {
            stop_child(&pid, &rfd);
            say("mic stop");
        }
        if (pid <= 0 || rfd < 0) {
            usleep(40000);
            continue;
        }
        size_t got = 0;
        while (got < sizeof(stereo) && !g_stop && g_mic_on) {
            struct pollfd pfd;
            int pr;
            pfd.fd = rfd;
            pfd.events = POLLIN;
            pfd.revents = 0;
            pr = poll(&pfd, 1, 50);
            if (pr == 0)
                continue;
            if (pr < 0) {
                if (errno == EINTR)
                    continue;
                stop_child(&pid, &rfd);
                say("mic stop");
                break;
            }
            ssize_t n = read(rfd, (uint8_t *)stereo + got, sizeof(stereo) - got);
            if (n <= 0) {
                if (n < 0 && errno == EINTR)
                    continue;
                stop_child(&pid, &rfd);
                say("mic stop");
                break;
            }
            got += (size_t)n;
        }
        if (got == sizeof(stereo) && pid > 0) {
            if (skip_reads > 0) {
                skip_reads--;
                continue;
            }
            float mg = g_mic_gain;
            int i;
            for (i = 0; i < 320; i++)
                mono[i] = aa_level_one(stereo[i * 2], mg);   /* left channel only (docs/54 section 4) */
            sendto(ufd, mono, sizeof(mono), MSG_DONTWAIT, (struct sockaddr *)&dst, sizeof(dst));
            g_mic_pkts++;
        }
    }
    stop_child(&pid, &rfd);
    close(ufd);
    return NULL;
}

static void on_term(int sig)
{
    (void)sig;
    g_stop = 1;
}

int main(int argc, char **argv)
{
    int i;
    pthread_t rxt[3], mixt, mict;
    char line[256];

    for (i = 1; i < argc; i++) {
        if (strcmp(argv[i], "--version") == 0) {
            printf("aaaudio 0.1.0\n");
            return 0;
        } else if (strcmp(argv[i], "--player") == 0 && i + 1 < argc) {
            g_player_cmd = argv[++i];
        } else if (strcmp(argv[i], "--voice-player") == 0 && i + 1 < argc) {
            g_voice_cmd = argv[++i];
        } else if (strcmp(argv[i], "--mic-rec") == 0 && i + 1 < argc) {
            g_mic_cmd = argv[++i];
        } else if (strcmp(argv[i], "--mic-port") == 0 && i + 1 < argc) {
            g_mic_port = atoi(argv[++i]);
        }
    }

    signal(SIGPIPE, SIG_IGN);
    signal(SIGTERM, on_term);
    signal(SIGINT, on_term);

    for (i = 0; i < 3; i++) {
        L[i].ring = (int16_t *)calloc(RING * 2, sizeof(int16_t));
        if (!L[i].ring) {
            say("error oom_%s", L[i].name);
            return 1;
        }
        L[i].fd = open_udp_any(&L[i].port);
        if (L[i].fd < 0) {
            say("error udp_bind_%s", L[i].name);
            return 1;
        }
        say("port %s %d", L[i].name, L[i].port);
        pthread_create(&rxt[i], NULL, rx_thread, (void *)(intptr_t)i);
    }
    pthread_create(&mixt, NULL, mixer_thread, NULL);
    pthread_create(&mict, NULL, mic_capture_thread, NULL);

    while (!g_stop && fgets(line, sizeof(line), stdin)) {
        size_t len = strlen(line);
        while (len > 0 && (line[len - 1] == '\n' || line[len - 1] == '\r'))
            line[--len] = '\0';
        if (strcmp(line, "quit") == 0)
            break;
        else if (strncmp(line, "play ", 5) == 0)
            g_play_mode = atoi(line + 5);
        else if (strncmp(line, "vmute ", 6) == 0)
            g_vmute = atoi(line + 6) ? 1 : 0;
        else if (strncmp(line, "level ", 6) == 0)
            g_voice_gain = aa_level_of(atoi(line + 6));
        else if (strncmp(line, "vlevel ", 7) == 0)
            g_mic_gain = aa_level_of(atoi(line + 7));
        else if (strncmp(line, "mic ", 4) == 0)
            g_mic_on = atoi(line + 4) ? 1 : 0;
    }

    g_stop = 1;
    pthread_join(mixt, NULL);
    pthread_join(mict, NULL);
    for (i = 0; i < 3; i++) {
        pthread_join(rxt[i], NULL);
        close(L[i].fd);
        free(L[i].ring);
    }
    return 0;
}
