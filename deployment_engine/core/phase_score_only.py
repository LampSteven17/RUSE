"""Read completed PHASE score-only evidence and emit native Control plans.

This module deliberately consumes only a selected score-only run directory.
It never reads ``*-best.json`` checkpoints and never substitutes an older run
when the selected or newest run is incomplete.
"""

from __future__ import annotations

from collections import defaultdict
from dataclasses import dataclass
from datetime import datetime
import json
import math
from pathlib import Path
import re
from typing import Mapping


DEFAULT_SCORE_ONLY_ROOT = Path(
    "/data/axes-mirror/baselines_analysis/phase-score-only/v12.5.1"
)
METHODS = ("random", "bayes", "rl")
WORKFLOWS = (
    "WebResearch",
    "VideoViewing",
    "FileDownload",
    "DocumentCreation",
    "FileSyncUpload",
    "NetworkShareAccess",
)
CAPACITY = 10
SCHEDULE_BUDGET = 3023
TIMEZONE = "America/New_York"
SUP_PROFILES = {
    "scripted-cpu": "scripted-v1",
    "mchp-cpu": "mchp-v1",
    "browseruse-gpu": "browseruse-v1",
    "smolagents-gpu": "smolagents-v1",
}
_RUN_DIRECTORY = re.compile(r"^(?P<timestamp>\d{8}T\d{6}Z)-(?P<run_method>random|bayes|rl|all)-seed(?P<seed>\d+)-.+$")


class PhaseScoreOnlyError(ValueError):
    """The selected score-only evidence cannot produce a Control plan."""


@dataclass(frozen=True)
class ScoreOnlyWinner:
    """One completed method result and its validated native-source schedule."""

    source: Path
    method: str
    seed: int
    score: float
    schedule: dict
    durations: dict[str, int]


def _read_object(path: Path, label: str) -> dict:
    try:
        value = json.loads(path.read_text(encoding="utf-8"))
    except FileNotFoundError as exc:
        raise PhaseScoreOnlyError(f"missing {label}: {path}") from exc
    except (OSError, json.JSONDecodeError) as exc:
        raise PhaseScoreOnlyError(f"invalid {label}: {path}: {exc}") from exc
    if not isinstance(value, dict):
        raise PhaseScoreOnlyError(f"{label} must be a JSON object: {path}")
    return value


def _is_int(value: object) -> bool:
    return type(value) is int


def _methods(method: str) -> tuple[str, ...]:
    if method == "all":
        return METHODS
    if method in METHODS:
        return (method,)
    raise PhaseScoreOnlyError("method must be random, bayes, rl, or all")


def _controls_resources() -> dict:
    path = (
        Path(__file__).resolve().parents[2]
        / "contracts/phase-workflow-plan-v1/resource-profiles/controls-v2.json"
    )
    payload = _read_object(path, "controls-v2 resource profile")
    resources = payload.get("resources")
    if not isinstance(resources, dict):
        raise PhaseScoreOnlyError("controls-v2 resource profile has no resources object")
    return resources


def _validate_durations(value: object, label: str) -> dict[str, int]:
    if not isinstance(value, dict) or set(value) != set(WORKFLOWS):
        raise PhaseScoreOnlyError(f"{label} must declare all six workflow durations")
    if any(not _is_int(minutes) or not 1 <= minutes <= 1440 for minutes in value.values()):
        raise PhaseScoreOnlyError(f"{label} must contain positive whole minutes")
    return dict(value)


def _validate_schedule(value: object, durations: Mapping[str, int], public_catalog: object) -> dict:
    if not isinstance(value, dict) or set(value) != {"actions", "interval"}:
        raise PhaseScoreOnlyError("best_schedule must contain exactly actions and interval")
    actions, interval = value["actions"], value["interval"]
    if not isinstance(actions, list) or not actions:
        raise PhaseScoreOnlyError("best_schedule.actions must be a nonempty list")
    if interval is not None:
        if (not isinstance(interval, list) or len(interval) != 2
                or any(not _is_int(item) for item in interval)
                or not 0 <= interval[0] < interval[1] <= 1440):
            raise PhaseScoreOnlyError("best_schedule.interval must be null or [start, end]")

    if not isinstance(public_catalog, dict):
        raise PhaseScoreOnlyError("config must contain a public_catalog object")
    resources = _controls_resources()
    capacity = [0] * 1440
    identities: set[tuple[int, str, str]] = set()
    for action in actions:
        if not isinstance(action, dict) or set(action) != {
            "minute", "workflow", "resource_id", "count"
        }:
            raise PhaseScoreOnlyError("each best_schedule action has the wrong fields")
        minute = action["minute"]
        workflow = action["workflow"]
        resource_id = action["resource_id"]
        count = action["count"]
        if (not _is_int(minute) or not _is_int(count) or not 0 <= minute < 1440
                or not 1 <= count <= CAPACITY or workflow not in WORKFLOWS
                or not isinstance(resource_id, str)):
            raise PhaseScoreOnlyError("best_schedule action has invalid values")
        native_resource = resources.get(resource_id)
        source_resource = public_catalog.get(resource_id)
        if (not isinstance(source_resource, dict) or source_resource != native_resource
                or native_resource.get("workflow") != workflow):
            raise PhaseScoreOnlyError(
                f"best_schedule resource is not the native controls-v2 resource: {resource_id!r}"
            )
        identity = minute, workflow, resource_id
        if identity in identities:
            raise PhaseScoreOnlyError("best_schedule repeats an action identity")
        identities.add(identity)
        end = minute + durations[workflow]
        if end > 1440:
            raise PhaseScoreOnlyError("best_schedule action lifetime leaves the day")
        for index in range(minute, end):
            capacity[index] += count
    if max(capacity) > CAPACITY:
        raise PhaseScoreOnlyError("best_schedule exceeds the ten-workflow capacity")
    return value


