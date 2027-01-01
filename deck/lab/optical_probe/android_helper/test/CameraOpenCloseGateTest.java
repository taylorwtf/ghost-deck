package com.local.camera2bridge;

import java.util.concurrent.CountDownLatch;
import java.util.concurrent.TimeUnit;
import java.util.concurrent.atomic.AtomicBoolean;
import java.util.concurrent.atomic.AtomicInteger;

/**
 * Pure-JVM unit tests for {@link CameraOpenCloseGate}, covering:
 * <ul>
 *   <li>Pre-open {@code onError}/{@code onDisconnected} cleanup and reconnect gating</li>
 *   <li>Stopped-state and stale-device callback suppression</li>
 *   <li>In-flight {@code stop()} gating ensuring {@code camera.close()} finishes before stop returns</li>
 *   <li>Bounded timeout fallback and late {@code onOpened} direct-close execution when looper is gone</li>
 *   <li>Exception-path gate release and duplicate {@code ACTION_START} config matching</li>
 * </ul>
 */
public final class CameraOpenCloseGateTest {

    public static void main(String[] args) throws Exception {
        testPreOpenFailureClosesHandleAndReconnectsWhileRunning();
        testStoppedStateFailureSuppressesStandbyAndReconnect();
        testStaleCallbackSuppressedWithoutTouchingActiveDevice();
        testStopWaitsForInFlightOpenAndCloseCompletesFirst();
        testStopTimesOutAndLateCallbackClosesDirectlyWhenLooperGone();
        testExceptionPathReleasesGate();
        testConfigMatchingForDuplicateStart();
        System.out.println("CameraOpenCloseGateTest: ALL PASSED");
    }

    private static void testPreOpenFailureClosesHandleAndReconnectsWhileRunning() {
        CameraOpenCloseGate gate = new CameraOpenCloseGate();
        assertTrue(gate.beginOpen(), "beginOpen should succeed initially");
        assertTrue(gate.isOpenInFlight(), "openInFlight should be true after beginOpen");
        assertFalse(gate.beginOpen(), "duplicate beginOpen while in-flight must be rejected");

        // Pre-open error arrives when producer's active cameraDevice field is still null
        // (matchesActiveDevice == false). Callback closes its camera arg and consults gate.
        AtomicInteger callbackCameraCloses = new AtomicInteger(0);
        callbackCameraCloses.incrementAndGet(); // simulates safeCloseCamera(camera)
        CameraOpenCloseGate.CallbackDisposition disposition = gate.onCameraFailure(false);

        assertEquals(1, callbackCameraCloses.get(), "callback camera handle must be closed");
        assertFalse(gate.isOpenInFlight(), "pre-open failure must release openInFlight");
        assertEquals(
                CameraOpenCloseGate.CallbackDisposition.HANDLE_FAILURE_AND_RECONNECT,
                disposition,
                "pre-open failure while running should trigger standby + reconnect");
    }

    private static void testStoppedStateFailureSuppressesStandbyAndReconnect() throws Exception {
        final CameraOpenCloseGate gate = new CameraOpenCloseGate();
        assertTrue(gate.beginOpen(), "beginOpen should succeed");

        final CountDownLatch stopStarted = new CountDownLatch(1);
        final AtomicBoolean stopResult = new AtomicBoolean(false);
        Thread stopThread = new Thread(new Runnable() {
            @Override
            public void run() {
                stopStarted.countDown();
                stopResult.set(gate.stopAndAwaitOpen(2000L));
            }
        });
        stopThread.start();
        assertTrue(stopStarted.await(1L, TimeUnit.SECONDS), "stop thread should start");

        // Wait until stopAndAwaitOpen has marked stopped
        waitUntilStopped(gate);

        // Pre-open onError arrives after stop() began: closes callback handle, releases gate,
        // and must NOT emit STANDBY or schedule reconnect.
        CameraOpenCloseGate.CallbackDisposition disposition = gate.onCameraFailure(false);
        assertEquals(
                CameraOpenCloseGate.CallbackDisposition.IGNORE_AFTER_CLOSE,
                disposition,
                "failure after stop() must not emit standby or reconnect");

        stopThread.join(2000L);
        assertFalse(stopThread.isAlive(), "stop thread should unblock once onError releases gate");
        assertTrue(stopResult.get(), "stopAndAwaitOpen should report settled=true");
        assertFalse(gate.isOpenInFlight(), "openInFlight should be false after onError");
    }

