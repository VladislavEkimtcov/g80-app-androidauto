/* aa_aoa.c: Android Open Accessory (AOA 2.0) + Linux usbfs bulk transport.
 *
 * Uses usbfs directly (no libusb dependency) so the static binary needs only libc/libpthread.
 * Bulk IN uses two pipelined usbdevfs URBs (SUBMITURB + poll + REAPURBNDELAY) so shutdown never
 * drops partial transfers and high-speed EHCI stays fed for 1280x720 H.264 video.
 */
#define _GNU_SOURCE
#include "aa_aoa.h"

#include <errno.h>
#include <stdio.h>
#include <stdlib.h>
#include <string.h>
#include <time.h>
#include <unistd.h>

#ifdef __linux__
#include <dirent.h>
#include <fcntl.h>
#include <linux/usbdevice_fs.h>
#include <poll.h>
#include <sys/ioctl.h>

#define GOOGLE_VID       0x18d1
#define APPLE_VID        0x05ac
#define AOA_GET_PROTOCOL 51
#define AOA_SEND_STRING  52
#define AOA_START        53
#define URB_BUF_LEN      16384
#define NUM_URBS         2

static const uint16_t KNOWN_ANDROID_VIDS[] = {
    0x18d1, /* Google */
    0x04e8, /* Samsung */
    0x22b8, /* Motorola */
    0x2a70, /* OnePlus */
    0x2717, /* Xiaomi */
    0x0fce, /* Sony */
    0x12d1, /* Huawei */
    0x22d9, /* Oppo */
    0x2d95, /* Vivo */
    0x0bb4, /* HTC */
    0x1004, /* LG */
    0x2ae5, /* Fairphone */
    0x0b05, /* Asus */
    0x05c6, /* Qualcomm */
    0x0e8d, /* MediaTek */
    0x19d2, /* ZTE */
    0x2b4c, /* Nothing */
};

static const char *const AOA_STRINGS[6] = {
    "Android",
    "Android Auto",
    "Android Auto",
    "2.0.1",
    "https://github.com/",
    "G80DH-0001",
};

typedef struct {
    char port[64];
    char sysfs[256];
    uint16_t vid;
    uint16_t pid;
    int busnum;
    int devnum;
    int is_hub;
    int has_non_storage_hid;
    int has_if;
} dev_info_t;

static int read_text(const char *path, char *out, size_t cap)
{
    int fd = open(path, O_RDONLY);
    ssize_t n;
    size_t len;
    if (fd < 0)
        return -1;
    n = read(fd, out, cap - 1);
    close(fd);
    if (n <= 0)
        return -1;
    len = (size_t)n;
    while (len > 0 && (out[len - 1] == '\n' || out[len - 1] == '\r' || out[len - 1] == ' '))
        len--;
    out[len] = '\0';
    return 0;
}

static int read_hex16(const char *dir, const char *file, uint16_t *val)
{
    char path[320], buf[32];
    unsigned long v;
    snprintf(path, sizeof(path), "%s/%s", dir, file);
    if (read_text(path, buf, sizeof(buf)) < 0)
        return -1;
    v = strtoul(buf, NULL, 16);
    *val = (uint16_t)v;
    return 0;
}

static int read_dec(const char *dir, const char *file, int *val)
{
    char path[320], buf[32];
    snprintf(path, sizeof(path), "%s/%s", dir, file);
    if (read_text(path, buf, sizeof(buf)) < 0)
        return -1;
    *val = atoi(buf);
    return 0;
}

static int is_acc_pid(uint16_t pid)
{
    return (pid >= 0x2d00 && pid <= 0x2d05);
}

static int is_accessory(const dev_info_t *d)
{
    return d->vid == GOOGLE_VID && is_acc_pid(d->pid);
}

