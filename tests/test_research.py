"""Offline checks for collection and research gates."""
import json
import os
import sys
import unittest
from pathlib import Path
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "scripts"))
import collect
from score_cases import score_case


class ResearchTests(unittest.TestCase):
    def setUp(self):
        self.case = json.loads((ROOT / "assets/example-verified.json").read_text(encoding="utf8"))
        self.a, self.b, self.mapping, self.baseline, self.log = self.case["evidence"]

    def state(self):
        return score_case(self.case)["research_state"]

    def test_control_at_threshold(self):
        result = score_case(self.case)
        self.assertEqual(result["scores"]["opportunity"]["priority_score"], 70)
        self.assertEqual(result["research_state"], "research_candidate")

    def test_shared_root(self):
        self.b["root_source_id"] = self.a["root_source_id"]
        self.assertEqual(self.state(), "needs_verification")

    def test_duplicate_locator(self):
        self.b["locator"] = self.a["locator"]
        self.assertEqual(self.state(), "needs_verification")

    def test_direct_record_proves_its_own_claim(self):
        self.a["direct_record"] = True
        self.case["gate_evidence"]["fact_status"] = ["A"]
        self.case["assessments"]["credibility"]["corroboration"].update(value=3, evidence_refs=["A"])
        self.assertEqual(self.state(), "research_candidate")

    def test_unknown_independence(self):
        self.b["independence_group_id"] = None
        self.assertEqual(self.state(), "needs_verification")

    def test_excerpt_only(self):
        self.a["access"] = "snippet"
        self.assertEqual(self.state(), "needs_verification")

    def test_log_is_not_a_source(self):
        self.case["gate_evidence"]["mapping_verified"] = ["L"]
        self.assertEqual(self.state(), "needs_verification")

    def test_one_comment_cannot_prove_all(self):
        self.case["gate_evidence"] = dict.fromkeys(self.case["gates"], ["A"])
        self.assertEqual(self.state(), "needs_verification")

    def test_late_forecast(self):
        self.baseline["published_at"] = "2026-09-02T12:00:00+08:00"
        self.assertEqual(self.state(), "watchlist")

    def test_proxy(self):
        self.baseline["baseline_type"] = "guidance"
        self.assertEqual(self.state(), "watchlist")

    def test_unit_mismatch(self):
        self.baseline["metric_key"] += "USD"
        self.assertEqual(self.state(), "watchlist")

    def test_future(self):
        self.baseline["first_seen_at"] = "2026-11-01T00:00:00Z"
        with self.assertRaises(ValueError):
            self.state()

    def test_conflict(self):
        self.case["gates"]["material_contradiction_unresolved"] = True
        self.assertEqual(self.state(), "conflicted")

    def test_exclusions_and_duplicate_hints(self):
        rows = [self.a, dict(self.a, id="copy"), dict(self.b, access="index"),
                dict(self.mapping, first_seen_at=None), dict(self.baseline, available_at="2026-11-01T00:00:00Z")]
        result = collect.inbox(rows, self.case["as_of"])
        self.assertEqual(result["text_matches_to_review"], [["A", "copy"]])
        self.assertEqual(len(result["excluded"]), 3)
        self.assertEqual(len(result["evidence"]), 2)

    def test_plan_aliases_and_dates(self):
        queries = collect.plan("X", ["Y", "X"], "supply", "HK", self.case["as_of"])["queries"]
        self.assertEqual(len(queries), 12)
        self.assertTrue(all("hkexnews.hk" in q["query"] for q in queries if q["lane"] == "mapping"))
        self.assertEqual(sum(bool(q["published_before_exclusive"]) for q in queries), 2)

    def test_filing_index_is_only_a_lead(self):
        response = {"cik": "0000000001", "name": "Demo", "filings": {"recent": {
            "accessionNumber": ["0000000001-26-000001"], "form": ["8-K"], "filingDate": ["2025-01-01"]}}}
        with patch.dict(os.environ, SEC_USER_AGENT="Fixture test@example.invalid"), patch.object(
                collect, "download", return_value=json.dumps(response).encode()):
            item = collect.filings("1", 1)[0]
        self.assertEqual(item["access"], "index")
        self.assertIn("/data/1/000000000126000001/", item["locator"])

    def test_reject_mismatched_registry_record(self):
        with patch.object(collect, "download", return_value=b'{"protocolSection": {"identificationModule":{"nctId":"NCT99999999"}, "statusModule":{}}}'):
            with self.assertRaisesRegex(ValueError, "ID mismatch"):
                collect.registry("NCT00000001")
