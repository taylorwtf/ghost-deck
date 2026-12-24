#!/usr/bin/env python3
"""Unit tests for W4 relationship graph SSID matching and fallback edge symmetry."""

import json
import os
import re
import subprocess
import unittest

REPO_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
INDEX_HTML = os.path.join(REPO_ROOT, "deck", "index.html")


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
            "var drawLog = { texts: [], measures: [], rects: [], strokes: [] };\n"
            "var _pathState = { moves: 0, lines: 0, arcs: 0 };\n"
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
            "  beginPath: function(){ _pathState = { moves: 0, lines: 0, arcs: 0 }; },\n"
            "  moveTo: function(){ _pathState.moves++; },\n"
            "  lineTo: function(){ _pathState.lines++; },\n"
            "  arc: function(){ _pathState.arcs++; },\n"
            "  fill: function(){},\n"
            "  stroke: function(){\n"
            "    drawLog.strokes.push({\n"
            "      lineWidth: this.lineWidth,\n"
            "      strokeStyle: this.strokeStyle,\n"
            "      moves: _pathState.moves,\n"
            "      lines: _pathState.lines,\n"
            "      arcs: _pathState.arcs\n"
            "    });\n"
            "  },\n"
            "  measureText: function(s){\n"
            "    var w = String(s).length * charWidthForFont(this.font);\n"
            "    drawLog.measures.push({ text: String(s), font: this.font, width: w });\n"
            "    return { width: w };\n"
            "  },\n"
            "  fillText: function(s, x, y){\n"
            "    var w = String(s).length * charWidthForFont(this.font);\n"
            "    drawLog.texts.push({ text: String(s), x: x, y: y, font: this.font, align: this.textAlign, fill: this.fillStyle, width: w });\n"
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

    def test_24h_edge_stroke_widths_are_capped_and_monotonic(self):
        # 24-hour capture (NB = 288 five-minute buckets):
        # - Dual-band shared-SSID anchor pair across all 288 buckets -> w = 288
        # - Co-present transient pair across 143 buckets (< 0.5*288) -> w = 143
        # - Weak transient fallback pair across 2 buckets -> w = 2
        hists = {
            "w:aa:00:00:00:00:01": _pts(list(range(1, 289)), repeats=1),
            "w:aa:00:00:00:00:02": _pts(list(range(1, 289)), repeats=1),
            "w:bb:00:00:00:00:01": _pts(list(range(1, 144)), repeats=1),
            "w:bb:00:00:00:00:02": _pts(list(range(1, 144)), repeats=1),
            "w:cc:00:00:00:00:01": _pts([200, 201], repeats=3),
            "w:cc:00:00:00:00:02": _pts([200, 201], repeats=3),
        }
        wifi = [
            {"bssid": "aa:00:00:00:00:01", "ssid": "DualBandMesh", "mhz": 2437, "chan": 6, "rssi": -50, "first": 1, "last": 2},
            {"bssid": "aa:00:00:00:00:02", "ssid": "DualBandMesh", "mhz": 5180, "chan": 36, "rssi": -52, "first": 1, "last": 2},
            {"bssid": "bb:00:00:00:00:01", "ssid": "TransA", "mhz": 2412, "chan": 1, "rssi": -60, "first": 1, "last": 2},
            {"bssid": "bb:00:00:00:00:02", "ssid": "TransB", "mhz": 2462, "chan": 11, "rssi": -61, "first": 1, "last": 2},
            {"bssid": "cc:00:00:00:00:01", "ssid": "WeakA", "mhz": 2437, "chan": 6, "rssi": -70, "first": 1, "last": 2},
            {"bssid": "cc:00:00:00:00:02", "ssid": "WeakB", "mhz": 2437, "chan": 6, "rssi": -71, "first": 1, "last": 2},
        ]
        watch = {"w:aa:00:00:00:00:01": 1}
        res = self._run_graph_with_draw(hists, wifi=wifi, watch=watch)
        self.assertEqual(res["NB"], 288)
        weights = [e[2] for e in res["edges"]]
        self.assertEqual(sorted(weights), [2, 143, 288])

        # Filter out 72-segment ring guides and watched-node arc rings (#e21b79)
        edge_strokes = [
            s for s in res["drawLog"]["strokes"]
            if s["lines"] == 1 and s["arcs"] == 0 and s["strokeStyle"].startswith("rgba(45,204,211,")
        ]
        self.assertEqual(len(edge_strokes), len(res["edges"]))

        # Verify watched node ring stayed at reset lineWidth=1 with #e21b79
        watched_strokes = [
            s for s in res["drawLog"]["strokes"]
            if s["arcs"] == 1 and s["strokeStyle"] == "#e21b79"
        ]
        self.assertEqual(len(watched_strokes), 1)
        self.assertEqual(watched_strokes[0]["lineWidth"], 1)

        width_by_weight = {
            w: s["lineWidth"] for w, s in zip(weights, edge_strokes)
        }
        for w, lw in width_by_weight.items():
            self.assertGreaterEqual(lw, 1.0, f"Edge weight {w} produced lineWidth < 1.0: {lw}")
            self.assertLessEqual(lw, 4.5, f"Edge weight {w} exceeded 4.5px cap: {lw}")
        self.assertLess(width_by_weight[2], width_by_weight[143])
        self.assertLess(width_by_weight[143], width_by_weight[288])

    def test_draw_graph_clamps_invalid_and_extreme_edge_weights(self):
        script = (
            "var HISTS = {};\n"
            "var WATCH = {};\n"
            "var INS = { contacts: {} };\n"
            "var strokes = [];\n"
            "var _pathState = { lines: 0, arcs: 0 };\n"
            "var ctx = {\n"
            "  font: '', fillStyle: '', strokeStyle: '', lineWidth: 1, textAlign: 'left',\n"
            "  fillRect: function(){}, strokeRect: function(){},\n"
            "  beginPath: function(){ _pathState = { lines: 0, arcs: 0 }; },\n"
            "  moveTo: function(){},\n"
            "  lineTo: function(){ _pathState.lines++; },\n"
            "  arc: function(){ _pathState.arcs++; },\n"
            "  fill: function(){},\n"
            "  stroke: function(){\n"
            "    if (_pathState.lines === 1 && _pathState.arcs === 0) {\n"
            "      strokes.push(this.lineWidth);\n"
            "    }\n"
            "  },\n"
            "  measureText: function(s){ return { width: String(s).length * 7 }; },\n"
            "  fillText: function(){}\n"
            "};\n"
            "function $(id) { return { width: 1200, height: 800, getContext: function(){ return ctx; } }; }\n"
            + self.draw_graph_js + "\n"
            "var GN = {\n"
            "  nodes: [\n"
            "    { k: 'w:01', x: 200, y: 200, deg: 1, ring: 0 },\n"
            "    { k: 'w:02', x: 400, y: 200, deg: 1, ring: 0 }\n"
            "  ],\n"
            "  edges: [\n"
            "    [0, 1, 0],\n"
            "    [0, 1, -5],\n"
            "    [0, 1, NaN],\n"
            "    [0, 1],\n"
            "    [0, 1, 1000]\n"
            "  ],\n"
            "  bcnt: { 'w:01': 1, 'w:02': 1 },\n"
            "  NB: 1000, sparse: false, rawCount: 2\n"
            "};\n"
            "drawGraph();\n"
            "console.log(JSON.stringify(strokes));\n"
        )
        proc = subprocess.run(
            ["node", "-e", script],
            capture_output=True,
            text=True,
            check=True,
        )
        widths = json.loads(proc.stdout)
        self.assertEqual(widths, [1, 1, 1, 1, 4.5])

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


if __name__ == "__main__":
    unittest.main()