static int is_known_vid(uint16_t vid, const aa_usb_opts_t *opts)
{
    size_t i;
    for (i = 0; i < sizeof(KNOWN_ANDROID_VIDS) / sizeof(KNOWN_ANDROID_VIDS[0]); i++) {
        if (KNOWN_ANDROID_VIDS[i] == vid)
            return 1;
    }
    for (i = 0; i < (size_t)opts->n_extra_vids; i++) {
        if (opts->extra_vids[i] == vid)
            return 1;
    }
    return 0;
}

static int port_matches(const char *port, const char *filter)
{
    size_t flen;
    if (!filter || !filter[0])
        return 1;
    flen = strlen(filter);
    return strcmp(port, filter) == 0 || (strncmp(port, filter, flen) == 0 && port[flen] == '.');
}

static int scan_devices(dev_info_t *out, int max_out, const char *port_filter)
{
    DIR *dp = opendir("/sys/bus/usb/devices");
    struct dirent *de;
    int count = 0;
    if (!dp)
        return 0;
    while ((de = readdir(dp)) != NULL && count < max_out) {
        const char *name = de->d_name;
        dev_info_t *d;
        char cls[32], ifdir[320];
        DIR *idp;
        struct dirent *ide;

        if (name[0] == '.' || strchr(name, ':') != NULL || strncmp(name, "usb", 3) == 0)
            continue;
        if (!port_matches(name, port_filter))
            continue;

        d = &out[count];
        memset(d, 0, sizeof(*d));
        snprintf(d->port, sizeof(d->port), "%s", name);
        snprintf(d->sysfs, sizeof(d->sysfs), "/sys/bus/usb/devices/%s", name);
        snprintf(ifdir, sizeof(ifdir), "%s/bDeviceClass", d->sysfs);
        if (read_text(ifdir, cls, sizeof(cls)) == 0 && strcmp(cls, "09") == 0)
            continue;
        if (read_hex16(d->sysfs, "idVendor", &d->vid) < 0)
            continue;
        if (read_hex16(d->sysfs, "idProduct", &d->pid) < 0)
            continue;
        if (read_dec(d->sysfs, "busnum", &d->busnum) < 0)
            continue;
        if (read_dec(d->sysfs, "devnum", &d->devnum) < 0)
            continue;

        idp = opendir(d->sysfs);
        if (idp) {
            size_t nlen = strlen(name);
            while ((ide = readdir(idp)) != NULL) {
                char cpath[512], icls[32];
                if (strncmp(ide->d_name, name, nlen) != 0 || ide->d_name[nlen] != ':')
                    continue;
                d->has_if = 1;
                snprintf(cpath, sizeof(cpath), "%s/%s/bInterfaceClass", d->sysfs, ide->d_name);
                if (read_text(cpath, icls, sizeof(icls)) == 0) {
                    if (strcmp(icls, "08") != 0 && strcmp(icls, "03") != 0)
                        d->has_non_storage_hid = 1;
                }
            }
            closedir(idp);
        }
        count++;
    }
    closedir(dp);
    return count;
}

static int parse_accessory_eps(const char *sysfs, int *ifnum, uint8_t *ep_in, uint8_t *ep_out)
{
    char path[320];
    uint8_t raw[4096];
    int fd;
    ssize_t n;
    size_t i = 0;
    int cur_if = -1, in_acc = 0;
    uint8_t found_in = 0, found_out = 0;

    snprintf(path, sizeof(path), "%s/descriptors", sysfs);
    fd = open(path, O_RDONLY);
    if (fd < 0)
        return -1;
    n = read(fd, raw, sizeof(raw));
    close(fd);
    if (n <= 0)
        return -1;

    while (i + 2 <= (size_t)n && raw[i] >= 2) {
        uint8_t ln = raw[i], typ = raw[i + 1];
        if (i + ln > (size_t)n)
            break;
        if (typ == 4 && ln >= 9) {
            if (in_acc && found_in && found_out)
                break;
            in_acc = (raw[i + 5] == 0xff && raw[i + 6] == 0xff && raw[i + 7] == 0x00);
            cur_if = in_acc ? (int)raw[i + 2] : -1;
            found_in = 0;
            found_out = 0;
        } else if (typ == 5 && ln >= 7 && in_acc) {
            uint8_t addr = raw[i + 2], attr = raw[i + 3];
            if ((attr & 3) == 2) {
                if ((addr & 0x80) && !found_in)
                    found_in = addr;
                else if (!(addr & 0x80) && !found_out)
                    found_out = addr;
            }
        }
        i += ln;
    }
    if (cur_if >= 0 && found_in && found_out) {
        *ifnum = cur_if;
        *ep_in = found_in;
        *ep_out = found_out;
        return 0;
    }
    return -1;
}

