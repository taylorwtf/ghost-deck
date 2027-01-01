package com.local.camera2bridge;

import android.Manifest;
import android.content.Context;
import android.content.pm.PackageManager;
import android.graphics.ImageFormat;
import android.hardware.camera2.CameraAccessException;
import android.hardware.camera2.CameraCaptureSession;
import android.hardware.camera2.CameraCharacteristics;
import android.hardware.camera2.CameraDevice;
import android.hardware.camera2.CameraManager;
import android.hardware.camera2.CaptureRequest;
import android.hardware.camera2.params.OutputConfiguration;
import android.hardware.camera2.params.SessionConfiguration;
import android.hardware.camera2.params.StreamConfigurationMap;
import android.media.Image;
import android.media.ImageReader;
import android.os.Build;
import android.os.Handler;
import android.os.HandlerThread;
import android.os.SystemClock;
import android.util.Log;
import android.util.Size;

import java.io.IOException;
import java.nio.ByteBuffer;
import java.util.Collections;
import java.util.concurrent.Executor;

/**
 * Low-rate (1 Hz) Android Camera2 producer that reads only the Y (luminance) plane
 * from {@link ImageFormat#YUV_420_888}, downsamples to a 16x12 grid, and writes
 * atomic JSON frames via {@link OpticalFrameWriter}.
 *
 * <p>Cooperates with Android {@code cameraserver} / {@code mm-qcamera-daemon} rather
 * than contending for {@code /dev/video*} locks. Never persists raw photographs.
 */
public final class Camera2LumaProducer {

    private static final String TAG = "Camera2LumaProducer";
    public static final long DEFAULT_INTERVAL_MS = 1000L;
    private static final long MIN_INTERVAL_MS = 250L;
    public static final long INITIAL_RECONNECT_DELAY_MS = ReconnectBackoff.INITIAL_DELAY_MS;
    public static final long MAX_RECONNECT_DELAY_MS = ReconnectBackoff.MAX_DELAY_MS;
    public static final long OPEN_CLOSE_TIMEOUT_MS =
            CameraOpenCloseGate.DEFAULT_OPEN_CLOSE_TIMEOUT_MS;

    private final Context context;
    private final OpticalFrameWriter writer;
    private final String requestedCameraId;
    private final long intervalMs;
    private final ReconnectBackoff reconnectBackoff = new ReconnectBackoff();
    private final CameraOpenCloseGate openCloseGate = new CameraOpenCloseGate();

    private HandlerThread workerThread;
    private volatile Handler workerHandler;
    private volatile CameraDevice cameraDevice;
    private CameraCaptureSession captureSession;
    private ImageReader imageReader;
    private String activeCameraId;
    private volatile boolean running;
    private long lastWriteElapsedMs;

    private final Runnable captureTickRunnable = new Runnable() {
        @Override
        public void run() {
            if (!running) {
                return;
            }
            triggerSingleCapture();
            Handler handler = workerHandler;
            if (running && handler != null) {
                handler.postDelayed(this, intervalMs);
            }
        }
    };

    private final Runnable reconnectRunnable = new Runnable() {
        @Override
        public void run() {
            if (running) {
                openCameraLocked();
            }
        }
    };

    public Camera2LumaProducer(
            Context context,
            OpticalFrameWriter writer,
            String requestedCameraId,
            long intervalMs) {
        this.context = context.getApplicationContext();
        this.writer = writer;
        this.requestedCameraId = requestedCameraId;
        this.intervalMs = Math.max(MIN_INTERVAL_MS, intervalMs);
    }

    public boolean isRunning() {
        return running;
    }

    public boolean matchesConfig(String cameraId, long requestedIntervalMs) {
        return CameraOpenCloseGate.isSameConfig(
                this.requestedCameraId,
                this.intervalMs,
                cameraId,
                requestedIntervalMs,
                MIN_INTERVAL_MS);
    }

    public synchronized void start() {
        if (running) {
            return;
        }
        running = true;
        lastWriteElapsedMs = 0L;
        reconnectBackoff.reset();
        openCloseGate.reset();
        workerThread = new HandlerThread("Camera2LumaWorker");
        workerThread.start();
        workerHandler = new Handler(workerThread.getLooper());
        workerHandler.post(new Runnable() {
            @Override
            public void run() {
                openCameraLocked();
            }
        });
    }

