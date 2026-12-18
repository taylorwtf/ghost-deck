package com.local.blebridge;

import android.bluetooth.BluetoothAdapter;
import android.bluetooth.BluetoothDevice;
import android.bluetooth.le.BluetoothLeScanner;
import android.bluetooth.le.ScanCallback;
import android.bluetooth.le.ScanRecord;
import android.bluetooth.le.ScanResult;
import android.bluetooth.le.ScanSettings;
import android.os.Handler;
import android.os.Looper;
import android.os.ParcelUuid;
import android.util.SparseArray;

import java.util.ArrayList;
import java.util.LinkedHashMap;
import java.util.List;
import java.util.Locale;
import java.util.Map;
import java.util.concurrent.ConcurrentHashMap;

/**
 * BleScannerBridge - Host-side Android 7.1.1 (API 25) BLE advertisement scanner.
 *
 * Designed to run via Android app_process in the shell SELinux domain (uid 2000),
 * avoiding the Magisk root binder denial observed on Lenovo TB-X704V (A7.1.1).
 *
 * Zero-mock contract: if BluetoothAdapter is unavailable or disabled, emits
 * status=STANDBY_STACK_LOCKED with adapter_enabled=false and an empty device list.
 *
 * Usage (invoked by root-owned deck/ble_poll.sh via su 2000):
 *   CLASSPATH=/data/adb/edge-core/ble_bridge.dex \
 *     /system/bin/app_process /system/bin com.local.blebridge.BleScannerBridge [scan_ms]
 */
public final class BleScannerBridge {
    private static final int DEFAULT_SCAN_MS = 4000;
    private static final int MIN_SCAN_MS = 1000;
    private static final int MAX_SCAN_MS = 15000;

    private static final class SeenDevice {
        final String addr;
        String name = "";
        int rssi = -127;
        int txPower = Integer.MIN_VALUE;
        int advFlags = -1;
        final List<Integer> companyIds = new ArrayList<>();
        final Map<String, String> mfrData = new LinkedHashMap<>();
        final List<String> serviceUuids = new ArrayList<>();
        double ts;

        SeenDevice(String addr) {
            this.addr = addr;
        }
    }

    public static void main(String[] args) {
        int scanMs = DEFAULT_SCAN_MS;
        if (args != null && args.length > 0) {
            try {
                scanMs = Integer.parseInt(args[0].trim());
            } catch (NumberFormatException ignored) {
                scanMs = DEFAULT_SCAN_MS;
            }
        }
        if (scanMs < MIN_SCAN_MS) {
            scanMs = MIN_SCAN_MS;
        } else if (scanMs > MAX_SCAN_MS) {
            scanMs = MAX_SCAN_MS;
        }

        if (Looper.myLooper() == null) {
            Looper.prepare();
        }

        final BluetoothAdapter adapter;
        try {
            adapter = BluetoothAdapter.getDefaultAdapter();
        } catch (Throwable t) {
            emitStandby("adapter_error:" + sanitize(t.getMessage()), scanMs);
            System.exit(0);
            return;
        }

        if (adapter == null) {
            emitStandby("no_bluetooth_adapter", scanMs);
            System.exit(0);
            return;
        }

        boolean enabled = false;
        try {
            enabled = adapter.isEnabled();
        } catch (Throwable t) {
            emitStandby("adapter_state_error:" + sanitize(t.getMessage()), scanMs);
            System.exit(0);
            return;
        }

        if (!enabled) {
            emitStandby("adapter_disabled", scanMs);
            System.exit(0);
            return;
        }

        final BluetoothLeScanner scanner;
        try {
            scanner = adapter.getBluetoothLeScanner();
        } catch (Throwable t) {
            emitStandby("scanner_error:" + sanitize(t.getMessage()), scanMs);
            System.exit(0);
            return;
        }

        if (scanner == null) {
            emitStandby("le_scanner_unavailable", scanMs);
            System.exit(0);
            return;
        }

        final Map<String, SeenDevice> seen = new ConcurrentHashMap<>();
        final int[] failedCode = new int[] { 0 };
        final int finalScanMs = scanMs;

        final ScanCallback callback = new ScanCallback() {
            @Override
            public void onScanResult(int callbackType, ScanResult result) {
                recordResult(seen, result);
            }

            @Override
            public void onBatchScanResults(List<ScanResult> results) {
                if (results == null) {
                    return;
                }
                for (ScanResult r : results) {
                    recordResult(seen, r);
                }
            }

            @Override
            public void onScanFailed(int errorCode) {
                failedCode[0] = errorCode;
            }
        };

        final ScanSettings settings = new ScanSettings.Builder()
                .setScanMode(ScanSettings.SCAN_MODE_LOW_LATENCY)
                .build();

        try {
            scanner.startScan(null, settings, callback);
        } catch (Throwable t) {
            emitStandby("start_scan_failed:" + sanitize(t.getMessage()), finalScanMs);
            System.exit(0);
            return;
        }

        final Looper looper = Looper.myLooper();
        new Handler(looper).postDelayed(new Runnable() {
            @Override
            public void run() {
                try {
                    scanner.stopScan(callback);
                } catch (Throwable ignored) {
                }
                if (failedCode[0] != 0) {
                    emitStandby("scan_failed_code_" + failedCode[0], finalScanMs);
                } else {
                    emitLive(seen, finalScanMs);
                }
                looper.quit();
            }
        }, finalScanMs);

        Looper.loop();
        System.exit(0);
    }

