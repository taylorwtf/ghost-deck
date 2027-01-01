#!/usr/bin/env python3
"""Unit tests for W4 relationship graph SSID matching and fallback edge symmetry."""

import functools
import json
import os
import re
import subprocess
import threading
import time
import unittest
from http.server import SimpleHTTPRequestHandler, ThreadingHTTPServer

try:
    from playwright.sync_api import sync_playwright
except ImportError:  # pragma: no cover
    sync_playwright = None

REPO_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
DECK_DIR = os.path.join(REPO_ROOT, "deck")
INDEX_HTML = os.path.join(DECK_DIR, "index.html")


class _QuietHandler(SimpleHTTPRequestHandler):
    def log_message(self, format, *args):
        pass


def _extract_graph_js():
    with open(INDEX_HTML, "r", encoding="utf-8") as fh:
        html = fh.read()
    band_of_m = re.search(r"function bandOf\(e\)\{[\s\S]*?return \"\?\";\}", html)
    band_freq_m = re.search(r"function bandFreq\(band,e\)\{[\s\S]*?return \{dl:[^\n]+\};\}", html)
    norm_m = re.search(r"function normContacts\(\)\{[\s\S]*?return out;\}", html)
    load_m = re.search(r"function loadGraph\(\)\{[\s\S]*?drawGraph\(\);\}", html)
    draw_m = re.search(r"function drawGraph\(\)\{[\s\S]*?\n(?=\(function\(\)\{)", html)
    if not (band_of_m and band_freq_m and norm_m and load_m and draw_m):
        raise AssertionError("Failed to extract bandOf/bandFreq/normContacts/loadGraph/drawGraph from deck/index.html")
    js_all = "\n".join([band_of_m.group(0), band_freq_m.group(0), norm_m.group(0), load_m.group(0)])
    return js_all, load_m.group(0), draw_m.group(0)


def _pts(buckets, repeats=1):
    """Build [timestamp, rssi] samples across 300s buckets."""
    out = []
    for b in buckets:
        base = b * 300
        for r in range(repeats):
            out.append([base + r * 10, -60])
    return out


