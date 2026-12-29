package com.local.camera2bridge;

import java.nio.ByteBuffer;

/**
 * Pure-Java Y-plane (luminance) downsampler for {@code ImageFormat.YUV_420_888}.
 *
 * <p>Reads only the Y (luminance) plane and box-averages each cell into a compact
 * 16x12 grid of 8-bit unsigned integers ({@code 0..255}). Raw frames are never
 * persisted to storage.
 */
public final class LumaDownsampler {

    public static final int GRID_WIDTH = 16;
    public static final int GRID_HEIGHT = 12;
    public static final int GRID_SIZE = GRID_WIDTH * GRID_HEIGHT;

    private LumaDownsampler() {
    }

    /**
     * Downsamples a Y-plane {@link ByteBuffer} into a flat 16x12 luma grid.
     *
     * @param yBuffer     Y-plane byte buffer (plane 0 of {@code YUV_420_888}).
     * @param srcWidth    Frame width in pixels (must be &gt; 0).
     * @param srcHeight   Frame height in pixels (must be &gt; 0).
     * @param rowStride   Bytes between consecutive rows in {@code yBuffer}.
     * @param pixelStride Bytes between consecutive pixels in a row (&gt;= 1).
     * @return Flat array of {@value #GRID_SIZE} integers in {@code [0, 255]}.
     */
    public static int[] downsampleYPlane(
            ByteBuffer yBuffer,
            int srcWidth,
            int srcHeight,
            int rowStride,
            int pixelStride) {
        if (yBuffer == null) {
            throw new IllegalArgumentException("yBuffer must not be null");
        }
        if (srcWidth <= 0 || srcHeight <= 0) {
            throw new IllegalArgumentException(
                    "Invalid source dimensions: " + srcWidth + "x" + srcHeight);
        }
        if (pixelStride < 1) {
            throw new IllegalArgumentException("pixelStride must be >= 1");
        }
        final long minRowBytes = ((long) (srcWidth - 1)) * pixelStride + 1L;
        if (rowStride < minRowBytes) {
            throw new IllegalArgumentException(
                    "rowStride (" + rowStride + ") must be >= minRowBytes (" + minRowBytes + ")");
        }
        final long requiredBytes = ((long) (srcHeight - 1)) * rowStride + minRowBytes;
        if (yBuffer.remaining() < requiredBytes) {
            throw new IllegalArgumentException(
                    "yBuffer remaining (" + yBuffer.remaining()
                            + ") must be >= requiredBytes (" + requiredBytes + ")");
        }

        final int basePos = yBuffer.position();
        final int[] grid = new int[GRID_SIZE];

        for (int gy = 0; gy < GRID_HEIGHT; gy++) {
            final int yStart = (gy * srcHeight) / GRID_HEIGHT;
            final int yEnd = Math.max(yStart + 1, ((gy + 1) * srcHeight) / GRID_HEIGHT);
            final int yStep = Math.max(1, (yEnd - yStart) / 8);

            for (int gx = 0; gx < GRID_WIDTH; gx++) {
                final int xStart = (gx * srcWidth) / GRID_WIDTH;
                final int xEnd = Math.max(xStart + 1, ((gx + 1) * srcWidth) / GRID_WIDTH);
                final int xStep = Math.max(1, (xEnd - xStart) / 8);

                long sum = 0L;
                int count = 0;

                for (int y = yStart; y < yEnd && y < srcHeight; y += yStep) {
                    final int rowOffset = basePos + (y * rowStride);
                    for (int x = xStart; x < xEnd && x < srcWidth; x += xStep) {
                        final int idx = rowOffset + (x * pixelStride);
                        sum += (yBuffer.get(idx) & 0xFF);
                        count++;
                    }
                }

                int avg = (count > 0) ? (int) Math.round((double) sum / count) : 0;
                if (avg < 0) {
                    avg = 0;
                } else if (avg > 255) {
                    avg = 255;
                }
                grid[gy * GRID_WIDTH + gx] = avg;
            }
        }
        return grid;
    }

    /**
     * Convenience overload for {@code byte[]} buffers (used by unit tests).
     */
    public static int[] downsampleYPlane(
            byte[] yBytes,
            int srcWidth,
            int srcHeight,
            int rowStride,
            int pixelStride) {
        if (yBytes == null) {
            throw new IllegalArgumentException("yBytes must not be null");
        }
        return downsampleYPlane(
                ByteBuffer.wrap(yBytes), srcWidth, srcHeight, rowStride, pixelStride);
    }
}
