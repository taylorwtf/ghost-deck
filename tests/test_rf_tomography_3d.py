#!/usr/bin/env python3
"""Offline unit tests for deck/lab/rf_tomography_3d.py using binary radiotap fixtures."""

from __future__ import annotations

import errno
import json
import os
import shutil
import struct
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

REPO_ROOT = Path(__file__).resolve().parent.parent
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

from deck.lab import rf_tomography_3d as rt3d
from deck.lab import runtime


def _mac_bytes(mac: str) -> bytes:
    return bytes(int(part, 16) for part in mac.split(":"))


def _build_radiotap_beacon(
    *,
    ta: str,
    bssid: str | None = None,
    tsft_us: int = 1000000,
    flags: int = 0x00,
    rate_mbps: float = 6.0,
    freq_mhz: int = 5180,
    signal_dbm: int = -52,
    noise_dbm: int = -92,
    antenna: int = 0,
) -> bytes:
    """Construct a real binary IEEE 802.11 radiotap + Management Beacon frame."""
    bssid_mac = bssid or ta
    # Present bits: 0=TSFT(8), 1=Flags(1), 2=Rate(1), 3=Channel(4), 5=dBmSig(1), 6=dBmNoise(1), 11=Ant(1)
    present = (1 << 0) | (1 << 1) | (1 << 2) | (1 << 3) | (1 << 5) | (1 << 6) | (1 << 11)
    fields = bytearray()
    fields.extend(struct.pack("<Q", tsft_us))
    fields.extend(struct.pack("<B", flags))
    fields.extend(struct.pack("<B", int(rate_mbps * 2)))
    if len(fields) % 2 != 0:
        fields.append(0)
    fields.extend(struct.pack("<HH", freq_mhz, 0x0140 if freq_mhz >= 4900 else 0x00A0))
    fields.extend(struct.pack("<b", signal_dbm))
    fields.extend(struct.pack("<b", noise_dbm))
    fields.extend(struct.pack("<B", antenna))

    it_len = 8 + len(fields)
    rt = struct.pack("<BBHI", 0, 0, it_len, present) + bytes(fields)

    # 802.11 Management Beacon: type=0, subtype=8 -> fc=0x0080
    fc = (0 << 0) | (0 << 2) | (8 << 4)
    dot11 = (
        struct.pack("<HH", fc, 0)
        + _mac_bytes("ff:ff:ff:ff:ff:ff")
        + _mac_bytes(ta)
        + _mac_bytes(bssid_mac)
        + struct.pack("<H", 0x0010)
    )
    return rt + dot11


def _build_radiotap_data(
    *,
    ta: str,
    bssid: str | None = None,
    ra: str = "aa:aa:aa:aa:aa:01",
    freq_mhz: int = 2437,
    signal_dbm: int = -58,
    rate_mbps: float = 54.0,
    antenna: int = 1,
    flags: int = 0x00,
) -> bytes:
    """Construct a real binary IEEE 802.11 radiotap + Data frame (from-DS)."""
    bssid_mac = bssid or ta
    # Present bits: 1=Flags(1), 2=Rate(1), 3=Channel(4), 5=dBmSig(1), 11=Ant(1)
    present = (1 << 1) | (1 << 2) | (1 << 3) | (1 << 5) | (1 << 11)
    fields = struct.pack(
        "<BBHHbB",
        flags,
        int(rate_mbps * 2),
        freq_mhz,
        0x0140 if freq_mhz >= 4900 else 0x00A0,
        signal_dbm,
        antenna,
    )
    it_len = 8 + len(fields)
    rt = struct.pack("<BBHI", 0, 0, it_len, present) + fields
    # Data frame, from_ds=1: Addr1=DA(ra), Addr2=BSSID/TA(ta), Addr3=SA
    fc = (2 << 2) | (0 << 4) | (1 << 9)
    dot11 = (
        struct.pack("<HH", fc, 0)
        + _mac_bytes(ra)
        + _mac_bytes(ta)
        + _mac_bytes(bssid_mac)
        + struct.pack("<H", 0x0020)
    )
    return rt + dot11