static int open_dev_node(int busnum, int devnum)
{
    char p1[64], p2[64];
    int fd;
    snprintf(p1, sizeof(p1), "/dev/bus/usb/%03d/%03d", busnum, devnum);
    fd = open(p1, O_RDWR);
    if (fd >= 0)
        return fd;
    snprintf(p2, sizeof(p2), "/proc/bus/usb/%03d/%03d", busnum, devnum);
    return open(p2, O_RDWR);
}

static int ctrl_in(int fd, uint8_t req, uint8_t *buf, uint16_t len, uint32_t timeout_ms)
{
    struct usbdevfs_ctrltransfer c;
    memset(&c, 0, sizeof(c));
    c.bRequestType = 0xC0;
    c.bRequest = req;
    c.wLength = len;
    c.timeout = timeout_ms;
    c.data = buf;
    return ioctl(fd, USBDEVFS_CONTROL, &c);
}

static int ctrl_out(int fd, uint8_t req, uint16_t index, const void *data, uint16_t len, uint32_t timeout_ms)
{
    struct usbdevfs_ctrltransfer c;
    memset(&c, 0, sizeof(c));
    c.bRequestType = 0x40;
    c.bRequest = req;
    c.wIndex = index;
    c.wLength = len;
    c.timeout = timeout_ms;
    c.data = (void *)data;
    return ioctl(fd, USBDEVFS_CONTROL, &c);
}

static int64_t mono_ms(void)
{
    struct timespec ts;
    clock_gettime(CLOCK_MONOTONIC, &ts);
    return (int64_t)ts.tv_sec * 1000 + ts.tv_nsec / 1000000;
}

static int submit_urb(aa_usb_t *u, int idx)
{
    struct usbdevfs_urb *urb = (struct usbdevfs_urb *)u->urb_mem[idx];
    int r;
    memset(urb, 0, sizeof(*urb));
    urb->type = USBDEVFS_URB_TYPE_BULK;
    urb->endpoint = u->ep_in;
    urb->buffer = u->urb_buf[idx];
    urb->buffer_length = URB_BUF_LEN;
    urb->usercontext = (void *)(uintptr_t)(idx + 1);
    do {
        r = ioctl(u->fd, USBDEVFS_SUBMITURB, urb);
    } while (r < 0 && errno == EINTR);
    if (r < 0)
        return -1;
    u->urb_submitted[idx] = 1;
    return 0;
}