class TestGraphEdges(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.js_code, cls.load_graph_js, cls.draw_graph_js = _extract_graph_js()

    def _run_graph(self, hists, state=None, wifi=None):
        payload = json.dumps({
            "hists": hists,
            "state": state or {},
            "wifi": wifi or [],
        })
        script = (
            "var payload = " + payload + ";\n"
            "var NOW = 1770000000000;\n"
            "var HISTS = payload.hists;\n"
            "var M = { state: payload.state, wifi: payload.wifi };\n"
            "var GN = null;\n"
            "function $(id) { return { width: 1816, height: 940 }; }\n"
            "function drawGraph() {}\n"
            + self.js_code
            + "\nloadGraph();\n"
            "console.log(JSON.stringify({\n"
            "  nodes: GN.nodes.map(function(n){ return { k: n.k, deg: n.deg, x: n.x, y: n.y, ring: n.ring }; }),\n"
            "  edges: GN.edges,\n"
            "  NB: GN.NB,\n"
            "  sparse: !!GN.sparse,\n"
            "  rawCount: GN.rawCount\n"
            "}));\n"
        )
        proc = subprocess.run(
            ["node", "-e", script],
            capture_output=True,
            text=True,
            check=True,
        )
        return json.loads(proc.stdout)

    def _run_graph_with_draw(self, hists, state=None, wifi=None, watch=None, ins_contacts=None, width=1816, height=940):
        payload = json.dumps({
            "hists": hists,
            "state": state or {},
            "wifi": wifi or [],
            "watch": watch or {},
            "ins": {"contacts": ins_contacts or {}},
            "width": width,
            "height": height,
        })
        script = (
            "var payload = " + payload + ";\n"
            "var NOW = 1770000000000;\n"
            "var HISTS = payload.hists;\n"
            "var M = { state: payload.state, wifi: payload.wifi };\n"
            "var WATCH = payload.watch;\n"
            "var INS = payload.ins;\n"
            "var GN = null;\n"
            "var drawLog = { texts: [], measures: [], rects: [] };\n"
            "function charWidthForFont(f) {\n"
            "  if (!f) return 0;\n"
            "  if (f.indexOf('16px') >= 0) return 9.6;\n"
            "  if (f.indexOf('14px') >= 0) return 8.6;\n"
            "  if (f.indexOf('12px') >= 0) return 7.2;\n"
            "  if (f.indexOf('11px') >= 0) return 6.6;\n"
            "  return 6.0;\n"
            "}\n"
            "var ctx = {\n"
            "  font: '', fillStyle: '', strokeStyle: '', lineWidth: 1, textAlign: 'left',\n"
            "  fillRect: function(x,y,w,h){ drawLog.rects.push({op:'fill',x:x,y:y,w:w,h:h,fill:this.fillStyle}); },\n"
            "  strokeRect: function(x,y,w,h){ drawLog.rects.push({op:'stroke',x:x,y:y,w:w,h:h,stroke:this.strokeStyle}); },\n"
            "  beginPath: function(){}, moveTo: function(){}, lineTo: function(){}, arc: function(){},\n"
            "  fill: function(){}, stroke: function(){},\n"
            "  measureText: function(s){\n"
            "    var w = String(s).length * charWidthForFont(this.font);\n"
            "    drawLog.measures.push({ text: String(s), font: this.font, width: w });\n"
            "    return { width: w };\n"
            "  },\n"
            "  fillText: function(s, x, y, maxW){\n"
            "    var w = String(s).length * charWidthForFont(this.font);\n"
            "    drawLog.texts.push({ text: String(s), x: x, y: y, font: this.font, align: this.textAlign, fill: this.fillStyle, width: w, maxWidth: (arguments.length > 3 ? maxW : null) });\n"
            "  }\n"
            "};\n"
            "function $(id) { return { width: payload.width, height: payload.height, getContext: function(){ return ctx; } }; }\n"
            + self.js_code + "\n"
            + self.draw_graph_js + "\n"
            "loadGraph();\n"
            "console.log(JSON.stringify({\n"
            "  nodes: GN.nodes.map(function(n){ return { k: n.k, deg: n.deg, x: n.x, y: n.y, ring: n.ring }; }),\n"
            "  edges: GN.edges,\n"
            "  NB: GN.NB,\n"
            "  sparse: !!GN.sparse,\n"
            "  rawCount: GN.rawCount,\n"
            "  drawLog: drawLog\n"
            "}));\n"
        )
        proc = subprocess.run(
            ["node", "-e", script],
            capture_output=True,
            text=True,
            check=True,
        )
        return json.loads(proc.stdout)

    def _edge_by_keys(self, res):
        nodes = res["nodes"]
        out = {}
        for u, v, w in res["edges"]:
            pair = tuple(sorted([nodes[u]["k"], nodes[v]["k"]]))
            out.setdefault(pair, []).append(w)
        return out

    def _deg_by_key(self, res):
        return {n["k"]: n["deg"] for n in res["nodes"]}

    def test_shared_wifi_ssid_links_distinct_bssids(self):
        # Two Wi-Fi APs with distinct BSSIDs sharing a visible SSID (with padding whitespace),
        # plus an unrelated AP and a background anchor spanning NB=20 buckets.
        # Overlap between ap1 and ap2 is only 1 bucket (w=1 < 6), so they can ONLY link via sameSS.
        hists = {
            "w:aa:00:00:00:00:01": _pts([1, 2], repeats=4),      # 8 pts, 2 buckets (< 0.5*20)
            "w:aa:00:00:00:00:02": _pts([2, 3], repeats=4),      # 8 pts, 2 buckets
            "w:aa:00:00:00:00:03": _pts([10, 11], repeats=4),    # 8 pts, 2 buckets, different SSID
            "w:ff:00:00:00:00:00": _pts(list(range(1, 21))),     # 20 pts, 20 buckets -> NB=20
        }
        wifi = [
            {"bssid": "aa:00:00:00:00:01", "ssid": "  CorpMesh  ", "mhz": 2437, "chan": 6, "rssi": -55, "first": 1, "last": 2},
            {"bssid": "aa:00:00:00:00:02", "ssid": "CorpMesh", "mhz": 5180, "chan": 36, "rssi": -58, "first": 1, "last": 2},
            {"bssid": "aa:00:00:00:00:03", "ssid": "GuestNet", "mhz": 2412, "chan": 1, "rssi": -65, "first": 1, "last": 2},
            {"bssid": "ff:00:00:00:00:00", "ssid": "AnchorNet", "mhz": 2462, "chan": 11, "rssi": -50, "first": 1, "last": 2},
        ]
        res = self._run_graph(hists, wifi=wifi)
        edges = self._edge_by_keys(res)
        pair = ("w:aa:00:00:00:00:01", "w:aa:00:00:00:00:02")
        self.assertIn(pair, edges)
        self.assertEqual(edges[pair], [10])
        self.assertNotIn(("w:aa:00:00:00:00:01", "w:aa:00:00:00:00:03"), edges)

    def test_hidden_blank_and_question_ssids_never_link_via_samess(self):
        # Four Wi-Fi APs with empty, whitespace, "?", and "<hidden>" SSIDs.
        # Non-overlapping buckets so w=0; none should link via sameSS.
        hists = {
            "w:bb:00:00:00:00:01": _pts([1, 2], repeats=4),
            "w:bb:00:00:00:00:02": _pts([4, 5], repeats=4),
            "w:bb:00:00:00:00:03": _pts([7, 8], repeats=4),
            "w:bb:00:00:00:00:04": _pts([10, 11], repeats=4),
            "w:ff:00:00:00:00:00": _pts(list(range(1, 21))),
        }
        wifi = [
            {"bssid": "bb:00:00:00:00:01", "ssid": "", "mhz": 2437, "chan": 6, "rssi": -60, "first": 1, "last": 2},
            {"bssid": "bb:00:00:00:00:02", "ssid": "   ", "mhz": 2437, "chan": 6, "rssi": -60, "first": 1, "last": 2},
            {"bssid": "bb:00:00:00:00:03", "ssid": "?", "mhz": 2437, "chan": 6, "rssi": -60, "first": 1, "last": 2},
            {"bssid": "bb:00:00:00:00:04", "ssid": "<hidden>", "mhz": 2437, "chan": 6, "rssi": -60, "first": 1, "last": 2},
            {"bssid": "ff:00:00:00:00:00", "ssid": "Anchor", "mhz": 2462, "chan": 11, "rssi": -50, "first": 1, "last": 2},
        ]
        res = self._run_graph(hists, wifi=wifi)
        edges = self._edge_by_keys(res)
        hidden_keys = [
            "w:bb:00:00:00:00:01",
            "w:bb:00:00:00:00:02",
            "w:bb:00:00:00:00:03",
            "w:bb:00:00:00:00:04",
        ]
        for i in range(len(hidden_keys)):
            for j in range(i + 1, len(hidden_keys)):
                self.assertNotIn((hidden_keys[i], hidden_keys[j]), edges)

    def test_identical_lte_mibs_do_not_create_false_samess_links(self):
        # Two LTE cells with identical MIB strings (same dl_bw and phich) and disjoint buckets.
        hists = {
            "c:101": _pts([1, 2], repeats=4),
            "c:202": _pts([10, 11], repeats=4),
            "w:ff:00:00:00:00:00": _pts(list(range(1, 21))),
        }
        state = {
            "lte_cells": [
                {"pci": 101, "earfcn": 1000, "rsrp": -90, "mib": {"dl_bw": 100, "phich": "normal"}},
                {"pci": 202, "earfcn": 1000, "rsrp": -95, "mib": {"dl_bw": 100, "phich": "normal"}},
            ]
        }
        wifi = [
            {"bssid": "ff:00:00:00:00:00", "ssid": "Anchor", "mhz": 2462, "chan": 11, "rssi": -50, "first": 1, "last": 2},
        ]
        res = self._run_graph(hists, state=state, wifi=wifi)
        edges = self._edge_by_keys(res)
        self.assertNotIn(("c:101", "c:202"), edges)

    def test_final_transient_node_receives_symmetric_fallback_edge(self):
        # hub1 and hub2 have high sample counts (placed at indices 0 and 1) and form a strong
        # primary edge (w=6, lift >= 1.4). tail_node has the lowest sample count so it lands at
        # the final index; it overlaps hub1 in 3 buckets (2 <= w < 6) and must receive a fallback edge.
        hists = {
            "w:00:00:00:00:00:01": _pts([1, 2, 3, 4, 5, 6], repeats=5),       # 30 pts, 6 buckets
            "w:00:00:00:00:00:02": _pts([1, 2, 3, 4, 5, 6], repeats=4),       # 24 pts, 6 buckets
            "w:00:00:00:00:00:03": _pts([1, 2, 3], repeats=3),                # 9 pts, 3 buckets (final transient node)
            "w:ff:00:00:00:00:00": _pts(list(range(1, 31))),                  # 30 pts, 30 buckets -> NB=30
        }
        wifi = [
            {"bssid": "00:00:00:00:00:01", "ssid": "HubA", "mhz": 2437, "chan": 6, "rssi": -55, "first": 1, "last": 2},
            {"bssid": "00:00:00:00:00:02", "ssid": "HubB", "mhz": 2437, "chan": 6, "rssi": -56, "first": 1, "last": 2},
            {"bssid": "00:00:00:00:00:03", "ssid": "Tail", "mhz": 2437, "chan": 6, "rssi": -70, "first": 1, "last": 2},
            {"bssid": "ff:00:00:00:00:00", "ssid": "Anchor", "mhz": 2462, "chan": 11, "rssi": -50, "first": 1, "last": 2},
        ]
        res = self._run_graph(hists, wifi=wifi)
        edges = self._edge_by_keys(res)
        degs = self._deg_by_key(res)
        # Tail node is transient and co-occurs with HubA and HubB in buckets 1,2,3 (w=3)
        self.assertEqual(degs["w:00:00:00:00:00:03"], 1)
        tail_edges = [
            (pair, ws) for pair, ws in edges.items()
            if "w:00:00:00:00:00:03" in pair
        ]
        self.assertEqual(len(tail_edges), 1)
        self.assertEqual(tail_edges[0][1], [3])

    def test_mutual_best_fallback_nodes_deduplicated_to_single_edge(self):
        # Two disconnected transient nodes that only co-occur with each other in 3 buckets
        # (w=3, below primary threshold w=6). Both have each other as best fallback partner;
        # they must produce exactly one undirected edge and degree 1 each.
        hists = {
            "w:11:00:00:00:00:01": _pts([2, 3, 4], repeats=4),                # 12 pts, 3 buckets
            "w:11:00:00:00:00:02": _pts([2, 3, 4], repeats=3),                # 9 pts, 3 buckets
            "w:ff:00:00:00:00:00": _pts([1] + list(range(10, 30))),           # 21 pts, 21 buckets -> NB=29
        }
        wifi = [
            {"bssid": "11:00:00:00:00:01", "ssid": "PeerA", "mhz": 2437, "chan": 6, "rssi": -60, "first": 1, "last": 2},
            {"bssid": "11:00:00:00:00:02", "ssid": "PeerB", "mhz": 2412, "chan": 1, "rssi": -62, "first": 1, "last": 2},
            {"bssid": "ff:00:00:00:00:00", "ssid": "Anchor", "mhz": 2462, "chan": 11, "rssi": -50, "first": 1, "last": 2},
        ]
        res = self._run_graph(hists, wifi=wifi)
        edges = self._edge_by_keys(res)
        degs = self._deg_by_key(res)
        pair = ("w:11:00:00:00:00:01", "w:11:00:00:00:00:02")
        self.assertEqual(edges.get(pair), [3])
        self.assertEqual(len(res["edges"]), 1)
        self.assertEqual(degs["w:11:00:00:00:00:01"], 1)
        self.assertEqual(degs["w:11:00:00:00:00:02"], 1)

    def test_sparse_startup_fallback_selects_stationary_contacts(self):
        # During startup (NB=2), stationary contacts span both buckets (>= 0.5*NB) with < 15 samples.
        # Primary selection drops them; sparse fallback must select up to 30 with >= 2 samples and set sparse=True.
        hists = {}
        for idx in range(35):
            key = f"w:aa:00:00:00:00:{idx:02x}"
            hists[key] = _pts([1, 2], repeats=2) if idx < 32 else _pts([1], repeats=1)
        res = self._run_graph(hists)
        self.assertTrue(res["sparse"])
        self.assertEqual(len(res["nodes"]), 30)
        # Verify the 1-sample contacts were not chosen when >= 2 sample contacts filled the cap.
        selected_keys = {n["k"] for n in res["nodes"]}
        self.assertNotIn("w:aa:00:00:00:00:20", selected_keys)

    def test_sparse_fallback_single_sample_when_no_two_sample_contacts(self):
        # When every contact only has 1 sample, sparse fallback drops down to >= 1 sample.
        hists = {
            f"b:cc:00:00:00:00:{idx:02x}": _pts([1], repeats=1)
            for idx in range(6)
        }
        res = self._run_graph_with_draw(hists)
        self.assertTrue(res["sparse"])
        self.assertEqual(len(res["nodes"]), 6)
        rendered_texts = [t["text"] for t in res["drawLog"]["texts"]]
        self.assertIn("SPARSE MODE", rendered_texts)
        self.assertTrue(any("6 nodes" in txt for txt in rendered_texts))

    def test_empty_state_renders_status_message_and_legend(self):
        # Empty HISTS -> centered "NO RF HISTORY YET", count badge, and legend.
        res_empty = self._run_graph_with_draw({})
        self.assertFalse(res_empty["sparse"])
        self.assertEqual(len(res_empty["nodes"]), 0)
        texts_empty = [t["text"] for t in res_empty["drawLog"]["texts"]]
        self.assertIn("NO RF HISTORY YET", texts_empty)
        self.assertTrue(any("0 nodes" in txt for txt in texts_empty))
        self.assertIn("Wi-Fi", texts_empty)
        self.assertIn("Watched", texts_empty)
        self.assertNotIn("SPARSE MODE", texts_empty)

        # HISTS with keys that have 0 samples -> "CONTACTS BELOW GRAPH THRESHOLDS".
        res_zero = self._run_graph_with_draw({"w:dd:00:00:00:00:01": [], "b:dd:00:00:00:00:02": []})
        self.assertFalse(res_zero["sparse"])
        self.assertEqual(len(res_zero["nodes"]), 0)
        texts_zero = [t["text"] for t in res_zero["drawLog"]["texts"]]
        self.assertIn("CONTACTS BELOW GRAPH THRESHOLDS", texts_zero)
        self.assertTrue(any("2 contacts tracked" in txt for txt in texts_zero))
        self.assertNotIn("SPARSE MODE", texts_zero)

    def test_single_node_graph_has_finite_in_bounds_coordinates(self):
        res = self._run_graph_with_draw({"w:ee:00:00:00:00:01": _pts([1], repeats=3)})
        self.assertEqual(len(res["nodes"]), 1)
        self.assertEqual(len(res["edges"]), 0)
        n = res["nodes"][0]
        self.assertGreaterEqual(n["x"], 100)
        self.assertLessEqual(n["x"], 1816 - 100)
        self.assertGreaterEqual(n["y"], 70)
        self.assertLessEqual(n["y"], 940 - 70)

    def test_crowded_graph_relaxation_enforces_minimum_node_separation(self):
        # 24 transient inner nodes + 6 anchor outer nodes (maximum 30 nodes) with shared SSID edges.
        hists = {}
        wifi = []
        for idx in range(24):
            bssid = f"aa:11:00:00:00:{idx:02x}"
            # Each transient node appears in 2 of 20 buckets with 4 samples/bucket = 8 samples (< 0.5*20)
            b0 = (idx % 18) + 1
            hists["w:" + bssid] = _pts([b0, b0 + 1], repeats=4)
            wifi.append({
                "bssid": bssid,
                "ssid": f"MeshGroup{idx % 6}" if idx < 18 else f"SoloAP{idx}",
                "mhz": 2437, "chan": 6, "rssi": -60, "first": 1, "last": 2,
            })
        for idx in range(6):
            bssid = f"ff:22:00:00:00:{idx:02x}"
            hists["w:" + bssid] = _pts(list(range(1, 21)), repeats=1)
            wifi.append({
                "bssid": bssid, "ssid": f"AnchorAP{idx}",
                "mhz": 5180, "chan": 36, "rssi": -50, "first": 1, "last": 2,
            })
        res1 = self._run_graph(hists, wifi=wifi)
        res2 = self._run_graph(hists, wifi=wifi)
        self.assertFalse(res1["sparse"])
        self.assertEqual(len(res1["nodes"]), 30)
        # Deterministic layout across repeated runs
        self.assertEqual(res1["nodes"], res2["nodes"])
        # All nodes stay inside canvas margins and maintain strong pairwise separation
        min_dist = 1e9
        nodes = res1["nodes"]
        for i in range(len(nodes)):
            self.assertGreaterEqual(nodes[i]["x"], 100)
            self.assertLessEqual(nodes[i]["x"], 1816 - 100)
            self.assertGreaterEqual(nodes[i]["y"], 70)
            self.assertLessEqual(nodes[i]["y"], 940 - 70)
            for j in range(i + 1, len(nodes)):
                d = ((nodes[i]["x"] - nodes[j]["x"]) ** 2 + (nodes[i]["y"] - nodes[j]["y"]) ** 2) ** 0.5
                if d < min_dist:
                    min_dist = d
        self.assertGreaterEqual(min_dist, 50.0, f"Nodes too crowded after relaxation: min_dist={min_dist:.2f}px")

    def test_draw_graph_sets_font_before_measure_and_avoids_label_overlap(self):
        hists = {}
        wifi = []
        ins_contacts = {}
        watch = {}
        for idx in range(24):
            bssid = f"aa:33:00:00:00:{idx:02x}"
            key = "w:" + bssid
            b0 = (idx % 18) + 1
            hists[key] = _pts([b0, b0 + 1], repeats=4)
            wifi.append({
                "bssid": bssid, "ssid": f"LongNetworkName_{idx:02d}",
                "mhz": 2437, "chan": 6, "rssi": -60, "first": 1, "last": 2,
            })
            ins_contacts[key] = {"label": f"VeryLongContactLabel_{idx:02d}"}
        for idx in range(6):
            bssid = f"ff:44:00:00:00:{idx:02x}"
            key = "w:" + bssid
            hists[key] = _pts(list(range(1, 21)), repeats=1)
            wifi.append({
                "bssid": bssid, "ssid": f"AnchorLongSSID_{idx:02d}",
                "mhz": 5180, "chan": 36, "rssi": -50, "first": 1, "last": 2,
            })
            ins_contacts[key] = {"label": f"AnchorStationLabel_{idx:02d}"}
        watch["w:aa:33:00:00:00:00"] = 1
        res = self._run_graph_with_draw(hists, wifi=wifi, watch=watch, ins_contacts=ins_contacts)
        # Every measureText call must occur with a non-empty font already set.
        self.assertGreater(len(res["drawLog"]["measures"]), 0)
        for m in res["drawLog"]["measures"]:
            self.assertTrue(m["font"], f"measureText called before x.font was set for {m['text']!r}")
        # Extract node labels (rendered after HUD/legend/ring captions, with #f2f2f2 or #8a90a0 and matching contact prefixes)
        node_labels = [
            t for t in res["drawLog"]["texts"]
            if t["text"].startswith("VeryLongCo") or t["text"].startswith("AnchorStat")
        ]
        self.assertGreaterEqual(len(node_labels), 24, "Expected most crowded node labels to be placed")
        # Watched node must be prioritized first among node labels
        self.assertTrue(node_labels[0]["text"].startswith("VeryLongContactLab"))
        self.assertEqual(node_labels[0]["font"], "bold 14px monospace")
        # Verify measured font matches rendered font for every node label
        measured_fonts = {(m["text"], m["font"]) for m in res["drawLog"]["measures"]}
        for lbl in node_labels:
            self.assertIn((lbl["text"], lbl["font"]), measured_fonts)
        # Verify NO two placed node labels overlap and none clip outside the canvas
        boxes = []
        for lbl in node_labels:
            th = 16 if "14px" in lbl["font"] else 13
            x1 = lbl["x"]
            y1 = lbl["y"] - (th - 3)
            x2 = x1 + lbl["width"]
            y2 = y1 + th
            self.assertGreaterEqual(x1, 0)
            self.assertLessEqual(x2, 1816)
            self.assertGreaterEqual(y1, 0)
            self.assertLessEqual(y2, 940)
            boxes.append((lbl["text"], x1, y1, x2, y2))
        for i in range(len(boxes)):
            for j in range(i + 1, len(boxes)):
                t1, ax1, ay1, ax2, ay2 = boxes[i]
                t2, bx1, by1, bx2, by2 = boxes[j]
                overlaps = not (ax2 <= bx1 or ax1 >= bx2 or ay2 <= by1 or ay1 >= by2)
                self.assertFalse(overlaps, f"Label overlap between {t1!r} and {t2!r}")

    def test_load_graph_and_draw_graph_are_strictly_es5(self):
        for fn_name, src in [("loadGraph", self.load_graph_js), ("drawGraph", self.draw_graph_js)]:
            for pattern, label in [
                (r"\bconst\b", "const"),
                (r"\blet\b", "let"),
                (r"=>", "arrow function"),
                (r"`", "template literal"),
                (r"\?\.", "optional chaining"),
                (r"\?\?", "nullish coalescing"),
                (r"\.startsWith\(", "String.prototype.startsWith"),
                (r"\.includes\(", "Array/String.prototype.includes"),
                (r"Number\.isFinite", "Number.isFinite"),
                (r"\.\.\.", "spread/rest operator"),
            ]:
                self.assertIsNone(
                    re.search(pattern, src),
                    f"ES5 violation ({label}) found in {fn_name}",
                )

    def _run_graph_custom(self, payload, tail_js):
        script = (
            "var payload = " + json.dumps(payload) + ";\n"
            "var NOW = 1770000000000;\n"
            "var HISTS = payload.hists || {};\n"
            "var TM_HISTS = payload.hasOwnProperty('tm_hists') ? payload.tm_hists : null;\n"
            "var TM = payload.tm || { on: false, t: 0, loading: false };\n"
            "var HISTS_REV = payload.hists_rev || 1;\n"
            "var M = { state: payload.state || {}, wifi: payload.wifi || [] };\n"
            "var WATCH = payload.watch || {};\n"
            "var INS = { contacts: payload.ins_contacts || {} };\n"
            "var GN = null, GRAPH_KB_KEY = payload.kb_key || null, GRAPH_HOVER_KEY = payload.hover_key || null;\n"
            "var DIRTY = { graph: true };\n"
            "var drawLog = { texts: [], measures: [], rects: [], lines: [], arcs: [] };\n"
            "var drawCount = 0;\n"
            "var curPath = [];\n"
            "function charWidthForFont(f) {\n"
            "  if (!f) return 0;\n"
            "  if (f.indexOf('16px') >= 0) return 9.6;\n"
            "  if (f.indexOf('14px') >= 0) return 8.6;\n"
            "  if (f.indexOf('12px') >= 0) return 7.2;\n"
            "  if (f.indexOf('11px') >= 0) return 6.6;\n"
            "  return 6.0;\n"
            "}\n"
            "var ctx = {\n"
            "  font: '', fillStyle: '', strokeStyle: '', lineWidth: 1, textAlign: 'left',\n"
            "  fillRect: function(x,y,w,h){ drawLog.rects.push({op:'fill',x:x,y:y,w:w,h:h,fill:this.fillStyle}); },\n"
            "  strokeRect: function(x,y,w,h){ drawLog.rects.push({op:'stroke',x:x,y:y,w:w,h:h,stroke:this.strokeStyle,lw:this.lineWidth}); },\n"
            "  beginPath: function(){ curPath = []; },\n"
            "  moveTo: function(x,y){ curPath.push({op:'M',x:x,y:y}); },\n"
            "  lineTo: function(x,y){ curPath.push({op:'L',x:x,y:y}); },\n"
            "  arc: function(x,y,r){ curPath.push({op:'A',x:x,y:y,r:r}); },\n"
            "  fill: function(){},\n"
            "  stroke: function(){\n"
            "    if (curPath.length === 2 && curPath[0].op === 'M' && curPath[1].op === 'L') {\n"
            "      drawLog.lines.push({x1:curPath[0].x,y1:curPath[0].y,x2:curPath[1].x,y2:curPath[1].y,stroke:this.strokeStyle,lw:this.lineWidth});\n"
            "    } else if (curPath.length === 1 && curPath[0].op === 'A') {\n"
            "      drawLog.arcs.push({x:curPath[0].x,y:curPath[0].y,r:curPath[0].r,stroke:this.strokeStyle,lw:this.lineWidth});\n"
            "    }\n"
            "  },\n"
            "  measureText: function(s){\n"
            "    var w = payload.zero_measure ? 0 : (String(s).length * charWidthForFont(this.font));\n"
            "    drawLog.measures.push({ text: String(s), font: this.font, width: w });\n"
            "    return { width: w };\n"
            "  },\n"
            "  fillText: function(s, x, y, maxW){\n"
            "    var w = String(s).length * charWidthForFont(this.font);\n"
            "    drawLog.texts.push({ text: String(s), x: x, y: y, font: this.font, align: this.textAlign, fill: this.fillStyle, width: w, maxWidth: (arguments.length > 3 ? maxW : null) });\n"
            "  }\n"
            "};\n"
            "var canvasW = payload.width || 1816, canvasH = payload.height || 940;\n"
            "function $(id) { return { width: canvasW, height: canvasH, getContext: function(){ return ctx; } }; }\n"
            + self.js_code + "\n"
            + self.draw_graph_js + "\n"
            "var _origDraw = drawGraph;\n"
            "drawGraph = function(){ drawCount++; return _origDraw.apply(this, arguments); };\n"
            + tail_js
        )
        proc = subprocess.run(
            ["node", "-e", script],
            capture_output=True,
            text=True,
            check=True,
        )
        return json.loads(proc.stdout)

    def test_time_machine_filters_future_samples_prefers_tm_hists_and_blocks_future_ssid(self):
        # Bucket 1..6 = ts 300..1830, cutoff TM.t = 1900.
        # Future contact appears only at buckets 10..15 (ts 3000..4530 > 1900).
        # Live HISTS has a live-only contact that is absent from TM_HISTS.
        # Future contact shares SSID "CorpMesh" with historical contact 1, but must not leak into replay.
        tm_t = 1900
        live_hists = {
            "w:99:00:00:00:00:01": _pts([1, 2, 3, 4, 5, 6], repeats=2),
        }
        tm_hists = {
            "w:aa:00:00:00:00:01": _pts([1, 2, 3, 4, 5, 6], repeats=2) + _pts([10, 11], repeats=2),
            "w:aa:00:00:00:00:02": _pts([1, 2, 3, 4, 5, 6], repeats=2),
            "w:aa:00:00:00:00:03": _pts([10, 11, 12, 13, 14, 15], repeats=2),  # future only
            "w:ff:00:00:00:00:00": _pts(list(range(1, 21))),
        }
        wifi = [
            {"bssid": "aa:00:00:00:00:01", "ssid": "CorpMesh", "mhz": 2437, "chan": 6, "rssi": -55, "first": 300, "last": 3500},
            {"bssid": "aa:00:00:00:00:02", "ssid": "OtherNet", "mhz": 2412, "chan": 1, "rssi": -60, "first": 300, "last": 1800},
            {"bssid": "aa:00:00:00:00:03", "ssid": "CorpMesh", "mhz": 5180, "chan": 36, "rssi": -58, "first": 3000, "last": 4500},
            {"bssid": "ff:00:00:00:00:00", "ssid": "Anchor", "mhz": 2462, "chan": 11, "rssi": -50, "first": 300, "last": 6000},
        ]
        res = self._run_graph_custom(
            {
                "hists": live_hists,
                "tm_hists": tm_hists,
                "tm": {"on": True, "t": tm_t, "loading": False},
                "wifi": wifi,
            },
            "loadGraph();\n"
            "console.log(JSON.stringify({\n"
            "  keys: GN.nodes.map(function(n){ return n.k; }),\n"
            "  edges: GN.edges,\n"
            "  NB: GN.NB,\n"
            "  tm: GN.tm,\n"
            "  texts: drawLog.texts.map(function(t){ return t.text; })\n"
            "}));\n",
        )
        self.assertIn("w:aa:00:00:00:00:01", res["keys"])
        self.assertIn("w:aa:00:00:00:00:02", res["keys"])
        self.assertNotIn("w:aa:00:00:00:00:03", res["keys"])
        self.assertNotIn("w:99:00:00:00:00:01", res["keys"])
        self.assertEqual(res["NB"], 6)
        self.assertTrue(res["tm"]["on"])
        self.assertEqual(res["tm"]["t"], tm_t)
        self.assertFalse(res["tm"]["loading"])
        self.assertTrue(any(txt.startswith("REPLAY @ ") for txt in res["texts"]), res["texts"])

    def test_time_machine_loading_fallback_and_replay_empty_states(self):
        # 1) TM_HISTS not loaded yet (null) and TM.loading=true -> falls back to HISTS filtered at TM.t and renders REPLAY LOADING badge
        res_loading = self._run_graph_custom(
            {
                "hists": {
                    "w:aa:00:00:00:00:01": _pts([1, 2], repeats=4),
                    "w:aa:00:00:00:00:02": _pts([10, 11], repeats=4),
                },
                "tm_hists": None,
                "tm": {"on": True, "t": 1000, "loading": True},
            },
            "loadGraph();\n"
            "console.log(JSON.stringify({\n"
            "  keys: GN.nodes.map(function(n){ return n.k; }),\n"
            "  tm: GN.tm,\n"
            "  texts: drawLog.texts.map(function(t){ return t.text; })\n"
            "}));\n",
        )
        self.assertEqual(res_loading["keys"], ["w:aa:00:00:00:00:01"])
        self.assertTrue(res_loading["tm"]["loading"])
        self.assertTrue(any("REPLAY LOADING" in txt for txt in res_loading["texts"]), res_loading["texts"])

        # 2) Replay at timestamp before any recorded sample -> replay-specific empty state
        res_empty = self._run_graph_custom(
            {
                "hists": {},
                "tm_hists": {"w:aa:00:00:00:00:01": _pts([10, 11], repeats=4)},
                "tm": {"on": True, "t": 500, "loading": False},
            },
            "loadGraph();\n"
            "console.log(JSON.stringify({\n"
            "  nodes: GN.nodes.length,\n"
            "  texts: drawLog.texts.map(function(t){ return t.text; })\n"
            "}));\n",
        )
        self.assertEqual(res_empty["nodes"], 0)
        self.assertTrue(any("NO HISTORICAL CO-PRESENCE AT" in txt for txt in res_empty["texts"]), res_empty["texts"])

    def test_load_graph_revision_gating_skips_unchanged_polls_and_rebuilds_on_changes(self):
        hists = {
            "w:aa:00:00:00:00:01": _pts([1, 2, 3, 4, 5, 6], repeats=2),
            "w:aa:00:00:00:00:02": _pts([1, 2, 3, 4, 5, 6], repeats=2),
            "w:ff:00:00:00:00:00": _pts(list(range(1, 21))),
        }
        res = self._run_graph_custom(
            {"hists": hists, "hists_rev": 1},
            "loadGraph(); var gn1 = GN, c1 = drawCount;\n"
            "loadGraph(); var gn2 = GN, c2 = drawCount;\n"
            "loadGraph(true); var gn3 = GN, c3 = drawCount;\n"
            "HISTS_REV++; loadGraph(); var c4 = drawCount;\n"
            "TM.on = true; TM.t = 1900; loadGraph(); var c5 = drawCount;\n"
            "loadGraph(); var c6 = drawCount;\n"
            "TM.t = 1600; loadGraph(); var c7 = drawCount;\n"
            "canvasW = 1280; loadGraph(); var c8 = drawCount;\n"
            "console.log(JSON.stringify({\n"
            "  sameRef: gn1 === gn2, forcedNew: gn3 !== gn2,\n"
            "  counts: [c1, c2, c3, c4, c5, c6, c7, c8]\n"
            "}));\n",
        )
        self.assertTrue(res["sameRef"])
        self.assertTrue(res["forcedNew"])
        self.assertEqual(res["counts"], [1, 1, 2, 3, 4, 4, 5, 6])

    def test_hover_and_keyboard_highlights_dim_unrelated_edges_and_guarantee_pill(self):
        # Two disjoint co-presence pairs + background anchor so hovering node A1 brightens A1-A2 and dims B1-B2.
        hists = {
            "w:aa:00:00:00:00:01": _pts([1, 2, 3, 4, 5, 6], repeats=2),
            "w:aa:00:00:00:00:02": _pts([1, 2, 3, 4, 5, 6], repeats=2),
            "w:bb:00:00:00:00:01": _pts([10, 11, 12, 13, 14, 15], repeats=2),
            "w:bb:00:00:00:00:02": _pts([10, 11, 12, 13, 14, 15], repeats=2),
            "w:ff:00:00:00:00:00": _pts(list(range(1, 21))),
        }
        ins_contacts = {
            "w:aa:00:00:00:00:01": {"label": "ALPHA-ONE"},
            "w:aa:00:00:00:00:02": {"label": "ALPHA-TWO"},
            "w:bb:00:00:00:00:01": {"label": "BETA-ONE"},
            "w:bb:00:00:00:00:02": {"label": "BETA-TWO"},
        }
        res = self._run_graph_custom(
            {"hists": hists, "ins_contacts": ins_contacts, "hover_key": "w:aa:00:00:00:00:01"},
            "loadGraph();\n"
            "var hovLines = drawLog.lines.slice(), hovArcs = drawLog.arcs.slice(), hovRects = drawLog.rects.slice(), hovTexts = drawLog.texts.slice();\n"
            "drawLog.lines = []; drawLog.arcs = []; drawLog.rects = []; drawLog.texts = [];\n"
            "GRAPH_HOVER_KEY = null; drawGraph();\n"
            "var normLines = drawLog.lines.slice();\n"
            "console.log(JSON.stringify({\n"
            "  hovLines: hovLines, hovArcs: hovArcs, hovRects: hovRects, hovTexts: hovTexts, normLines: normLines\n"
            "}));\n",
        )
        bright_edges = [l for l in res["hovLines"] if "120,242,248" in l["stroke"] and l["lw"] >= 2.0]
        dim_edges = [l for l in res["hovLines"] if l["stroke"] == "rgba(45,204,211,0.06)"]
        self.assertGreaterEqual(len(bright_edges), 1)
        self.assertGreaterEqual(len(dim_edges), 1)
        # Hover halo (#e8fcff) and neighbor accent ring (rgba(160,244,248,0.58))
        self.assertTrue(any(a["stroke"] == "#e8fcff" for a in res["hovArcs"]))
        self.assertTrue(any("160,244,248" in a["stroke"] for a in res["hovArcs"]))
        # Hover label pill (#e8fcff border + #f0fdff text)
        self.assertTrue(any(r["op"] == "stroke" and r["stroke"] == "#e8fcff" for r in res["hovRects"]))
        self.assertTrue(any(t["text"] == "ALPHA-ONE" and t["fill"] == "#f0fdff" for t in res["hovTexts"]))
        # Clearing hover restores normal edge opacity (no 0.06 dimmed edges)
        self.assertFalse(any(l["stroke"] == "rgba(45,204,211,0.06)" for l in res["normLines"]))

    def test_dirty_graph_render_dispatch_and_pointer_handlers_in_html(self):
        with open(INDEX_HTML, "r", encoding="utf-8") as fh:
            html = fh.read()
        self.assertIn("var DIRTY={hud:true,wifi:true,lte:true,alr:true,fx:true,graph:true};", html)
        self.assertIn('else if(VIEW==="graph"&&DIRTY.graph){DIRTY.graph=false;if(typeof loadGraph==="function")loadGraph();}', html)
        self.assertIn("DIRTY.hud=DIRTY.wifi=DIRTY.lte=DIRTY.alr=DIRTY.fx=DIRTY.graph=true;", html)
        self.assertIn("var GN=null,GRAPH_KB_KEY=null,GRAPH_HOVER_KEY=null;", html)
        self.assertIn('if(v!=="graph"){if(typeof GRAPH_KB_KEY!=="undefined")GRAPH_KB_KEY=null;if(typeof GRAPH_HOVER_KEY!=="undefined")GRAPH_HOVER_KEY=null;}', html)
        self.assertIn("if(nextKey!==GRAPH_HOVER_KEY){", html)
        self.assertIn("if(GRAPH_HOVER_KEY!==null){", html)

    def test_empty_state_wraps_within_box_across_viewports(self):
        # Verify empty-state title and wrapped subtitle lines fit within bw - 24 across mobile,
        # portrait tablet, landscape tablet, and desktop viewports for all empty-state messages.
        viewports = [(390, 844), (600, 900), (720, 900), (1280, 800)]
        scenarios = [
            ("empty_hists", {}, None),
            ("zero_samples", {"w:dd:00:00:00:00:01": [], "b:dd:00:00:00:00:02": []}, None),
            ("tm_replay_empty", {}, {"on": True, "t": 500, "loading": False}),
        ]
        for width, height in viewports:
            expected_max_bw = width - (24 if width < 440 else 80)
            for label, hists, tm_cfg in scenarios:
                payload = {"hists": hists, "width": width, "height": height}
                if tm_cfg is not None:
                    payload["tm"] = tm_cfg
                    payload["tm_hists"] = {"w:aa:00:00:00:00:01": _pts([10, 11], repeats=4)}
                res = self._run_graph_custom(
                    payload,
                    "loadGraph();\n"
                    "console.log(JSON.stringify({ rects: drawLog.rects, texts: drawLog.texts }));\n",
                )
                empty_boxes = [
                    r for r in res["rects"]
                    if r["op"] == "fill" and r["fill"] == "rgba(8,14,28,0.90)"
                ]
                self.assertEqual(len(empty_boxes), 1, f"{label} @ {width}x{height}: expected 1 empty-state box")
                box = empty_boxes[0]
                bw = box["w"]
                bh = box["h"]
                self.assertLessEqual(bw, expected_max_bw, f"{label} @ {width}x{height}: box width exceeded clamp")
                max_text_w = max(80, bw - 24)
                centered = [t for t in res["texts"] if t["align"] == "center" and t["fill"] in ("#e2e8f0", "#8a90a0")]
                title_texts = [t for t in centered if t["fill"] == "#e2e8f0"]
                sub_texts = [t for t in centered if t["fill"] == "#8a90a0"]
                self.assertEqual(len(title_texts), 1, f"{label} @ {width}x{height}: expected 1 title")
                self.assertGreaterEqual(len(sub_texts), 1, f"{label} @ {width}x{height}: expected >=1 subtitle line")
                self.assertEqual(title_texts[0]["maxWidth"], max_text_w)
                if width in (390, 600, 720) and label == "zero_samples":
                    self.assertGreater(len(sub_texts), 1, f"{label} @ {width}x{height}: expected wrapped multi-line subtitle")
                    self.assertGreater(bh, 82, f"{label} @ {width}x{height}: expected box height to grow for wrapped lines")
                for sub_line in sub_texts:
                    self.assertEqual(sub_line["maxWidth"], max_text_w, f"{label} @ {width}x{height}: maxWidth mismatch")
                    self.assertLessEqual(
                        sub_line["width"],
                        max_text_w + 0.01,
                        f"{label} @ {width}x{height}: subtitle line {sub_line['text']!r} ({sub_line['width']}px) > {max_text_w}px",
                    )
                    self.assertGreater(sub_line["y"], box["y"], f"{label} @ {width}x{height}: line above box")
                    self.assertLess(sub_line["y"], box["y"] + bh, f"{label} @ {width}x{height}: line below box")

    def test_empty_state_zero_measure_fallback_and_unbroken_token_ellipsis(self):
        # 1) When ctx.measureText returns 0, fallback character-width estimation still wraps cleanly.
        res_zero = self._run_graph_custom(
            {
                "hists": {"w:dd:00:00:00:00:01": [], "b:dd:00:00:00:00:02": []},
                "width": 600,
                "height": 900,
                "zero_measure": True,
            },
            "loadGraph();\n"
            "console.log(JSON.stringify({ rects: drawLog.rects, texts: drawLog.texts }));\n",
        )
        box = [r for r in res_zero["rects"] if r["op"] == "fill" and r["fill"] == "rgba(8,14,28,0.90)"][0]
        sub_texts = [t for t in res_zero["texts"] if t["align"] == "center" and t["fill"] == "#8a90a0"]
        self.assertGreater(len(sub_texts), 1)
        for line in sub_texts:
            self.assertLessEqual(line["width"], box["w"] - 24 + 0.01)

        # 2) Unbroken token wider than maxTextW is truncated with an ellipsis.
        res_tok = self._run_graph_custom(
            {"hists": {}, "width": 110, "height": 400},
            "loadGraph();\n"
            "drawLog.rects = []; drawLog.texts = [];\n"
            "GN.rawCount = 123456789012345678;\n"
            "drawGraph();\n"
            "console.log(JSON.stringify({ rects: drawLog.rects, texts: drawLog.texts }));\n",
        )
        box_tok = [r for r in res_tok["rects"] if r["op"] == "fill" and r["fill"] == "rgba(8,14,28,0.90)"][0]
        sub_tok = [t for t in res_tok["texts"] if t["align"] == "center" and t["fill"] == "#8a90a0"]
        self.assertTrue(any("\u2026" in t["text"] for t in sub_tok), sub_tok)
        max_tok_w = max(80, box_tok["w"] - 24)
        for line in sub_tok:
            self.assertLessEqual(line["width"], max_tok_w + 0.01)


@unittest.skipIf(sync_playwright is None, "playwright not installed")
class TestGraphRedrawAndEmptyStatePlaywright(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        handler = functools.partial(_QuietHandler, directory=DECK_DIR)
        cls.server = ThreadingHTTPServer(("127.0.0.1", 0), handler)
        cls.port = cls.server.server_address[1]
        cls.thread = threading.Thread(target=cls.server.serve_forever, daemon=True)
        cls.thread.start()

    @classmethod
    def tearDownClass(cls):
        cls.server.shutdown()
        cls.server.server_close()
        cls.thread.join(timeout=2)

    def _base_fixtures(self):
        now_s = int(time.time())
        key1 = "w:aa:bb:cc:dd:ee:01"
        key2 = "w:aa:bb:cc:dd:ee:02"
        key3 = "w:ff:00:00:00:00:00"
        hists = {
            key1: [[now_s - (20 - b) * 300, -52] for b in range(1, 7) for _ in range(2)],
            key2: [[now_s - (20 - b) * 300, -58] for b in range(1, 7) for _ in range(2)],
            key3: [[now_s - (20 - b) * 300, -48] for b in range(1, 21)],
        }
        wifi = [
            {"bssid": "aa:bb:cc:dd:ee:01", "ssid": "CORP-AP-01", "rssi": -52, "mhz": 2437, "chan": 6, "cipher": "WPA2", "first": now_s - 7200, "last": now_s - 10},
            {"bssid": "aa:bb:cc:dd:ee:02", "ssid": "CORP-AP-02", "rssi": -58, "mhz": 5180, "chan": 36, "cipher": "WPA2", "first": now_s - 7200, "last": now_s - 10},
            {"bssid": "ff:00:00:00:00:00", "ssid": "ANCHOR-AP", "rssi": -48, "mhz": 2462, "chan": 11, "cipher": "WPA2", "first": now_s - 7200, "last": now_s - 10},
        ]
        stage2 = {
            "state": {"wifi": "LIVE", "lte": "STANDBY", "ble": "STANDBY", "gnss": "STANDBY", "wifi_networks": 3, "lte_cells": []},
            "watchdog": {"alerts": []},
            "wifi": wifi,
            "ring": [],
            "mib": None,
            "paging": None,
            "phy": {"vals": []},
            "cells_n": 0,
            "gnss_n": 0,
        }
        return now_s, key1, key2, hists, stage2

    def test_graph_redraws_on_watch_toggle_meta_304_and_ins_load(self):
        now_s, key1, key2, hists, stage2 = self._base_fixtures()
        state = {
            "watch": [],
            "hists_304": False,
            "ins_label": "INITIAL-LABEL-01",
            "meta_etag": '"m-v1"',
            "ins_etag": '"i-v1"',
        }

        with sync_playwright() as p:
            browser = p.chromium.launch(headless=True)
            context = browser.new_context(viewport={"width": 1280, "height": 800})
            page = context.new_page()

            def handle_route(route):
                url = route.request.url
                if "/api/stage2" in url:
                    route.fulfill(status=200, content_type="application/json", body=json.dumps(stage2))
                elif "/api/hists" in url:
                    if state["hists_304"]:
                        route.fulfill(status=304, headers={"ETag": '"h-v1"'}, body="")
                    else:
                        route.fulfill(status=200, content_type="application/json", headers={"ETag": '"h-v1"'}, body=json.dumps(hists))
                elif "/api/meta" in url:
                    route.fulfill(
                        status=200,
                        content_type="application/json",
                        headers={"ETag": state["meta_etag"]},
                        body=json.dumps({"watch": list(state["watch"]), "occ": {}, "presence_1h": 3}),
                    )
                elif "/api/insights" in url:
                    ins = {
                        "contacts": {
                            key1: {"label": state["ins_label"], "kind": "wifi", "close": -52, "last_ago": 10, "dwell_h": 1.0, "slope": 0.0, "n": 12, "labeled": True},
                        },
                        "arrivals": [],
                        "approaching": [],
                        "receding": [],
                    }
                    route.fulfill(status=200, content_type="application/json", headers={"ETag": state["ins_etag"]}, body=json.dumps(ins))
                elif "/api/contact" in url:
                    route.fulfill(
                        status=200,
                        content_type="application/json",
                        body=json.dumps({
                            "key": key1,
                            "label": "CORP-AP-01",
                            "kind": "wifi",
                            "watch": key1 in state["watch"],
                            "note": "",
                            "first": now_s - 3600,
                            "last": now_s - 10,
                            "samples": 12,
                            "hist": hists[key1],
                        }),
                    )
                elif "/api/action" in url:
                    body = json.loads(route.request.post_data or "{}")
                    act = body.get("action")
                    k = body.get("key")
                    if act == "watch_add" and k and k not in state["watch"]:
                        state["watch"].append(k)
                        state["meta_etag"] = '"m-v2"'
                    elif act == "watch_del" and k in state["watch"]:
                        state["watch"].remove(k)
                        state["meta_etag"] = '"m-v3"'
                    route.fulfill(status=200, content_type="application/json", body=json.dumps({"ok": True}))
                elif "/api/" in url:
                    route.fulfill(status=200, content_type="application/json", body="{}")
                else:
                    route.continue_()

            page.route("**/*", handle_route)
            page.goto(f"http://127.0.0.1:{self.port}/index.html?boot=0", wait_until="domcontentloaded")
            page.wait_for_function("() => typeof setView === 'function' && typeof drawGraph === 'function'")

            # Switch to graph view and wait for GN to initialize
            page.evaluate("""() => {
                var bz = document.getElementById('bootz'); if (bz) bz.remove();
                setView('graph');
            }""")
            page.wait_for_function("() => typeof GN === 'object' && GN && GN.nodes && GN.nodes.length >= 2")

            # Instrument drawGraph and canvas strokes/texts
            page.evaluate("""() => {
                window.__testGraph = { draws: 0, gnRef: GN, magentaStrokes: 0, texts: [] };
                var origDraw = window.drawGraph;
                var origStroke = CanvasRenderingContext2D.prototype.stroke;
                var origFillText = CanvasRenderingContext2D.prototype.fillText;
                CanvasRenderingContext2D.prototype.stroke = function() {
                    if (this.canvas && this.canvas.id === 'graphC' && this.strokeStyle === '#e21b79') {
                        window.__testGraph.magentaStrokes++;
                    }
                    return origStroke.apply(this, arguments);
                };
                CanvasRenderingContext2D.prototype.fillText = function(txt) {
                    if (this.canvas && this.canvas.id === 'graphC') {
                        window.__testGraph.texts.push(String(txt));
                    }
                    return origFillText.apply(this, arguments);
                };
                window.drawGraph = function() {
                    window.__testGraph.draws++;
                    return origDraw.apply(this, arguments);
                };
            }""")

            # 1) #dwS watch toggle triggers drawGraph immediately without recomputing GN layout
            state["hists_304"] = True
            page.evaluate(f"() => openDrawer({json.dumps(key1)})")
            page.wait_for_function("() => document.getElementById('drawer').style.display === 'block' && DW && DW.key")
            page.evaluate("() => { window.__testGraph.draws = 0; window.__testGraph.magentaStrokes = 0; }")
            page.eval_on_selector("#dwS", "el => el.click()")
            page.wait_for_function("() => window.__testGraph.draws >= 1 && window.__testGraph.magentaStrokes >= 1")
            dw_res = page.evaluate("""() => ({
                draws: window.__testGraph.draws,
                sameGnRef: GN === window.__testGraph.gnRef,
                magentaStrokes: window.__testGraph.magentaStrokes
            })""")
            self.assertGreaterEqual(dw_res["draws"], 1)
            self.assertTrue(dw_res["sameGnRef"], "Watch toggle should redraw without recomputing GN layout")
            self.assertGreaterEqual(dw_res["magentaStrokes"], 1)

            # 2) /api/meta sync in fm() with 304 /api/hists redraws #graphC when WATCH changes, skips when unchanged
            page.evaluate("() => { closeDrawer(); window.__testGraph.draws = 0; window.__testGraph.magentaStrokes = 0; }")
            state["watch"] = [key1, key2]
            state["meta_etag"] = '"m-v4"'
            page.evaluate("() => fm('graph')")
            page.wait_for_function("() => window.__testGraph.draws >= 1 && Object.keys(WATCH).length === 2")
            fm_changed = page.evaluate("""() => ({
                draws: window.__testGraph.draws,
                sameGnRef: GN === window.__testGraph.gnRef,
                magentaStrokes: window.__testGraph.magentaStrokes
            })""")
            self.assertEqual(fm_changed["draws"], 1)
            self.assertTrue(fm_changed["sameGnRef"])
            self.assertGreaterEqual(fm_changed["magentaStrokes"], 2)

            # Unchanged /api/meta watch list should not trigger another drawGraph()
            page.evaluate("() => { window.__testGraph.draws = 0; }")
            state["meta_etag"] = '"m-v5"'
            page.evaluate("() => fm('graph')")
            page.wait_for_timeout(200)
            self.assertEqual(page.evaluate("() => window.__testGraph.draws"), 0)

            # 3) fetchINS() resolving asynchronously redraws #graphC with updated contact label
            page.evaluate("() => { window.__testGraph.draws = 0; window.__testGraph.texts = []; }")
            state["ins_label"] = "UPDATED-INS-NODE"
            state["ins_etag"] = '"i-v2"'
            page.evaluate("() => fetchINS()")
            page.wait_for_function("() => window.__testGraph.draws >= 1 && window.__testGraph.texts.indexOf('UPDATED-INS-NODE') >= 0")
            ins_res = page.evaluate("""() => ({
                draws: window.__testGraph.draws,
                sameGnRef: GN === window.__testGraph.gnRef,
                hasUpdatedLabel: window.__testGraph.texts.indexOf('UPDATED-INS-NODE') >= 0
            })""")
            self.assertEqual(ins_res["draws"], 1)
            self.assertTrue(ins_res["sameGnRef"])
            self.assertTrue(ins_res["hasUpdatedLabel"])

            browser.close()

    def test_empty_state_browser_canvas_never_overflows_box(self):
        _, _, _, _, stage2 = self._base_fixtures()
        zero_hists = {"w:dd:00:00:00:00:01": [], "b:dd:00:00:00:00:02": []}

        with sync_playwright() as p:
            browser = p.chromium.launch(headless=True)
            for width, height in ((390, 844), (600, 900), (720, 900), (1280, 800)):
                context = browser.new_context(viewport={"width": width, "height": height})
                page = context.new_page()

                def handle_route(route):
                    url = route.request.url
                    if "/api/stage2" in url:
                        route.fulfill(status=200, content_type="application/json", body=json.dumps(stage2))
                    elif "/api/hists" in url:
                        route.fulfill(status=200, content_type="application/json", body=json.dumps(zero_hists))
                    elif "/api/meta" in url:
                        route.fulfill(status=200, content_type="application/json", body=json.dumps({"watch": [], "occ": {}, "presence_1h": 0}))
                    elif "/api/insights" in url:
                        route.fulfill(status=200, content_type="application/json", body=json.dumps({"contacts": {}, "arrivals": [], "approaching": [], "receding": []}))
                    elif "/api/" in url:
                        route.fulfill(status=200, content_type="application/json", body="{}")
                    else:
                        route.continue_()

                page.route("**/*", handle_route)
                page.goto(f"http://127.0.0.1:{self.port}/index.html?boot=0", wait_until="domcontentloaded")
                page.wait_for_function("() => typeof setView === 'function' && typeof drawGraph === 'function'")

                metrics = page.evaluate("""() => {
                    var bz = document.getElementById('bootz'); if (bz) bz.remove();
                    var log = { rects: [], texts: [] };
                    var origFillRect = CanvasRenderingContext2D.prototype.fillRect;
                    var origFillText = CanvasRenderingContext2D.prototype.fillText;
                    CanvasRenderingContext2D.prototype.fillRect = function(x, y, w, h) {
                        if (this.canvas && this.canvas.id === 'graphC' && this.fillStyle === 'rgba(8, 14, 28, 0.9)') {
                            log.rects.push({ x: x, y: y, w: w, h: h });
                        }
                        return origFillRect.apply(this, arguments);
                    };
                    CanvasRenderingContext2D.prototype.fillText = function(txt, x, y, maxW) {
                        if (this.canvas && this.canvas.id === 'graphC' && this.textAlign === 'center') {
                            var m = this.measureText(String(txt));
                            log.texts.push({
                                text: String(txt),
                                x: x,
                                y: y,
                                fill: this.fillStyle,
                                measuredW: m ? m.width : 0,
                                maxW: arguments.length > 3 ? maxW : null
                            });
                        }
                        return origFillText.apply(this, arguments);
                    };
                    HISTS = {"w:dd:00:00:00:00:01": [], "b:dd:00:00:00:00:02": []};
                    HISTS_REV++;
                    setView('graph');
                    loadGraph(true);
                    return log;
                }""")
                self.assertGreaterEqual(len(metrics["rects"]), 1, f"{width}x{height}: missing empty-state box")
                box = metrics["rects"][-1]
                max_text_w = max(80, box["w"] - 24)
                sub_lines = [t for t in metrics["texts"] if t["fill"] == "#8a90a0"]
                self.assertGreaterEqual(len(sub_lines), 1, f"{width}x{height}: missing subtitle lines")
                for line in sub_lines:
                    self.assertEqual(line["maxW"], max_text_w, f"{width}x{height}: maxWidth not passed")
                    self.assertLessEqual(
                        line["measuredW"],
                        max_text_w + 0.5,
                        f"{width}x{height}: real browser overflow for {line['text']!r}: {line['measuredW']:.1f}px > {max_text_w}px",
                    )
                    self.assertGreater(line["y"], box["y"])
                    self.assertLess(line["y"], box["y"] + box["h"])
                context.close()
            browser.close()


if __name__ == "__main__":
    unittest.main()