    public synchronized void stop() {
        if (!running) {
            return;
        }
        running = false;
        Handler handler = workerHandler;
        if (handler != null) {
            handler.removeCallbacks(reconnectRunnable);
            handler.removeCallbacks(captureTickRunnable);
        }
        boolean openSettled = openCloseGate.stopAndAwaitOpen(OPEN_CLOSE_TIMEOUT_MS);
        if (!openSettled) {
            Log.w(TAG, "Timed out waiting " + OPEN_CLOSE_TIMEOUT_MS
                    + "ms for in-flight camera open; proceeding with teardown");
        }
        if (handler != null) {
            handler.removeCallbacks(reconnectRunnable);
            handler.removeCallbacks(captureTickRunnable);
            handler.post(new Runnable() {
                @Override
                public void run() {
                    closeCameraResources();
                }
            });
        }
        if (workerThread != null) {
            workerThread.quitSafely();
            try {
                workerThread.join(1500L);
            } catch (InterruptedException ignored) {
                Thread.currentThread().interrupt();
            }
            workerThread = null;
            workerHandler = null;
        }
    }

    private void openCameraLocked() {
        if (!running) {
            return;
        }
        if (Build.VERSION.SDK_INT >= 23
                && context.checkSelfPermission(Manifest.permission.CAMERA)
                        != PackageManager.PERMISSION_GRANTED) {
            Log.w(TAG, "CAMERA permission not granted; reporting STANDBY_PERMISSION_DENIED");
            emitStandby("STANDBY_PERMISSION_DENIED", requestedCameraId);
            scheduleReconnect();
            return;
        }

        CameraManager manager = (CameraManager) context.getSystemService(Context.CAMERA_SERVICE);
        if (manager == null) {
            emitStandby("STANDBY_NO_CAMERA", requestedCameraId);
            scheduleReconnect();
            return;
        }

        try {
            String camId = selectCameraId(manager, requestedCameraId);
            if (camId == null) {
                Log.w(TAG, "No Camera2 device available");
                emitStandby("STANDBY_NO_CAMERA", requestedCameraId);
                scheduleReconnect();
                return;
            }
            activeCameraId = camId;

            CameraCharacteristics chars = manager.getCameraCharacteristics(camId);
            Size captureSize = chooseSmallestYuvSize(chars);
            Log.i(TAG, "Opening camera_id=" + camId
                    + " captureSize=" + captureSize.getWidth() + "x" + captureSize.getHeight()
                    + " intervalMs=" + intervalMs);

            closeCameraResources();
            imageReader = ImageReader.newInstance(
                    captureSize.getWidth(),
                    captureSize.getHeight(),
                    ImageFormat.YUV_420_888,
                    2);
            imageReader.setOnImageAvailableListener(onImageAvailableListener, workerHandler);

            if (!openCloseGate.beginOpen()) {
                closeCameraResources();
                return;
            }
            boolean openDispatched = false;
            try {
                if (Build.VERSION.SDK_INT >= 28) {
                    manager.openCamera(camId, callbackExecutor, cameraStateCallback);
                } else {
                    manager.openCamera(camId, cameraStateCallback, workerHandler);
                }
                openDispatched = true;
            } finally {
                if (!openDispatched) {
                    openCloseGate.finishOpen();
                }
            }
        } catch (SecurityException se) {
            Log.e(TAG, "Camera permission denied", se);
            emitStandby("STANDBY_PERMISSION_DENIED", activeCameraId);
            closeCameraResources();
            scheduleReconnect();
        } catch (CameraAccessException cae) {
            Log.e(TAG, "CameraAccessException opening camera", cae);
            emitStandby("STANDBY_CAMERA_BUSY", activeCameraId);
            closeCameraResources();
            scheduleReconnect();
        } catch (RuntimeException re) {
            Log.e(TAG, "Unexpected error opening camera", re);
            emitStandby("STANDBY_CAMERA_ERROR", activeCameraId);
            closeCameraResources();
            scheduleReconnect();
        }
    }

    private static String selectCameraId(CameraManager manager, String requested)
            throws CameraAccessException {
        String[] ids = manager.getCameraIdList();
        if (ids == null || ids.length == 0) {
            return null;
        }
        if (requested != null && !requested.trim().isEmpty()) {
            String trimmed = requested.trim();
            for (String id : ids) {
                if (trimmed.equals(id)) {
                    return id;
                }
            }
        }
        // Prefer back-facing camera if available.
        for (String id : ids) {
            CameraCharacteristics chars = manager.getCameraCharacteristics(id);
            Integer facing = chars.get(CameraCharacteristics.LENS_FACING);
            if (facing != null && facing == CameraCharacteristics.LENS_FACING_BACK) {
                return id;
            }
        }
        return ids[0];
    }

    private static Size chooseSmallestYuvSize(CameraCharacteristics chars) {
        StreamConfigurationMap map =
                chars.get(CameraCharacteristics.SCALER_STREAM_CONFIGURATION_MAP);
        if (map == null) {
            return new Size(320, 240);
        }
        Size[] sizes = map.getOutputSizes(ImageFormat.YUV_420_888);
        if (sizes == null || sizes.length == 0) {
            return new Size(320, 240);
        }
        Size best = null;
        long bestArea = Long.MAX_VALUE;
        for (Size s : sizes) {
            if (s.getWidth() < LumaDownsampler.GRID_WIDTH
                    || s.getHeight() < LumaDownsampler.GRID_HEIGHT) {
                continue;
            }
            long area = (long) s.getWidth() * (long) s.getHeight();
            if (area < bestArea) {
                bestArea = area;
                best = s;
            }
        }
        return (best != null) ? best : sizes[0];
    }

