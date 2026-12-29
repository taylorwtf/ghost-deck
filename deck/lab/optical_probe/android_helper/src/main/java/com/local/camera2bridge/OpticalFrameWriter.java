package com.local.camera2bridge;

import java.io.File;
import java.io.FileOutputStream;
import java.io.IOException;
import java.nio.charset.StandardCharsets;
import java.util.Locale;

/**
 * Atomic JSON writer matching {@code deck/lab/optical_probe/backends.py:Camera2BridgeBackend}.
 *
 * <p>Writes UTF-8 JSON to a sibling temporary file ({@code optical_frame.json.tmp}),
 * flushes and {@code fsync}s the descriptor, sets world-readable permissions so the
 * chroot bind-mount can read it across UID boundaries, and atomically renames it to
 * {@code optical_frame.json}.
 */
public final class OpticalFrameWriter {

    public static final String DEFAULT_FILENAME = "optical_frame.json";
    public static final String PIXEL_FORMAT = "CAMERA2_LUMA";
    public static final String STATUS_LIVE = "LIVE";
    public static final String STATUS_STANDBY = "STANDBY";
    public static final int MAX_BRIDGE_FILE_BYTES = 512 * 1024;

    private final File outputDir;
    private final File targetFile;
    private final File tempFile;

    public OpticalFrameWriter(File outputDir) {
        this(outputDir, DEFAULT_FILENAME);
    }

    public OpticalFrameWriter(File outputDir, String filename) {
        if (outputDir == null) {
            throw new IllegalArgumentException("outputDir must not be null");
        }
        if (filename == null || filename.trim().isEmpty()) {
            throw new IllegalArgumentException("filename must not be empty");
        }
        this.outputDir = outputDir;
        this.targetFile = new File(outputDir, filename);
        this.tempFile = new File(outputDir, filename + ".tmp");
    }

    public File getTargetFile() {
        return targetFile;
    }

    /**
     * Serializes a LIVE frame payload matching {@code Camera2BridgeBackend}.
     */
    public static String formatLiveJson(
            double tsSeconds,
            String cameraId,
            int width,
            int height,
            int[] lumaGrid) {
        if (lumaGrid == null || lumaGrid.length != width * height || width <= 0 || height <= 0) {
            throw new IllegalArgumentException("lumaGrid length must equal width * height");
        }
        StringBuilder sb = new StringBuilder(128 + lumaGrid.length * 4);
        sb.append('{');
        sb.append("\"ts\":").append(formatTimestamp(tsSeconds)).append(',');
        sb.append("\"status\":\"").append(STATUS_LIVE).append("\",");
        sb.append("\"camera_id\":\"").append(escapeJson(cameraId == null ? "0" : cameraId)).append("\",");
        sb.append("\"width\":").append(width).append(',');
        sb.append("\"height\":").append(height).append(',');
        sb.append("\"pixel_format\":\"").append(PIXEL_FORMAT).append("\",");
        sb.append("\"luma_grid\":[");
        for (int i = 0; i < lumaGrid.length; i++) {
            if (i > 0) {
                sb.append(',');
            }
            int v = lumaGrid[i];
            if (v < 0) {
                v = 0;
            } else if (v > 255) {
                v = 255;
            }
            sb.append(v);
        }
        sb.append("]}\n");
        return sb.toString();
    }

    /**
     * Serializes an explicit STANDBY payload (ZERO-MOCK: never fabricates frames).
     */
    public static String formatStandbyJson(
            double tsSeconds,
            String reason,
            String cameraId) {
        String safeReason = (reason == null || reason.trim().isEmpty())
                ? "STANDBY_CAMERA_UNAVAILABLE"
                : reason.trim();
        StringBuilder sb = new StringBuilder(160);
        sb.append('{');
        sb.append("\"ts\":").append(formatTimestamp(tsSeconds)).append(',');
        sb.append("\"status\":\"").append(STATUS_STANDBY).append("\",");
        sb.append("\"reason\":\"").append(escapeJson(safeReason)).append('"');
        if (cameraId != null && !cameraId.isEmpty()) {
            sb.append(",\"camera_id\":\"").append(escapeJson(cameraId)).append('"');
        }
        sb.append("}\n");
        return sb.toString();
    }

    public void writeLiveFrame(
            double tsSeconds,
            String cameraId,
            int width,
            int height,
            int[] lumaGrid) throws IOException {
        writeAtomically(formatLiveJson(tsSeconds, cameraId, width, height, lumaGrid));
    }

    public void writeStandby(
            double tsSeconds,
            String reason,
            String cameraId) throws IOException {
        writeAtomically(formatStandbyJson(tsSeconds, reason, cameraId));
    }

    /**
     * Writes UTF-8 JSON to a sibling temporary file, fsyncs, sets 0644 permissions,
     * and atomically renames to {@code optical_frame.json}.
     */
    public synchronized void writeAtomically(String jsonPayload) throws IOException {
        byte[] bytes = jsonPayload.getBytes(StandardCharsets.UTF_8);
        if (bytes.length == 0 || bytes.length > MAX_BRIDGE_FILE_BYTES) {
            throw new IOException("Bridge JSON payload size out of bounds: " + bytes.length);
        }
        if (!outputDir.exists() && !outputDir.mkdirs()) {
            throw new IOException("Failed to create bridge output directory: " + outputDir);
        }

        boolean ok = false;
        try {
            FileOutputStream fos = new FileOutputStream(tempFile, false);
            try {
                fos.write(bytes);
                fos.flush();
                fos.getFD().sync();
            } finally {
                fos.close();
            }
            // Ensure chroot reader can read across UID boundaries via bind mount.
            tempFile.setReadable(true, false);

            if (!tempFile.renameTo(targetFile)) {
                throw new IOException(
                        "Atomic rename failed: " + tempFile + " -> " + targetFile);
            }
            ok = true;
        } finally {
            if (!ok && tempFile.exists()) {
                // Best-effort cleanup of partial temp file.
                //noinspection ResultOfMethodCallIgnored
                tempFile.delete();
            }
        }
    }

    private static String formatTimestamp(double tsSeconds) {
        if (!Double.isFinite(tsSeconds)) {
            throw new IllegalArgumentException("tsSeconds must be finite: " + tsSeconds);
        }
        return String.format(Locale.US, "%.3f", tsSeconds);
    }

    private static String escapeJson(String input) {
        StringBuilder out = new StringBuilder(input.length());
        for (int i = 0; i < input.length(); i++) {
            char c = input.charAt(i);
            switch (c) {
                case '"':
                    out.append("\\\"");
                    break;
                case '\\':
                    out.append("\\\\");
                    break;
                case '\n':
                    out.append("\\n");
                    break;
                case '\r':
                    out.append("\\r");
                    break;
                case '\t':
                    out.append("\\t");
                    break;
                default:
                    if (c < 0x20) {
                        out.append(String.format(Locale.US, "\\u%04x", (int) c));
                    } else {
                        out.append(c);
                    }
                    break;
            }
        }
        return out.toString();
    }
}