int aa_usb_open_accessory(aa_usb_t *u, const aa_usb_opts_t *opts, char *errbuf, size_t errlen)
{
    dev_info_t devs[32];
    int n, i, wait_s = opts->wait_timeout_s > 0 ? opts->wait_timeout_s : 15;
    int found_acc = -1, found_phone = -1;
    int acc_fd = -1;
    dev_info_t acc;

    memset(u, 0, sizeof(*u));
    u->fd = -1;
    u->ifnum = -1;

    n = scan_devices(devs, 32, opts->port_filter);
    for (i = 0; i < n; i++) {
        if (is_accessory(&devs[i]) && found_acc < 0) {
            found_acc = i;
        } else if (devs[i].vid != APPLE_VID && !is_accessory(&devs[i]) &&
                   (!devs[i].has_if || devs[i].has_non_storage_hid) &&
                   is_known_vid(devs[i].vid, opts) && found_phone < 0) {
            found_phone = i;
        }
    }

    if (found_acc >= 0 && opts->reset_stale) {
        int rfd = open_dev_node(devs[found_acc].busnum, devs[found_acc].devnum);
        if (rfd >= 0) {
            fprintf(stdout, "USB reset_stale %04x:%04x port=%s\n",
                    devs[found_acc].vid, devs[found_acc].pid, devs[found_acc].port);
            fflush(stdout);
            ioctl(rfd, USBDEVFS_RESET, 0);
            close(rfd);
            int64_t end = mono_ms() + 6000;
            int64_t t0 = mono_ms();
            found_acc = -1;
            found_phone = -1;
            while (mono_ms() < end && !(opts->stop_flag && *opts->stop_flag)) {
                usleep(250000);
                n = scan_devices(devs, 32, opts->port_filter);
                for (i = 0; i < n; i++) {
                    if (devs[i].vid != APPLE_VID && !is_accessory(&devs[i]) &&
                        (!devs[i].has_if || devs[i].has_non_storage_hid) &&
                        is_known_vid(devs[i].vid, opts)) {
                        found_phone = i;
                        break;
                    }
                    if (is_accessory(&devs[i]) && mono_ms() - t0 > 3000) {
                        found_acc = i;
                    }
                }
                if (found_phone >= 0 || found_acc >= 0)
                    break;
            }
        }
    }

    if (found_acc >= 0) {
        acc = devs[found_acc];
        fprintf(stdout, "USB accessory %04x:%04x port=%s (already)\n", acc.vid, acc.pid, acc.port);
        fflush(stdout);
    } else if (found_phone >= 0) {
        dev_info_t *ph = &devs[found_phone];
        uint8_t ver_buf[2] = {0, 0};
        int pfd = open_dev_node(ph->busnum, ph->devnum);
        int ver, r;
        int64_t t0, end;

        if (pfd < 0) {
            snprintf(errbuf, errlen, "cannot open USB device %04x:%04x (%s)", ph->vid, ph->pid, strerror(errno));
            return -1;
        }
        r = ctrl_in(pfd, AOA_GET_PROTOCOL, ver_buf, 2, 1000);
        if (r < 2) {
            int ce = errno;
            close(pfd);
            /* The phone may have switched into accessory mode mid-request (e.g. ENODEV/ESHUTDOWN). */
            if (r < 0 && (ce == ENODEV || ce == ESHUTDOWN || ce == EPIPE)) {
                int64_t rend = mono_ms() + 4000;
                while (mono_ms() < rend && !(opts->stop_flag && *opts->stop_flag)) {
                    int ifn = -1;
                    uint8_t ein = 0, eout = 0;
                    usleep(250000);
                    n = scan_devices(devs, 32, opts->port_filter);
                    for (i = 0; i < n; i++) {
                        if (is_accessory(&devs[i]) &&
                            parse_accessory_eps(devs[i].sysfs, &ifn, &ein, &eout) == 0) {
                            acc = devs[i];
                            goto got_acc_late;
                        }
                    }
                }
            }
            snprintf(errbuf, errlen, "device %04x:%04x did not answer AOA GET_PROTOCOL (%d)", ph->vid, ph->pid, r);
            return -1;
        }
        ver = ver_buf[0] | ((int)ver_buf[1] << 8);
        if (ver < 1) {
            close(pfd);
            snprintf(errbuf, errlen, "device %04x:%04x reports AOA version 0", ph->vid, ph->pid);
            return -1;
        }
        fprintf(stdout, "USB switching %04x:%04x port=%s aoa=%d\n", ph->vid, ph->pid, ph->port, ver);
        fflush(stdout);
        for (i = 0; i < 6; i++) {
            size_t slen = strlen(AOA_STRINGS[i]) + 1;
            if (ctrl_out(pfd, AOA_SEND_STRING, (uint16_t)i, AOA_STRINGS[i], (uint16_t)slen, 1000) < 0) {
                close(pfd);
                snprintf(errbuf, errlen, "AOA SEND_STRING %d failed (%s)", i, strerror(errno));
                return -1;
            }
        }
        if (ctrl_out(pfd, AOA_START, 0, NULL, 0, 1000) < 0) {
            close(pfd);
            snprintf(errbuf, errlen, "AOA START failed (%s)", strerror(errno));
            return -1;
        }
        close(pfd);

        t0 = mono_ms();
        end = t0 + (int64_t)wait_s * 1000;
        memset(&acc, 0, sizeof(acc));
        while (mono_ms() < end && !(opts->stop_flag && *opts->stop_flag)) {
            int ifn = -1;
            uint8_t ein = 0, eout = 0;
            usleep(250000);
            n = scan_devices(devs, 32, opts->port_filter);
            for (i = 0; i < n; i++) {
                if (is_accessory(&devs[i]) && parse_accessory_eps(devs[i].sysfs, &ifn, &ein, &eout) == 0) {
                    acc = devs[i];
                    goto got_acc;
                }
            }
        }
        snprintf(errbuf, errlen, "phone did not re-enumerate as accessory within %d s", wait_s);
        return -1;
got_acc:
        fprintf(stdout, "USB accessory %04x:%04x port=%s after=%.1fs\n",
                acc.vid, acc.pid, acc.port, (mono_ms() - t0) / 1000.0);
        fflush(stdout);
got_acc_late:
        ;
    } else {
        snprintf(errbuf, errlen, "no Android phone found on USB");
        return -1;
    }

    if (parse_accessory_eps(acc.sysfs, &u->ifnum, &u->ep_in, &u->ep_out) < 0) {
        snprintf(errbuf, errlen, "accessory %04x:%04x has no bulk ff/ff/00 interface", acc.vid, acc.pid);
        return -1;
    }
    {
        /* Wait briefly for the kernel to finish SET_CONFIGURATION after re-enumeration. */
        int64_t cend = mono_ms() + 3000;
        int cfg = 0;
        while (mono_ms() < cend && !(opts->stop_flag && *opts->stop_flag)) {
            if (read_dec(acc.sysfs, "bConfigurationValue", &cfg) == 0 && cfg > 0)
                break;
            usleep(100000);
        }
        acc_fd = open_dev_node(acc.busnum, acc.devnum);
        if (acc_fd < 0) {
            snprintf(errbuf, errlen, "cannot open accessory node (%s)", strerror(errno));
            return -1;
        }
        int last_err = 0;
        int claimed_ok = 0;
        while (mono_ms() < cend && !(opts->stop_flag && *opts->stop_flag)) {
            if (ioctl(acc_fd, USBDEVFS_CLAIMINTERFACE, &u->ifnum) == 0) {
                claimed_ok = 1;
                break;
            }
            last_err = errno;
            if (last_err != ENOENT && last_err != EBUSY && last_err != EAGAIN)
                break;
            usleep(100000);
        }
        if (!claimed_ok) {
            close(acc_fd);
            snprintf(errbuf, errlen, "cannot claim accessory interface %d (cfg=%d, %s)",
                     u->ifnum, cfg, strerror(last_err));
            return -1;
        }
    }

    u->fd = acc_fd;
    u->vid = acc.vid;
    u->pid = acc.pid;
    u->busnum = acc.busnum;
    u->devnum = acc.devnum;
    u->claimed = 1;
    snprintf(u->port, sizeof(u->port), "%s", acc.port);

    for (i = 0; i < NUM_URBS; i++) {
        u->urb_mem[i] = calloc(1, sizeof(struct usbdevfs_urb));
        u->urb_buf[i] = malloc(URB_BUF_LEN);
        if (!u->urb_mem[i] || !u->urb_buf[i]) {
            snprintf(errbuf, errlen, "out of memory allocating URBs");
            aa_usb_close(u, 0);
            return -1;
        }
    }
    for (i = 0; i < NUM_URBS; i++) {
        if (submit_urb(u, i) < 0) {
            snprintf(errbuf, errlen, "USBDEVFS_SUBMITURB failed (%s)", strerror(errno));
            aa_usb_close(u, 0);
            return -1;
        }
    }
    fprintf(stdout, "USB claimed if=%d in=0x%02x out=0x%02x\n", u->ifnum, u->ep_in, u->ep_out);
    fflush(stdout);
    return 0;
}