def _validate_result(source: Path, method: str, config: Mapping[str, object], directory_seed: int) -> ScoreOnlyWinner:
    result = _read_object(source / f"{method}.json", f"{method} result")
    expected_seed = config.get("seed")
    if not _is_int(expected_seed) or expected_seed < 0 or expected_seed != directory_seed:
        raise PhaseScoreOnlyError("config must contain a nonnegative integer seed")
    if not _is_int(config.get("budget")) or config.get("budget") != SCHEDULE_BUDGET:
        raise PhaseScoreOnlyError(f"config budget must be exactly {SCHEDULE_BUDGET}")
    if result.get("method") != method:
        raise PhaseScoreOnlyError(f"{method}: method does not match its result file")
    if not _is_int(result.get("seed")) or result.get("seed") != expected_seed:
        raise PhaseScoreOnlyError(f"{method}: seed does not match config")
    if result.get("status") != "complete":
        raise PhaseScoreOnlyError(f"{method}: status={result.get('status')!r}")
    if not _is_int(result.get("budget")) or result.get("budget") != SCHEDULE_BUDGET:
        raise PhaseScoreOnlyError(
            f"{method}: budget must be exactly {SCHEDULE_BUDGET}"
        )
    counts = result.get("counts")
    if (not isinstance(counts, dict) or not _is_int(counts.get("score_calls"))
            or not _is_int(counts.get("finite_evaluations"))
            or counts.get("score_calls") != SCHEDULE_BUDGET
            or counts.get("finite_evaluations") != SCHEDULE_BUDGET):
        raise PhaseScoreOnlyError(
            f"{method} result must have exactly {SCHEDULE_BUDGET} submitted and finite scores"
        )
    score = result.get("best_score")
    if (isinstance(score, bool) or not isinstance(score, (int, float))
            or not math.isfinite(score)):
        raise PhaseScoreOnlyError(f"{method} result has no finite best_score")
    durations = _validate_durations(config.get("nominal_duration_minutes"), "config durations")
    if result.get("nominal_duration_minutes") != durations:
        raise PhaseScoreOnlyError(f"{method} result durations differ from its config")
    schedule = _validate_schedule(result.get("best_schedule"), durations, config.get("public_catalog"))
    return ScoreOnlyWinner(source, method, expected_seed, float(score), schedule, durations)


def select_score_only_winners(source_dir: Path, method: str) -> dict[str, ScoreOnlyWinner]:
    """Validate one exact completed source directory and return its method winners.

    ``method='all'`` requires the whole invocation and all three results from
    this directory.  This function intentionally has no cross-method ranking:
    each completed method retains its own winner.
    """
    selected = _methods(method)
    source = Path(source_dir)
    if not source.is_dir():
        raise PhaseScoreOnlyError(f"score-only source is not a directory: {source}")
    match = _run_name(source)
    run_method = match.group("run_method")
    if (method == "all" and run_method != "all") or (
            method != "all" and run_method not in {method, "all"}):
        raise PhaseScoreOnlyError(
            f"score-only source run method {run_method!r} does not apply to {method!r}"
        )
    config = _read_object(source / "config.json", "score-only config")
    if config.get("version") != "12.5.1":
        raise PhaseScoreOnlyError("score-only config version must be 12.5.1")
    if method == "all":
        status = _read_object(source / "status.json", "score-only status")
        if status.get("status") != "complete" or status.get("complete") is not True:
            raise PhaseScoreOnlyError("score-only all source must have completed as a whole")
    return {name: _validate_result(source, name, config, int(match.group("seed"))) for name in selected}


def _run_name(source: Path) -> re.Match[str]:
    match = _RUN_DIRECTORY.fullmatch(source.name)
    if match is None:
        raise PhaseScoreOnlyError(f"invalid score-only producer directory name: {source.name}")
    try:
        datetime.strptime(match.group("timestamp"), "%Y%m%dT%H%M%SZ")
    except ValueError as exc:
        raise PhaseScoreOnlyError(f"invalid score-only producer timestamp: {source.name}") from exc
    return match