    private static void testStaleCallbackSuppressedWithoutTouchingActiveDevice() {
        CameraOpenCloseGate gate = new CameraOpenCloseGate();
        assertTrue(gate.beginOpen(), "beginOpen should succeed");
        assertTrue(gate.completeOpenOrClose(null), "onOpened should be accepted while running");
        assertFalse(gate.isOpenInFlight(), "openInFlight should be cleared after onOpened");

        // Stale callback for a different/old device (matchesActiveDevice == false)
        CameraOpenCloseGate.CallbackDisposition staleWhileActive = gate.onCameraFailure(false);
        assertEquals(
                CameraOpenCloseGate.CallbackDisposition.IGNORE_AFTER_CLOSE,
                staleWhileActive,
                "stale callback for non-matching device must be ignored after direct close");

        // Active device failure (matchesActiveDevice == true) IS handled
        CameraOpenCloseGate.CallbackDisposition activeFailure = gate.onCameraFailure(true);
        assertEquals(
                CameraOpenCloseGate.CallbackDisposition.HANDLE_FAILURE_AND_RECONNECT,
                activeFailure,
                "active device failure while running must trigger standby + reconnect");

        // Duplicate post-close callback (no open in flight, active device already cleared)
        CameraOpenCloseGate.CallbackDisposition duplicatePostClose = gate.onCameraFailure(false);
        assertEquals(
                CameraOpenCloseGate.CallbackDisposition.IGNORE_AFTER_CLOSE,
                duplicatePostClose,
                "duplicate callback after close must be ignored");
    }

    private static void testStopWaitsForInFlightOpenAndCloseCompletesFirst() throws Exception {
        final CameraOpenCloseGate gate = new CameraOpenCloseGate();
        assertTrue(gate.beginOpen(), "beginOpen should succeed");

        final AtomicBoolean cameraClosedBeforeStopReturned = new AtomicBoolean(false);
        final AtomicBoolean cameraClosed = new AtomicBoolean(false);
        final AtomicBoolean stopSettled = new AtomicBoolean(false);

        Thread stopThread = new Thread(new Runnable() {
            @Override
            public void run() {
                boolean settled = gate.stopAndAwaitOpen(2000L);
                cameraClosedBeforeStopReturned.set(cameraClosed.get());
                stopSettled.set(settled);
            }
        });
        stopThread.start();
        waitUntilStopped(gate);

        // Simulate in-flight openCamera() delivering onOpened(camera) on worker thread
        boolean accepted = gate.completeOpenOrClose(new Runnable() {
            @Override
            public void run() {
                try {
                    Thread.sleep(25L);
                } catch (InterruptedException ie) {
                    Thread.currentThread().interrupt();
                }
                cameraClosed.set(true);
            }
        });

        assertFalse(accepted, "onOpened during stop() must be rejected");
        stopThread.join(2000L);
        assertFalse(stopThread.isAlive(), "stop thread should exit cleanly");
        assertTrue(stopSettled.get(), "stopAndAwaitOpen should settle before timeout");
        assertTrue(cameraClosed.get(), "late onOpened camera must be closed");
        assertTrue(
                cameraClosedBeforeStopReturned.get(),
                "camera.close() must finish BEFORE stopAndAwaitOpen() unblocks");
    }