def _build_radiotap_ack(*, ra: str = "aa:bb:cc:dd:ee:01", signal_dbm: int = -55) -> bytes:
    """Construct a real binary radiotap + 802.11 Control ACK frame (type=1, subtype=13)."""
    present = (1 << 3) | (1 << 5)
    fields = struct.pack("<HHb", 2437, 0x00A0, signal_dbm)
    rt = struct.pack("<BBHI", 0, 0, 8 + len(fields), present) + fields
    fc = (1 << 2) | (13 << 4)
    dot11 = struct.pack("<HH", fc, 0) + _mac_bytes(ra)
    return rt + dot11


def _write_pcap(
    path: Path,
    packets: list[tuple[float, bytes]],
    *,
    linktype: int = rt3d.DLT_IEEE802_11_RADIO,
    big_endian: bool = False,
    nanosec: bool = False,
) -> None:
    """Write a real binary libpcap file with radiotap (or custom DLT) packets."""
    if big_endian:
        magic = 0xA1B23C4D if nanosec else 0xA1B2C3D4
        endian = ">"
    else:
        magic = 0xA1B23C4D if nanosec else 0xA1B2C3D4
        endian = "<"
    sub_scale = 1_000_000_000 if nanosec else 1_000_000
    buf = bytearray()
    buf.extend(struct.pack(f"{endian}IHHiIII", magic, 2, 4, 0, 0, 65535, linktype))
    for ts, pkt in packets:
        ts_sec = int(ts)
        ts_sub = int(round((ts - ts_sec) * sub_scale))
        if ts_sub >= sub_scale:
            ts_sec += 1
            ts_sub -= sub_scale
        buf.extend(struct.pack(f"{endian}IIII", ts_sec, ts_sub, len(pkt), len(pkt)))
        buf.extend(pkt)
    path.write_bytes(bytes(buf))


class TestMonitorInterfaceSafetyAndStandby(unittest.TestCase):
    def setUp(self) -> None:
        self.tmpdir = Path(tempfile.mkdtemp(prefix="rf_tomo_mon_"))

    def tearDown(self) -> None:
        shutil.rmtree(self.tmpdir, ignore_errors=True)

    def test_missing_mon0_degrades_to_standby(self) -> None:
        sys_net = self.tmpdir / "sys_net"
        sys_net.mkdir()
        state_file = self.tmpdir / "state.json"
        lockfile = self.tmpdir / "tomo.lock"

        mon = rt3d.check_monitor_interface("mon0", sys_net_dir=sys_net)
        self.assertFalse(mon.available)
        self.assertEqual(mon.status, rt3d.STATUS_STANDBY)
        self.assertEqual(mon.reason, rt3d.REASON_MONITOR_INTERFACE_MISSING)

        res = rt3d.run_tomography(
            iface="mon0",
            duration_s=1.0,
            sys_net_dir=sys_net,
            state_file=str(state_file),
            events_file=None,
            baseline_file=None,
            lockfile=str(lockfile),
        )
        self.assertEqual(res["status"], rt3d.STATUS_STANDBY)
        self.assertEqual(res["occupancy_state"], rt3d.OCCUPANCY_STANDBY)
        self.assertEqual(res["reason"], rt3d.REASON_MONITOR_INTERFACE_MISSING)
        self.assertIsNone(res["grid"])
        self.assertTrue(state_file.is_file())
        persisted = json.loads(state_file.read_text(encoding="utf-8"))
        self.assertEqual(persisted["reason"], rt3d.REASON_MONITOR_INTERFACE_MISSING)

    def test_non_radiotap_interface_degrades_to_standby(self) -> None:
        sys_net = self.tmpdir / "sys_net"
        (sys_net / "wlan0").mkdir(parents=True)
        (sys_net / "wlan0" / "type").write_text("1\n", encoding="utf-8")

        mon = rt3d.check_monitor_interface("wlan0", sys_net_dir=sys_net)
        self.assertFalse(mon.available)
        self.assertEqual(mon.status, rt3d.STATUS_STANDBY)
        self.assertEqual(mon.reason, rt3d.REASON_MONITOR_INTERFACE_NOT_RADIOTAP)
        self.assertEqual(mon.arphrd_type, 1)

    def test_radiotap_interface_803_is_available(self) -> None:
        sys_net = self.tmpdir / "sys_net"
        (sys_net / "mon0").mkdir(parents=True)
        (sys_net / "mon0" / "type").write_text("803\n", encoding="utf-8")

        mon = rt3d.check_monitor_interface("mon0", sys_net_dir=sys_net)
        self.assertTrue(mon.available)
        self.assertEqual(mon.status, rt3d.STATUS_LIVE)
        self.assertEqual(mon.reason, rt3d.REASON_OK)
        self.assertEqual(mon.arphrd_type, 803)

    def test_symlinked_sysfs_type_refused(self) -> None:
        sys_net = self.tmpdir / "sys_net"
        (sys_net / "mon0").mkdir(parents=True)
        target = self.tmpdir / "real_type"
        target.write_text("803\n", encoding="utf-8")
        os.symlink(target, sys_net / "mon0" / "type")

        mon = rt3d.check_monitor_interface("mon0", sys_net_dir=sys_net)
        self.assertFalse(mon.available)
        self.assertEqual(mon.reason, rt3d.REASON_MONITOR_INTERFACE_UNSAFE_SYMLINK)

    def test_raw_socket_permission_error_degrades_to_standby(self) -> None:
        sys_net = self.tmpdir / "sys_net"
        (sys_net / "mon0").mkdir(parents=True)
        (sys_net / "mon0" / "type").write_text("803\n", encoding="utf-8")

        with mock.patch.object(
            rt3d.RawPacketSource,
            "open",
            side_effect=PermissionError(errno.EPERM, "Operation not permitted"),
        ):
            res = rt3d.run_tomography(
                iface="mon0",
                duration_s=1.0,
                sys_net_dir=sys_net,
                state_file=str(self.tmpdir / "state.json"),
                events_file=None,
                baseline_file=None,
                lockfile=str(self.tmpdir / "tomo.lock"),
            )
        self.assertEqual(res["status"], rt3d.STATUS_STANDBY)
        self.assertEqual(res["reason"], rt3d.REASON_RAW_SOCKET_UNAVAILABLE)

    def test_lock_contention_degrades_to_standby(self) -> None:
        lock_path = self.tmpdir / "tomo.lock"
        holder = runtime.LabInstanceLock(lock_path)
        self.assertTrue(holder.try_acquire().acquired)
        try:
            res = rt3d.run_tomography(
                iface="mon0",
                duration_s=1.0,
                state_file=str(self.tmpdir / "state.json"),
                events_file=None,
                baseline_file=None,
                lockfile=str(lock_path),
            )
            self.assertEqual(res["status"], rt3d.STATUS_STANDBY)
            self.assertEqual(res["reason"], runtime.STANDBY_LOCK_CONTENDED)
        finally:
            holder.release()