    private static void recordResult(Map<String, SeenDevice> seen, ScanResult result) {
        if (result == null) {
            return;
        }
        BluetoothDevice dev = result.getDevice();
        if (dev == null) {
            return;
        }
        String rawAddr = dev.getAddress();
        if (rawAddr == null || rawAddr.isEmpty()) {
            return;
        }
        String addr = rawAddr.trim().toUpperCase(Locale.US);
        SeenDevice entry = seen.get(addr);
        if (entry == null) {
            entry = new SeenDevice(addr);
            seen.put(addr, entry);
        }

        entry.rssi = result.getRssi();
        entry.ts = System.currentTimeMillis() / 1000.0;

        ScanRecord rec = result.getScanRecord();
        if (rec != null) {
            String recName = rec.getDeviceName();
            if (recName != null && !recName.trim().isEmpty()) {
                entry.name = recName.trim();
            }
            entry.txPower = rec.getTxPowerLevel();
            entry.advFlags = rec.getAdvertiseFlags();

            SparseArray<byte[]> mfr = rec.getManufacturerSpecificData();
            if (mfr != null) {
                for (int i = 0; i < mfr.size(); i++) {
                    int cid = mfr.keyAt(i) & 0xFFFF;
                    byte[] payload = mfr.valueAt(i);
                    if (!entry.companyIds.contains(cid)) {
                        entry.companyIds.add(cid);
                    }
                    String cidHex = String.format(Locale.US, "%04X", cid);
                    entry.mfrData.put(cidHex, toHex(payload));
                }
            }

            List<ParcelUuid> uuids = rec.getServiceUuids();
            if (uuids != null) {
                for (ParcelUuid pu : uuids) {
                    if (pu != null && pu.getUuid() != null) {
                        String u = pu.getUuid().toString().toLowerCase(Locale.US);
                        if (!entry.serviceUuids.contains(u)) {
                            entry.serviceUuids.add(u);
                        }
                    }
                }
            }
        }

        if (entry.name.isEmpty()) {
            try {
                String devName = dev.getName();
                if (devName != null && !devName.trim().isEmpty()) {
                    entry.name = devName.trim();
                }
            } catch (Throwable ignored) {
            }
        }
    }

    private static void emitStandby(String reason, int scanMs) {
        double now = System.currentTimeMillis() / 1000.0;
        StringBuilder sb = new StringBuilder(256);
        sb.append('{');
        sb.append("\"ts\":").append(String.format(Locale.US, "%.3f", now));
        sb.append(",\"status\":\"STANDBY_STACK_LOCKED\"");
        sb.append(",\"adapter_enabled\":false");
        sb.append(",\"scan_ms\":").append(scanMs);
        sb.append(",\"source\":\"android_ble_bridge\"");
        sb.append(",\"reason\":\"").append(jsonEscape(reason)).append('"');
        sb.append(",\"devices\":[]");
        sb.append('}');
        System.out.println(sb.toString());
        System.out.flush();
    }

