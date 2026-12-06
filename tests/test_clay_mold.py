from __future__ import annotations

import copy
import json
import sys
import tempfile
import threading
import unittest
import urllib.request
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from clay_mold.core import (  # noqa: E402
    canonical_placement,
    load_json,
    material_desk,
    offcut_from_order,
    reclaim_worktree_handoff,
    run_reclaim,
    run_reclaim_process_choice,
    run_reclaim_scenarios,
    run_session_plan,
    validate_intake,
    verify_package,
    evaluate_order,
)
from clay_mold.render import write_artifact, write_reclaim_artifact  # noqa: E402
from clay_mold.cli import make_handler  # noqa: E402
from http.server import ThreadingHTTPServer  # noqa: E402


class ClayMoldExerciseTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        cls.package_path = ROOT / "examples" / "package.json"
        cls.pkg = load_json(cls.package_path)
        cls.base_dir = cls.package_path.parent

    def test_chain_and_all_present_fingerprints_verify(self) -> None:
        report = verify_package(self.pkg, self.base_dir)
        self.assertTrue(report["fingerprints_ok"])
        # The one missing independent original is an expected, localized block.
        self.assertFalse(report["complete"])
        self.assertEqual(report["blocked_drawing_ids"], ["D-STANDALONE-01"])
        chain_errors = [c for c in report["checks"] if c["code"].startswith("CHAIN") and c["severity"] == "error"]
        self.assertEqual(chain_errors, [])

    def test_material_desk_reports_usable_layers_and_remake_regions(self) -> None:
        desk = material_desk(self.pkg, self.base_dir)
        usable = {(layer["build_id"], layer["layer_id"]): layer["usable"]
                  for layer in desk["usable_layers"]}
        self.assertTrue(usable[("BUILD-NORMAL-LEGAL", "L-TOP")])
        self.assertTrue(usable[("BUILD-A-INSET", "L-A-INSERT")])
        self.assertFalse(usable[("BUILD-MISSING-DEP", "L-IND")])
        regions = {(region["source"], region["build_id"], region["block_id"])
                   for region in desk["reworkable_regions"]}
        self.assertIn(("build_author_redo", "BUILD-A-INSET", "BLK-A-PATTERN"), regions)
        self.assertIn(("approved_revision", "BUILD-A-INSET", "BLK-A-PATTERN"), regions)
        self.assertEqual(desk["protected_old_finished"][0]["id"], "OLD-FIN-LOCKED-01")

    def test_same_named_real_versions_are_different_builds(self) -> None:
        self.assertEqual(canonical_placement(self.pkg, "D-TOP-LEGAL"),
                         ([2, 0], "BUILD-NORMAL-LEGAL"))
        self.assertEqual(canonical_placement(self.pkg, "D-TOP-ALT"),
                         ([0, 0], "BUILD-TOP-ALT"))

    def test_legal_normal_order_aligns_notch_to_two_cell_flange(self) -> None:
        result = evaluate_order(self.pkg, "ORD-NORMAL", base_dir=self.base_dir)
        self.assertEqual(result["status"], "ready",
                         json.dumps(result["checks"], ensure_ascii=False, indent=2))
        alignment = result["alignment"][0]
        self.assertTrue(alignment["ok"])
        self.assertEqual(alignment["expected_rect"], [2, 0, 2, 1])
        self.assertEqual(alignment["actual_rect"], [2, 0, 2, 1])
        self.assertEqual(result["material_usage_mm3"], 56800.0)
        self.assertTrue(any(c["code"] == "MOLD_HEAD_READY" for c in result["checks"]))

    def test_swapping_real_but_other_version_is_blocked_with_reasons(self) -> None:
        result = evaluate_order(
            self.pkg, "ORD-NORMAL",
            overrides={"surface_drawing_id": "D-TOP-ALT"},
            base_dir=self.base_dir,
        )
        self.assertEqual(result["status"], "blocked")
        codes = {c["code"] for c in result["checks"] if c["severity"] == "error"}
        self.assertIn("SURFACE_VERSION_NOT_REGISTERED_FOR_BUILD", codes)
        self.assertIn("FEATURE_ALIGNMENT_MISMATCH", codes)
        self.assertIn("OVERLAP_AUTHOR_NOT_AUTHORIZED", codes)
        alignment = result["alignment"][0]
        self.assertEqual(alignment["actual_rect"], [0, 0, 2, 1])
        self.assertEqual(alignment["expected_rect"], [2, 0, 2, 1])

    def test_thin_head_blocks_even_though_clay_is_ready(self) -> None:
        result = evaluate_order(
            self.pkg, "ORD-NORMAL",
            overrides={"mold_head_id": "HEAD-THIN-8"},
            base_dir=self.base_dir,
        )
        self.assertEqual(result["status"], "blocked")
        codes = {c["code"] for c in result["checks"] if c["severity"] == "error"}
        self.assertIn("MOLD_HEAD_THICKNESS_BELOW_REQUIRED", codes)
        self.assertTrue(any(c["code"] == "CLAY_MATERIAL_READY" for c in result["checks"]))
        self.assertFalse(any(c["code"].startswith("CLAY_") and c["severity"] == "error"
                             for c in result["checks"]))

    def test_missing_independent_drawing_only_blocks_its_order(self) -> None:
        missing = evaluate_order(self.pkg, "ORD-MISSING", base_dir=self.base_dir)
        self.assertEqual(missing["status"], "blocked")
        self.assertIn("ORIGINAL_NOT_RECEIVED",
                      {c["code"] for c in missing["checks"] if c["severity"] == "error"})

        normal = evaluate_order(self.pkg, "ORD-NORMAL", base_dir=self.base_dir)
        self.assertEqual(normal["status"], "ready")
        a = evaluate_order(self.pkg, "ORD-A", base_dir=self.base_dir)
        self.assertEqual(a["status"], "ready")
        b = evaluate_order(self.pkg, "ORD-B", base_dir=self.base_dir)
        self.assertEqual(b["status"], "ready")

    def test_modular_inset_revises_only_pattern_block_and_keeps_slot_free(self) -> None:
        session = run_session_plan(self.pkg, "modular_inset", base_dir=self.base_dir)
        result = session["chosen_result"]
        self.assertEqual(result["status"], "ready")
        self.assertEqual(result["rework"]["changed_block_ids"], ["BLK-A-PATTERN"])
        self.assertIn("A-INSERT-FRAME", result["rework"]["reusable_block_ids"])
        self.assertIn("A-BASE-BODY", result["rework"]["reusable_block_ids"])
        self.assertEqual(result["rework"]["incremental_clay_mm3"], 1600.0)
        self.assertIsNone(session["whole_slot_after"]["used_by"])

        with tempfile.TemporaryDirectory() as tmp:
            paths = write_artifact(result, tmp, "a-inset")
            html = paths["html"].read_text(encoding="utf-8")
            self.assertIn("回字纹", html)
            self.assertTrue(paths["svg"].read_text(encoding="utf-8").startswith("<svg"))

    def test_stacked_whole_uses_only_slot_and_delivers_b(self) -> None:
        session = run_session_plan(self.pkg, "stacked_whole", base_dir=self.base_dir)
        b = session["chosen_result"]
        a = session["revision_result"]
        self.assertEqual(b["status"], "ready")
        self.assertEqual(session["whole_slot_after"]["used_by"], "ORD-B")
        self.assertEqual(b["slot"]["reserved_for"], "ORD-B")
        self.assertEqual(a["rework"]["changed_block_ids"], ["BLK-A-PATTERN"])
        self.assertIn("A-BASE-BODY", a["rework"]["reusable_block_ids"])
        self.assertIn("A-INSERT-FRAME", a["rework"]["reusable_block_ids"])

        with tempfile.TemporaryDirectory() as tmp:
            paths = write_artifact(b, tmp, "b-whole")
            html = paths["html"].read_text(encoding="utf-8")
            self.assertIn("ORD-B", html)
            self.assertIn("SLOT-WHOLE-01", html)
            self.assertIn("锁定外缘", html)

    def test_intake_sample_and_invalid_tool(self) -> None:
        payload = load_json(ROOT / "examples" / "new-customer.json")
        receipt = validate_intake(payload)
        self.assertTrue(receipt["accepted"], json.dumps(receipt["checks"], ensure_ascii=False, indent=2))
        self.assertEqual(receipt["material_usage_mm3"], 42400.0)

        bad = copy.deepcopy(payload)
        bad["intake_id"] = "NEW-CUST-BAD-HEAD"
        bad["tool"]["rated_blank_thickness_mm"] = 8
        bad_receipt = validate_intake(bad)
        self.assertFalse(bad_receipt["accepted"])
        self.assertIn("INTAKE_TOOL_THICKNESS_INSUFFICIENT",
                      {c["code"] for c in bad_receipt["checks"] if c["severity"] == "error"})

    def test_reclaim_offcut_lands_on_flange_and_excludes_product(self) -> None:
        offcut = offcut_from_order(self.pkg, "ORD-NORMAL", base_dir=self.base_dir)
        # The only true offcut is the two-cell notch the surface flange lands on.
        self.assertEqual(offcut["drawing_ids"], ["D-TOP-LEGAL"])
        cells = sorted(c for o in offcut["offcuts"] for c in o["cells"])
        self.assertEqual(cells, [(2, 0), (3, 0)])
        self.assertEqual(offcut["offcut_mm3"], 800.0)
        # Product usage (56,800) is not the offcut; both must be reported separately.
        self.assertEqual(offcut["product_usage_mm3"], 56800.0)

    def test_reclaim_usage_scope_distinguishes_lookalike_bags(self) -> None:
        result = run_reclaim(self.pkg, base_dir=self.base_dir)
        verdict = {b["bag_id"]: b for b in result["bags"]}
        # Two look-alike cleaned bags: general goes to the kiln batch; replica-only
        # is held on the usage constraint and continues the morning pure bucket.
        self.assertEqual(verdict["BAG-TOPNOTCH-LEGAL"]["bucket_route"],
                         "KILN-NEXT-01-GENERAL-BATCH")
        self.assertEqual(verdict["BAG-STANDALONE-01"]["usage_scope"], "replica_only")
        self.assertEqual(verdict["BAG-STANDALONE-01"]["continue_supply_to"],
                         "BUCKET-REPLICA-MORNING")
        self.assertNotEqual(verdict["BAG-STANDALONE-01"]["bucket_route"],
                            "KILN-NEXT-01-GENERAL-BATCH")
        self.assertTrue(result["blended_bucket"]["produced"])

    def test_reclaim_wash_state_alone_changes_reclaimable_volume(self) -> None:
        scenarios = run_reclaim_scenarios(self.pkg, base_dir=self.base_dir)
        # Changing only the wash state of one already-legal bag: the bucket may still
        # form, but the actual re-claimable quantity drops because the bag is held.
        self.assertTrue(scenarios["wash_produced"])
        self.assertEqual(scenarios["base"]["reclaimable_mm3"], 1600.0)
        self.assertEqual(scenarios["wash_reclaimable_mm3"], 800.0)
        self.assertEqual(scenarios["wash_swap"]["next_kiln_volume_mm3"], 0.0)
        held = scenarios["wash_swap"]["held_bags"]
        self.assertIn("BAG-TOPNOTCH-LEGAL", held)

    def test_reclaim_source_usage_swap_keeps_sensitive_bag_separate_or_releases(self) -> None:
        scenarios = run_reclaim_scenarios(self.pkg, base_dir=self.base_dir)
        # Re-registering the source drawing as general lets the bag into the general
        # batch; total reclaimable is conserved but the next-kiln volume increases.
        self.assertTrue(scenarios["scope_produced"])
        self.assertEqual(scenarios["base"]["next_kiln_volume_mm3"], 800.0)
        self.assertEqual(scenarios["scope_swap"]["next_kiln_volume_mm3"], 1600.0)
        self.assertEqual(scenarios["scope_swap"]["reclaimable_mm3"], 1600.0)

    def test_reclaim_unwashed_bag_goes_to_hold_pending_one_washer(self) -> None:
        result = run_reclaim(self.pkg, base_dir=self.base_dir)
        late = next(b for b in result["bags"] if b["bag_id"] == "BAG-LATE-REV")
        self.assertFalse(late["must_keep"])
        self.assertTrue(late["needs_wash"])
        self.assertIn("清洗程度不足", ";".join(late["hold_reasons"]))
        self.assertIn("BAG-LATE-REV", {b["bag_id"] for b in result["held_verdicts"]})

    def test_reclaim_process_choice_keeps_morning_bucket_supplied_and_late_cannot_claim(self) -> None:
        choice = run_reclaim_process_choice(self.pkg, base_dir=self.base_dir)
        self.assertTrue(choice["bucket_must_continue"])
        self.assertIn("BAG-STANDALONE-01", choice["bucket_suppliers"])
        # Usage-restricted and wash-pending holds are reported separately.
        self.assertEqual(choice["usage_restricted_bags"], ["BAG-STANDALONE-01"])
        self.assertEqual(choice["wash_pending_bags"], ["BAG-LATE-REV"])
        self.assertTrue(choice["both_processes_supply"])
        # The late revised-source bag is unwashed, so its existing bucket cannot re-claim yet.
        self.assertFalse(choice["late_reclaimable"])
        self.assertIsNone(choice["late_bucket"])
        self.assertIn("未清洗", choice["late_status"])

    def test_worktree_handoff_reports_product_offcut_and_usage_restricted(self) -> None:
        handoff = reclaim_worktree_handoff(self.pkg, "ORD-NORMAL", base_dir=self.base_dir)
        self.assertEqual(handoff["actual_offcut_mm3"], 800.0)
        self.assertEqual(handoff["reclaimable_mm3"], 800.0)
        retained = {b["block_id"] for b in handoff["product_blocks"] if b["retained_in_product"]}
        # The flange stays in the product; only the notch cells are cut away.
        self.assertIn("BASE-FLANGE", retained)
        self.assertNotIn("TOP-NOTCH", retained)
        restricted = {b["bag_id"] for b in handoff["usage_restricted"]}
        self.assertIn("BAG-STANDALONE-01", restricted)
        # The unwashed late bag is a wash block, not a usage restriction.
        self.assertIn("BAG-LATE-REV", {b["bag_id"] for b in handoff["wash_blocked"]})
        self.assertNotIn("BAG-LATE-REV", restricted)
        self.assertEqual({b["bag_id"] for b in handoff["reclaimable"]}, {"BAG-TOPNOTCH-LEGAL"})

    def test_reclaim_artifact_renders(self) -> None:
        result = run_reclaim(self.pkg, base_dir=self.base_dir)
        with tempfile.TemporaryDirectory() as tmp:
            paths = write_reclaim_artifact(result, tmp, "reclaim")
            html = paths["html"].read_text(encoding="utf-8")
            self.assertIn("回料", html)
            self.assertIn("BAG-STANDALONE-01", html)

    def test_local_intake_http_entry(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            handler = make_handler(self.package_path, Path(tmp))
            server = ThreadingHTTPServer(("127.0.0.1", 0), handler)
            thread = threading.Thread(target=server.serve_forever, daemon=True)
            thread.start()
            try:
                port = server.server_address[1]
                with urllib.request.urlopen(f"http://127.0.0.1:{port}/", timeout=5) as response:
                    self.assertEqual(response.status, 200)
                    self.assertIn("新客户层位与工具办理入口", response.read().decode("utf-8"))

                payload = load_json(ROOT / "examples" / "new-customer.json")
                data = json.dumps(payload, ensure_ascii=False).encode("utf-8")
                request = urllib.request.Request(
                    f"http://127.0.0.1:{port}/api/intake",
                    data=data, headers={"Content-Type": "application/json"}, method="POST",
                )
                with urllib.request.urlopen(request, timeout=5) as response:
                    body = json.loads(response.read().decode("utf-8"))
                self.assertTrue(body["ok"])
                self.assertTrue(body["receipt"]["accepted"])
                self.assertIsNotNone(body["artifact_url"])
            finally:
                server.shutdown()
                server.server_close()
                thread.join(timeout=2)


if __name__ == "__main__":
    unittest.main(verbosity=2)
