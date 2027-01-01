#define _POSIX_C_SOURCE 200809L

#include "adb_bridge_clients.h"
#include "adb_bridge_diag.h"

#include <assert.h>
#include <errno.h>
#include <fcntl.h>
#include <signal.h>
#include <stdint.h>
#include <stdio.h>
#include <stdlib.h>
#include <string.h>
#include <sys/socket.h>
#include <unistd.h>

static void append_u32(uint8_t *dst, size_t *offset, uint32_t val) {
    memcpy(dst + *offset, &val, sizeof(val));
    *offset += sizeof(val);
}

static void test_remove_closes_fd_and_shifts_full_table(void) {
    struct pollfd slots[6];
    struct adb_client_table table;
    int pipes[6][2];
    size_t i;

    adb_client_table_init(&table, slots, 6);

    for (i = 0; i < 6; i++) {
        assert(pipe(pipes[i]) == 0);
        assert(adb_client_table_add(&table, pipes[i][0], POLLIN) == 0);
    }
    assert(table.count == 6);

    /* Remove index 1 from a 100% full table (previously dropped trailing entries via memcpy(FDS_LEN - number_fds)). */
    assert(adb_client_table_remove_at(&table, 1, close) == 0);
    assert(table.count == 5);

    /* Verify removed FD was actually closed in the OS descriptor table. */
    errno = 0;
    assert(fcntl(pipes[1][0], F_GETFD) == -1);
    assert(errno == EBADF);

    /* Verify trailing entries shifted cleanly in order. */
    assert(slots[0].fd == pipes[0][0]);
    assert(slots[1].fd == pipes[2][0]);
    assert(slots[2].fd == pipes[3][0]);
    assert(slots[3].fd == pipes[4][0]);
    assert(slots[4].fd == pipes[5][0]);
    assert(slots[5].fd == -1);

    /* Remove head and tail and verify remaining elements. */
    assert(adb_client_table_remove_at(&table, 0, close) == 0);
    assert(table.count == 4);
    assert(slots[0].fd == pipes[2][0]);

    assert(adb_client_table_remove_at(&table, table.count - 1, close) == 0);
    assert(table.count == 3);
    assert(slots[0].fd == pipes[2][0]);
    assert(slots[1].fd == pipes[3][0]);
    assert(slots[2].fd == pipes[4][0]);

    /* Cleanup remaining descriptors. */
    while (table.count > 0) {
        assert(adb_client_table_remove_at(&table, 0, close) == 0);
    }
    for (i = 0; i < 6; i++) {
        close(pipes[i][1]);
    }
}

static void test_capacity_boundary_prevents_oob_write(void) {
    struct {
        struct pollfd slots[4];
        uint64_t canary;
    } guarded;
    struct adb_client_table table;

    guarded.canary = 0xDEADBEEFCAFEBABEULL;
    adb_client_table_init(&table, guarded.slots, 4);

    assert(adb_client_table_add(&table, 10, POLLIN) == 0);
    assert(adb_client_table_add(&table, 11, POLLIN) == 0);
    assert(adb_client_table_add(&table, 12, POLLIN) == 0);
    assert(adb_client_table_add(&table, 13, POLLIN) == 0);
    assert(table.count == 4);

    /* Adding at count == capacity must fail without touching memory past slots[3]. */
    assert(adb_client_table_add(&table, 14, POLLIN) == -1);
    assert(table.count == 4);
    assert(guarded.canary == 0xDEADBEEFCAFEBABEULL);

    /* Removing out-of-range index must also fail cleanly. */
    assert(adb_client_table_remove_at(&table, 4, NULL) == -1);
    assert(guarded.canary == 0xDEADBEEFCAFEBABEULL);
}

static int closed_fds_log[16];
static size_t closed_fds_count = 0;

static int fake_close(int fd) {
    if (closed_fds_count < 16) {
        closed_fds_log[closed_fds_count++] = fd;
    }
    return 0;
}