def resolve_score_only_source(
    method: str,
    source: Path | None = None,
    *,
    root: Path = DEFAULT_SCORE_ONLY_ROOT,
) -> Path:
    """Resolve an explicit source or newest applicable timestamp run.

    Explicit ``source`` is a pin. A bad newest candidate is an error; callers
    must choose another explicit source rather than receiving an older fallback.
    """
    _methods(method)
    base = Path(root)
    if not base.is_dir():
        raise PhaseScoreOnlyError(f"score-only root is not a directory: {base}")
    if source is not None:
        resolved = Path(source)
        if resolved.parent.resolve() != base.resolve():
            raise PhaseScoreOnlyError("score-only source must be an exact directory under its version root")
    else:
        candidates = []
        for child in base.iterdir():
            match = _RUN_DIRECTORY.fullmatch(child.name)
            if child.is_dir() and match is not None:
                _run_name(child)
                run_method = match.group("run_method")
                applies = (method == "all" and run_method == "all") or (
                    method != "all" and run_method in {method, "all"}
                )
                if applies:
                    candidates.append((match.group("timestamp"), child))
        if not candidates:
            raise PhaseScoreOnlyError(f"no timestamp score-only runs found in {base}")
        candidates.sort(key=lambda item: item[0])
        newest = candidates[-1][0]
        tied = [child for stamp, child in candidates if stamp == newest]
        if len(tied) != 1:
            raise PhaseScoreOnlyError(f"ambiguous newest score-only timestamp: {newest}")
        resolved = tied[0]
    if not resolved.is_dir():
        raise PhaseScoreOnlyError(f"score-only source is not a directory: {resolved}")
    run = _run_name(resolved)
    run_method = run.group("run_method")
    if (method == "all" and run_method != "all") or (method != "all" and run_method not in {method, "all"}):
        raise PhaseScoreOnlyError(f"score-only source run method {run_method!r} does not apply to {method!r}")
    return resolved


def _native_schedule(winner: ScoreOnlyWinner) -> tuple[list[dict], int]:
    by_minute: dict[int, list[dict]] = defaultdict(list)
    capacity = [0] * 1440
    for action in winner.schedule["actions"]:
        minute = action["minute"]
        for _ in range(action["count"]):
            by_minute[minute].append({
                "offset_minutes": 0,
                "workflow": action["workflow"],
                "resource_id": action["resource_id"],
            })
        for index in range(minute, minute + winner.durations[action["workflow"]]):
            capacity[index] += action["count"]
    return (
        [
            {"window_local": [minute, minute + 1], "sequence": entries}
            for minute, entries in sorted(by_minute.items())
        ],
        max(capacity),
    )


def build_controls_v2_plans(
    winners: Mapping[str, ScoreOnlyWinner],
) -> dict[str, dict[str, dict]]:
    """Translate validated winners into JSON-ready controls-v2 plan documents."""
    if not winners or any(method not in METHODS for method in winners):
        raise PhaseScoreOnlyError("plans require one or more recognized method winners")
    plans_by_method: dict[str, dict[str, dict]] = {}
    instructions = _read_object(
        Path(__file__).resolve().parents[2]
        / "contracts/phase-workflow-plan-v1/capabilities-v1.json",
        "workflow capabilities",
    ).get("instructions", {}).get("controls-v2")
    if not isinstance(instructions, dict):
        raise PhaseScoreOnlyError("controls-v2 instructions are unavailable")
    for method, winner in winners.items():
        schedule, maximum = _native_schedule(winner)
        background = None
        if winner.schedule["interval"] is not None:
            background = {
                "enabled": True,
                "ntp": {"off_intervals_local": [winner.schedule["interval"]]},
            }
        plans = {}
        for sup_config, brain_profile in SUP_PROFILES.items():
            document = {
                "schema": "phase-workflow-plan-v1",
                "sup_config": sup_config,
                "brain_profile": brain_profile,
                "resource_profile": "controls-v2",
                "timezone": TIMEZONE,
                "max_parallel": maximum,
                "schedule": [
                    {
                        "window_local": list(window["window_local"]),
                        "sequence": [dict(entry) for entry in window["sequence"]],
                    }
                    for window in schedule
                ],
            }
            if background is not None:
                document["background_services"] = background
            if sup_config in {"browseruse-gpu", "smolagents-gpu"}:
                for window in document["schedule"]:
                    for entry in window["sequence"]:
                        entry["instruction"] = instructions[entry["workflow"]]
            plans[sup_config] = document
        try:
            from decoys.phase_workflow.loader import WorkflowPlanError, parse_workflow_plan
        except ImportError as exc:
            raise PhaseScoreOnlyError(
                f"translated {method} controls-v2 plans fail native validation: {exc}"
            ) from exc
        try:
            for sup_config, document in plans.items():
                parse_workflow_plan(document, sup_config)
        except WorkflowPlanError as exc:
            raise PhaseScoreOnlyError(
                f"translated {method} controls-v2 plans fail native validation: {exc}"
            ) from exc
        plans_by_method[method] = plans
    return plans_by_method