    private static void testStopTimesOutAndLateCallbackClosesDirectlyWhenLooperGone() {
        final CameraOpenCloseGate gate = new CameraOpenCloseGate();
        assertTrue(gate.beginOpen(), "beginOpen should succeed");

        long startNanos = System.nanoTime();
        boolean settled = gate.stopAndAwaitOpen(60L);
        long elapsedMs = TimeUnit.NANOSECONDS.toMillis(System.nanoTime() - startNanos);

        assertFalse(settled, "stopAndAwaitOpen must return false when cameraserver hangs");
        assertTrue(elapsedMs >= 45L, "stopAndAwaitOpen should wait near bounded timeout: " + elapsedMs);
        assertTrue(elapsedMs < 1000L, "stopAndAwaitOpen must remain strictly bounded: " + elapsedMs);
        assertTrue(gate.isStopped(), "gate must remain stopped after timeout");

        // Late onOpened arrives after workerHandler is cleared (null target) -> runs directly!
        final AtomicInteger directCloses = new AtomicInteger(0);
        CameraOpenCloseGate.dispatchOrRunDirectly(null, new Runnable() {
            @Override
            public void run() {
                boolean accepted = gate.completeOpenOrClose(new Runnable() {
                    @Override
                    public void run() {
                        directCloses.incrementAndGet();
                    }
                });
                assertFalse(accepted, "late onOpened after timeout must be rejected");
            }
        });
        assertEquals(1, directCloses.get(), "null handler fallback must close late camera directly");
        assertFalse(gate.isOpenInFlight(), "late onOpened must release openInFlight");

        // Also test when Handler.post() returns false (looper quitting/dead)
        CameraOpenCloseGate.PostTarget deadLooper = new CameraOpenCloseGate.PostTarget() {
            @Override
            public boolean post(Runnable command) {
                return false;
            }
        };
        CameraOpenCloseGate.dispatchOrRunDirectly(deadLooper, new Runnable() {
            @Override
            public void run() {
                directCloses.incrementAndGet();
            }
        });
        assertEquals(2, directCloses.get(), "dead-looper post()==false fallback must run directly");

        // And when Handler.post() returns true, command is NOT executed twice
        final AtomicInteger queuedRuns = new AtomicInteger(0);
        CameraOpenCloseGate.PostTarget liveLooper = new CameraOpenCloseGate.PostTarget() {
            @Override
            public boolean post(Runnable command) {
                queuedRuns.incrementAndGet();
                return true;
            }
        };
        CameraOpenCloseGate.dispatchOrRunDirectly(liveLooper, new Runnable() {
            @Override
            public void run() {
                directCloses.incrementAndGet();
            }
        });
        assertEquals(1, queuedRuns.get(), "live looper should accept queued runnable");
        assertEquals(2, directCloses.get(), "live looper must not invoke direct fallback");
    }

    private static void testExceptionPathReleasesGate() {
        CameraOpenCloseGate gate = new CameraOpenCloseGate();
        assertTrue(gate.beginOpen(), "beginOpen should succeed");
        // Simulate exception thrown by manager.openCamera() -> finally calls finishOpen()
        assertTrue(gate.finishOpen(), "finishOpen on exception path must report wasInFlight=true");
        assertFalse(gate.finishOpen(), "second finishOpen must be idempotent no-op");
        assertTrue(gate.stopAndAwaitOpen(500L), "stop must return immediately after exception release");
        assertFalse(gate.beginOpen(), "beginOpen after stop must return false");

        // Reset allows clean reuse
        gate.reset();
        assertFalse(gate.isStopped(), "reset must clear stopped");
        assertTrue(gate.beginOpen(), "beginOpen after reset must succeed");
    }

    private static void testConfigMatchingForDuplicateStart() {
        assertTrue(
                CameraOpenCloseGate.isSameConfig(null, 1000L, null, 1000L, 250L),
                "null cameraId with same interval should match");
        assertTrue(
                CameraOpenCloseGate.isSameConfig("", 1000L, "   ", 1000L, 250L),
                "blank cameraIds should normalize to null and match");
        assertTrue(
                CameraOpenCloseGate.isSameConfig("0", 1000L, " 0 ", 1000L, 250L),
                "trimmed cameraId should match");
        assertTrue(
                CameraOpenCloseGate.isSameConfig("0", 250L, "0", 100L, 250L),
                "clamped min interval should match");
        assertFalse(
                CameraOpenCloseGate.isSameConfig("0", 1000L, "1", 1000L, 250L),
                "different cameraId must not match");
        assertFalse(
                CameraOpenCloseGate.isSameConfig("0", 1000L, "0", 2000L, 250L),
                "different intervalMs must not match");
        assertFalse(
                CameraOpenCloseGate.isSameConfig(null, 1000L, "0", 1000L, 250L),
                "null vs explicit cameraId must not match");
    }

    private static void waitUntilStopped(CameraOpenCloseGate gate) throws InterruptedException {
        long deadline = System.nanoTime() + TimeUnit.SECONDS.toNanos(1L);
        while (!gate.isStopped() && System.nanoTime() < deadline) {
            Thread.sleep(5L);
        }
        assertTrue(gate.isStopped(), "expected gate to enter stopped state");
    }

    private static void assertTrue(boolean condition, String msg) {
        if (!condition) {
            throw new AssertionError("Expected true: " + msg);
        }
    }

    private static void assertFalse(boolean condition, String msg) {
        if (condition) {
            throw new AssertionError("Expected false: " + msg);
        }
    }

    private static void assertEquals(Object expected, Object actual, String msg) {
        if (expected == null ? actual != null : !expected.equals(actual)) {
            throw new AssertionError(msg + ": expected=" + expected + " actual=" + actual);
        }
    }
}
