#define _POSIX_C_SOURCE 200809L

#include "adb_bridge_diag.h"

#include <errno.h>
#include <string.h>
#include <sys/socket.h>
#include <unistd.h>

#ifndef MSG_NOSIGNAL
#define MSG_NOSIGNAL 0
#endif

int adb_write_all(int fd, const void *buf, size_t len) {
    const uint8_t *ptr = (const uint8_t *)buf;
    size_t remaining = len;

    if (fd < 0 || (buf == NULL && len > 0)) {
        errno = EINVAL;
        return -1;
    }

    while (remaining > 0) {
        ssize_t written = send(fd, ptr, remaining, MSG_NOSIGNAL);
        if (written < 0 && errno == ENOTSOCK) {
            written = write(fd, ptr, remaining);
        }
        if (written < 0) {
            if (errno == EINTR) {
                continue;
            }
            return -1;
        }
        if (written == 0) {
            errno = EPIPE;
            return -1;
        }
        ptr += (size_t)written;
        remaining -= (size_t)written;
    }

    return 0;
}

size_t adb_diag_broadcast_clients(
    const struct pollfd *fds,
    size_t start_index,
    size_t count,
    const uint8_t *msg,
    size_t msg_len
) {
    size_t delivered = 0;
    size_t j;

    if (fds == NULL || start_index >= count) {
        return 0;
    }

    for (j = start_index; j < count; j++) {
        if (fds[j].fd < 0) {
            continue;
        }
        if (adb_write_all(fds[j].fd, msg, msg_len) == 0) {
            delivered++;
        }
    }

    return delivered;
}

int adb_diag_parse_and_dispatch(
    const uint8_t *buf,
    size_t bytes_read,
    int use_mdm,
    adb_diag_msg_cb cb,
    void *ctx,
    size_t *out_dispatched
) {
    uint32_t data_type = 0;
    uint32_t nb_msgs = 0;
    size_t offset = 0;
    size_t dispatched = 0;
    uint32_t i;

    if (out_dispatched != NULL) {
        *out_dispatched = 0;
    }

    if (buf == NULL || bytes_read < 4) {
        return -1;
    }

    memcpy(&data_type, buf, sizeof(data_type));
    if (data_type != ADB_DIAG_USER_SPACE_DATA_TYPE) {
        return 0;
    }

    if (bytes_read < 8) {
        return -1;
    }

    memcpy(&nb_msgs, buf + 4, sizeof(nb_msgs));
    offset = 8;

    for (i = 0; i < nb_msgs; i++) {
        uint32_t msg_length = 0;

        if (bytes_read - offset < 4) {
            return -1;
        }

        if (use_mdm) {
            int32_t maybe_mdm = 0;
            memcpy(&maybe_mdm, buf + offset, sizeof(maybe_mdm));
            if (maybe_mdm == -1) {
                offset += 4;
                if (bytes_read - offset < 4) {
                    return -1;
                }
            }
        }

        memcpy(&msg_length, buf + offset, sizeof(msg_length));
        offset += 4;

        if ((size_t)msg_length > bytes_read - offset) {
            return -1;
        }

        if (cb != NULL) {
            if (cb(buf + offset, (size_t)msg_length, ctx) != 0) {
                return -1;
            }
        }

        dispatched++;
        offset += (size_t)msg_length;
    }

    if (out_dispatched != NULL) {
        *out_dispatched = dispatched;
    }
    return 0;
}
