"""Check the published W6 comparisons without access to the private traces."""
from collections import Counter
import json
from pathlib import Path
from statistics import median
import unittest


ROOT = Path(__file__).resolve().parents[1] / "evidence"


class W6EvidenceTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.first = json.loads((ROOT / "w6-4gpu-20261205/summary.json").read_bytes())
        cls.followup = json.loads((ROOT / "w6-followup-20261205/summary.json").read_bytes())

    def test_measurement_windows(self):
        first, last = self.first["measured"], self.followup
        self.assertEqual(first["replays"] + last["formal_replays"], 101)
        counts = Counter(first["outcomes"]) + Counter(last["outcomes"])
        self.assertEqual(counts.total(), first["attempts"] + last["attempts"])
        self.assertEqual(counts.total(), 250618)
        self.assertEqual(counts, {"complete": 242090, "incomplete_stream": 179, "http_429": 1046, "timeout": 7303})

    def test_h2_endpoint_selection_and_goodput(self):
        totals, deltas = Counter(), []
        for pair in self.first["h2"]["pairs"]:
            a, b = pair["routing"]["queue"], pair["routing"]["slo"]
            self.assertEqual(sum(a["endpoint_counts"].values()), sum(b["endpoint_counts"].values()))
            totals.update(a["endpoint_counts"])
            deltas.append((b["on_slo"] - a["on_slo"]) / 36)
        self.assertEqual(totals, {"gpu-0": 3208, "gpu-1": 358})
        self.assertAlmostEqual(median(deltas), self.first["h2"]["paired_effect"]["goodput_rps"]["median"])

    def test_h4_all_attempts_in_denominators(self):
        gains, refusals = [], []
        for pair in self.first["h4"]["pairs"]:
            a, b = pair["by_priority"]["accept"], pair["by_priority"]["reject"]
            for priority in ("online-high", "batch-low"):
                self.assertEqual(a[priority]["attempts"], b[priority]["attempts"])
                for arm in (a, b):
                    self.assertEqual(sum(arm[priority]["outcomes"].values()), arm[priority]["attempts"])
            gains.append(100 * (b["online-high"]["on_slo"] - a["online-high"]["on_slo"]) / a["online-high"]["attempts"])
            refusals.append(100 * b["batch-low"]["outcomes"]["http_429"] / b["batch-low"]["attempts"])
        self.assertAlmostEqual(median(gains), self.first["h4"]["paired_effect"]["online_slo_pct"]["median"])
        self.assertAlmostEqual(median(refusals), self.first["h4"]["paired_effect"]["batch_reject_pct"]["median"])

    def test_fault_window_excludes_healthy_intervals(self):
        rates = []
        for pair in self.followup["suites"]["fault"].values():
            a, b = (pair[arm]["degraded_window"] for arm in ("control", "injected"))
            self.assertEqual(a["attempts"], b["attempts"])
            self.assertEqual(a["on_slo"], a["attempts"])
            self.assertLess(b["attempts"], pair["injected"]["attempts"])
            rates.append(100 * b["on_slo"] / b["attempts"])
        self.assertEqual(round(median(rates), 2), 54.24)