int aa_usb_read(aa_usb_t *u, uint8_t *buf, size_t cap, int timeout_ms)
{
    struct pollfd pfd;
    int pr;
    void *reaped = NULL;
    struct usbdevfs_urb *urb;
    int idx, status, got;

    if (u->fd < 0 || u->closing)
        return -1;

    /* Check if a URB already completed before blocking in poll */
    {
        int rc = ioctl(u->fd, USBDEVFS_REAPURBNDELAY, &reaped);
        if (rc == 0 && reaped != NULL)
            goto got_urb;
        if (rc < 0 && errno != EAGAIN && errno != EINTR) {
            fprintf(stdout, "USB read_reap0 err=%d (%s)\n", errno, strerror(errno));
            fflush(stdout);
            return -1;
        }
    }

    pfd.fd = u->fd;
    pfd.events = POLLOUT;
    pfd.revents = 0;
    pr = poll(&pfd, 1, timeout_ms);
    if (pr == 0)
        return 0;
    if (pr < 0) {
        if (errno == EINTR)
            return 0;
        fprintf(stdout, "USB read_poll err=%d (%s)\n", errno, strerror(errno));
        fflush(stdout);
        return -1;
    }
    if (pfd.revents & (POLLERR | POLLHUP | POLLNVAL)) {
        fprintf(stdout, "USB read_poll revents=0x%x\n", pfd.revents);
        fflush(stdout);
        return -1;
    }
    if (ioctl(u->fd, USBDEVFS_REAPURBNDELAY, &reaped) < 0 || reaped == NULL) {
        if (errno == EAGAIN || errno == EINTR)
            return 0;
        fprintf(stdout, "USB read_reap err=%d (%s)\n", errno, strerror(errno));
        fflush(stdout);
        return -1;
    }

got_urb:
    urb = (struct usbdevfs_urb *)reaped;
    idx = (int)(uintptr_t)urb->usercontext - 1;
    if (idx < 0 || idx >= NUM_URBS)
        return -1;
    u->urb_submitted[idx] = 0;
    status = urb->status;
    got = urb->actual_length;

    if (got > 0) {
        size_t copy = (size_t)got < cap ? (size_t)got : cap;
        memcpy(buf, u->urb_buf[idx], copy);
        if (!u->closing && (status == 0 || status == -EAGAIN)) {
            if (submit_urb(u, idx) < 0) {
                fprintf(stdout, "USB resubmit_after_data err=%d (%s)\n", errno, strerror(errno));
                fflush(stdout);
                return -1;
            }
        }
        return (int)copy;
    }
    if (u->closing)
        return -1;
    if (status == -ENODEV || status == -ESHUTDOWN || status == -EPIPE ||
        status == -EPROTO || status == -EILSEQ || status == -ECONNRESET || status == -ENOENT) {
        fprintf(stdout, "USB urb_fatal idx=%d status=%d (%s)\n", idx, status, strerror(-status));
        fflush(stdout);
        return -1;
    }
    if (submit_urb(u, idx) < 0) {
        fprintf(stdout, "USB resubmit err=%d (%s)\n", errno, strerror(errno));
        fflush(stdout);
        return -1;
    }
    return 0;
}