    private final Executor callbackExecutor = new Executor() {
        @Override
        public void execute(Runnable command) {
            dispatchToWorkerOrDirect(command);
        }
    };

    private void dispatchToWorkerOrDirect(Runnable command) {
        if (command == null) {
            return;
        }
        final Handler handler = workerHandler;
        CameraOpenCloseGate.dispatchOrRunDirectly(
                (handler != null) ? new CameraOpenCloseGate.PostTarget() {
                    @Override
                    public boolean post(Runnable r) {
                        return handler.post(r);
                    }
                } : null,
                command);
    }

    private final CameraDevice.StateCallback cameraStateCallback =
            new CameraDevice.StateCallback() {
                @Override
                public void onOpened(final CameraDevice camera) {
                    boolean accepted = openCloseGate.completeOpenOrClose(new Runnable() {
                        @Override
                        public void run() {
                            safeCloseCamera(camera);
                        }
                    });
                    if (!accepted || !running) {
                        if (accepted) {
                            safeCloseCamera(camera);
                        }
                        return;
                    }
                    if (cameraDevice != null && cameraDevice != camera) {
                        safeCloseCamera(cameraDevice);
                    }
                    cameraDevice = camera;
                    reconnectBackoff.reset();
                    createCaptureSession(camera);
                }

                @Override
                public void onDisconnected(CameraDevice camera) {
                    String camId = (camera != null) ? camera.getId() : activeCameraId;
                    boolean matchesActive = (camera != null && cameraDevice == camera);
                    if (matchesActive) {
                        cameraDevice = null;
                    }
                    safeCloseCamera(camera);
                    CameraOpenCloseGate.CallbackDisposition disposition =
                            openCloseGate.onCameraFailure(matchesActive);
                    if (disposition
                            != CameraOpenCloseGate.CallbackDisposition.HANDLE_FAILURE_AND_RECONNECT
                            || !running) {
                        return;
                    }
                    Log.w(TAG, "Camera disconnected: " + camId);
                    emitStandby("STANDBY_CAMERA_BUSY", camId);
                    closeCameraResources();
                    scheduleReconnect();
                }

                @Override
                public void onError(CameraDevice camera, int error) {
                    String camId = (camera != null) ? camera.getId() : activeCameraId;
                    boolean matchesActive = (camera != null && cameraDevice == camera);
                    if (matchesActive) {
                        cameraDevice = null;
                    }
                    safeCloseCamera(camera);
                    CameraOpenCloseGate.CallbackDisposition disposition =
                            openCloseGate.onCameraFailure(matchesActive);
                    if (disposition
                            != CameraOpenCloseGate.CallbackDisposition.HANDLE_FAILURE_AND_RECONNECT
                            || !running) {
                        return;
                    }
                    Log.e(TAG, "Camera error " + error + " on camera " + camId);
                    String reason = (error == CameraDevice.StateCallback.ERROR_CAMERA_IN_USE
                            || error == CameraDevice.StateCallback.ERROR_MAX_CAMERAS_IN_USE)
                            ? "STANDBY_CAMERA_BUSY"
                            : "STANDBY_CAMERA_ERROR";
                    emitStandby(reason, camId);
                    closeCameraResources();
                    scheduleReconnect();
                }
            };

    @SuppressWarnings("deprecation")
    private void createCaptureSession(CameraDevice camera) {
        if (imageReader == null) {
            return;
        }
        CameraCaptureSession.StateCallback sessionCallback =
                new CameraCaptureSession.StateCallback() {
                    @Override
                    public void onConfigured(CameraCaptureSession session) {
                        if (!running || cameraDevice == null) {
                            try {
                                session.close();
                            } catch (RuntimeException ignored) {
                            }
                            return;
                        }
                        captureSession = session;
                        Handler handler = workerHandler;
                        if (handler != null) {
                            handler.removeCallbacks(captureTickRunnable);
                            handler.post(captureTickRunnable);
                        }
                    }

                    @Override
                    public void onConfigureFailed(CameraCaptureSession session) {
                        if (!running) {
                            return;
                        }
                        Log.e(TAG, "Camera capture session configuration failed");
                        emitStandby("STANDBY_CAMERA_ERROR", activeCameraId);
                        closeCameraResources();
                        scheduleReconnect();
                    }
                };

        try {
            if (Build.VERSION.SDK_INT >= 28) {
                OutputConfiguration outCfg = new OutputConfiguration(imageReader.getSurface());
                SessionConfiguration sessionCfg = new SessionConfiguration(
                        SessionConfiguration.SESSION_REGULAR,
                        Collections.singletonList(outCfg),
                        callbackExecutor,
                        sessionCallback);
                camera.createCaptureSession(sessionCfg);
            } else {
                camera.createCaptureSession(
                        Collections.singletonList(imageReader.getSurface()),
                        sessionCallback,
                        workerHandler);
            }
        } catch (CameraAccessException | IllegalStateException e) {
            Log.e(TAG, "Failed to create capture session", e);
            emitStandby("STANDBY_CAMERA_BUSY", activeCameraId);
            closeCameraResources();
            scheduleReconnect();
        }
    }

