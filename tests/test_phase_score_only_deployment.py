import json
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

from deployment_engine.core.config import DeploymentConfig
from deployment_engine.core.phase_score_only import WORKFLOWS
from deployment_engine.core.plan import (
    build_phase_score_only_plan, execute_plan, show_plan_and_confirm,
)
from deployment_engine.core.vm_naming import make_run_dep_id, make_vm_prefix
from deployment_engine.teardown import run_teardown


class PhaseScoreOnlyDeploymentTests(unittest.TestCase):
    def _plan(self, method: str, source: Path):
        with patch(
            "deployment_engine.core.phase_score_only.resolve_score_only_source",
            return_value=source,
        ):
            return build_phase_score_only_plan(method, source)

    def _source(self, root: Path, *, method: str = "all", seed: int = 72,
                timestamp: str = "20261201T010101Z") -> Path:
        source = root / f"{timestamp}-{method}-seed{seed}-fixture"
        source.mkdir()
        resources = json.loads(
            (Path(__file__).parents[1]
             / "contracts/phase-workflow-plan-v1/resource-profiles/controls-v2.json")
            .read_text(encoding="utf-8")
        )["resources"]
        selected = {}
        for resource_id, resource in resources.items():
            selected.setdefault(resource["workflow"], resource_id)
        durations = {workflow: 1 for workflow in WORKFLOWS}
        config = {
            "version": "12.5.1", "seed": seed, "budget": 3023,
            "nominal_duration_minutes": durations,
            "public_catalog": {resource_id: resources[resource_id]
                               for resource_id in selected.values()},
        }
        (source / "config.json").write_text(json.dumps(config), encoding="utf-8")
        (source / "status.json").write_text(
            json.dumps({"status": "complete", "complete": True}), encoding="utf-8"
        )
        actions = [
            {"minute": index, "workflow": workflow,
             "resource_id": selected[workflow], "count": 1}
            for index, workflow in enumerate(WORKFLOWS)
        ]
        for method in ("random", "bayes", "rl"):
            method_actions = [
                action for action in actions
                if method != "bayes" or action["workflow"] != "NetworkShareAccess"
            ]
            result = {
                "method": method, "seed": seed, "status": "complete", "budget": 3023,
                "counts": {"score_calls": 3023, "finite_evaluations": 3023},
                "best_score": 0.5, "nominal_duration_minutes": durations,
                "best_schedule": {
                    "actions": method_actions,
                    "interval": None if method == "bayes" else [100, 200],
                },
            }
            (source / f"{method}.json").write_text(json.dumps(result), encoding="utf-8")
        return source

    def test_unpinned_all_expands_individual_sources_in_method_order(self):
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            sources = {
                "random": self._source(root, method="random", seed=1114,
                                        timestamp="20261201T010101Z"),
                "bayes": self._source(root, method="bayes", seed=1114,
                                       timestamp="20261201T010102Z"),
                "rl": self._source(root, method="rl", seed=1115,
                                   timestamp="20261201T010103Z"),
            }

            with patch(
                "deployment_engine.core.phase_score_only.resolve_score_only_source",
                side_effect=lambda method, source=None: sources[method],
            ):
                batch = build_phase_score_only_plan("all")
                individual = {
                    method: build_phase_score_only_plan(method)[0]
                    for method in sources
                }

            self.assertEqual(
                [task["phase_score_only"]["method"] for task in batch],
                ["random", "bayes", "rl"],
            )
            self.assertEqual(
                [task["phase_score_only"]["seed"] for task in batch],
                [1114, 1114, 1115],
            )
            for task in batch:
                method = task["phase_score_only"]["method"]
                self.assertEqual(task["behavior_source"], sources[method])
                self.assertEqual(task["translated_plans"], individual[method]["translated_plans"])

    def test_unpinned_all_does_not_fall_back_to_older_combined_source(self):
        from deployment_engine.core.phase_score_only import PhaseScoreOnlyError

        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            self._source(root, seed=1114, timestamp="20261201T010101Z")
            newest = self._source(root, method="rl", seed=1115,
                                  timestamp="20261201T010103Z")
            result = json.loads((newest / "rl.json").read_text(encoding="utf-8"))
            result["status"] = "running"
            (newest / "rl.json").write_text(json.dumps(result), encoding="utf-8")

            from deployment_engine.core.phase_score_only import resolve_score_only_source
            with patch(
                "deployment_engine.core.phase_score_only.resolve_score_only_source",
                side_effect=lambda method, source=None: resolve_score_only_source(
                    method, source, root=root
                ),
            ), self.assertRaisesRegex(PhaseScoreOnlyError, "rl: status='running'"):
                build_phase_score_only_plan("all")

    def test_all_preview_is_write_free_and_confirmed_execution_pins_native_plans(self):
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            source = self._source(root)
            deploy_dir = root / "deployments"

            tasks = self._plan("all", source)

            self.assertEqual([task["config_name"] for task in tasks], [
                "decoy-phase-score-only-ctrlfix-v12-5-1-human-random",
                "decoy-phase-score-only-ctrlfix-v12-5-1-human-bayes",
                "decoy-phase-score-only-ctrlfix-v12-5-1-human-rl",
            ])
            self.assertEqual(
                sum(
                    deployment["count"]
                    for task in tasks for deployment in task["deployments"]
                ),
                12,
            )
            self.assertEqual([task["share_required"] for task in tasks], [True, False, True])
            self.assertFalse(deploy_dir.exists())
            for task in tasks:
                expected = [
                    (action["minute"], action["workflow"], action["resource_id"])
                    for action in json.loads(
                        (source / f"{task['phase_score_only']['method']}.json").read_text(
                            encoding="utf-8"
                        )
                    )["best_schedule"]["actions"]
                    for _ in range(action["count"])
                ]
                for document in task["translated_plans"].values():
                    actual = [
                        (window["window_local"][0] + entry["offset_minutes"],
                         entry["workflow"], entry["resource_id"])
                        for window in document["schedule"]
                        for entry in window["sequence"]
                    ]
                    self.assertEqual(actual, expected)
            with patch("deployment_engine.core.output.confirm", return_value=True), patch(
                "deployment_engine.core.output.info"
            ) as info:
                self.assertTrue(show_plan_and_confirm(tasks, "decoy"))
            rendered = "\n".join(str(call.args[0]) for call in info.call_args_list)
            self.assertIn(
                "Score-only total: 3 fleets, 12 SUPs + 2 selected-plan share sidecars = 14 VMs",
                rendered,
            )

            with patch("deployment_engine.decoy.spinup.run_decoy_spinup", return_value=0) as spinup:
                self.assertEqual(execute_plan(tasks, "decoy", None, deploy_dir), 0)

            self.assertEqual(spinup.call_count, 3)
            for task, call in zip(tasks, spinup.call_args_list):
                pinned = (deploy_dir / task["config_name"] / "phase-score-only-plans"
                          / source.name / "2026-12-01_0101Z")
                self.assertEqual(call.args[2], str(pinned))
                self.assertTrue(pinned.is_dir())
                config = DeploymentConfig.load(
                    deploy_dir / task["config_name"] / "config.yaml"
                )
                self.assertEqual(config.behavior_source, str(pinned))
                self.assertEqual(config.phase_score_only, {
                    "method": task["phase_score_only"]["method"],
                    "seed": 72,
                    "source": str(source),
                })

            with patch("deployment_engine.decoy.spinup.run_decoy_spinup", return_value=0):
                self.assertEqual(execute_plan(tasks, "decoy", None, deploy_dir), 0)

    def test_exact_dated_teardown_dispatches_only_the_selected_score_only_run(self):
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            source = self._source(root)
            deploy_dir = root / "deployments"
            task = self._plan("random", source)[0]
            with patch("deployment_engine.decoy.spinup.run_decoy_spinup", return_value=0):
                execute_plan([task], "decoy", None, deploy_dir)
            run_id = "2026-12-01_010101Z"
            (deploy_dir / task["config_name"] / "runs" / run_id).mkdir(parents=True)
            legacy_name = "decoy-baseline-ctrlfix-v12-5-1-human-method-random"
            legacy_dir = deploy_dir / legacy_name
            legacy_dir.mkdir()
            (legacy_dir / "config.yaml").write_text(
                json.dumps({
                    "deployment_name": legacy_name,
                    "purpose": "control",
                    "target": None,
                    "baseline_direction": "human",
                    "model_preset": "ctrlfix_v12.5.1",
                    "capture_interface": "eno2",
                    "behavior_source": (
                        "/home/ubuntu/PHASE/experiments/paper_schedule_comparator/global/"
                        "random-seed72-budget64-2026-09-27-attempt2/plans/2026-11-30_1453Z"
                    ),
                    "gpu_tier": "v100",
                    "deployments": task["deployments"],
                    "method": "random",
                }),
                encoding="utf-8",
            )
            (legacy_dir / "runs" / run_id).mkdir(parents=True)
            new_prefix = make_vm_prefix(make_run_dep_id(task["config_name"], run_id))
            legacy_prefix = make_vm_prefix(make_run_dep_id(legacy_name, run_id))
            self.assertNotEqual(new_prefix, legacy_prefix)
            self.assertNotEqual(f"{new_prefix}share-0", f"{legacy_prefix}share-0")

            with patch("deployment_engine.decoy.teardown.run_decoy_teardown", return_value=0) as teardown:
                self.assertEqual(run_teardown(f"{task['config_name']}-{run_id}", deploy_dir), 0)
                self.assertEqual(run_teardown(f"{legacy_name}-{run_id}", deploy_dir), 0)

            self.assertEqual(teardown.call_count, 2)
            self.assertEqual(
                [call.args[1] for call in teardown.call_args_list],
                [task["config_name"], legacy_name],
            )
            self.assertTrue(all(call.args[2] == run_id for call in teardown.call_args_list))

    def test_cli_does_not_prompt_or_execute_when_score_only_source_is_incomplete(self):
        from deployment_engine import __main__
        from deployment_engine.core.phase_score_only import PhaseScoreOnlyError

        with patch(
            "deployment_engine.core.plan.build_phase_score_only_plan",
            side_effect=PhaseScoreOnlyError("score-only all source must have completed as a whole"),
        ), patch("deployment_engine.core.plan.show_plan_and_confirm") as confirm, patch(
            "deployment_engine.core.plan.execute_plan"
        ) as execute:
            self.assertEqual(__main__._cmd_deploy([
                "--decoys", "--baseline", "--ctrlfix", "--human",
                "--phase-score-only", "all",
            ]), 1)

        confirm.assert_not_called()
        execute.assert_not_called()