int aa_usb_write(aa_usb_t *u, const uint8_t *buf, size_t len, int timeout_ms)
{
    size_t off = 0;
    if (u->fd < 0 || u->closing)
        return -1;
    while (off < len) {
        struct usbdevfs_bulktransfer b;
        size_t chunk = len - off;
        int n;
        if (chunk > 16384)
            chunk = 16384;
        memset(&b, 0, sizeof(b));
        b.ep = u->ep_out;
        b.len = (unsigned int)chunk;
        b.timeout = (unsigned int)(timeout_ms > 0 ? timeout_ms : 5000);
        b.data = (void *)(buf + off);
        do {
            n = ioctl(u->fd, USBDEVFS_BULK, &b);
        } while (n < 0 && errno == EINTR && !u->closing);
        if (n <= 0) {
            fprintf(stdout, "USB write_err ep=0x%02x len=%u rc=%d err=%d (%s)\n",
                    b.ep, b.len, n, errno, strerror(errno));
            fflush(stdout);
            return -1;
        }
        off += (size_t)n;
    }
    return 0;
}

void aa_usb_abort(aa_usb_t *u)
{
    int i;
    u->closing = 1;
    if (u->fd < 0)
        return;
    for (i = 0; i < NUM_URBS; i++) {
        if (u->urb_submitted[i] && u->urb_mem[i])
            ioctl(u->fd, USBDEVFS_DISCARDURB, u->urb_mem[i]);
    }
}

