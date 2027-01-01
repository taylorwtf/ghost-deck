package com.local.camera2bridge;

/**
 * Pure-JVM synchronization gate and callback-lifecycle guard for {@link Camera2LumaProducer}.
 *
 * <p>Coordinates asynchronous {@code CameraManager.openCamera()} calls with {@code stop()} so:
 * <ul>
 *   <li>{@code stop()} waits up to a bounded timeout for an in-flight open to finish before
 *       tearing down the worker looper.</li>
 *   <li>Pre-open {@code onError}/{@code onDisconnected} callbacks release the gate and are
 *       distinguished from stale post-close callbacks.</li>
 *   <li>Late callbacks arriving after timeout or looper exit still close their handle directly
 *       without emitting {@code STANDBY} or scheduling reconnects.</li>
 * </ul>
 */
public final class CameraOpenCloseGate {

    public static final long DEFAULT_OPEN_CLOSE_TIMEOUT_MS = 2500L;

    /**
     * Post target abstraction allowing pure-JVM tests to exercise looper-present vs
     * looper-gone callback dispatch fallback without Android {@code Handler} dependencies.
     */
    public interface PostTarget {
        boolean post(Runnable command);
    }

    /**
     * Disposition for {@code onDisconnected} / {@code onError} callbacks after closing
     * the callback's {@code CameraDevice} handle.
     */
    public enum CallbackDisposition {
        /** Active or in-flight camera failed while running: emit standby, close resources, reconnect. */
        HANDLE_FAILURE_AND_RECONNECT,
        /** Producer is stopped or callback is stale/already-closed: do not emit standby or reconnect. */
        IGNORE_AFTER_CLOSE
    }

    private final Object lock = new Object();
    private boolean stopped;
    private boolean openInFlight;

    public void reset() {
        synchronized (lock) {
            stopped = false;
            openInFlight = false;
            lock.notifyAll();
        }
    }

    /**
     * Attempts to enter the in-flight open state.
     *
     * @return {@code true} if the open may proceed, or {@code false} if stopped or another open
     *         is already in flight.
     */
    public boolean beginOpen() {
        synchronized (lock) {
            if (stopped || openInFlight) {
                return false;
            }
            openInFlight = true;
            return true;
        }
    }

    /**
     * Releases the in-flight open state and wakes any thread waiting in {@link #stopAndAwaitOpen}.
     *
     * @return {@code true} if an open was in flight, {@code false} otherwise.
     */
    public boolean finishOpen() {
        synchronized (lock) {
            if (!openInFlight) {
                return false;
            }
            openInFlight = false;
            lock.notifyAll();
            return true;
        }
    }

    public boolean isStopped() {
        synchronized (lock) {
            return stopped;
        }
    }

    public boolean isOpenInFlight() {
        synchronized (lock) {
            return openInFlight;
        }
    }

    /**
     * Marks the gate stopped and waits up to {@code timeoutMs} for any in-flight open to finish.
     *
     * @param timeoutMs maximum wait duration in milliseconds (must be {@code >= 0})
     * @return {@code true} if no open remains in flight; {@code false} if the wait timed out
     *         while an open was still pending.
     */
    public boolean stopAndAwaitOpen(long timeoutMs) {
        if (timeoutMs < 0L) {
            throw new IllegalArgumentException("timeoutMs must be >= 0: " + timeoutMs);
        }
        final long deadlineNanos = System.nanoTime() + timeoutMs * 1_000_000L;
        synchronized (lock) {
            stopped = true;
            while (openInFlight) {
                long remainingNanos = deadlineNanos - System.nanoTime();
                if (remainingNanos <= 0L) {
                    return false;
                }
                long waitMs = remainingNanos / 1_000_000L;
                int waitNanos = (int) (remainingNanos % 1_000_000L);
                try {
                    lock.wait(waitMs, waitNanos);
                } catch (InterruptedException ie) {
                    Thread.currentThread().interrupt();
                    return !openInFlight;
                }
            }
            return true;
        }
    }

    /**
     * Handles {@code onOpened(camera)} completion.
     *
     * <p>If the gate is still active, releases {@code openInFlight} and returns {@code true}.
     * If the gate is stopped, executes {@code closeCameraAction} <em>before</em> releasing
     * {@code openInFlight} so a thread blocked in {@link #stopAndAwaitOpen(long)} does not
     * return until {@code camera.close()} has completed.
     *
     * @param closeCameraAction action that closes the opened {@code CameraDevice} when stopped
     * @return {@code true} if the opened camera should be accepted, {@code false} if it was
     *         closed due to stopped state.
     */
    public boolean completeOpenOrClose(Runnable closeCameraAction) {
        synchronized (lock) {
            if (!stopped) {
                openInFlight = false;
                lock.notifyAll();
                return true;
            }
        }
        try {
            if (closeCameraAction != null) {
                closeCameraAction.run();
            }
        } finally {
            finishOpen();
        }
        return false;
    }

    /**
     * Handles {@code onDisconnected(camera)} and {@code onError(camera, error)} after the
     * caller has already closed the callback's {@code CameraDevice} handle directly.
     *
     * @param matchesActiveDevice {@code true} if the callback's device equals the producer's
     *                            currently tracked {@code cameraDevice}
     * @return {@link CallbackDisposition#HANDLE_FAILURE_AND_RECONNECT} if the producer should
     *         emit {@code STANDBY_*}, close remaining resources, and schedule a reconnect;
     *         {@link CallbackDisposition#IGNORE_AFTER_CLOSE} if stopped or stale.
     */
    public CallbackDisposition onCameraFailure(boolean matchesActiveDevice) {
        synchronized (lock) {
            boolean wasInFlight = openInFlight;
            if (openInFlight) {
                openInFlight = false;
                lock.notifyAll();
            }
            if (stopped) {
                return CallbackDisposition.IGNORE_AFTER_CLOSE;
            }
            if (wasInFlight || matchesActiveDevice) {
                return CallbackDisposition.HANDLE_FAILURE_AND_RECONNECT;
            }
            return CallbackDisposition.IGNORE_AFTER_CLOSE;
        }
    }

    /**
     * Dispatches {@code command} to {@code target} if available and accepting messages;
     * otherwise runs {@code command} directly on the calling thread so late callbacks
     * (such as {@code onOpened} after worker looper exit) still close their handle.
     */
    public static void dispatchOrRunDirectly(PostTarget target, Runnable command) {
        if (command == null) {
            return;
        }
        if (target != null && target.post(command)) {
            return;
        }
        command.run();
    }

    public static String normalizeCameraId(String cameraId) {
        if (cameraId == null) {
            return null;
        }
        String trimmed = cameraId.trim();
        return trimmed.isEmpty() ? null : trimmed;
    }

    public static boolean isSameConfig(
            String currentCameraId,
            long currentIntervalMs,
            String requestedCameraId,
            long requestedIntervalMs,
            long minIntervalMs) {
        String normCurrent = normalizeCameraId(currentCameraId);
        String normRequested = normalizeCameraId(requestedCameraId);
        boolean sameCam = (normCurrent == null)
                ? (normRequested == null)
                : normCurrent.equals(normRequested);
        long clampedCurrent = Math.max(minIntervalMs, currentIntervalMs);
        long clampedRequested = Math.max(minIntervalMs, requestedIntervalMs);
        return sameCam && clampedCurrent == clampedRequested;
    }
}
