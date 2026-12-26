package com.local.sensorbridge;

import java.util.HashMap;
import java.util.Map;

/**
 * Pure-Java monotonic-to-wall time anchoring with per-slot sensor event drift re-anchoring.
 *
 * Keeps no Android SDK dependencies so it can be compiled and exercised directly on the host JVM.
 */
public final class EventTimeAnchor {
    public static final double DEFAULT_CLOCK_STEP_REANCHOR_THRESHOLD_S = 0.5;
    public static final double DEFAULT_EVENT_DRIFT_REANCHOR_THRESHOLD_S = 0.5;

    private static final double NS_PER_SEC = 1_000_000_000.0;

    private static final class SlotAnchor {
        long eventAnchorNs;
        double eventAnchorWallSec;
        boolean hasAnchor;

        void reset() {
            eventAnchorNs = 0L;
            eventAnchorWallSec = 0.0;
            hasAnchor = false;
        }
    }

    private final double clockStepReanchorThresholdSec;
    private final double eventDriftReanchorThresholdSec;
    private final Map<String, SlotAnchor> slotAnchors = new HashMap<String, SlotAnchor>();

    private double anchorWallSec;
    private long anchorMonoNs;
    private boolean hasTimeAnchor;

    public EventTimeAnchor() {
        this(
                DEFAULT_CLOCK_STEP_REANCHOR_THRESHOLD_S,
                DEFAULT_EVENT_DRIFT_REANCHOR_THRESHOLD_S
        );
    }

    public EventTimeAnchor(
            double clockStepReanchorThresholdSec,
            double eventDriftReanchorThresholdSec
    ) {
        if (!Double.isFinite(clockStepReanchorThresholdSec) || clockStepReanchorThresholdSec < 0.0) {
            throw new IllegalArgumentException(
                    "clockStepReanchorThresholdSec must be finite and >= 0"
            );
        }
        if (!Double.isFinite(eventDriftReanchorThresholdSec) || eventDriftReanchorThresholdSec < 0.0) {
            throw new IllegalArgumentException(
                    "eventDriftReanchorThresholdSec must be finite and >= 0"
            );
        }
        this.clockStepReanchorThresholdSec = clockStepReanchorThresholdSec;
        this.eventDriftReanchorThresholdSec = eventDriftReanchorThresholdSec;
    }

    /**
     * Initializes or re-anchors the monotonic-to-wall clock mapping when liveWallSec
     * steps by more than clockStepReanchorThresholdSec relative to the anchored wall time.
     *
     * @return true if a wall-clock step triggered re-anchoring and reset all slot anchors.
     */
    public boolean ensureTimeAnchor(long nowMonoNs, double liveWallSec) {
        if (!hasTimeAnchor) {
            anchorWallSec = liveWallSec;
            anchorMonoNs = nowMonoNs;
            hasTimeAnchor = true;
            return false;
        }
        double anchoredWallSec = anchorWallSec + ((nowMonoNs - anchorMonoNs) / NS_PER_SEC);
        if (Math.abs(liveWallSec - anchoredWallSec) > clockStepReanchorThresholdSec) {
            anchorWallSec = liveWallSec;
            anchorMonoNs = nowMonoNs;
            resetAllEventAnchors();
            return true;
        }
        return false;
    }

    /**
     * Returns the current anchored wall-clock timestamp in epoch seconds.
     */
    public double currentAnchoredWallSec(long nowMonoNs, double liveWallSec) {
        ensureTimeAnchor(nowMonoNs, liveWallSec);
        return anchorWallSec + ((nowMonoNs - anchorMonoNs) / NS_PER_SEC);
    }

    /**
     * Maps a sensor slot's monotonic event.timestamp (nanoseconds) into epoch seconds,
     * preserving sub-threshold hardware event deltas while re-anchoring the slot when
     * mapped time diverges from anchored wall time by more than eventDriftReanchorThresholdSec.
     */
    public double eventTimestampToWallSec(
            String slotKey,
            long eventTimestampNs,
            long nowMonoNs,
            double liveWallSec
    ) {
        double nowSec = currentAnchoredWallSec(nowMonoNs, liveWallSec);
        if (eventTimestampNs <= 0L) {
            return nowSec;
        }
        String key = (slotKey != null) ? slotKey : "";
        SlotAnchor slot = slotAnchors.get(key);
        if (slot == null) {
            slot = new SlotAnchor();
            slotAnchors.put(key, slot);
        }
        if (!slot.hasAnchor) {
            slot.eventAnchorNs = eventTimestampNs;
            slot.eventAnchorWallSec = nowSec;
            slot.hasAnchor = true;
            return nowSec;
        }
        double mappedSec = slot.eventAnchorWallSec
                + ((eventTimestampNs - slot.eventAnchorNs) / NS_PER_SEC);
        if (Math.abs(mappedSec - nowSec) > eventDriftReanchorThresholdSec) {
            slot.eventAnchorNs = eventTimestampNs;
            slot.eventAnchorWallSec = nowSec;
            return nowSec;
        }
        return mappedSec;
    }

    /**
     * Resets all per-slot event anchors (invoked automatically on wall-clock steps).
     */
    public void resetAllEventAnchors() {
        for (SlotAnchor slot : slotAnchors.values()) {
            slot.reset();
        }
    }

    /**
     * Resets a single slot's event anchor if present.
     */
    public void resetSlotEventAnchor(String slotKey) {
        String key = (slotKey != null) ? slotKey : "";
        SlotAnchor slot = slotAnchors.get(key);
        if (slot != null) {
            slot.reset();
        }
    }
}