    private static void emitLive(Map<String, SeenDevice> seen, int scanMs) {
        double now = System.currentTimeMillis() / 1000.0;
        StringBuilder sb = new StringBuilder(1024);
        sb.append('{');
        sb.append("\"ts\":").append(String.format(Locale.US, "%.3f", now));
        sb.append(",\"status\":\"LIVE\"");
        sb.append(",\"adapter_enabled\":true");
        sb.append(",\"scan_ms\":").append(scanMs);
        sb.append(",\"source\":\"android_ble_bridge\"");
        sb.append(",\"devices\":[");

        boolean firstDev = true;
        for (SeenDevice d : seen.values()) {
            if (!firstDev) {
                sb.append(',');
            }
            firstDev = false;
            sb.append('{');
            sb.append("\"addr\":\"").append(jsonEscape(d.addr)).append('"');
            sb.append(",\"name\":\"").append(jsonEscape(d.name)).append('"');
            sb.append(",\"rssi\":").append(d.rssi);
            if (d.txPower != Integer.MIN_VALUE) {
                sb.append(",\"tx_power\":").append(d.txPower);
            }
            if (d.advFlags >= 0) {
                sb.append(",\"adv_flags\":").append(d.advFlags);
            }
            sb.append(",\"company_ids\":[");
            for (int i = 0; i < d.companyIds.size(); i++) {
                if (i > 0) sb.append(',');
                sb.append(d.companyIds.get(i));
            }
            sb.append(']');

            sb.append(",\"mfr_data\":{");
            boolean firstMfr = true;
            for (Map.Entry<String, String> me : d.mfrData.entrySet()) {
                if (!firstMfr) sb.append(',');
                firstMfr = false;
                sb.append('"').append(jsonEscape(me.getKey())).append("\":\"")
                  .append(jsonEscape(me.getValue())).append('"');
            }
            sb.append('}');

            sb.append(",\"service_uuids\":[");
            for (int i = 0; i < d.serviceUuids.size(); i++) {
                if (i > 0) sb.append(',');
                sb.append('"').append(jsonEscape(d.serviceUuids.get(i))).append('"');
            }
            sb.append(']');

            sb.append(",\"ts\":").append(String.format(Locale.US, "%.3f", d.ts));
            sb.append('}');
        }

        sb.append("]}");
        System.out.println(sb.toString());
        System.out.flush();
    }

    private static String toHex(byte[] bytes) {
        if (bytes == null || bytes.length == 0) {
            return "";
        }
        final char[] hexChars = "0123456789abcdef".toCharArray();
        char[] out = new char[bytes.length * 2];
        for (int i = 0; i < bytes.length; i++) {
            int v = bytes[i] & 0xFF;
            out[i * 2] = hexChars[v >>> 4];
            out[i * 2 + 1] = hexChars[v & 0x0F];
        }
        return new String(out);
    }

    private static String sanitize(String s) {
        return s == null ? "unknown" : s.replace('\n', ' ').replace('\r', ' ');
    }

    private static String jsonEscape(String s) {
        if (s == null) {
            return "";
        }
        StringBuilder out = new StringBuilder(s.length() + 8);
        for (int i = 0; i < s.length(); i++) {
            char c = s.charAt(i);
            switch (c) {
                case '"': out.append("\\\""); break;
                case '\\': out.append("\\\\"); break;
                case '\b': out.append("\\b"); break;
                case '\f': out.append("\\f"); break;
                case '\n': out.append("\\n"); break;
                case '\r': out.append("\\r"); break;
                case '\t': out.append("\\t"); break;
                default:
                    if (c < 0x20) {
                        out.append(String.format(Locale.US, "\\u%04x", (int) c));
                    } else {
                        out.append(c);
                    }
            }
        }
        return out.toString();
    }
}
