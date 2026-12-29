package com.local.sensorbridge;

import android.app.Notification;
import android.app.NotificationChannel;
import android.app.NotificationManager;
import android.app.Service;
import android.content.Context;
import android.content.Intent;
import android.hardware.Sensor;
import android.hardware.SensorEvent;
import android.hardware.SensorEventListener;
import android.hardware.SensorManager;
import android.os.Build;
import android.os.Handler;
import android.os.HandlerThread;
import android.os.IBinder;
import android.os.SystemClock;
import android.system.ErrnoException;
import android.system.Os;
import android.util.Log;

import org.json.JSONException;
import org.json.JSONObject;

import java.io.File;
import java.io.FileOutputStream;
import java.io.IOException;
import java.nio.charset.StandardCharsets;

/**
 * Isolated Android SensorManager bridge service for Ghost Deck lab sensor_probe.
 *
 * Mirrors the com.local.wifiscan bind-mount bridge pattern:
 * - Reads live SI-unit accelerometer (m/s^2), gyroscope (rad/s), magnetometer (uT),
 *   and optional barometer (hPa) events via Android SensorManager (SLPI/QMI userspace).
 * - Atomically writes bounded JSON (<= 64 KiB) to
 *   /data/data/com.local.sensorbridge/files/sensor_bridge.json
 *   (bind-mounted into the Ubuntu chroot at /data/adb/edge-core/sensor_bridge/).
 * - ZERO-MOCK: absent or unreceived sensors are emitted as JSON null; never invents values.
 */
public final class SensorBridgeService extends Service implements SensorEventListener {
    private static final String TAG = "SensorBridgeService";
    private static final String CHANNEL_ID = "sensor_bridge";
    private static final int NOTIFICATION_ID = 7041;

    private static final String SNAPSHOT_FILENAME = "sensor_bridge.json";
    private static final String TEMP_PREFIX = "sensor_bridge_";
    private static final String TEMP_SUFFIX = ".tmp";
    private static final String LEGACY_TEMP_FILENAME = "sensor_bridge.json.tmp";
    private static final int MAX_SNAPSHOT_BYTES = 64 * 1024;
    private static final long WRITE_INTERVAL_MS = 50L; // 20 Hz bounded snapshot cadence
    private static final long LOG_WARN_INTERVAL_MS = 10_000L;
    private static final double DEFAULT_STALE_AFTER_S = 5.0;
    private static final double CLOCK_STEP_REANCHOR_THRESHOLD_S = 0.5;
    private static final double EVENT_DRIFT_REANCHOR_THRESHOLD_S = 0.5;

    private static final class SensorSlot {
        final String key;
        final String unit;
        final boolean isVector3;
        String sensorName;
        boolean available;
        boolean hasValue;
        double x;
        double y;
        double z;
        double scalar;
        double lastTsSec;
        long lastMonoNs;
        int accuracy = SensorManager.SENSOR_STATUS_UNRELIABLE;

        SensorSlot(String key, String unit, boolean isVector3) {
            this.key = key;
            this.unit = unit;
            this.isVector3 = isVector3;
        }
    }

    private final Object lock = new Object();
    private final SensorSlot accelSlot = new SensorSlot("accel", "m/s^2", true);
    private final SensorSlot gyroSlot = new SensorSlot("gyro", "rad/s", true);
    private final SensorSlot magSlot = new SensorSlot("mag", "uT", true);
    private final SensorSlot baroSlot = new SensorSlot("baro", "hPa", false);

    private SensorManager sensorManager;
    private HandlerThread workerThread;
    private Handler workerHandler;
    private volatile boolean running;

    private final EventTimeAnchor timeAnchor = new EventTimeAnchor(
            CLOCK_STEP_REANCHOR_THRESHOLD_S,
            EVENT_DRIFT_REANCHOR_THRESHOLD_S
    );
    private long lastWriteWarnMonoMs;

    private final Runnable writerTask = new Runnable() {
        @Override
        public void run() {
            if (!running) {
                return;
            }
            writeAtomicSnapshot();
            if (running && workerHandler != null) {
                workerHandler.postDelayed(this, WRITE_INTERVAL_MS);
            }
        }
    };

    @Override
    public void onCreate() {
        super.onCreate();
        startForegroundIfSupported();
        sensorManager = (SensorManager) getSystemService(Context.SENSOR_SERVICE);
        workerThread = new HandlerThread("SensorBridgeWriter");
        workerThread.start();
        workerHandler = new Handler(workerThread.getLooper());
        synchronized (lock) {
            ensureTimeAnchorLocked(SystemClock.elapsedRealtimeNanos());
        }
        registerSensors();
        cleanupStaleTempFiles();
        running = true;
        workerHandler.post(writerTask);
    }

    @Override
    public int onStartCommand(Intent intent, int flags, int startId) {
        startForegroundIfSupported();
        return START_STICKY;
    }

    @Override
    public IBinder onBind(Intent intent) {
        return null;
    }

    @Override
    public void onDestroy() {
        running = false;
        if (workerHandler != null) {
            workerHandler.removeCallbacksAndMessages(null);
        }
        if (sensorManager != null) {
            sensorManager.unregisterListener(this);
        }
        if (workerThread != null) {
            workerThread.quitSafely();
        }
        super.onDestroy();
    }