    private void triggerSingleCapture() {
        if (!running || cameraDevice == null || captureSession == null || imageReader == null) {
            return;
        }
        try {
            CaptureRequest.Builder req =
                    cameraDevice.createCaptureRequest(CameraDevice.TEMPLATE_PREVIEW);
            req.addTarget(imageReader.getSurface());
            req.set(CaptureRequest.CONTROL_MODE, CaptureRequest.CONTROL_MODE_AUTO);
            req.set(CaptureRequest.CONTROL_AE_MODE, CaptureRequest.CONTROL_AE_MODE_ON);
            captureSession.capture(req.build(), null, workerHandler);
        } catch (CameraAccessException | IllegalStateException e) {
            Log.w(TAG, "Single capture failed; scheduling reconnect", e);
            emitStandby("STANDBY_CAMERA_BUSY", activeCameraId);
            closeCameraResources();
            scheduleReconnect();
        }
    }

    private final ImageReader.OnImageAvailableListener onImageAvailableListener =
            new ImageReader.OnImageAvailableListener() {
                @Override
                public void onImageAvailable(ImageReader reader) {
                    Image image = null;
                    try {
                        image = reader.acquireLatestImage();
                        if (image == null || !running) {
                            return;
                        }
                        long nowElapsed = SystemClock.elapsedRealtime();
                        if (lastWriteElapsedMs != 0L
                                && (nowElapsed - lastWriteElapsedMs) < (intervalMs / 2L)) {
                            return;
                        }

                        // Read ONLY plane 0 (Y luminance). Never touch U/V or store raw frames.
                        Image.Plane yPlane = image.getPlanes()[0];
                        ByteBuffer yBuf = yPlane.getBuffer();
                        int[] lumaGrid = LumaDownsampler.downsampleYPlane(
                                yBuf,
                                image.getWidth(),
                                image.getHeight(),
                                yPlane.getRowStride(),
                                yPlane.getPixelStride());

                        double tsSec = System.currentTimeMillis() / 1000.0;
                        writer.writeLiveFrame(
                                tsSec,
                                activeCameraId != null ? activeCameraId : "0",
                                LumaDownsampler.GRID_WIDTH,
                                LumaDownsampler.GRID_HEIGHT,
                                lumaGrid);
                        lastWriteElapsedMs = nowElapsed;
                        reconnectBackoff.reset();
                    } catch (IOException ioe) {
                        Log.e(TAG, "Failed writing optical_frame.json", ioe);
                    } catch (RuntimeException re) {
                        Log.e(TAG, "Error processing Y-plane frame", re);
                    } finally {
                        if (image != null) {
                            image.close();
                        }
                    }
                }
            };

    private void emitStandby(String reason, String camId) {
        if (!running) {
            return;
        }
        try {
            double tsSec = System.currentTimeMillis() / 1000.0;
            writer.writeStandby(tsSec, reason, camId);
        } catch (IOException ioe) {
            Log.e(TAG, "Failed writing STANDBY frame", ioe);
        }
    }

    private void scheduleReconnect() {
        Handler handler = workerHandler;
        if (running && handler != null) {
            long delayMs = reconnectBackoff.nextDelayMs();
            handler.removeCallbacks(reconnectRunnable);
            handler.postDelayed(reconnectRunnable, delayMs);
        }
    }

    private void closeCameraResources() {
        Handler handler = workerHandler;
        if (handler != null) {
            handler.removeCallbacks(captureTickRunnable);
        }
        if (captureSession != null) {
            try {
                captureSession.close();
            } catch (RuntimeException ignored) {
            }
            captureSession = null;
        }
        CameraDevice device = cameraDevice;
        if (device != null) {
            safeCloseCamera(device);
            cameraDevice = null;
        }
        if (imageReader != null) {
            try {
                imageReader.close();
            } catch (RuntimeException ignored) {
            }
            imageReader = null;
        }
    }

    private static void safeCloseCamera(CameraDevice camera) {
        if (camera == null) {
            return;
        }
        try {
            camera.close();
        } catch (RuntimeException ignored) {
        }
    }
}
