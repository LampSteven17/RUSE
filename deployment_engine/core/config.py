"""Deployment configuration loading and validation."""

from __future__ import annotations

import os
import re
from dataclasses import dataclass, field
from pathlib import Path

import yaml


@dataclass
class DeploymentConfig:
    """Parsed deployment configuration from config.yaml."""

    deployment_name: str
    deployment_type: str = "decoy"  # "decoy", "probe", "rampart", or "ghosts"
    purpose: str = ""
    target: str | None = None
    capture_interface: str = "eno2"
    flavor_capacity: dict[str, int] = field(default_factory=dict)
    deployments: list[dict] = field(default_factory=list)
    behavior_source: str | None = None
    behavior_configs: list[str] | str | None = None  # "all", list of filenames, or None
    enterprise: dict | None = None
    emulate: dict | None = None
    ghosts: dict | None = None
    gpu_tier: str | None = None  # "v100" | "rtx" | "rtx-a" — decoy feedback only
    probe_workflow: str | None = None  # explicit null means the idle reference
    probe_service: str | None = None  # explicit background-only Probe variant
    baseline_direction: str | None = None
    model_preset: str | None = None
    llm_comparison: bool = False
    no_schedule: bool = False
    single_schedule: bool = False
    requested_model: str | None = None
    comparison_hardware: str | None = None
    method: str | None = None
    phase_score_only: dict | None = None

    @classmethod
    def load(cls, config_path: Path) -> DeploymentConfig:
        """Load and parse a config.yaml file."""
        with open(config_path) as f:
            raw = yaml.safe_load(f)

        if not isinstance(raw, dict):
            raise ValueError(f"deployment config must be a mapping: {config_path}")
        missing = [field for field in ("purpose", "target") if field not in raw]
        if missing:
            raise ValueError(
                f"deployment config missing required field(s): {', '.join(missing)}"
            )
        purpose = raw["purpose"]
        if purpose not in {"control", "feedback", "other"}:
            raise ValueError(
                "deployment config purpose must be control, feedback, or other"
            )
        target = raw["target"]
        if target is not None and (
            not isinstance(target, str)
            or re.fullmatch(r"[a-z0-9][a-z0-9._-]*", target) is None
        ):
            raise ValueError("deployment config target must be an identifier or null")
        if purpose == "feedback" and target is None:
            raise ValueError("feedback deployment config target must not be null")
        capture_interface = raw.get("capture_interface", "eno2")
        if "baseline_direction" in raw or "model_preset" in raw:
            if (raw.get("baseline_direction") not in {"human", "not-human"}
                    or raw.get("model_preset") not in {"colfix_v12.5.0", "ctrlfix_v12.5.1"}
                    or raw.get("type", "decoy") != "decoy"
                    or purpose != "control" or target is not None):
                raise ValueError("Baseline requires direction, model preset, Decoy control purpose and null target")
        if raw.get("llm_comparison"):
            from .plan import LLM_COMPARISON_CPU_MODELS, LLM_COMPARISON_MODELS
            hardware = raw.get("comparison_hardware")
            expected_flavor = (
                "v100-1gpu.14vcpu.28g" if hardware == "gpu" else "v1.14vcpu.28g"
            )
            if (raw.get("baseline_direction") != "human"
                    or raw.get("gpu_tier") != ("v100" if hardware == "gpu" else "cpu")
                    or hardware not in {"gpu", "cpu"}
                    or raw.get("requested_model") not in (
                        LLM_COMPARISON_MODELS if hardware == "gpu" else LLM_COMPARISON_CPU_MODELS
                    )
                    or raw.get("deployments") not in (
                        [{"behavior": "browseruse-gpu", "flavor": expected_flavor, "count": 1}],
                        [{"behavior": "smolagents-gpu", "flavor": expected_flavor, "count": 1}],
                    )):
                raise ValueError("LLM comparison requires one canonical BrowserUse/SmolAgents plan and the approved model/hardware lineup")
        elif "requested_model" in raw:
            raise ValueError("requested_model is only valid for an LLM comparison")
        if "method" in raw:
            from .feedback import FeedbackSourceError, canonical_decoy_feedback_deployments
            from .plan import COMPARATOR_METHODS, validate_comparator_method_source_path
            if (raw["method"] not in COMPARATOR_METHODS
                    or raw.get("baseline_direction") != "human"
                    or raw.get("model_preset") != "ctrlfix_v12.5.1"
                    or raw.get("type", "decoy") != "decoy"
                    or purpose != "control" or target is not None
                    or raw.get("gpu_tier") != "v100"
                    or raw.get("llm_comparison") or raw.get("no_schedule")
                    or raw.get("single_schedule")
                    or raw.get("deployments")
                    != list(canonical_decoy_feedback_deployments("v100"))):
                raise ValueError("method requires the fixed human ctrlfix Decoy control comparator")
            try:
                validate_comparator_method_source_path(raw["method"], raw.get("behavior_source"))
            except (FeedbackSourceError, TypeError, ValueError, OSError) as exc:
                raise ValueError("method comparator has an invalid immutable source") from exc
        if "phase_score_only" in raw:
            from .feedback import canonical_decoy_feedback_deployments
            score_only = raw["phase_score_only"]
            if (
                not isinstance(score_only, dict)
                or set(score_only) != {"method", "seed", "source"}
                or score_only.get("method") not in {"random", "bayes", "rl"}
                or not isinstance(score_only.get("seed"), int)
                or isinstance(score_only.get("seed"), bool)
                or score_only["seed"] < 0
                or not isinstance(score_only.get("source"), str)
                or not Path(score_only["source"]).is_absolute()
                or raw.get("method") is not None
                or raw.get("baseline_direction") != "human"
                or raw.get("model_preset") != "ctrlfix_v12.5.1"
                or raw.get("type", "decoy") != "decoy"
                or purpose != "control" or target is not None
                or raw.get("gpu_tier") != "v100"
                or raw.get("llm_comparison") or raw.get("no_schedule")
                or raw.get("single_schedule")
                or raw.get("deployments")
                != list(canonical_decoy_feedback_deployments("v100"))
            ):
                raise ValueError(
                    "phase_score_only requires one fixed human ctrlfix Decoy control fleet"
                )
        if "no_schedule" in raw and not isinstance(raw["no_schedule"], bool):
            raise ValueError("no_schedule must be a boolean")
        if raw.get("no_schedule") and not raw.get("llm_comparison"):
            raise ValueError("no_schedule is only valid for an LLM comparison")
        if "single_schedule" in raw and not isinstance(raw["single_schedule"], bool):
            raise ValueError("single_schedule must be a boolean")
        if raw.get("single_schedule") and (
            raw.get("no_schedule")
            or raw.get("baseline_direction") not in {"human", "not-human"}
            or raw.get("model_preset") not in {"colfix_v12.5.0", "ctrlfix_v12.5.1"}
            or raw.get("type", "decoy") != "decoy"
            or purpose != "control" or target is not None
        ):
            raise ValueError("single_schedule is only valid for a scheduled Baseline")
        if not isinstance(capture_interface, str) or not capture_interface:
            raise ValueError("deployment config capture_interface must be non-empty")
        if raw.get("type") == "probe":
            from decoys.phase_workflow.probes import PROBE_RESOURCES, PROBE_SUPS
            if "probe_workflow" not in raw or raw["probe_workflow"] not in (*PROBE_RESOURCES, None):
                raise ValueError("probe_workflow must be an explicit canonical workflow or null (idle)")
            if purpose != "other" or target is not None:
                raise ValueError("probes require purpose: other and target: null")
            if (raw.get("deployments") not in [
                    [{"behavior": sup, "flavor": "v1.14vcpu.28g", "count": 1}]
                    for sup in PROBE_SUPS] or raw.get("gpu_tier")):
                raise ValueError("each probe requires exactly one Scripted or MCHP CPU VM and no GPU tier")
            if raw["probe_workflow"] is None and raw.get("behavior_source") is not None:
                raise ValueError("idle probes must not have a behavior_source")
            if "probe_service" in raw:
                if (raw["probe_service"] not in {"ntp", "firmware", "motd"}
                        or raw["probe_workflow"] is not None
                        or raw["deployments"][0]["behavior"] != "scripted-cpu"):
                    raise ValueError("background probes require ntp/firmware/motd, null workflow and Scripted CPU environment")
        elif "probe_workflow" in raw or "probe_service" in raw:
            raise ValueError("probe_workflow requires type: probe")

        return cls(
            deployment_name=raw.get("deployment_name", config_path.parent.name),
            deployment_type=raw.get("type", "decoy"),
            purpose=purpose,
            target=target,
            capture_interface=capture_interface,
            flavor_capacity=raw.get("flavor_capacity", {}),
            deployments=raw.get("deployments", []),
            behavior_source=raw.get("behavior_source"),
            behavior_configs=raw.get("behavior_configs"),
            enterprise=raw.get("enterprise"),
            emulate=raw.get("emulate"),
            ghosts=raw.get("ghosts"),
            gpu_tier=raw.get("gpu_tier"),
            probe_workflow=raw.get("probe_workflow"),
            probe_service=raw.get("probe_service"),
            baseline_direction=raw.get("baseline_direction"),
            model_preset=raw.get("model_preset"),
            llm_comparison=raw.get("llm_comparison", False),
            no_schedule=raw.get("no_schedule", False),
            single_schedule=raw.get("single_schedule", False),
            requested_model=raw.get("requested_model"),
            comparison_hardware=raw.get("comparison_hardware"),
            method=raw.get("method"),
            phase_score_only=raw.get("phase_score_only"),
        )

    def vm_count(self) -> int:
        return sum(d.get("count", 1) for d in self.deployments)

    def has_behavior_configs(self) -> bool:
        return self.behavior_source is not None

    def is_rampart(self) -> bool:
        return self.deployment_type == "rampart"

    def is_ghosts(self) -> bool:
        return self.deployment_type == "ghosts"

    def is_probe(self) -> bool:
        return self.deployment_type == "probe"


    def count_brains(self) -> dict[str, int]:
        """Count VMs by brain category. Returns {C, M, B, S, total}."""
        counts = {"C": 0, "M": 0, "B": 0, "S": 0, "total": 0}
        for d in self.deployments:
            b = d["behavior"]
            count = d.get("count", 1)
            counts["total"] += count
            if b.startswith("C"):
                counts["C"] += count
            elif b.startswith("M"):
                counts["M"] += count
            elif b.startswith("B"):
                counts["B"] += count
            elif b.startswith("S"):
                counts["S"] += count
        return counts

    def brain_summary(self) -> str:
        """Human-readable brain count string like '3c 1m 4b 4s'."""
        c = self.count_brains()
        parts = []
        if c["C"]:
            parts.append(f"{c['C']}c")
        if c["M"]:
            parts.append(f"{c['M']}m")
        if c["B"]:
            parts.append(f"{c['B']}b")
        if c["S"]:
            parts.append(f"{c['S']}s")
        return f"{c['total']} ({' '.join(parts)})" if parts else str(c["total"])

    # --- Enterprise helpers ---

    def enterprise_workflow_dir(self) -> Path:
        if not self.enterprise:
            raise ValueError("Not an enterprise config")
        return Path(os.path.expanduser(self.enterprise.get("workflow_dir", "~/uva-cs-workflow")))

    def enterprise_cloud_config(self) -> str:
        return (self.enterprise or {}).get("cloud_config", "")

    def enterprise_config_file(self) -> str:
        return (self.enterprise or {}).get("enterprise_config", "")

    def enterprise_user_roles(self) -> str:
        return (self.enterprise or {}).get("user_roles", "")

    def emulate_seed(self) -> int:
        return (self.emulate or {}).get("seed", 42)

    def emulate_duration_days(self) -> int:
        return (self.emulate or {}).get("duration_days", 7)

    # --- GHOSTS helpers ---

    def ghosts_api_flavor(self) -> str:
        return (self.ghosts or {}).get("api_flavor", "v1.14vcpu.28g")

    def ghosts_client_flavor(self) -> str:
        return (self.ghosts or {}).get("client_flavor", "v1.14vcpu.28g")

    def ghosts_client_count(self) -> int:
        return (self.ghosts or {}).get("client_count", 5)

    def ghosts_repo(self) -> str:
        return (self.ghosts or {}).get("ghosts_repo", "https://github.com/cmu-sei/GHOSTS.git")

    def ghosts_branch(self) -> str:
        return (self.ghosts or {}).get("ghosts_branch", "master")