    private void startForegroundIfSupported() {
        if (Build.VERSION.SDK_INT >= Build.VERSION_CODES.O) {
            NotificationManager nm =
                    (NotificationManager) getSystemService(Context.NOTIFICATION_SERVICE);
            if (nm != null) {
                NotificationChannel ch = new NotificationChannel(
                        CHANNEL_ID,
                        "Ghost Deck Sensor Bridge",
                        NotificationManager.IMPORTANCE_LOW
                );
                nm.createNotificationChannel(ch);
            }
            Notification notification = new Notification.Builder(this, CHANNEL_ID)
                    .setContentTitle("Ghost Deck Sensor Bridge")
                    .setContentText("Publishing bounded SensorManager snapshots")
                    .setSmallIcon(android.R.drawable.ic_menu_compass)
                    .build();
            startForeground(NOTIFICATION_ID, notification);
        }
    }

    private void registerSensors() {
        if (sensorManager == null) {
            return;
        }
        registerOne(Sensor.TYPE_ACCELEROMETER, accelSlot);
        registerOne(Sensor.TYPE_GYROSCOPE, gyroSlot);
        registerOne(Sensor.TYPE_MAGNETIC_FIELD, magSlot);
        registerOne(Sensor.TYPE_PRESSURE, baroSlot);
    }

    private void registerOne(int sensorType, SensorSlot slot) {
        Sensor sensor = sensorManager.getDefaultSensor(sensorType);
        synchronized (lock) {
            if (sensor == null) {
                slot.available = false;
                slot.sensorName = null;
                return;
            }
            slot.available = true;
            slot.sensorName = sensor.getName();
        }
        sensorManager.registerListener(
                this,
                sensor,
                SensorManager.SENSOR_DELAY_GAME,
                workerHandler
        );
    }

    private SensorSlot slotForType(int sensorType) {
        switch (sensorType) {
            case Sensor.TYPE_ACCELEROMETER:
                return accelSlot;
            case Sensor.TYPE_GYROSCOPE:
                return gyroSlot;
            case Sensor.TYPE_MAGNETIC_FIELD:
                return magSlot;
            case Sensor.TYPE_PRESSURE:
                return baroSlot;
            default:
                return null;
        }
    }

    private void ensureTimeAnchorLocked(long nowMonoNs) {
        double liveWallSec = System.currentTimeMillis() / 1000.0;
        if (timeAnchor.ensureTimeAnchor(nowMonoNs, liveWallSec)) {
            timeAnchor.resetSlotEventAnchor(accelSlot.key);
            timeAnchor.resetSlotEventAnchor(gyroSlot.key);
            timeAnchor.resetSlotEventAnchor(magSlot.key);
            timeAnchor.resetSlotEventAnchor(baroSlot.key);
        }
    }

    private double currentAnchoredWallSecLocked(long nowMonoNs) {
        double liveWallSec = System.currentTimeMillis() / 1000.0;
        return timeAnchor.currentAnchoredWallSec(nowMonoNs, liveWallSec);
    }

    private double eventTimestampToWallSecLocked(
            SensorSlot slot,
            long eventTimestampNs,
            long nowMonoNs
    ) {
        double liveWallSec = System.currentTimeMillis() / 1000.0;
        return timeAnchor.eventTimestampToWallSec(slot.key, eventTimestampNs, nowMonoNs, liveWallSec);
    }

    private void logWriteWarningRateLimited(String message, Throwable exc) {
        long nowMonoMs = SystemClock.elapsedRealtime();
        if (lastWriteWarnMonoMs == 0L || (nowMonoMs - lastWriteWarnMonoMs) >= LOG_WARN_INTERVAL_MS) {
            lastWriteWarnMonoMs = nowMonoMs;
            if (exc != null) {
                Log.w(TAG, message, exc);
            } else {
                Log.w(TAG, message);
            }
        }
    }

    @Override
    public void onSensorChanged(SensorEvent event) {
        if (event == null || event.sensor == null || event.values == null) {
            return;
        }
        SensorSlot slot = slotForType(event.sensor.getType());
        if (slot == null) {
            return;
        }
        synchronized (lock) {
            if (slot.isVector3) {
                if (event.values.length < 3) {
                    return;
                }
                double x = event.values[0];
                double y = event.values[1];
                double z = event.values[2];
                if (!Double.isFinite(x) || !Double.isFinite(y) || !Double.isFinite(z)) {
                    return;
                }
                slot.x = x;
                slot.y = y;
                slot.z = z;
            } else {
                if (event.values.length < 1) {
                    return;
                }
                double p = event.values[0];
                if (!Double.isFinite(p) || p <= 0.0) {
                    return;
                }
                slot.scalar = p;
            }
            long nowMonoNs = SystemClock.elapsedRealtimeNanos();
            slot.accuracy = event.accuracy;
            slot.lastMonoNs = nowMonoNs;
            slot.lastTsSec = eventTimestampToWallSecLocked(slot, event.timestamp, nowMonoNs);
            slot.hasValue = true;
        }
    }

