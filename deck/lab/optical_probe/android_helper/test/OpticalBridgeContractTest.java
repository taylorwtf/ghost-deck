package com.local.camera2bridge;

import java.io.File;
import java.nio.ByteBuffer;
import java.nio.charset.StandardCharsets;
import java.nio.file.Files;
import javax.xml.XMLConstants;
import javax.xml.parsers.DocumentBuilderFactory;
import org.w3c.dom.Document;
import org.w3c.dom.Element;
import org.w3c.dom.NodeList;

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
        if ("standby_permission_denied".equals(mode)) {
            writer.writeStandby(ts, "STANDBY_PERMISSION_DENIED", "0");
            return;
        }
        if ("standby_no_camera".equals(mode)) {
            writer.writeStandby(ts, "STANDBY_NO_CAMERA", null);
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

        // 4. Capped exponential backoff progression (5000 -> 10000 -> 15000 ms), cap < 30s, reset
        runBackoffSelfTests();

        // 5. Hardened LumaDownsampler stride, capacity, and ByteBuffer.position() checks
        runDownsamplerHardeningTests();

        // 6. Hardened OpticalFrameWriter non-finite timestamp rejection
        runTimestampHardeningTests();

        // 7. Manifest regression checks for .MainActivity translucent theme contract
        runManifestRegressionTests();
    }

    private static void runDownsamplerHardeningTests() {
        // 5a. Undersized rowStride with pixelStride > 1 must be rejected even when rowStride >= srcWidth
        final int w = 16;
        final int h = 12;
        final int pixelStride = 2;
        final int minRowBytes = (w - 1) * pixelStride + 1; // 31
        byte[] largeBuf = new byte[1024];

        assertThrowsIllegalArg(
                () -> LumaDownsampler.downsampleYPlane(largeBuf, w, h, w, pixelStride),
                "rowStride == srcWidth with pixelStride=2");
        assertThrowsIllegalArg(
                () -> LumaDownsampler.downsampleYPlane(largeBuf, w, h, minRowBytes - 1, pixelStride),
                "rowStride == minRowBytes - 1 with pixelStride=2");

        // 5b. Valid last row omitting trailing rowStride padding must be accepted
        final int paddedRowStride = 40;
        final int exactRequired = (h - 1) * paddedRowStride + minRowBytes; // 471
        byte[] exactBuf = new byte[exactRequired];
        for (int y = 0; y < h; y++) {
            int val = (y < h / 2) ? 35 : 195;
            for (int x = 0; x < w; x++) {
                exactBuf[y * paddedRowStride + x * pixelStride] = (byte) val;
            }
        }
        int[] exactGrid = LumaDownsampler.downsampleYPlane(exactBuf, w, h, paddedRowStride, pixelStride);
        assertEq(35, exactGrid[0], "exact last-row top-left");
        assertEq(195, exactGrid[LumaDownsampler.GRID_SIZE - 1], "exact last-row bottom-right");

        // 5c. Truncated buffers must be rejected
        byte[] truncatedP1 = new byte[w * h - 1];
        assertThrowsIllegalArg(
                () -> LumaDownsampler.downsampleYPlane(truncatedP1, w, h, w, 1),
                "truncated pixelStride=1 buffer");
        byte[] truncatedP2 = new byte[exactRequired - 1];
        assertThrowsIllegalArg(
                () -> LumaDownsampler.downsampleYPlane(truncatedP2, w, h, paddedRowStride, pixelStride),
                "truncated pixelStride=2 buffer");

        // 5d. Non-zero ByteBuffer.position() is honored without mutating position/limit
        final int prefix = 64;
        final int suffix = 16;
        byte[] raw = new byte[prefix + exactRequired + suffix];
        for (int i = 0; i < prefix; i++) {
            raw[i] = (byte) 250; // sentinel before position()
        }
        System.arraycopy(exactBuf, 0, raw, prefix, exactRequired);
        for (int i = prefix + exactRequired; i < raw.length; i++) {
            raw[i] = (byte) 251; // sentinel after limit()
        }
        ByteBuffer offsetBuf = ByteBuffer.wrap(raw);
        offsetBuf.position(prefix);
        offsetBuf.limit(prefix + exactRequired);

        int[] offsetGrid = LumaDownsampler.downsampleYPlane(offsetBuf, w, h, paddedRowStride, pixelStride);
        assertEq(35, offsetGrid[0], "offset buffer top-left");
        assertEq(195, offsetGrid[LumaDownsampler.GRID_SIZE - 1], "offset buffer bottom-right");
        assertEq(prefix, offsetBuf.position(), "ByteBuffer.position() must remain unchanged");
        assertEq(prefix + exactRequired, offsetBuf.limit(), "ByteBuffer.limit() must remain unchanged");

        // 5e. Non-zero position() reducing remaining() below requiredBytes must be rejected
        ByteBuffer shortRemaining = ByteBuffer.wrap(raw);
        shortRemaining.position(prefix + 1);
        shortRemaining.limit(prefix + exactRequired);
        assertThrowsIllegalArg(
                () -> LumaDownsampler.downsampleYPlane(shortRemaining, w, h, paddedRowStride, pixelStride),
                "non-zero position reducing remaining() below requiredBytes");
    }

    private static void runTimestampHardeningTests() {
        int[] validGrid = new int[LumaDownsampler.GRID_SIZE];
        double[] nonFiniteValues = new double[]{
                Double.NaN,
                Double.POSITIVE_INFINITY,
                Double.NEGATIVE_INFINITY
        };
        for (double badTs : nonFiniteValues) {
            assertThrowsIllegalArg(
                    () -> OpticalFrameWriter.formatLiveJson(
                            badTs, "0", LumaDownsampler.GRID_WIDTH, LumaDownsampler.GRID_HEIGHT, validGrid),
                    "formatLiveJson non-finite ts=" + badTs);
            assertThrowsIllegalArg(
                    () -> OpticalFrameWriter.formatStandbyJson(badTs, "STANDBY_CAMERA_BUSY", "0"),
                    "formatStandbyJson non-finite ts=" + badTs);
        }
    }

    private static void assertThrowsIllegalArg(Runnable action, String label) {
        boolean threw = false;
        try {
            action.run();
        } catch (IllegalArgumentException expected) {
            threw = true;
        }
        if (!threw) {
            throw new AssertionError("Expected IllegalArgumentException for: " + label);
        }
    }

    private static void runBackoffSelfTests() {
        final long bridgeStaleThresholdMs = 30000L;
        ReconnectBackoff backoff = new ReconnectBackoff();
        assertLongEq(5000L, backoff.getInitialDelayMs(), "initial backoff constant");
        assertLongEq(15000L, backoff.getMaxDelayMs(), "max backoff constant");
        if (backoff.getMaxDelayMs() >= bridgeStaleThresholdMs) {
            throw new AssertionError(
                    "Backoff cap must remain strictly below 30s bridge stale threshold: "
                            + backoff.getMaxDelayMs());
        }

        // Progression: 5000 -> 10000 -> 15000 -> 15000 -> 15000
        assertLongEq(5000L, backoff.currentDelayMs(), "initial peek before first retry");
        assertLongEq(5000L, backoff.nextDelayMs(), "retry 1 delay");
        assertLongEq(10000L, backoff.nextDelayMs(), "retry 2 delay");
        assertLongEq(15000L, backoff.nextDelayMs(), "retry 3 delay (capped)");
        assertLongEq(15000L, backoff.nextDelayMs(), "retry 4 delay (stays capped)");
        assertLongEq(15000L, backoff.nextDelayMs(), "retry 5 delay (stays capped)");

        // Reset restores initial delay and repeats progression cleanly
        backoff.reset();
        assertLongEq(5000L, backoff.currentDelayMs(), "peek after reset");
        assertLongEq(5000L, backoff.nextDelayMs(), "retry 1 after reset");
        assertLongEq(10000L, backoff.nextDelayMs(), "retry 2 after reset");
        assertLongEq(15000L, backoff.nextDelayMs(), "retry 3 after reset");

        // Second reset (e.g., after LIVE frame write) resets from capped state
        backoff.reset();
        assertLongEq(5000L, backoff.nextDelayMs(), "retry 1 after second reset");

        // Invalid bounds are rejected
        boolean rejectedZero = false;
        try {
            new ReconnectBackoff(0L, 15000L);
        } catch (IllegalArgumentException expected) {
            rejectedZero = true;
        }
        if (!rejectedZero) {
            throw new AssertionError("Expected IllegalArgumentException for non-positive initialDelayMs");
        }

        boolean rejectedCap = false;
        try {
            new ReconnectBackoff(10000L, 5000L);
        } catch (IllegalArgumentException expected) {
            rejectedCap = true;
        }
        if (!rejectedCap) {
            throw new AssertionError("Expected IllegalArgumentException when maxDelayMs < initialDelayMs");
        }
    }

    private static void runManifestRegressionTests() throws Exception {
        File manifestFile = resolveAndroidManifest();
        String manifestText = new String(
                Files.readAllBytes(manifestFile.toPath()), StandardCharsets.UTF_8);
        if (manifestText.contains("Theme.NoDisplay")) {
            throw new AssertionError(
                    "AndroidManifest.xml must not use Theme.NoDisplay: " + manifestFile);
        }

        DocumentBuilderFactory dbf = DocumentBuilderFactory.newInstance();
        dbf.setNamespaceAware(true);
        dbf.setFeature(XMLConstants.FEATURE_SECURE_PROCESSING, true);
        dbf.setFeature("http://apache.org/xml/features/disallow-doctype-decl", true);
        Document doc = dbf.newDocumentBuilder().parse(manifestFile);

        final String androidNs = "http://schemas.android.com/apk/res/android";
        NodeList activities = doc.getElementsByTagName("activity");
        Element mainActivity = null;
        for (int i = 0; i < activities.getLength(); i++) {
            Element el = (Element) activities.item(i);
            String name = el.getAttributeNS(androidNs, "name");
            if (".MainActivity".equals(name)
                    || "com.local.camera2bridge.MainActivity".equals(name)) {
                mainActivity = el;
                break;
            }
        }
        if (mainActivity == null) {
            throw new AssertionError(
                    "AndroidManifest.xml is missing .MainActivity declaration: " + manifestFile);
        }

        String theme = mainActivity.getAttributeNS(androidNs, "theme");
        if (!"@android:style/Theme.Translucent.NoTitleBar".equals(theme)) {
            throw new AssertionError(
                    ".MainActivity must declare android:theme=\"@android:style/Theme.Translucent.NoTitleBar\", found: "
                            + theme);
        }
        if (theme.contains("Theme.NoDisplay")) {
            throw new AssertionError(
                    ".MainActivity must not use Theme.NoDisplay, found: " + theme);
        }

        String noHistory = mainActivity.getAttributeNS(androidNs, "noHistory");
        if ("true".equalsIgnoreCase(noHistory.trim())) {
            throw new AssertionError(
                    ".MainActivity must not set android:noHistory=\"true\"");
        }
    }

    private static File resolveAndroidManifest() {
        File dir = new File(System.getProperty("user.dir")).getAbsoluteFile();
        while (dir != null) {
            File fromRepo = new File(dir, "deck/lab/optical_probe/android_helper/AndroidManifest.xml");
            if (fromRepo.isFile()) {
                return fromRepo;
            }
            if ("android_helper".equals(dir.getName())
                    && dir.getParentFile() != null
                    && "optical_probe".equals(dir.getParentFile().getName())) {
                File localManifest = new File(dir, "AndroidManifest.xml");
                if (localManifest.isFile()) {
                    return localManifest;
                }
            }
            dir = dir.getParentFile();
        }
        throw new AssertionError(
                "Could not locate deck/lab/optical_probe/android_helper/AndroidManifest.xml from "
                        + System.getProperty("user.dir"));
    }

    private static void assertEq(int expected, int actual, String msg) {
        if (expected != actual) {
            throw new AssertionError(msg + ": expected=" + expected + " actual=" + actual);
        }
    }

    private static void assertLongEq(long expected, long actual, String msg) {
        if (expected != actual) {
            throw new AssertionError(msg + ": expected=" + expected + " actual=" + actual);
        }
    }
}
