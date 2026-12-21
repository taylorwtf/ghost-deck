package com.local.camera2bridge;

import android.app.Notification;
import android.app.NotificationChannel;
import android.app.NotificationManager;
import android.app.Service;
import android.content.Intent;
import android.content.pm.ServiceInfo;
import android.os.Build;
import android.os.IBinder;
import android.util.Log;

import java.io.File;

/**
 * Foreground service hosting {@link Camera2LumaProducer}.
 *
 * <p>Default output directory is {@code /data/data/com.local.camera2bridge/files}
 * (mirroring {@code com.local.wifiscan}), intended to be bind-mounted to
 * {@code /data/adb/edge-core/camera2_bridge} inside the Ubuntu chroot.
 */
public final class Camera2BridgeService extends Service {

    private static final String TAG = "Camera2BridgeService";
    private static final String CHANNEL_ID = "camera2_optical_bridge";
    private static final int NOTIFICATION_ID = 4102;

    public static final String ACTION_START = "com.local.camera2bridge.START";
    public static final String ACTION_STOP = "com.local.camera2bridge.STOP";

    public static final String EXTRA_CAMERA_ID = "camera_id";
    public static final String EXTRA_INTERVAL_MS = "interval_ms";
    public static final String EXTRA_OUTPUT_DIR = "output_dir";

    private Camera2LumaProducer producer;

    @Override
    public int onStartCommand(Intent intent, int flags, int startId) {
        if (intent != null && ACTION_STOP.equals(intent.getAction())) {
            Log.i(TAG, "Received STOP action");
            stopProducer();
            if (Build.VERSION.SDK_INT >= 24) {
                stopForeground(STOP_FOREGROUND_REMOVE);
            } else {
                stopForegroundLegacy();
            }
            stopSelf();
            return START_NOT_STICKY;
        }

        startAsForeground();

        String cameraId = (intent != null) ? intent.getStringExtra(EXTRA_CAMERA_ID) : null;
        long intervalMs = (intent != null)
                ? intent.getLongExtra(EXTRA_INTERVAL_MS, Camera2LumaProducer.DEFAULT_INTERVAL_MS)
                : Camera2LumaProducer.DEFAULT_INTERVAL_MS;
        String outputDirExtra = (intent != null) ? intent.getStringExtra(EXTRA_OUTPUT_DIR) : null;

        File outputDir;
        if (outputDirExtra != null && !outputDirExtra.trim().isEmpty()) {
            outputDir = new File(outputDirExtra.trim());
        } else {
            outputDir = getFilesDir();
            // Ensure bind-mount consumers in the chroot can traverse and read optical_frame.json.
            //noinspection ResultOfMethodCallIgnored
            outputDir.setReadable(true, false);
            //noinspection ResultOfMethodCallIgnored
            outputDir.setExecutable(true, false);
        }

        stopProducer();
        OpticalFrameWriter writer = new OpticalFrameWriter(outputDir);
        producer = new Camera2LumaProducer(this, writer, cameraId, intervalMs);
        producer.start();
        Log.i(TAG, "Camera2 bridge started; writing to " + writer.getTargetFile());

        return START_STICKY;
    }

    @Override
    public void onDestroy() {
        stopProducer();
        super.onDestroy();
    }

    @Override
    public IBinder onBind(Intent intent) {
        return null;
    }

    private void stopProducer() {
        if (producer != null) {
            producer.stop();
            producer = null;
        }
    }

    @SuppressWarnings("deprecation")
    private void stopForegroundLegacy() {
        stopForeground(true);
    }

    @SuppressWarnings("deprecation")
    private void startAsForeground() {
        Notification.Builder builder;
        if (Build.VERSION.SDK_INT >= 26) {
            NotificationManager nm = (NotificationManager) getSystemService(NOTIFICATION_SERVICE);
            if (nm != null) {
                NotificationChannel channel = new NotificationChannel(
                        CHANNEL_ID,
                        getString(R.string.notif_channel_name),
                        NotificationManager.IMPORTANCE_LOW);
                nm.createNotificationChannel(channel);
            }
            builder = new Notification.Builder(this, CHANNEL_ID);
        } else {
            builder = new Notification.Builder(this);
        }

        Notification notification = builder
                .setContentTitle(getString(R.string.notif_title))
                .setContentText(getString(R.string.notif_text))
                .setSmallIcon(android.R.drawable.ic_menu_camera)
                .setOngoing(true)
                .build();

        if (Build.VERSION.SDK_INT >= 29) {
            startForeground(
                    NOTIFICATION_ID,
                    notification,
                    ServiceInfo.FOREGROUND_SERVICE_TYPE_CAMERA);
        } else {
            startForeground(NOTIFICATION_ID, notification);
        }
    }
}