static void test_poll_error_and_hup_pruning(void) {
    struct pollfd slots[6];
    struct adb_client_table table;
    size_t removed;

    closed_fds_count = 0;
    adb_client_table_init(&table, slots, 6);

    /* Slot 0 is server socket, slots 1..5 are clients. */
    assert(adb_client_table_add(&table, 100, POLLIN) == 0);
    assert(adb_client_table_add(&table, 101, POLLIN) == 0);
    assert(adb_client_table_add(&table, 102, POLLIN) == 0);
    assert(adb_client_table_add(&table, 103, POLLIN) == 0);
    assert(adb_client_table_add(&table, 104, POLLIN) == 0);
    assert(adb_client_table_add(&table, 105, POLLIN) == 0);

    /* Consecutive POLLHUP, POLLERR, POLLNVAL plus POLLIN|POLLHUP and healthy POLLIN. */
    slots[0].revents = POLLERR;             /* Server slot should be untouched by start_index=1 */
    slots[1].revents = POLLHUP;             /* Remove */
    slots[2].revents = POLLERR;             /* Consecutive remove (tests index decrement) */
    slots[3].revents = POLLIN | POLLHUP;    /* Keep for read() drain first */
    slots[4].revents = POLLNVAL;            /* Remove */
    slots[5].revents = POLLIN | POLLERR;    /* Remove immediately on POLLERR */

    assert(adb_poll_should_remove_client(POLLHUP) == 1);
    assert(adb_poll_should_remove_client(POLLERR) == 1);
    assert(adb_poll_should_remove_client(POLLNVAL) == 1);
    assert(adb_poll_should_remove_client(POLLIN | POLLERR) == 1);
    assert(adb_poll_should_remove_client(POLLIN | POLLHUP) == 0);
    assert(adb_poll_should_remove_client(POLLIN) == 0);
    assert(adb_poll_has_input(POLLIN) == 1);
    assert(adb_poll_has_input(POLLIN | POLLHUP) == 1);
    assert(adb_poll_has_input(POLLIN | POLLERR) == 0);

    removed = adb_client_table_prune_errors(&table, 1, fake_close);
    assert(removed == 4);
    assert(table.count == 2);
    assert(slots[0].fd == 100);
    assert(slots[1].fd == 103);

    assert(closed_fds_count == 4);
    assert(closed_fds_log[0] == 101);
    assert(closed_fds_log[1] == 102);
    assert(closed_fds_log[2] == 104);
    assert(closed_fds_log[3] == 105);
}

struct msg_capture {
    size_t count;
    size_t lengths[8];
    uint8_t payloads[8][32];
};

static int capture_msg_cb(const uint8_t *msg, size_t msg_len, void *ctx) {
    struct msg_capture *cap = (struct msg_capture *)ctx;
    assert(cap->count < 8);
    assert(msg_len <= sizeof(cap->payloads[0]));
    cap->lengths[cap->count] = msg_len;
    if (msg_len > 0) {
        memcpy(cap->payloads[cap->count], msg, msg_len);
    }
    cap->count++;
    return 0;
}

static void test_diag_short_reads_and_high_bit_length_rejected(void) {
    uint8_t buf[64];
    size_t off = 0;
    size_t dispatched = 99;
    struct msg_capture cap;

    /* 1. bytes_read < 4 rejected. */
    memset(buf, 0, sizeof(buf));
    assert(adb_diag_parse_and_dispatch(buf, 3, 0, capture_msg_cb, &cap, &dispatched) == -1);
    assert(dispatched == 0);

    /* 2. Non-USER_SPACE_DATA_TYPE 4-byte control packet skipped cleanly. */
    off = 0;
    append_u32(buf, &off, 0x00000001u);
    memset(&cap, 0, sizeof(cap));
    assert(adb_diag_parse_and_dispatch(buf, 4, 0, capture_msg_cb, &cap, &dispatched) == 0);
    assert(cap.count == 0);

    /* 3. USER_SPACE_DATA_TYPE with bytes_read == 4..7 rejected (missing nb_msgs). */
    off = 0;
    append_u32(buf, &off, ADB_DIAG_USER_SPACE_DATA_TYPE);
    assert(adb_diag_parse_and_dispatch(buf, 4, 0, capture_msg_cb, &cap, &dispatched) == -1);
    assert(adb_diag_parse_and_dispatch(buf, 7, 0, capture_msg_cb, &cap, &dispatched) == -1);

    /* 4. High-bit msg_length (0x80000000, 0xffffffff, 0x80000001) rejected. */
    const uint32_t malicious_lengths[] = {0x80000000u, 0xffffffffu, 0x80000001u};
    for (size_t i = 0; i < sizeof(malicious_lengths) / sizeof(malicious_lengths[0]); i++) {
        off = 0;
        append_u32(buf, &off, ADB_DIAG_USER_SPACE_DATA_TYPE);
        append_u32(buf, &off, 1u);
        append_u32(buf, &off, malicious_lengths[i]);
        buf[off++] = 0x7eu;
        memset(&cap, 0, sizeof(cap));
        assert(adb_diag_parse_and_dispatch(buf, off, 0, capture_msg_cb, &cap, &dispatched) == -1);
        assert(cap.count == 0);
    }

    /* 5. Truncated payload rejected. */
    off = 0;
    append_u32(buf, &off, ADB_DIAG_USER_SPACE_DATA_TYPE);
    append_u32(buf, &off, 1u);
    append_u32(buf, &off, 10u);
    buf[off++] = 0xaa;
    buf[off++] = 0xbb;
    memset(&cap, 0, sizeof(cap));
    assert(adb_diag_parse_and_dispatch(buf, off, 0, capture_msg_cb, &cap, &dispatched) == -1);
    assert(cap.count == 0);

    /* 6. Truncated use_mdm marker (-1 with no following msg_length) rejected. */
    off = 0;
    append_u32(buf, &off, ADB_DIAG_USER_SPACE_DATA_TYPE);
    append_u32(buf, &off, 1u);
    append_u32(buf, &off, 0xffffffffu);
    memset(&cap, 0, sizeof(cap));
    assert(adb_diag_parse_and_dispatch(buf, off, 1, capture_msg_cb, &cap, &dispatched) == -1);
    assert(cap.count == 0);
}

