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
import android.net.LocalServerSocket;
import android.net.LocalSocket;
import android.os.Build;
import android.os.Handler;
import android.os.HandlerThread;
import android.os.IBinder;
import android.os.SystemClock;
import android.util.Log;

import org.json.JSONException;
import org.json.JSONObject;

import java.io.IOException;
import java.io.OutputStream;
import java.nio.charset.StandardCharsets;

/**
 * Isolated Android SensorManager bridge service for Ghost Deck lab sensor_probe.
 *
 * Serves bounded UTF-8 JSON snapshots (<= 64 KiB) over an Android LocalServerSocket
 * bound to the Linux abstract Unix domain socket namespace ("ghostdeck.sensorbridge.v1"):
 * - Reads live SI-unit accelerometer (m/s^2), gyroscope (rad/s), magnetometer (uT),
 *   and optional barometer (hPa) events via Android SensorManager (SLPI/QMI userspace).
 * - Derives monotonic delta-safe sensor timestamps from event.timestamp anchored to
 *   wall-clock time via EventTimeAnchor so NTP adjustments do not corrupt gyro integration.
 * - Zero disk writes to /data/data/com.local.sensorbridge/files and no INTERNET permission.
 * - ZERO-MOCK: absent or unreceived sensors are emitted as JSON null; never invents values.
 */
public final class SensorBridgeService extends Service implements SensorEventListener {
    private static final String TAG = "SensorBridgeService";
    private static final String CHANNEL_ID = "sensor_bridge";
    private static final int NOTIFICATION_ID = 7041;

    public static final String SOCKET_NAME = "ghostdeck.sensorbridge.v1";
    private static final int MAX_SNAPSHOT_BYTES = 64 * 1024;
    private static final int CLIENT_SO_TIMEOUT_MS = 500;
    private static final long BIND_RETRY_DELAY_MS = 500L;
    private static final long SERVER_JOIN_TIMEOUT_MS = 1000L;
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
    private Thread serverThread;
    private volatile LocalServerSocket serverSocket;
    private volatile boolean running;

    private final EventTimeAnchor timeAnchor = new EventTimeAnchor(
            CLOCK_STEP_REANCHOR_THRESHOLD_S,
            EVENT_DRIFT_REANCHOR_THRESHOLD_S
    );
    private long lastTransportWarnMonoMs;

    private final Runnable serverLoop = new Runnable() {
        @Override
        public void run() {
            runSocketServer();
        }
    };

    @Override
    public void onCreate() {
        super.onCreate();
        startForegroundIfSupported();
        sensorManager = (SensorManager) getSystemService(Context.SENSOR_SERVICE);
        workerThread = new HandlerThread("SensorBridgeSensors");
        workerThread.start();
        workerHandler = new Handler(workerThread.getLooper());
        synchronized (lock) {
            ensureTimeAnchorLocked(SystemClock.elapsedRealtimeNanos());
        }
        registerSensors();
        running = true;
        serverThread = new Thread(serverLoop, "SensorBridgeSocket");
        serverThread.start();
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
        LocalServerSocket socket = serverSocket;
        serverSocket = null;
        if (socket != null) {
            try {
                socket.close();
            } catch (IOException exc) {
                Log.w(TAG, "Failed closing LocalServerSocket @" + SOCKET_NAME, exc);
            }
        }
        if (serverThread != null) {
            serverThread.interrupt();
            try {
                serverThread.join(SERVER_JOIN_TIMEOUT_MS);
            } catch (InterruptedException ignored) {
                Thread.currentThread().interrupt();
            }
            serverThread = null;
        }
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
                    .setContentText("Serving SensorManager snapshots over @" + SOCKET_NAME)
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

    private void logTransportWarningRateLimited(String message, Throwable exc) {
        long nowMonoMs = SystemClock.elapsedRealtime();
        synchronized (lock) {
            if (lastTransportWarnMonoMs != 0L
                    && (nowMonoMs - lastTransportWarnMonoMs) < LOG_WARN_INTERVAL_MS) {
                return;
            }
            lastTransportWarnMonoMs = nowMonoMs;
        }
        if (exc != null) {
            Log.w(TAG, message, exc);
        } else {
            Log.w(TAG, message);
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

    private byte[] buildSnapshotPayload() {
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
            byte[] payload = (root.toString() + "\n").getBytes(StandardCharsets.UTF_8);
            if (payload.length == 0 || payload.length > MAX_SNAPSHOT_BYTES) {
                logTransportWarningRateLimited(
                        "Sensor bridge snapshot exceeded size cap: " + payload.length + " bytes",
                        null
                );
                return null;
            }
            return payload;
        } catch (JSONException exc) {
            logTransportWarningRateLimited("Failed serializing sensor bridge snapshot", exc);
            return null;
        }
    }

    private void runSocketServer() {
        while (running) {
            LocalServerSocket server = null;
            try {
                server = new LocalServerSocket(SOCKET_NAME);
                serverSocket = server;
                Log.i(TAG, "Listening on abstract Unix socket @" + SOCKET_NAME);
                while (running) {
                    LocalSocket client = server.accept();
                    serveClient(client);
                }
            } catch (IOException exc) {
                if (running) {
                    logTransportWarningRateLimited(
                            "LocalServerSocket error on @" + SOCKET_NAME,
                            exc
                    );
                }
            } finally {
                if (server != null) {
                    if (serverSocket == server) {
                        serverSocket = null;
                    }
                    try {
                        server.close();
                    } catch (IOException ignored) {
                        // Best-effort close on exit or retry
                    }
                }
            }
            if (running) {
                try {
                    Thread.sleep(BIND_RETRY_DELAY_MS);
                } catch (InterruptedException ignored) {
                    Thread.currentThread().interrupt();
                    break;
                }
            }
        }
    }

    private void serveClient(LocalSocket client) {
        if (client == null) {
            return;
        }
        try {
            client.setSoTimeout(CLIENT_SO_TIMEOUT_MS);
            byte[] payload = buildSnapshotPayload();
            if (payload == null) {
                return;
            }
            OutputStream out = client.getOutputStream();
            out.write(payload);
            out.flush();
            client.shutdownOutput();
        } catch (IOException exc) {
            if (running) {
                logTransportWarningRateLimited(
                        "Failed writing sensor bridge snapshot to @" + SOCKET_NAME + " client",
                        exc
                );
            }
        } finally {
            try {
                client.close();
            } catch (IOException ignored) {
                // Best-effort close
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
