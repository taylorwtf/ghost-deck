package com.local.camera2bridge;

/**
 * Capped exponential backoff schedule for {@link Camera2LumaProducer} reconnects
 * and standby heartbeat refreshes.
 *
 * <p>Progresses {@code 5000 ms -> 10000 ms -> 15000 ms} (capped at 15 s) so
 * {@code optical_frame.json} stays well below {@code Camera2BridgeBackend}'s
 * 30-second {@code STANDBY_BRIDGE_STALE} threshold while bounding eMMC
 * {@code fsync} writes to at most 4 per minute during prolonged standby.
 */
public final class ReconnectBackoff {

    public static final long INITIAL_DELAY_MS = 5000L;
    public static final long MAX_DELAY_MS = 15000L;

    private final long initialDelayMs;
    private final long maxDelayMs;
    private long currentDelayMs;

    public ReconnectBackoff() {
        this(INITIAL_DELAY_MS, MAX_DELAY_MS);
    }

    public ReconnectBackoff(long initialDelayMs, long maxDelayMs) {
        if (initialDelayMs <= 0L) {
            throw new IllegalArgumentException("initialDelayMs must be positive: " + initialDelayMs);
        }
        if (maxDelayMs < initialDelayMs) {
            throw new IllegalArgumentException(
                    "maxDelayMs (" + maxDelayMs + ") must be >= initialDelayMs (" + initialDelayMs + ")");
        }
        this.initialDelayMs = initialDelayMs;
        this.maxDelayMs = maxDelayMs;
        this.currentDelayMs = initialDelayMs;
    }

    public long getInitialDelayMs() {
        return initialDelayMs;
    }

    public long getMaxDelayMs() {
        return maxDelayMs;
    }

    public synchronized long currentDelayMs() {
        return currentDelayMs;
    }

    /**
     * Returns the delay to use for the next retry and advances the internal
     * backoff state (doubling up to {@link #getMaxDelayMs()}).
     */
    public synchronized long nextDelayMs() {
        long delay = currentDelayMs;
        if (currentDelayMs >= maxDelayMs / 2L) {
            currentDelayMs = maxDelayMs;
        } else {
            currentDelayMs = currentDelayMs * 2L;
        }
        return delay;
    }

    /**
     * Resets the backoff delay back to {@link #getInitialDelayMs()}.
     */
    public synchronized void reset() {
        currentDelayMs = initialDelayMs;
    }
}