static void test_diag_valid_frames_dispatched(void) {
    uint8_t buf[64];
    size_t off = 0;
    size_t dispatched = 0;
    struct msg_capture cap;

    /* Two messages without MDM marker. */
    append_u32(buf, &off, ADB_DIAG_USER_SPACE_DATA_TYPE);
    append_u32(buf, &off, 2u);
    append_u32(buf, &off, 3u);
    buf[off++] = 0x10;
    buf[off++] = 0x20;
    buf[off++] = 0x7e;
    append_u32(buf, &off, 2u);
    buf[off++] = 0x30;
    buf[off++] = 0x7e;

    memset(&cap, 0, sizeof(cap));
    assert(adb_diag_parse_and_dispatch(buf, off, 0, capture_msg_cb, &cap, &dispatched) == 0);
    assert(dispatched == 2);
    assert(cap.count == 2);
    assert(cap.lengths[0] == 3);
    assert(cap.payloads[0][0] == 0x10 && cap.payloads[0][2] == 0x7e);
    assert(cap.lengths[1] == 2);
    assert(cap.payloads[1][0] == 0x30 && cap.payloads[1][1] == 0x7e);

    /* One message with use_mdm == 1 and -1 marker. */
    off = 0;
    append_u32(buf, &off, ADB_DIAG_USER_SPACE_DATA_TYPE);
    append_u32(buf, &off, 1u);
    append_u32(buf, &off, 0xffffffffu);
    append_u32(buf, &off, 4u);
    buf[off++] = 0x13;
    buf[off++] = 0x62;
    buf[off++] = 0xd2;
    buf[off++] = 0x7e;

    memset(&cap, 0, sizeof(cap));
    assert(adb_diag_parse_and_dispatch(buf, off, 1, capture_msg_cb, &cap, &dispatched) == 0);
    assert(dispatched == 1);
    assert(cap.count == 1);
    assert(cap.lengths[0] == 4);
    assert(cap.payloads[0][0] == 0x13 && cap.payloads[0][3] == 0x7e);
}

static void test_sigpipe_resilience_and_broadcast(void) {
    int dead_sv[2];
    int live_sv[2];
    struct pollfd slots[3];
    uint8_t msg[4] = { 0x13, 0x62, 0xd2, 0x7e };
    uint8_t recv_buf[4] = { 0 };
    size_t delivered;

    /* Explicitly keep SIGPIPE at SIG_DFL to prove MSG_NOSIGNAL prevents process death. */
    signal(SIGPIPE, SIG_DFL);

    assert(socketpair(AF_UNIX, SOCK_STREAM, 0, dead_sv) == 0);
    assert(socketpair(AF_UNIX, SOCK_STREAM, 0, live_sv) == 0);

    /* Close the reader side of dead_sv so writes trigger EPIPE/SIGPIPE. */
    close(dead_sv[1]);

    errno = 0;
    assert(adb_write_all(dead_sv[0], msg, sizeof(msg)) == -1);
    assert(errno == EPIPE || errno == ECONNRESET);

    /* Broadcast to both dead and live clients: dead fails cleanly, live still receives full frame. */
    memset(slots, 0, sizeof(slots));
    slots[0].fd = -1; /* server placeholder */
    slots[1].fd = dead_sv[0];
    slots[2].fd = live_sv[0];

    delivered = adb_diag_broadcast_clients(slots, 1, 3, msg, sizeof(msg));
    assert(delivered == 1);

    assert(read(live_sv[1], recv_buf, sizeof(recv_buf)) == (ssize_t)sizeof(recv_buf));
    assert(memcmp(recv_buf, msg, sizeof(msg)) == 0);

    close(dead_sv[0]);
    close(live_sv[0]);
    close(live_sv[1]);
}

int main(void) {
    test_remove_closes_fd_and_shifts_full_table();
    test_capacity_boundary_prevents_oob_write();
    test_poll_error_and_hup_pruning();
    test_diag_short_reads_and_high_bit_length_rejected();
    test_diag_valid_frames_dispatched();
    test_sigpipe_resilience_and_broadcast();
    printf("All adb_bridge host C unit tests passed.\n");
    return 0;
}