class TestBinaryRadiotapAndPcapIngestion(unittest.TestCase):
    def setUp(self) -> None:
        self.tmpdir = Path(tempfile.mkdtemp(prefix="rf_tomo_pcap_"))

    def tearDown(self) -> None:
        shutil.rmtree(self.tmpdir, ignore_errors=True)

    def test_pcap_little_and_big_endian_radiotap_parsing(self) -> None:
        mac_a = "aa:bb:cc:dd:ee:01"
        mac_b = "aa:bb:cc:dd:ee:02"
        pkts = [
            (1750000000.00, _build_radiotap_beacon(ta=mac_a, signal_dbm=-50, freq_mhz=5180)),
            (1750000000.05, _build_radiotap_data(ta=mac_b, signal_dbm=-62, freq_mhz=2437)),
            # Control ACK should be filtered when mgmt_and_data_only=True
            (1750000000.07, _build_radiotap_ack(ra=mac_a, signal_dbm=-55)),
            # BADFCS beacon should be rejected by radiotap parser
            (
                1750000000.09,
                _build_radiotap_beacon(
                    ta=mac_a, signal_dbm=-40, flags=rt3d.RADIOTAP_FLAG_BADFCS
                ),
            ),
        ]

        for label, be, ns in (("le_usec", False, False), ("be_nsec", True, True)):
            with self.subTest(format=label):
                pcap_path = self.tmpdir / f"cap_{label}.pcap"
                _write_pcap(pcap_path, pkts, big_endian=be, nanosec=ns)
                raw_items = list(rt3d.iter_pcap_packets(pcap_path))
                self.assertEqual(len(raw_items), 4)

                tracker = rt3d.TransmitterWindowTracker(target_hz=20.0)
                for ts, raw in raw_items:
                    frame = rt3d.parse_radiotap_frame(raw, ts=ts)
                    if frame is not None:
                        tracker.ingest_frame(frame)

                self.assertEqual(tracker.frames_ingested, 2)
                self.assertEqual(tracker.frames_dropped_filter, 1)
                feats = tracker.extract_features(now=1750000000.10)
                self.assertIn(mac_a, feats)
                self.assertIn(mac_b, feats)
                self.assertEqual(feats[mac_a].freq_mhz, 5180)
                self.assertEqual(feats[mac_b].freq_mhz, 2437)

    def test_pcap_rejects_non_radiotap_dlt_and_symlinks(self) -> None:
        eth_pcap = self.tmpdir / "eth.pcap"
        _write_pcap(eth_pcap, [], linktype=1)  # DLT_EN10MB
        with self.assertRaises(rt3d.PcapFormatError) as ctx:
            list(rt3d.iter_pcap_packets(eth_pcap))
        self.assertEqual(ctx.exception.reason, rt3d.REASON_PCAP_NOT_RADIOTAP)

        valid_pcap = self.tmpdir / "valid.pcap"
        _write_pcap(valid_pcap, [])
        sym_pcap = self.tmpdir / "sym.pcap"
        os.symlink(valid_pcap, sym_pcap)
        with self.assertRaises(rt3d.PcapFormatError) as sym_ctx:
            list(rt3d.iter_pcap_packets(sym_pcap))
        self.assertEqual(sym_ctx.exception.reason, rt3d.REASON_PCAP_UNSAFE_SYMLINK)


