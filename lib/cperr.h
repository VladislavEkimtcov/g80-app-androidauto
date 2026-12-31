/* cperr.h: filter ALSA's noisy pcm_wait_nocheck stderr lines (24 KB/s on the unit would fill /tmp). */
#ifndef AA_CPERR_H
#define AA_CPERR_H
#define AA_CPERR_MAX 40

static void *aaerr_reader(void *arg)
{
    static pthread_mutex_t m = PTHREAD_MUTEX_INITIALIZER;
    static int told;
    int fd = *(int *)arg;
    char b[512], line[200];
    size_t n = 0;
    ssize_t k;
    free(arg);
    while ((k = read(fd, b, sizeof b)) > 0 || (k < 0 && errno == EINTR)) {
        for (ssize_t i = 0; i < k; i++) {
            if (b[i] != '\n') {
                if (n < sizeof line - 1)
                    line[n++] = b[i];
                continue;
            }
            line[n] = 0;
            n = 0;
            if (strstr(line, "pcm_wait_nocheck"))
                continue;
            pthread_mutex_lock(&m);
            if (told < AA_CPERR_MAX) {
                told++;
                fprintf(stderr, "%s\n", line);
            }
            pthread_mutex_unlock(&m);
        }
    }
    close(fd);
    return NULL;
}

static int aaerr_open(void)
{
    int p[2], *a = malloc(sizeof *a);
    pthread_t t;
    if (!a || pipe(p) < 0) {
        free(a);
        return -1;
    }
    fcntl(p[0], F_SETFD, FD_CLOEXEC);
    fcntl(p[1], F_SETFD, FD_CLOEXEC);
    *a = p[0];
    if (pthread_create(&t, NULL, aaerr_reader, a) != 0) {
        free(a);
        close(p[0]);
        close(p[1]);
        return -1;
    }
    pthread_detach(t);
    return p[1];
}
#endif