void aa_usb_close(aa_usb_t *u, int do_reset)
{
    int i;
    aa_usb_abort(u);
    if (u->fd >= 0) {
        /* Drain discarded URBs briefly so kernel frees them before closing */
        for (i = 0; i < NUM_URBS; i++) {
            void *reaped = NULL;
            int tries = 0;
            while (tries++ < 20) {
                if (ioctl(u->fd, USBDEVFS_REAPURBNDELAY, &reaped) == 0 && reaped != NULL) {
                    struct usbdevfs_urb *urb = (struct usbdevfs_urb *)reaped;
                    int idx = (int)(uintptr_t)urb->usercontext - 1;
                    if (idx >= 0 && idx < NUM_URBS)
                        u->urb_submitted[idx] = 0;
                } else {
                    break;
                }
            }
        }
        if (u->claimed && u->ifnum >= 0)
            ioctl(u->fd, USBDEVFS_RELEASEINTERFACE, &u->ifnum);
        if (do_reset) {
            fprintf(stdout, "USB reset %04x:%04x\n", u->vid, u->pid);
            fflush(stdout);
            ioctl(u->fd, USBDEVFS_RESET, 0);
        }
        close(u->fd);
        u->fd = -1;
    }
    for (i = 0; i < NUM_URBS; i++) {
        free(u->urb_mem[i]);
        free(u->urb_buf[i]);
        u->urb_mem[i] = NULL;
        u->urb_buf[i] = NULL;
        u->urb_submitted[i] = 0;
    }
    u->claimed = 0;
}

#else /* Non-Linux host build stub: TCP mock mode is used for host tests. */

int aa_usb_open_accessory(aa_usb_t *u, const aa_usb_opts_t *opts, char *errbuf, size_t errlen)
{
    (void)opts;
    memset(u, 0, sizeof(*u));
    u->fd = -1;
    snprintf(errbuf, errlen, "USB AOA mode requires Linux usbfs");
    return -1;
}

int aa_usb_read(aa_usb_t *u, uint8_t *buf, size_t cap, int timeout_ms)
{
    (void)u; (void)buf; (void)cap; (void)timeout_ms;
    return -1;
}

int aa_usb_write(aa_usb_t *u, const uint8_t *buf, size_t len, int timeout_ms)
{
    (void)u; (void)buf; (void)len; (void)timeout_ms;
    return -1;
}

void aa_usb_abort(aa_usb_t *u)
{
    u->closing = 1;
}

void aa_usb_close(aa_usb_t *u, int do_reset)
{
    (void)do_reset;
    u->closing = 1;
    u->fd = -1;
}

#endif