    @Override
    public void onAccuracyChanged(Sensor sensor, int accuracy) {
        if (sensor == null) {
            return;
        }
        SensorSlot slot = slotForType(sensor.getType());
        if (slot == null) {
            return;
        }
        synchronized (lock) {
            slot.accuracy = accuracy;
        }
    }

    private JSONObject serializeSlot(SensorSlot slot, long nowMonoNs) throws JSONException {
        if (!slot.available || !slot.hasValue) {
            return null;
        }
        boolean isStale = ((nowMonoNs - slot.lastMonoNs) / 1_000_000_000.0) > DEFAULT_STALE_AFTER_S;
        JSONObject obj = new JSONObject();
        if (slot.isVector3) {
            obj.put("x", slot.x);
            obj.put("y", slot.y);
            obj.put("z", slot.z);
        } else {
            obj.put("pressure_hpa", slot.scalar);
        }
        obj.put("unit", slot.unit);
        obj.put("ts", slot.lastTsSec);
        obj.put("accuracy", slot.accuracy);
        obj.put("stale", isStale);
        if (slot.sensorName != null) {
            obj.put("sensor_name", slot.sensorName);
        }
        return obj;
    }

    private void cleanupStaleTempFiles() {
        File dir = getFilesDir();
        if (dir == null) {
            return;
        }
        File[] entries = dir.listFiles();
        if (entries == null) {
            return;
        }
        for (File entry : entries) {
            if (entry == null || entry.isDirectory()) {
                continue;
            }
            String name = entry.getName();
            boolean isStaleTemp = (name.startsWith(TEMP_PREFIX) && name.endsWith(TEMP_SUFFIX))
                    || LEGACY_TEMP_FILENAME.equals(name);
            if (isStaleTemp && !entry.delete() && entry.exists()) {
                logWriteWarningRateLimited(
                        "Failed to remove stale temporary file " + entry,
                        null
                );
            }
        }
    }

    private void writeAtomicSnapshot() {
        byte[] payload;
        try {
            JSONObject root = new JSONObject();
            root.put("schema_version", 1);
            root.put("source", "android_sensor_manager");
            root.put("status", "LIVE");
            root.put("stale_after_s", DEFAULT_STALE_AFTER_S);

            synchronized (lock) {
                long nowMonoNs = SystemClock.elapsedRealtimeNanos();
                double nowSec = currentAnchoredWallSecLocked(nowMonoNs);
                root.put("ts", nowSec);
                root.put("elapsed_realtime_ns", nowMonoNs);
                putNullable(root, accelSlot.key, serializeSlot(accelSlot, nowMonoNs));
                putNullable(root, gyroSlot.key, serializeSlot(gyroSlot, nowMonoNs));
                putNullable(root, magSlot.key, serializeSlot(magSlot, nowMonoNs));
                putNullable(root, baroSlot.key, serializeSlot(baroSlot, nowMonoNs));
            }
            payload = (root.toString() + "\n").getBytes(StandardCharsets.UTF_8);
        } catch (JSONException exc) {
            logWriteWarningRateLimited("Failed serializing sensor bridge snapshot", exc);
            return;
        }

        if (payload.length == 0 || payload.length > MAX_SNAPSHOT_BYTES) {
            return;
        }

        File dir = getFilesDir();
        if (dir == null) {
            return;
        }
        File targetFile = new File(dir, SNAPSHOT_FILENAME);
        File tmpFile = null;
        FileOutputStream fos = null;
        boolean renamed = false;
        try {
            tmpFile = File.createTempFile(TEMP_PREFIX, TEMP_SUFFIX, dir);
            // Owner-only 0600 permissions; chroot SensorBridgeBackend reads as root.
            Os.chmod(tmpFile.getPath(), 0600);
            fos = new FileOutputStream(tmpFile, false);
            fos.write(payload);
            fos.flush();
            fos.close();
            fos = null;
            // Intentionally omit fsync at 20 Hz to protect TB-X704V eMMC wear;
            // SensorBridgeBackend fails closed (STANDBY_BRIDGE_INVALID) on truncated files.
            if (!tmpFile.renameTo(targetFile)) {
                logWriteWarningRateLimited(
                        "Failed to atomically rename " + tmpFile + " -> " + targetFile,
                        null
                );
            } else {
                renamed = true;
            }
        } catch (IOException | ErrnoException exc) {
            logWriteWarningRateLimited(
                    "Failed writing sensor bridge snapshot to " + targetFile,
                    exc
            );
        } finally {
            if (fos != null) {
                try {
                    fos.close();
                } catch (IOException ignored) {
                    // Best-effort close
                }
            }
            if (!renamed && tmpFile != null && !tmpFile.delete() && tmpFile.exists()) {
                logWriteWarningRateLimited(
                        "Failed to delete temporary sensor bridge snapshot " + tmpFile,
                        null
                );
            }
        }
    }

    private static void putNullable(JSONObject root, String key, JSONObject value)
            throws JSONException {
        if (value == null) {
            root.put(key, JSONObject.NULL);
        } else {
            root.put(key, value);
        }
    }
}
