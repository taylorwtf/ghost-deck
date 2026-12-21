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
    if not (band_of_m and band_freq_m and norm_m and load_m):
        raise AssertionError("Failed to extract bandOf/bandFreq/normContacts/loadGraph from deck/index.html")
    return "\n".join([band_of_m.group(0), band_freq_m.group(0), norm_m.group(0), load_m.group(0)]), load_m.group(0)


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
        cls.js_code, cls.load_graph_js = _extract_graph_js()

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
            "  nodes: GN.nodes.map(function(n){ return { k: n.k, deg: n.deg }; }),\n"
            "  edges: GN.edges,\n"
            "  NB: GN.NB\n"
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

    def test_load_graph_is_strictly_es5(self):
        for pattern, label in [
            (r"\bconst\b", "const"),
            (r"\blet\b", "let"),
            (r"=>", "arrow function"),
            (r"`", "template literal"),
            (r"\?\.", "optional chaining"),
            (r"\?\?", "nullish coalescing"),
            (r"\.startsWith\(", "String.prototype.startsWith"),
        ]:
            self.assertIsNone(
                re.search(pattern, self.load_graph_js),
                f"ES5 violation ({label}) found in loadGraph",
            )


if __name__ == "__main__":
    unittest.main()
