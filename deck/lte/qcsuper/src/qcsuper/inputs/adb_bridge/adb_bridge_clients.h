#ifndef ADB_BRIDGE_CLIENTS_H
#define ADB_BRIDGE_CLIENTS_H

#include <poll.h>
#include <stddef.h>

typedef int (*adb_close_fn)(int fd);

struct adb_client_table {
    struct pollfd *fds;
    size_t capacity;
    size_t count;
};

void adb_client_table_init(
    struct adb_client_table *table,
    struct pollfd *fds,
    size_t capacity
);

int adb_client_table_add(
    struct adb_client_table *table,
    int fd,
    short events
);

int adb_client_table_remove_at(
    struct adb_client_table *table,
    size_t index,
    adb_close_fn close_fn
);

int adb_poll_should_remove_client(short revents);
int adb_poll_has_input(short revents);

size_t adb_client_table_prune_errors(
    struct adb_client_table *table,
    size_t start_index,
    adb_close_fn close_fn
);

#endif /* ADB_BRIDGE_CLIENTS_H */
