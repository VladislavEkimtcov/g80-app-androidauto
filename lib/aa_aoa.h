/* aa_aoa.h: Android Open Accessory (AOA 2.0) + usbfs transport (Linux; stub on macOS host). */
#ifndef AA_AOA_H
#define AA_AOA_H

#include <stddef.h>
#include <stdint.h>

#define AA_MAX_EXTRA_VIDS 16

typedef struct {
    int fd;
    int ifnum;
    uint8_t ep_in;
    uint8_t ep_out;
    uint16_t vid;
    uint16_t pid;
    char port[64];
    int busnum;
    int devnum;
    int claimed;
    /* Linux async bulk-IN URB state */
    void *urb_mem[2];
    uint8_t *urb_buf[2];
    int urb_submitted[2];
    volatile int closing;
} aa_usb_t;

typedef struct {
    const char *port_filter;          /* e.g. "1-1" (matches "1-1" and "1-1.*"), or NULL = any port */
    uint16_t extra_vids[AA_MAX_EXTRA_VIDS];
    int n_extra_vids;
    int reset_stale;                  /* reset an already-accessory device once before trying it */
    int wait_timeout_s;               /* max seconds to wait for re-enumeration after AOA_START */
    volatile int *stop_flag;          /* optional external stop flag */
} aa_usb_opts_t;

/* Find phone, switch to AOA accessory mode if needed, claim bulk interface.
 * Returns 0 on success, -1 on error (reason written to errbuf). */
int aa_usb_open_accessory(aa_usb_t *u, const aa_usb_opts_t *opts, char *errbuf, size_t errlen);

/* Read up to cap bytes from bulk IN, waiting up to timeout_ms.
 * Returns >0 bytes read, 0 on timeout, -1 on error/unplug. */
int aa_usb_read(aa_usb_t *u, uint8_t *buf, size_t cap, int timeout_ms);

/* Write exactly len bytes to bulk OUT. Returns 0 on success, -1 on error/unplug. */
int aa_usb_write(aa_usb_t *u, const uint8_t *buf, size_t len, int timeout_ms);

/* Signal reader to abort pending URBs promptly. */
void aa_usb_abort(aa_usb_t *u);

/* Release interface, optionally reset device (so phone leaves accessory mode), and close fd. */
void aa_usb_close(aa_usb_t *u, int do_reset);

#endif /* AA_AOA_H */