class TestTomographyBaselineConvergenceAndVoxelUpdates(unittest.TestCase):
    def setUp(self) -> None:
        self.tmpdir = Path(tempfile.mkdtemp(prefix="rf_tomo_3d_"))

    def tearDown(self) -> None:
        shutil.rmtree(self.tmpdir, ignore_errors=True)

    def test_stationary_baseline_convergence_keeps_voxels_empty(self) -> None:
        mac_a = "10:20:30:40:50:01"
        mac_b = "10:20:30:40:50:02"
        tracker = rt3d.TransmitterWindowTracker(target_hz=20.0, baseline_min_samples=16)
        cfg = rt3d.VoxelGridConfig(
            size_x_m=6.0,
            size_y_m=6.0,
            size_z_m=3.0,
            nx=6,
            ny=6,
            nz=3,
            tx_positions={
                mac_a: (5.5, 3.0, 1.5),
                mac_b: (0.5, 3.0, 1.5),
            },
        )
        engine = rt3d.RfTomography3DEngine(cfg, tracker=tracker)

        # Feed 2 seconds of calm 20 Hz binary radiotap frames (40 frames per TX)
        t0 = 1750001000.0
        for i in range(40):
            ts = t0 + i * 0.05
            # Tiny +-1 dBm stationary quantization ripple
            sig_a = -52 + (i % 2)
            sig_b = -60 + (i % 2)
            fa = rt3d.parse_radiotap_frame(
                _build_radiotap_beacon(ta=mac_a, signal_dbm=sig_a, freq_mhz=5180), ts=ts
            )
            fb = rt3d.parse_radiotap_frame(
                _build_radiotap_data(ta=mac_b, signal_dbm=sig_b, freq_mhz=2437), ts=ts
            )
            assert fa is not None and fb is not None
            tracker.ingest_frame(fa, calibrate=(i < 24))
            tracker.ingest_frame(fb, calibrate=(i < 24))

        summary = tracker.baseline_summary()
        self.assertTrue(summary["converged"])
        self.assertEqual(summary["converged_count"], 2)

        snap = engine.update(now=t0 + 2.0)
        self.assertEqual(snap["status"], rt3d.STATUS_LIVE)
        self.assertEqual(snap["occupancy_state"], rt3d.OCCUPANCY_EMPTY)
        self.assertEqual(snap["occupied_voxel_count"], 0)
        self.assertLess(snap["max_occupancy_prob"], 0.15)
        self.assertEqual(len(snap["grid"]), 6)
        self.assertEqual(len(snap["grid"][0]), 6)
        self.assertEqual(len(snap["grid"][0][0]), 3)

    def test_localized_multipath_doppler_perturbation_updates_target_voxels(self) -> None:
        mac_east = "20:20:20:20:20:01"
        mac_west = "20:20:20:20:20:02"
        tracker = rt3d.TransmitterWindowTracker(target_hz=25.0, baseline_min_samples=16)
        cfg = rt3d.VoxelGridConfig(
            size_x_m=6.0,
            size_y_m=6.0,
            size_z_m=3.0,
            nx=6,
            ny=6,
            nz=3,
            tablet_x_m=3.0,
            tablet_y_m=3.0,
            tablet_z_m=1.0,
            ewma_alpha=0.8,
            tx_positions={
                mac_east: (5.6, 3.0, 1.5),
                mac_west: (0.4, 3.0, 1.5),
            },
        )
        engine = rt3d.RfTomography3DEngine(cfg, tracker=tracker)

        t0 = 1750002000.0
        # Phase 1: 1.0 s calm stationary baseline at 25 Hz (25 frames each)
        for i in range(25):
            ts = t0 + i * 0.04
            fe = rt3d.parse_radiotap_frame(
                _build_radiotap_beacon(ta=mac_east, signal_dbm=-50, freq_mhz=5220), ts=ts
            )
            fw = rt3d.parse_radiotap_frame(
                _build_radiotap_beacon(ta=mac_west, signal_dbm=-54, freq_mhz=5220), ts=ts
            )
            assert fe is not None and fw is not None
            tracker.ingest_frame(fe, calibrate=True)
            tracker.ingest_frame(fw, calibrate=True)

        snap_still = engine.update(now=t0 + 1.0)
        self.assertEqual(snap_still["occupancy_state"], rt3d.OCCUPANCY_EMPTY)

        # Phase 2: 2.0 s strong multipath fading + Doppler slew ONLY on east link
        for i in range(50):
            ts = t0 + 1.04 + i * 0.04
            # Rapid multipath fading oscillation (-46 to -66 dBm) on east link
            east_sig = -56 + (10 if i % 2 == 0 else -10)
            fe = rt3d.parse_radiotap_frame(
                _build_radiotap_beacon(ta=mac_east, signal_dbm=east_sig, freq_mhz=5220), ts=ts
            )
            fw = rt3d.parse_radiotap_frame(
                _build_radiotap_beacon(ta=mac_west, signal_dbm=-54, freq_mhz=5220), ts=ts
            )
            assert fe is not None and fw is not None
            tracker.ingest_frame(fe, calibrate=False)
            tracker.ingest_frame(fw, calibrate=False)

        snap_occ = engine.update(now=t0 + 3.04)
        self.assertEqual(snap_occ["occupancy_state"], rt3d.OCCUPANCY_OCCUPIED)
        self.assertGreater(snap_occ["occupied_voxel_count"], 0)
        self.assertGreater(snap_occ["max_occupancy_prob"], 0.70)

        # Peak voxel and center of mass must be on the east (+X > 3.0 m) side of the tablet
        peak = snap_occ["peak_voxel"]
        self.assertIsNotNone(peak)
        self.assertGreater(peak["center_m"][0], 3.0)
        self.assertIsNotNone(snap_occ["center_of_mass_m"])
        self.assertGreater(snap_occ["center_of_mass_m"][0], 3.0)

        # Far west voxel (ix=0, iy=3, iz=1) must remain near stationary prior
        self.assertLess(snap_occ["grid"][0][3][1], 0.25)

        # Doppler-proxy & fading energy must be high on east link, zero on west link
        self.assertGreater(snap_occ["transmitters"][mac_east]["doppler_proxy_db_per_s"], 100.0)
        self.assertEqual(snap_occ["transmitters"][mac_west]["doppler_proxy_db_per_s"], 0.0)

    def test_imu_heading_anchor_and_tablet_motion_damping(self) -> None:
        sensor_state = self.tmpdir / "sensor_state.json"
        t_now = 1750003000.0
        sensor_state.write_text(
            json.dumps(
                {
                    "status": "LIVE",
                    "ts": t_now,
                    "sensors": {"accel": {"status": "LIVE"}, "mag": {"status": "LIVE"}},
                    "orientation": {
                        "pitch_deg": 1.5,
                        "roll_deg": -0.5,
                        "heading_deg": 90.0,
                        "gravity_mps2": 9.81,
                    },
                }
            ),
            encoding="utf-8",
        )

        imu_live = rt3d.read_imu_anchor(
            state_file=str(sensor_state),
            jsonl_file=None,
            now=t_now,
        )
        self.assertEqual(imu_live.status, rt3d.STATUS_LIVE)
        self.assertTrue(imu_live.anchored)
        self.assertAlmostEqual(imu_live.heading_deg, 90.0, places=2)

        # With heading=90 deg (facing East), body +X maps to world (0, -1, 0)
        rot_x = rt3d._mat3_mul_vec3(imu_live.rotation_body_to_world, (1.0, 0.0, 0.0))
        self.assertAlmostEqual(rot_x[0], 0.0, places=1)
        self.assertLess(rot_x[1], -0.95)

        # Missing sensor_probe degrades cleanly to STANDBY
        imu_absent = rt3d.read_imu_anchor(
            state_file=str(self.tmpdir / "missing_sensor.json"),
            jsonl_file=None,
            now=t_now,
        )
        self.assertEqual(imu_absent.status, rt3d.STATUS_STANDBY)
        self.assertFalse(imu_absent.anchored)

    def test_multi_radio_fusion_lte_0xb112_dual_antenna_and_rtl_sdr(self) -> None:
        t_now = 1750004000.0

        # 1. Populate LTE 0xB112 dual-antenna JSONL with strong cross-antenna differential
        lte_dir = self.tmpdir / "phy_tap"
        lte_dir.mkdir()
        lte_state = self.tmpdir / "lte_state.json"
        lte_state.write_text(json.dumps({"status": "LIVE", "ts": t_now}), encoding="utf-8")
        lte_lines = []
        for i in range(10):
            # ant0 fluctuates -70..-80 while ant1 stays -74 (spatial diversity delta)
            r0 = -70 if i % 2 == 0 else -80
            r1 = -74
            lte_lines.append(
                json.dumps(
                    {
                        "type": "phy_0xb112",
                        "log_code": "0xB112",
                        "rx_ts": t_now - 5.0 + i * 0.4,
                        "rssi_ant0_dbm": r0,
                        "rssi_ant1_uncertified_dbm": r1,
                    }
                )
            )
        (lte_dir / "phy_tap_20250101_0001.jsonl").write_text(
            "\n".join(lte_lines) + "\n", encoding="utf-8"
        )

        lte_res = rt3d.read_lte_dual_antenna_adapter(
            lte_dir=str(lte_dir), state_file=str(lte_state), now=t_now
        )
        self.assertEqual(lte_res["status"], rt3d.STATUS_LIVE)
        self.assertEqual(lte_res["ant0_sample_count"], 10)
        self.assertEqual(lte_res["ant1_sample_count"], 10)
        self.assertTrue(lte_res["perturbed"])
        self.assertGreater(lte_res["dual_ant_diff_std_db"], 4.0)
        self.assertGreater(lte_res["log_odds_boost"], 0.3)

        # 2. Populate RTL-SDR ambient power bin JSONL with perturbed transmitter bin
        rtl_dir = self.tmpdir / "rtl_sdr"
        rtl_dir.mkdir()
        (rtl_dir / "status.json").write_text(
            json.dumps(
                {
                    "state": "CAPTURING",
                    "mode": "ism433",
                    "ts": t_now,
                    "output_file": "capture_ism433_20250101T000000Z.jsonl",
                }
            ),
            encoding="utf-8",
        )
        rtl_lines = [
            json.dumps(
                {
                    "ts": t_now - 4.0 + i * 0.3,
                    "model": "ambient-bin",
                    "id": 43392,
                    "channel": 1,
                    "rssi": -10.0 if i % 2 == 0 else -18.0,
                }
            )
            for i in range(8)
        ]
        (rtl_dir / "capture_ism433_20250101T000000Z.jsonl").write_text(
            "\n".join(rtl_lines) + "\n", encoding="utf-8"
        )

        rtl_res = rt3d.read_rtl_ambient_adapter(rtl_dir=str(rtl_dir), now=t_now)
        self.assertEqual(rtl_res["status"], rt3d.STATUS_LIVE)
        self.assertTrue(rtl_res["perturbed"])
        self.assertGreater(rtl_res["log_odds_boost"], 0.15)

        # 3. Verify fused occupancy probability is higher with LTE + RTL-SDR than Wi-Fi alone
        mac = "30:30:30:30:30:01"
        tracker = rt3d.TransmitterWindowTracker(target_hz=20.0, baseline_min_samples=16)
        for i in range(20):
            ts = t_now - 1.0 + i * 0.05
            f = rt3d.parse_radiotap_frame(
                _build_radiotap_beacon(ta=mac, signal_dbm=-55, freq_mhz=5180), ts=ts
            )
            assert f is not None
            tracker.ingest_frame(f, calibrate=True)

        eng_wifi_only = rt3d.RfTomography3DEngine(tracker=tracker)
        snap_wifi = eng_wifi_only.update(now=t_now)

        eng_fused = rt3d.RfTomography3DEngine(tracker=tracker)
        snap_fused = eng_fused.update(now=t_now, lte_adapter=lte_res, rtl_adapter=rtl_res)

        self.assertGreater(snap_fused["max_occupancy_prob"], snap_wifi["max_occupancy_prob"])

    def test_end_to_end_pcap_replay_and_standalone_cli(self) -> None:
        mac = "40:40:40:40:40:01"
        t0 = 1750005000.0
        pkts: list[tuple[float, bytes]] = []
        # 20 calm baseline frames at 20 Hz
        for i in range(20):
            pkts.append(
                (t0 + i * 0.05, _build_radiotap_beacon(ta=mac, signal_dbm=-52, freq_mhz=5180))
            )
        # 30 strongly perturbed frames at 20 Hz
        for i in range(30):
            sig = -44 if i % 2 == 0 else -68
            pkts.append(
                (t0 + 1.05 + i * 0.05, _build_radiotap_data(ta=mac, signal_dbm=sig, freq_mhz=5180))
            )

        pcap_path = self.tmpdir / "room_walk.pcap"
        _write_pcap(pcap_path, pkts)
        state_file = self.tmpdir / "state.json"
        events_file = self.tmpdir / "events.jsonl"
        baseline_file = self.tmpdir / "baseline.json"
        lockfile = self.tmpdir / "tomo.lock"

        res = rt3d.run_tomography(
            pcap_path=str(pcap_path),
            calibrate_s=1.0,
            target_hz=20.0,
            state_file=str(state_file),
            events_file=str(events_file),
            baseline_file=str(baseline_file),
            lockfile=str(lockfile),
            sensor_state_file=None,
            sensor_jsonl_file=None,
            lte_dir=None,
            lte_state_file=None,
            rtl_dir=None,
        )
        self.assertEqual(res["status"], rt3d.STATUS_LIVE)
        self.assertEqual(res["source_mode"], "pcap")
        self.assertEqual(res["occupancy_state"], rt3d.OCCUPANCY_OCCUPIED)
        self.assertEqual(res["frames_ingested"], 50)
        self.assertTrue(state_file.is_file())
        self.assertTrue(events_file.is_file())
        self.assertTrue(baseline_file.is_file())

        # Verify standalone CLI --help works with PYTHONPATH unset (lab isolation rule)
        env = {k: v for k, v in os.environ.items() if k != "PYTHONPATH"}
        proc = subprocess.run(
            [sys.executable, str(REPO_ROOT / "deck" / "lab" / "rf_tomography_3d.py"), "--help"],
            env=env,
            capture_output=True,
            text=True,
            timeout=15,
            check=False,
        )
        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertIn("--iface", proc.stdout)
        self.assertIn("--pcap", proc.stdout)

        # Verify --check-monitor emits valid JSON STANDBY when mon0 is missing
        mon_proc = subprocess.run(
            [
                sys.executable,
                str(REPO_ROOT / "deck" / "lab" / "rf_tomography_3d.py"),
                "--check-monitor",
                "--iface",
                "mon0",
                "--sys-net-dir",
                str(self.tmpdir),
                "--json",
            ],
            env=env,
            capture_output=True,
            text=True,
            timeout=15,
            check=False,
        )
        self.assertEqual(mon_proc.returncode, 0, mon_proc.stderr)
        mon_json = json.loads(mon_proc.stdout)
        self.assertEqual(mon_json["status"], rt3d.STATUS_STANDBY)
        self.assertEqual(mon_json["reason"], rt3d.REASON_MONITOR_INTERFACE_MISSING)


if __name__ == "__main__":
    unittest.main()
