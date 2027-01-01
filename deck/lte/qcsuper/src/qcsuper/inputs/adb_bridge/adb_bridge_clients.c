#define _POSIX_C_SOURCE 200809L

#include "adb_bridge_clients.h"

#include <string.h>
#include <unistd.h>

void adb_client_table_init(
    struct adb_client_table *table,
    struct pollfd *fds,
    size_t capacity
) {
    if (table == NULL) {
        return;
    }
    table->fds = fds;
    table->capacity = (fds != NULL) ? capacity : 0;
    table->count = 0;
    if (fds != NULL && capacity > 0) {
        memset(fds, 0, sizeof(fds[0]) * capacity);
    }
}

int adb_client_table_add(
    struct adb_client_table *table,
    int fd,
    short events
) {
    if (table == NULL || table->fds == NULL || fd < 0) {
        return -1;
    }
    if (table->count >= table->capacity) {
        return -1;
    }

    table->fds[table->count].fd = fd;
    table->fds[table->count].events = events;
    table->fds[table->count].revents = 0;
    table->count++;
    return 0;
}

int adb_client_table_remove_at(
    struct adb_client_table *table,
    size_t index,
    adb_close_fn close_fn
) {
    int fd;
    size_t trailing;

    if (table == NULL || table->fds == NULL || index >= table->count) {
        return -1;
    }

    fd = table->fds[index].fd;
    if (fd >= 0) {
        if (close_fn != NULL) {
            close_fn(fd);
        } else {
            close(fd);
        }
    }

    trailing = table->count - index - 1;
    if (trailing > 0) {
        memmove(
            &table->fds[index],
            &table->fds[index + 1],
            sizeof(table->fds[0]) * trailing
        );
    }

    table->count--;
    memset(&table->fds[table->count], 0, sizeof(table->fds[0]));
    table->fds[table->count].fd = -1;
    return 0;
}

int adb_poll_should_remove_client(short revents) {
    if (revents & (POLLERR | POLLNVAL)) {
        return 1;
    }
    if ((revents & POLLHUP) && !(revents & POLLIN)) {
        return 1;
    }
    return 0;
}

int adb_poll_has_input(short revents) {
    if (revents & (POLLERR | POLLNVAL)) {
        return 0;
    }
    return (revents & POLLIN) != 0;
}

size_t adb_client_table_prune_errors(
    struct adb_client_table *table,
    size_t start_index,
    adb_close_fn close_fn
) {
    size_t removed = 0;
    size_t i;

    if (table == NULL || table->fds == NULL) {
        return 0;
    }

    for (i = start_index; i < table->count; ) {
        if (adb_poll_should_remove_client(table->fds[i].revents)) {
            if (adb_client_table_remove_at(table, i, close_fn) == 0) {
                removed++;
                continue;
            }
        }
        i++;
    }

    return removed;
}
