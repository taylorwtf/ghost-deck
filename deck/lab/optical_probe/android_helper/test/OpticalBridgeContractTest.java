package com.local.camera2bridge;

import java.io.File;
import java.nio.charset.StandardCharsets;
import java.nio.file.Files;

/**
 * Pure-JVM unit tests and contract fixture emitter for {@link LumaDownsampler}
 * and {@link OpticalFrameWriter}.
 *
 * <p>Modes:
 * <ul>
 *   <li>No args: runs self-tests and exits 0 on pass.</li>
 *   <li>{@code --emit-fixture <dir> <mode> <ts>}: writes a real {@code optical_frame.json}
 *       into {@code <dir>} using the production Java classes so Python tests can verify
 *       schema compatibility with {@code Camera2BridgeBackend.read_sample()}.</li>
 * </ul>
 */
public final class OpticalBridgeContractTest {

    public static void main(String[] args) throws Exception {
        if (args.length >= 4 && "--emit-fixture".equals(args[0])) {
            emitFixture(new File(args[1]), args[2], Double.parseDouble(args[3]));
            return;
        }
        runSelfTests();
        System.out.println("OpticalBridgeContractTest: ALL PASSED");
    }

    private static void emitFixture(File outDir, String mode, double ts) throws Exception {
        OpticalFrameWriter writer = new OpticalFrameWriter(outDir);
        if ("standby".equals(mode)) {
            writer.writeStandby(ts, "STANDBY_CAMERA_BUSY", "0");
            return;
        }

        // Simulate a 320x240 YUV_420_888 Y plane with 352-byte rowStride padding (MSM8953-like).
        final int w = 320;
        final int h = 240;
        final int rowStride = 352;
        byte[] yPlane = new byte[rowStride * h];

        if ("dark".equals(mode)) {
            fillY(yPlane, w, h, rowStride, 8, 8);
        } else if ("lit".equals(mode)) {
            fillY(yPlane, w, h, rowStride, 148, 148);
        } else if ("wave".equals(mode)) {
            fillY(yPlane, w, h, rowStride, 148, 28);
        } else {
            throw new IllegalArgumentException("Unknown fixture mode: " + mode);
        }

        int[] grid = LumaDownsampler.downsampleYPlane(yPlane, w, h, rowStride, 1);
        writer.writeLiveFrame(
                ts, "0", LumaDownsampler.GRID_WIDTH, LumaDownsampler.GRID_HEIGHT, grid);
    }

    private static void fillY(
            byte[] yPlane, int w, int h, int rowStride, int topVal, int bottomVal) {
        for (int y = 0; y < h; y++) {
            int val = (y < h / 2) ? topVal : bottomVal;
            int rowOff = y * rowStride;
            for (int x = 0; x < w; x++) {
                yPlane[rowOff + x] = (byte) (val & 0xFF);
            }
        }
    }

    private static void runSelfTests() throws Exception {
        // 1. Uniform bright frame with padded rowStride and pixelStride=2
        int w = 64;
        int h = 48;
        int pixelStride = 2;
        int rowStride = w * pixelStride + 16;
        byte[] buf = new byte[rowStride * h];
        for (int y = 0; y < h; y++) {
            for (int x = 0; x < w; x++) {
                buf[y * rowStride + x * pixelStride] = (byte) 200;
            }
        }
        int[] grid = LumaDownsampler.downsampleYPlane(buf, w, h, rowStride, pixelStride);
        assertEq(LumaDownsampler.GRID_SIZE, grid.length, "grid length");
        for (int i = 0; i < grid.length; i++) {
            assertEq(200, grid[i], "uniform luma cell " + i);
        }

        // 2. Top-dark / bottom-bright split verifies spatial preservation
        byte[] split = new byte[320 * 240];
        fillY(split, 320, 240, 320, 12, 220);
        int[] splitGrid = LumaDownsampler.downsampleYPlane(split, 320, 240, 320, 1);
        assertEq(12, splitGrid[0], "top-left dark cell");
        assertEq(220, splitGrid[LumaDownsampler.GRID_SIZE - 1], "bottom-right bright cell");

        // 3. Atomic write produces clean optical_frame.json with no leftover .tmp file
        File tmpDir = Files.createTempDirectory("camera2_contract_test_").toFile();
        try {
            OpticalFrameWriter writer = new OpticalFrameWriter(tmpDir);
            writer.writeLiveFrame(1766198400.25, "0", 16, 12, splitGrid);
            File target = new File(tmpDir, "optical_frame.json");
            File temp = new File(tmpDir, "optical_frame.json.tmp");
            if (!target.isFile()) {
                throw new AssertionError("optical_frame.json was not created");
            }
            if (temp.exists()) {
                throw new AssertionError("Leftover temp file exists after atomic rename");
            }
            String content = new String(Files.readAllBytes(target.toPath()), StandardCharsets.UTF_8);
            if (!content.contains("\"status\":\"LIVE\"")
                    || !content.contains("\"pixel_format\":\"CAMERA2_LUMA\"")
                    || !content.contains("\"width\":16")
                    || !content.contains("\"height\":12")) {
                throw new AssertionError("Unexpected JSON content: " + content);
            }
        } finally {
            for (File f : tmpDir.listFiles()) {
                //noinspection ResultOfMethodCallIgnored
                f.delete();
            }
            //noinspection ResultOfMethodCallIgnored
            tmpDir.delete();
        }
    }

    private static void assertEq(int expected, int actual, String msg) {
        if (expected != actual) {
            throw new AssertionError(msg + ": expected=" + expected + " actual=" + actual);
        }
    }
}
