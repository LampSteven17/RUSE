"""Offline evidence-to-plan checks for PHASE score-only results."""

from __future__ import annotations

import json
from pathlib import Path
import tempfile
import unittest

from deployment_engine.core.phase_score_only import (
    PhaseScoreOnlyError,
    build_controls_v2_plans,
    resolve_score_only_source,
    select_score_only_winners,
)
from decoys.phase_workflow.loader import parse_workflow_plan


METHODS = ("random", "bayes", "rl")


def schedule(*, interval=None):
    return {
        "actions": [
            {"minute": 3, "workflow": "WebResearch", "resource_id": "wikipedia_compiler", "count": 2},
            {"minute": 4, "workflow": "VideoViewing", "resource_id": "video_hls_mux_bbb", "count": 1},
            {"minute": 9, "workflow": "FileDownload", "resource_id": "download_cloudflare_1m", "count": 3},
        ],
        "interval": interval,
    }


class PhaseScoreOnlyPlansTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)

    def make_run(self, name="20261201T195719Z-all-seed42-test", *, complete=True):
        path = self.root / name
        path.mkdir()
        config = {
            "version": "12.5.1", "seed": 42, "budget": 3023,
            "nominal_duration_minutes": {
                "WebResearch": 1, "VideoViewing": 5, "FileDownload": 1,
                "DocumentCreation": 5, "FileSyncUpload": 1, "NetworkShareAccess": 1,
            },
        }
        controls = json.loads(
            (Path(__file__).resolve().parents[1]
             / "contracts/phase-workflow-plan-v1/resource-profiles/controls-v2.json").read_text()
        )["resources"]
        config["public_catalog"] = {
            action["resource_id"]: controls[action["resource_id"]]
            for action in schedule()["actions"]
        }
        (path / "config.json").write_text(json.dumps(config))
        (path / "status.json").write_text(json.dumps({"status": "complete" if complete else "loading", "complete": complete}))
        for number, method in enumerate(METHODS):
            result = {
                "method": method, "seed": 42, "status": "complete", "budget": 3023,
                "counts": {"score_calls": 3023, "finite_evaluations": 3023},
                "best_score": 0.7 + number / 100,
                "best_schedule": schedule(),
                "nominal_duration_minutes": config["nominal_duration_minutes"],
            }
            (path / f"{method}.json").write_text(json.dumps(result))
            (path / f"{method}-best.json").write_text(json.dumps({"best_score": .99, "best_schedule": {}}))
        return path

    def test_all_keeps_each_method_winner_and_generates_four_valid_native_plans(self):
        source = self.make_run()
        winners = select_score_only_winners(source, "all")
        self.assertEqual(tuple(winners), METHODS)
        self.assertEqual(winners["random"].seed, 42)
        self.assertEqual(winners["bayes"].score, .71)
        rendered = build_controls_v2_plans(winners)
        self.assertEqual(set(rendered), set(METHODS))
        for method, plans in rendered.items():
            self.assertEqual(set(plans), {"scripted-cpu", "mchp-cpu", "browseruse-gpu", "smolagents-gpu"})
            for sup, document in plans.items():
                loaded = parse_workflow_plan(document, sup)
                self.assertEqual(loaded.resource_profile, "controls-v2")
                self.assertEqual(document["max_parallel"], 3)
                self.assertEqual([item["window_local"] for item in document["schedule"]], [[3, 4], [4, 5], [9, 10]])
                self.assertEqual(len(document["schedule"][0]["sequence"]), 2)
                if sup in {"browseruse-gpu", "smolagents-gpu"}:
                    self.assertTrue(all("instruction" in entry for window in document["schedule"] for entry in window["sequence"]))
                else:
                    self.assertTrue(all("instruction" not in entry for window in document["schedule"] for entry in window["sequence"]))
            self.assertNotIn("background_services", plans["scripted-cpu"])
            self.assertEqual(method, winners[method].method)

    def test_interval_maps_to_the_only_native_ntp_policy(self):
        source = self.make_run()
        result = json.loads((source / "random.json").read_text())
        result["best_schedule"] = schedule(interval=[60, 120])
        (source / "random.json").write_text(json.dumps(result))
        selected = resolve_score_only_source("random", source, root=self.root)
        plans = build_controls_v2_plans(select_score_only_winners(selected, "random"))
        self.assertEqual(
            plans["random"]["scripted-cpu"]["background_services"],
            {"enabled": True, "ntp": {"off_intervals_local": [[60, 120]]}},
        )

    def test_result_json_is_authoritative_never_best_checkpoint(self):
        source = self.make_run()
        winner = select_score_only_winners(source, "random")["random"]
        self.assertEqual(winner.score, .7)
        self.assertEqual(winner.schedule, schedule())

    def test_all_requires_complete_run_and_all_local_results(self):
        source = self.make_run(complete=False)
        with self.assertRaisesRegex(PhaseScoreOnlyError, "completed as a whole"):
            select_score_only_winners(source, "all")
        source = self.make_run(name="20261201T195720Z-all-seed42-test")
        (source / "bayes.json").unlink()
        with self.assertRaisesRegex(PhaseScoreOnlyError, "missing bayes result"):
            select_score_only_winners(source, "all")

    def test_rejects_incomplete_budget_and_invalid_source_schedule(self):
        source = self.make_run()
        result = json.loads((source / "random.json").read_text())
        result["counts"]["finite_evaluations"] = 3022
        (source / "random.json").write_text(json.dumps(result))
        with self.assertRaisesRegex(PhaseScoreOnlyError, "3023 submitted and finite"):
            select_score_only_winners(source, "random")
        result["counts"]["finite_evaluations"] = 3023
        result["best_schedule"]["actions"][1]["minute"] = 3
        result["best_schedule"]["actions"][1]["count"] = 10
        (source / "random.json").write_text(json.dumps(result))
        with self.assertRaisesRegex(PhaseScoreOnlyError, "ten-workflow capacity"):
            select_score_only_winners(source, "random")

    def test_default_discovery_uses_newest_and_never_falls_back(self):
        older = self.make_run("20261201T195719Z-all-seed42-old")
        newer = self.make_run("20261201T195720Z-all-seed42-new", complete=False)
        self.assertEqual(resolve_score_only_source("random", root=self.root), newer)
        newest = resolve_score_only_source("all", root=self.root)
        with self.assertRaisesRegex(PhaseScoreOnlyError, "completed as a whole"):
            select_score_only_winners(newest, "all")
        self.assertEqual(resolve_score_only_source("random", older, root=self.root), older)

    def test_finite_score_is_not_restricted_to_probability_range(self):
        source = self.make_run()
        result = json.loads((source / "random.json").read_text())
        result["best_score"] = 7.5
        (source / "random.json").write_text(json.dumps(result))
        self.assertEqual(select_score_only_winners(source, "random")["random"].score, 7.5)

    def test_numeric_booleans_and_resource_substitution_are_rejected(self):
        source = self.make_run()
        result = json.loads((source / "random.json").read_text())
        result["seed"] = True
        (source / "random.json").write_text(json.dumps(result))
        with self.assertRaises(PhaseScoreOnlyError):
            select_score_only_winners(source, "random")
        result["seed"] = 42
        result["counts"]["score_calls"] = True
        (source / "random.json").write_text(json.dumps(result))
        with self.assertRaises(PhaseScoreOnlyError):
            select_score_only_winners(source, "random")
        result["counts"]["score_calls"] = 3023
        result["budget"] = True
        (source / "random.json").write_text(json.dumps(result))
        with self.assertRaisesRegex(PhaseScoreOnlyError, "budget"):
            select_score_only_winners(source, "random")
        result["budget"] = 3023
        config = json.loads((source / "config.json").read_text())
        config["public_catalog"]["wikipedia_compiler"]["url"] = "https://example.test/substitute"
        (source / "config.json").write_text(json.dumps(config))
        (source / "random.json").write_text(json.dumps(result))
        with self.assertRaisesRegex(PhaseScoreOnlyError, "native controls-v2"):
            select_score_only_winners(source, "random")

    def test_individual_incomplete_status_names_the_failed_method(self):
        source = self.make_run()
        result = json.loads((source / "random.json").read_text())
        result["status"] = "running"
        (source / "random.json").write_text(json.dumps(result))
        with self.assertRaisesRegex(PhaseScoreOnlyError, "random: status='running'"):
            select_score_only_winners(source, "random")

    def test_nonlexical_producer_action_order_is_preserved(self):
        source = self.make_run()
        result = json.loads((source / "random.json").read_text())
        result["best_schedule"]["actions"] = [
            {"minute": 3, "workflow": "VideoViewing", "resource_id": "video_hls_mux_bbb", "count": 1},
            {"minute": 3, "workflow": "WebResearch", "resource_id": "wikipedia_compiler", "count": 2},
        ]
        config = json.loads((source / "config.json").read_text())
        config["public_catalog"] = {
            key: value for key, value in config["public_catalog"].items()
            if key in {"video_hls_mux_bbb", "wikipedia_compiler"}
        }
        (source / "config.json").write_text(json.dumps(config))
        (source / "random.json").write_text(json.dumps(result))
        plans = build_controls_v2_plans(select_score_only_winners(source, "random"))
        self.assertEqual(
            [entry["workflow"] for entry in plans["random"]["scripted-cpu"]["schedule"][0]["sequence"]],
            ["VideoViewing", "WebResearch", "WebResearch"],
        )

    def test_timestamp_tie_and_method_applicability_fail_but_pin_is_exact(self):
        first = self.make_run("20261201T195719Z-all-seed42-first")
        self.make_run("20261201T195719Z-all-seed42-second")
        with self.assertRaisesRegex(PhaseScoreOnlyError, "ambiguous newest"):
            resolve_score_only_source("all", root=self.root)
        self.assertEqual(resolve_score_only_source("all", first, root=self.root), first)
        specific = self.make_run("20261201T195720Z-random-seed42-only")
        with self.assertRaisesRegex(PhaseScoreOnlyError, "does not apply"):
            resolve_score_only_source("all", specific, root=self.root)


if __name__ == "__main__":
    unittest.main()
