#ifndef ADB_BRIDGE_DIAG_H
#define ADB_BRIDGE_DIAG_H

#include <poll.h>
#include <stddef.h>
#include <stdint.h>

#define ADB_DIAG_USER_SPACE_DATA_TYPE 0x00000020u

typedef int (*adb_diag_msg_cb)(
    const uint8_t *msg,
    size_t msg_len,
    void *ctx
);

int adb_write_all(int fd, const void *buf, size_t len);

size_t adb_diag_broadcast_clients(
    const struct pollfd *fds,
    size_t start_index,
    size_t count,
    const uint8_t *msg,
    size_t msg_len
);

int adb_diag_parse_and_dispatch(
    const uint8_t *buf,
    size_t bytes_read,
    int use_mdm,
    adb_diag_msg_cb cb,
    void *ctx,
    size_t *out_dispatched
);

#endif /* ADB_BRIDGE_DIAG_H */
