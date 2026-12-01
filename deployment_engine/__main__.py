"""RUSE Deploy CLI — Python-based deployment orchestrator.

Entry points (via shell scripts at RUSE/ root):
  ./deploy   → python3 -m deployment_engine deploy [--decoy|--rampart|--ghosts] [--feedback] ...
  ./teardown → python3 -m deployment_engine teardown <target> | --all
  ./list     → python3 -m deployment_engine list
  ./audit    → python3 -m deployment_engine audit [--decoy|--rampart|--ghosts]

Layout (post 2026-05-08 restructure):
  deployment_engine/        ← code (this package)
    core/                   ← shared utilities (output, config, openstack,
                              ansible_runner, ssh_config, vm_naming,
                              feedback, teardown_steps, deploy_steps,
                              phase_run_registry, enterprise_ssh_config)
    decoy/  rampart/  ghosts/   ← per-type spinup, teardown, audit
    teardown.py / list.py              ← thin top-level routers
    playbooks/              ← Ansible YAMLs

  deployments/              ← state only (no code)
    {type}-controls/        ← per-deploy config + runs/
    {type}-feedback-*/
    hosts.ini, ansible.cfg, catalog.yaml, logs/
"""

from __future__ import annotations

import argparse
import os
import signal
import sys
from pathlib import Path

from .core import output

# ENGINE_DIR = where this code + playbooks live (RUSE/deployment_engine).
# DEPLOY_DIR = where per-deploy state lives (RUSE/deployments/), set
# below from ENGINE_DIR.parent. Two distinct roots so code and state are
# decoupled.
ENGINE_DIR = Path(__file__).resolve().parent
DEPLOY_DIR = ENGINE_DIR.parent / "deployments"
LOGS_DIR = DEPLOY_DIR / "logs"


def _deploy_parser() -> argparse.ArgumentParser:
    from .core.plan import COMPARATOR_METHODS

    p = argparse.ArgumentParser(
        prog="deploy",
        description="Deploy DECOY SUP agents, RAMPART enterprise networks, or GHOSTS NPCs",
        formatter_class=argparse.RawDescriptionHelpFormatter,
        epilog="""default behavior (no scope flags):
  Deploys BOTH controls AND every discovered PHASE feedback dataset for the
  chosen type. Use --controls or --feedback to narrow.

scope flags:
  --controls            deploy the control fleet only
  --feedback            deploy feedback variants (all, or selected targets/source)
  --canary              deploy the isolated RUSE runtime qualification fleet

Feedback without --target/--source = batch every discovered dataset.
For canonical Decoy feedback, --target accepts one or more exact targets.
Pass --source to deploy one exact generation directory.

examples:
  ./deploy --decoy --preset colfix_v12.5.0 controls + ALL feedback targets
  ./deploy --decoy --controls               control fleet only
  ./deploy --decoy --canary                 isolated RUSE-only runtime canary
  ./deploy --decoys SAVED_COMPARISON_CONFIG deploy exactly one saved LLM comparison
  ./deploy --decoy --feedback --preset colfix_v12.5.0
                                            all canonical feedback targets
  ./deploy --decoys --feedback --ctrlfix --target cptc11-zeektx axes-summer24
                                            selected ctrlfix_v12.5.1 targets only
  ./deploy --decoy --feedback --preset colfix_v12.5.0 \
      --target axes-summer24                 one exact target
  ./deploy --decoy --feedback --preset colfix_v12.5.0 \
      --target axes-fall24 axes-spring25     selected targets in this order
  ./deploy --decoys --feedback --preset colfix_v12.5.0 --gpu rtx \
      --target vt-spring22 vt-summer21       selected targets on explicit RTX
  ./deploy --decoy --controls --feedback --preset colfix_v12.5.0
                                            controls + ALL feedback (explicit)
  ./deploy --decoy --controls --preset colfix_v12.5.0 \
      --target axes-summer24                controls + one feedback target
  ./deploy --ghosts                         controls + ALL GHOSTS feedback
  ./deploy --rampart --controls             RAMPART control fleet only""",
    )
    p.add_argument("--decoy", "--decoys", action="store_true", dest="decoy",
                   help="Deploy DECOY SUP agents (default; --decoys alias)")
    p.add_argument("--probes", action="store_true", help="Deploy isolated CPU workflow probes and idle reference")
    p.add_argument("--background-services", action="store_true",
                   help="With --probes, select ONLY the three NTP/firmware/MOTD CPU probes")
    p.add_argument("--probe-sup", choices=["scripted-cpu", "mchp-cpu"],
                   help="With --probes, select the CPU Brain fleet (default: scripted-cpu)")
    p.add_argument("--rampart", "--ramparts", action="store_true", dest="rampart",
                   help="Deploy RAMPART enterprise network (--ramparts alias)")
    p.add_argument("--ghosts", "--ghost", action="store_true", dest="ghosts",
                   help="Deploy GHOSTS NPC traffic generators (--ghost alias)")
    p.add_argument("config_name", nargs="?", help="Deployment config name (default: {type}-controls)")

    # Scope flags — opt into just controls, just feedback, or (default) both.
    p.add_argument("--controls", action="store_true", help="Deploy the control fleet (no feedback)")
    p.add_argument("--baseline", action="store_true", help="Deploy one global PHASE Baseline fleet")
    p.add_argument("--llm-comparison", action="store_true",
                   help="With --decoys --baseline --human, compare the approved LLM lineup")
    p.add_argument("--method", choices=(*COMPARATOR_METHODS, "4test"),
                   action="append",
                   help="With --decoys --baseline --ctrlfix --human, deploy one fixed schedule comparator or all four with 4test")
    p.add_argument(
        "--phase-score-only", choices=("random", "bayes", "rl", "all"),
        help="With --decoys --baseline --ctrlfix --human, deploy PHASE score-only controls",
    )
    p.add_argument("--no-schedule", action="store_true",
                   help="With the human Baseline LLM comparison, run autonomously without PHASE timing")
    p.add_argument("--single-schedule", action="store_true",
                   help="With a Baseline, use the shared-schedule PHASE generation")
    direction = p.add_mutually_exclusive_group()
    direction.add_argument("--human", action="store_true", help="With --baseline, select human direction")
    direction.add_argument("--not-human", action="store_true", help="With --baseline, select not-human (default)")
    p.add_argument("--feedback", action="store_true", help="Deploy PHASE feedback variants")
    p.add_argument(
        "--canary", action="store_true",
        help="Deploy the isolated RUSE-only Decoy runtime canary",
    )

    p.add_argument("--canary-sup", choices=["mchp-cpu", "browseruse-gpu"],
                   help="With --canary, select one isolated CPU MCHP or V100 BrowserUse VM")
    presets = p.add_mutually_exclusive_group()
    presets.add_argument("--ctrlfix", action="store_true",
                        help="Select ctrlfix_v12.5.1 for Decoy Controls/Feedback (instead of --preset)")
    presets.add_argument("--preset", type=str,
                   help="PHASE preset (Decoy Controls default: colfix_v12.5.0; feedback: "
                        "/data/axes-mirror/feedback/{preset}/{target}/). Required "
                        "for feedback discovery; not needed with an exact --source.")
    p.add_argument("--source", type=str, help="Explicit PHASE feedback source directory (single)")
    p.add_argument(
        "--target",
        type=str,
        nargs="+",
        help="One or more space-separated exact Decoy feedback target names.",
    )
    p.add_argument("--gpu", type=str, choices=["v100", "rtx"], default=None,
                   help="Canonical Decoy feedback GPU hardware (default: v100).")
    return p


def _teardown_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(
        prog="teardown",
        description="Teardown deployments",
        formatter_class=argparse.RawDescriptionHelpFormatter,
        epilog="""examples:
  ./teardown decoy-controls-2026-08-20_130523Z
                                             teardown one exact dated run
  ./teardown --decoy --controls            teardown all active DECOY control deployments
  ./teardown --decoy --feedback            teardown all active DECOY feedback deployments
  ./teardown --decoys --llm-comparison     teardown scheduled and autonomous LLM comparisons
  ./teardown --decoys --llm-comparison --scheduled
                                             teardown scheduled LLM comparisons only
  ./teardown --rampart                     teardown all active RAMPART deployments
  ./teardown --ghosts --feedback           teardown all active GHOSTS feedback deployments
  ./teardown --all                         nuclear: delete ALL VMs""",
    )
    p.add_argument(
        "target", nargs="?", help="Teardown target: name-YYYY-MM-DD_HHMMSSZ"
    )
    p.add_argument("--all", action="store_true", dest="teardown_all", help="Delete ALL DECOY, Enterprise, and GHOSTS VMs")

    # Filter flags for batch teardown
    p.add_argument("--probes", action="store_true", help="Filter: explicit Probe deployments only")
    p.add_argument("--decoy", "--decoys", action="store_true", dest="decoy",
                   help="Filter: DECOY SUP deployments (--decoys alias)")
    p.add_argument("--rampart", "--ramparts", action="store_true", dest="rampart",
                   help="Filter: RAMPART enterprise deployments (--ramparts alias)")
    p.add_argument("--ghosts", "--ghost", action="store_true", dest="ghosts",
                   help="Filter: GHOSTS NPC deployments (--ghost alias)")
    purpose = p.add_mutually_exclusive_group()
    purpose.add_argument(
        "--controls",
        action="store_true",
        help="Filter: only deployments with purpose: control",
    )
    purpose.add_argument(
        "--feedback",
        action="store_true",
        help="Filter: only deployments with purpose: feedback",
    )
    p.add_argument(
        "--llm-comparison",
        action="store_true",
        help="With --decoys, filter LLM comparisons (both scheduled and autonomous by default)",
    )
    schedule = p.add_mutually_exclusive_group()
    schedule.add_argument(
        "--scheduled",
        action="store_true",
        help="With --llm-comparison, filter scheduled comparisons only",
    )
    schedule.add_argument(
        "--no-schedule",
        action="store_true",
        help="With --llm-comparison, filter autonomous comparisons only",
    )
    p.add_argument("--failed", action="store_true",
                   help="Filter: only runs stamped failed (deploy_status.json) "
                        "with an exact-prefix OpenStack VM. Composes with "
                        "system/purpose filters; alone, spans all types")
    return p


def _list_parser() -> argparse.ArgumentParser:
    return argparse.ArgumentParser(prog="list", description="List active deployments")


def _audit_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(
        prog="audit",
        description="Health audit of active deployments (DECOY by default)",
        formatter_class=argparse.RawDescriptionHelpFormatter,
        epilog="""subsystem flags (mutually exclusive; default --decoy):
  --decoy     audit DECOY SUP deployments (default)
  --rampart   audit RAMPART enterprise deployments (not yet implemented)
  --ghosts    audit GHOSTS NPC deployments

DECOY checks per VM:
  - SSH reachable
  - SUP systemd service active + NRestarts probe
  - Brain process running
  - Ollama model loaded (matches expected for behavior)
  - GPU model loaded into VRAM (V100 VMs)
  - Recent log activity (latest jsonl fresh)
  - MCHP maintenance cron entries (M VMs)
  - behavior.json present + window-mode contract (FEEDBACK / CONTROLS / FATAL)
  - Volume — median bg-conn/min during ON-windows vs target

cross-deployment:
  - OpenStack vs inventory orphans/missing
  - PHASE phase-run-v1 registration
  - duplicate run_ids
  - orphan boot volumes

Outputs a terminal summary + markdown report at deployments/logs/audit_*.md""",
    )
    p.add_argument("--decoy", "--decoys", action="store_true", dest="decoy",
                   help="Audit DECOY deployments (default; --decoys alias)")
    p.add_argument("--rampart", "--ramparts", action="store_true", dest="rampart",
                   help="Audit RAMPART deployments (not yet implemented; --ramparts alias)")
    p.add_argument("--ghosts", "--ghost", action="store_true", dest="ghosts",
                   help="Audit GHOSTS deployments (--ghost alias)")
    return p


def main(argv: list[str] | None = None) -> int:
    argv = argv or sys.argv[1:]

    if not argv:
        print("Usage: deploy|teardown|list|audit [options]", file=sys.stderr)
        return 1

    command = argv[0]
    rest = argv[1:]

    LOGS_DIR.mkdir(parents=True, exist_ok=True)
    session_log = output.start_session_log(LOGS_DIR, command)

    try:
        if command == "deploy":
            return _cmd_deploy(rest)
        elif command == "teardown":
            return _cmd_teardown(rest)
        elif command == "list":
            return _cmd_list(rest)
        elif command == "audit":
            return _cmd_audit(rest)
        else:
            print(f"Unknown command: {command}", file=sys.stderr)
            print("Usage: deploy|teardown|list|audit [options]", file=sys.stderr)
            return 1

    except KeyboardInterrupt:
        output.info("\nInterrupted.")
        return 130

    finally:
        output.close_session_log()


def _print_available_presets(deploy_type: str) -> None:
    """List available feedback preset directories for one deploy type."""
    from .core.feedback import (
        BASELINE_DATASET_SLOTS,
        DECOY_FEEDBACK_BASE,
        FEEDBACK_BASE,
    )
    root = (
        DECOY_FEEDBACK_BASE
        if deploy_type == "decoy"
        else FEEDBACK_BASE / f"{deploy_type}-controls"
    )
    if not root.is_dir():
        output.info(f"  (no feedback root at {root})")
        return
    presets = sorted(d.name for d in root.iterdir()
                     if d.is_dir() and d.name not in BASELINE_DATASET_SLOTS)
    if presets:
        output.info("  Available --preset namespaces:")
        for p in presets:
            output.info(f"    {p}")
    else:
        output.info(f"  (no namespaces found under {root})")


def _cmd_deploy(argv: list[str]) -> int:
    parser = _deploy_parser()
    args = parser.parse_args(argv)

    # --- Resolve deploy type ---
    if (args.human or args.not_human or args.llm_comparison or args.no_schedule
            or args.single_schedule or args.method or args.phase_score_only) and not args.baseline:
        parser.error("--human/--not-human/--llm-comparison/--no-schedule/--single-schedule/--method/--phase-score-only require --baseline")
    if args.baseline:
        if any((args.controls, args.feedback, args.rampart, args.ghosts, args.probes,
                args.background_services, args.probe_sup, args.canary, args.canary_sup,
                args.target, args.config_name)):
            parser.error("--baseline is a global Decoy fleet; cannot combine scopes, targets, or config names")
        if args.source and not args.phase_score_only:
            parser.error("--source is only valid with --phase-score-only for a Baseline")
        if args.phase_score_only:
            if args.method or (not args.decoy or not args.ctrlfix or not args.human
                    or args.not_human or args.llm_comparison or args.no_schedule
                    or args.single_schedule or args.gpu is not None):
                parser.error(
                    "--phase-score-only requires exactly --decoys --baseline --ctrlfix "
                    "--human and cannot combine with another Baseline mode or GPU selector"
                )
            from .core.plan import (
                build_phase_score_only_plan, execute_plan, show_plan_and_confirm,
            )
            from .core.feedback import FeedbackSourceError
            from .core.phase_score_only import PhaseScoreOnlyError
            try:
                tasks = build_phase_score_only_plan(
                    args.phase_score_only,
                    Path(args.source) if args.source else None,
                )
            except (FeedbackSourceError, PhaseScoreOnlyError, OSError, ValueError) as exc:
                output.error(f"ERROR: {exc}")
                return 1
            if not show_plan_and_confirm(tasks, "decoy", gpu_tier="v100"):
                return 0
            return execute_plan(tasks, "decoy", None, DEPLOY_DIR, gpu_tier="v100")
        if args.method:
            if len(args.method) != 1:
                parser.error("--method may be specified exactly once")
            if (not args.decoy or not args.ctrlfix or not args.human or args.not_human
                    or args.llm_comparison or args.no_schedule or args.single_schedule
                    or args.gpu is not None):
                parser.error(
                    "--method requires exactly --decoys --baseline --ctrlfix --human "
                    "and cannot combine with another Baseline mode or GPU selector"
                )
        if args.llm_comparison and (
            not args.decoy or not args.human or args.not_human or args.gpu == "rtx"
        ):
            parser.error("--llm-comparison requires --decoys --baseline --human and V100 hardware")
        if args.no_schedule and not args.llm_comparison:
            parser.error("--no-schedule requires --decoys --baseline --human --llm-comparison")
        if args.single_schedule and args.no_schedule:
            parser.error("--single-schedule cannot combine with --no-schedule")
        from .core.plan import build_baseline_plan, execute_plan, show_plan_and_confirm
        from .core.feedback import FeedbackSourceError
        preset = "ctrlfix_v12.5.1" if args.ctrlfix else (args.preset or "colfix_v12.5.0")
        gpu_tier = args.gpu or "v100"
        try:
            tasks = build_baseline_plan(
                preset, "human" if args.human else "not-human", gpu_tier,
                llm_comparison=args.llm_comparison,
                no_schedule=args.no_schedule,
                single_schedule=args.single_schedule,
                method=args.method[0] if args.method else None,
            )
        except FeedbackSourceError as exc:
            output.error(f"ERROR: {exc}")
            return 1
        if not show_plan_and_confirm(tasks, "decoy", gpu_tier=gpu_tier):
            return 0
        return execute_plan(tasks, "decoy", None, DEPLOY_DIR, gpu_tier=gpu_tier)
    if args.ctrlfix:
        if any((args.rampart, args.ghosts, args.probes,
                args.background_services, args.canary, args.canary_sup, args.config_name)):
            parser.error("--ctrlfix selects only canonical Decoy Controls/Feedback, not another category or configuration")
        args.preset = "ctrlfix_v12.5.1"
        if not args.controls:
            args.feedback = True
    if args.background_services and (not args.probes or args.probe_sup):
        parser.error("--background-services requires --probes and cannot select a Brain fleet")
    if args.probe_sup and not args.probes:
        parser.error("--probe-sup requires --probes")
    if args.probes:
        if any((args.decoy, args.rampart, args.ghosts, args.controls, args.feedback,
                args.canary, args.canary_sup, args.preset, args.source, args.target, args.gpu)):
            parser.error("--probes cannot be combined with another category or plan selector")
        from .core.plan import build_probe_plan, show_plan_and_confirm, execute_plan
        from decoys.phase_workflow.loader import WorkflowPlanError
        try:
            plan = build_probe_plan(DEPLOY_DIR, args.config_name,
                                    sup_config=args.probe_sup or "scripted-cpu",
                                    background_services=args.background_services)
        except (ValueError, OSError, WorkflowPlanError) as exc:
            output.error(f"ERROR: {exc}")
            return 1
        if not show_plan_and_confirm(plan, "probe"):
            return 0
        return execute_plan(plan, "decoy", None, DEPLOY_DIR)

    if args.config_name:
        from .core.config import DeploymentConfig
        path = DEPLOY_DIR / args.config_name / "config.yaml"
        if path.is_file():
            try:
                config = DeploymentConfig.load(path)
            except (OSError, ValueError) as exc:
                output.error(f"ERROR: {exc}")
                return 1
            if config.is_probe():
                parser.error("Probe configurations require --probes")
            if config.llm_comparison:
                if not args.decoy or any((
                    args.controls, args.feedback, args.baseline, args.human,
                    args.not_human, args.llm_comparison, args.no_schedule,
                    args.single_schedule,
                    args.rampart, args.ghosts, args.canary, args.canary_sup,
                    args.ctrlfix, args.preset, args.source, args.target, args.gpu,
                )):
                    parser.error(
                        "a saved LLM comparison config requires only "
                        "--decoys and its config name"
                    )
                from .core.plan import (
                    build_saved_llm_comparison_plan, execute_plan,
                    show_plan_and_confirm,
                )
                from .core.feedback import FeedbackSourceError
                try:
                    saved_plan = build_saved_llm_comparison_plan(
                        DEPLOY_DIR, args.config_name
                    )
                except (OSError, ValueError, FeedbackSourceError) as exc:
                    output.error(f"ERROR: {exc}")
                    return 1
                if not show_plan_and_confirm(
                    saved_plan, "decoy", gpu_tier=config.gpu_tier or "v100"
                ):
                    return 0
                return execute_plan(
                    saved_plan, "decoy", args.config_name, DEPLOY_DIR,
                    gpu_tier=config.gpu_tier or "v100",
                )
    deploy_type = "rampart" if args.rampart else ("ghosts" if args.ghosts else "decoy")

    if args.canary_sup and not args.canary:
        output.error("ERROR: --canary-sup requires --canary")
        return 1
    if args.canary:
        incompatible = (
            deploy_type != "decoy" or args.controls or args.feedback
            or args.preset or args.source or args.target or args.gpu
            or args.config_name
        )
        if incompatible:
            output.error(
                "ERROR: --canary is an isolated Decoy scope and cannot be "
                "combined with another system, scope, selector, GPU tier, "
                "or config name."
            )
            return 1
        from .core.plan import (
            build_decoy_canary_plan, execute_plan, show_plan_and_confirm,
        )
        try:
            plan = build_decoy_canary_plan(DEPLOY_DIR, sup_config=args.canary_sup)
        except (ValueError, OSError, feedback.FeedbackSourceError) as exc:
            output.error(f"ERROR: {exc}")
            return 1
        if not show_plan_and_confirm(plan, "decoy", gpu_tier="v100"):
            return 0
        return execute_plan(plan, "decoy", None, DEPLOY_DIR, gpu_tier="v100")

    # Canonical Decoy feedback accepts an ordered list of exact targets. Keep
    # the established Rampart/GHOSTS planner contract scalar, and reject
    # ambiguous comma-separated or repeated Decoy values before plan building.
    target: str | list[str] | None = args.target
    if args.target:
        if deploy_type == "decoy":
            for value in args.target:
                if "," in value:
                    output.error(
                        f"ERROR: comma-separated --target value {value!r} is not "
                        "supported; pass targets as separate arguments."
                    )
                    return 1
            seen: set[str] = set()
            for value in args.target:
                if value in seen:
                    output.error(f"ERROR: duplicate --target value: {value}")
                    return 1
                seen.add(value)
        else:
            if len(args.target) != 1:
                output.error(
                    f"ERROR: {deploy_type} --target accepts exactly one value."
                )
                return 1
            target = args.target[0]

    # PHASE consolidated to a single behavior.json per SUP — there are no
    # per-config-file knobs to filter on the deploy side anymore. configs_spec
    # is plumbed through to the distribute playbook for legacy reasons; "all"
    # means "copy *.json" (i.e. behavior.json), None means controls-only path.
    configs_spec = "all" if args.feedback else None

    # --- Resolve intent: controls? feedback? ---
    # --target / --source imply feedback (harmless shorthand).
    explicit_feedback = (bool(configs_spec) or bool(args.source)
                         or bool(target))
    explicit_controls = args.controls
    single_selector = target or args.source

    # Default (neither flag specified): deploy BOTH controls and all feedback.
    # This matches the "full experimental run" mental model and is the new
    # behavior as of 2026-04-23. Use --controls or --feedback to narrow.
    if not explicit_feedback and not explicit_controls:
        want_controls = True
        want_feedback = True
        configs_spec = "all"
    else:
        want_controls = explicit_controls
        want_feedback = explicit_feedback
        if want_feedback and not configs_spec:
            configs_spec = "all"

    # Require an explicit discovery namespace. Decoy uses the canonical PHASE
    # tree; Rampart/GHOSTS retain their established per-type trees.
    if want_feedback and not args.source:
        if not args.preset:
            detail = (
                "canonical Decoy feedback lives under "
                "/data/axes-mirror/feedback/{preset}/{target}/"
                "{YYYY-MM-DD_HHMMZ}/"
                if deploy_type == "decoy"
                else "PHASE feedback requires an explicit preset namespace"
            )
            output.error(
                f"ERROR: --preset is required when deploying feedback ({detail})."
            )
            _print_available_presets(deploy_type)
            return 1
        from .core.feedback import DECOY_FEEDBACK_BASE, FEEDBACK_BASE
        if deploy_type == "decoy":
            preset_root = DECOY_FEEDBACK_BASE / args.preset
        else:
            preset_root = FEEDBACK_BASE / f"{deploy_type}-controls" / args.preset
        if not preset_root.is_dir():
            output.error(f"ERROR: --preset {args.preset!r} not found "
                         f"({preset_root}).")
            _print_available_presets(deploy_type)
            return 1

    gpu_tier = getattr(args, "gpu", None) or "v100"

    # --- Build plan: list of (label, behavior_source, configs_spec) tasks ---
    from .core.plan import build_deploy_plan, show_plan_and_confirm, execute_plan

    plan = build_deploy_plan(
        deploy_type,
        want_controls=want_controls,
        want_feedback=want_feedback,
        configs_spec=configs_spec,
        single_selector=single_selector,
        target=target,
        source=args.source,
        preset=args.preset,
        deploy_dir=DEPLOY_DIR,
        tier_plan=None,
        gpu_tier=gpu_tier,
    )
    if plan is None:
        return 1
    if not plan:
        output.error("Nothing to deploy. Use --controls and/or --feedback.")
        return 1

    if not show_plan_and_confirm(plan, deploy_type, gpu_tier=gpu_tier):
        return 0

    return execute_plan(plan, deploy_type, args.config_name, DEPLOY_DIR,
                        gpu_tier=gpu_tier)



def _cmd_teardown(argv: list[str]) -> int:
    parser = _teardown_parser()
    args = parser.parse_args(argv)

    comparison_mode = args.scheduled or args.no_schedule
    if comparison_mode and not args.llm_comparison:
        parser.error("--scheduled/--no-schedule require --llm-comparison")
    if args.llm_comparison:
        if not args.decoy:
            parser.error("--llm-comparison requires --decoys")
        if any((args.teardown_all, args.probes, args.rampart, args.ghosts,
                args.feedback, args.target)):
            parser.error(
                "--llm-comparison cannot combine with --all, --probes, "
                "--rampart, --ghosts, --feedback, or an exact target"
            )

    if args.probes:
        if any((args.decoy, args.rampart, args.ghosts, args.controls, args.feedback,
                args.teardown_all, args.target)):
            parser.error("--probes selects only probes; use an exact dated target separately")
        from .teardown import run_teardown_filtered
        return run_teardown_filtered(DEPLOY_DIR, types={"probe": True}, failed_only=args.failed)

    has_system = args.decoy or args.rampart or args.ghosts
    purpose = "control" if args.controls else ("feedback" if args.feedback else None)
    if purpose is not None and not has_system:
        output.error(
            "ERROR: --controls/--feedback requires a system selector "
            "(--decoy, --rampart, or --ghosts)"
        )
        return 1

    if args.teardown_all:
        from .teardown import run_teardown_all
        return run_teardown_all(DEPLOY_DIR)

    has_filter = has_system or purpose is not None or args.failed
    if has_filter:
        from .teardown import run_teardown_filtered
        # --failed with no explicit type spans all types (otherwise the
        # type filter would match nothing). With a type flag it narrows.
        types = {"decoy": args.decoy, "rampart": args.rampart, "ghosts": args.ghosts}
        if args.failed and not has_system:
            types = {"decoy": True, "rampart": True, "ghosts": True}
        if args.llm_comparison:
            no_schedule = True if args.no_schedule else (False if args.scheduled else None)
            return run_teardown_filtered(
                DEPLOY_DIR,
                types=types,
                purpose=purpose,
                failed_only=args.failed,
                comparison_only=True,
                no_schedule=no_schedule,
            )
        return run_teardown_filtered(
            DEPLOY_DIR,
            types=types,
            purpose=purpose,
            failed_only=args.failed,
        )

    if not args.target:
        output.error(
            "ERROR: specify a target (name-YYYY-MM-DD_HHMMSSZ), "
            "use filter flags, or use --all"
        )
        parser.print_help(sys.stderr)
        return 1

    from .teardown import run_teardown
    return run_teardown(args.target, DEPLOY_DIR)


def _cmd_list(argv: list[str]) -> int:
    _list_parser().parse_args(argv)  # just for --help support
    from .list import run_list
    return run_list(DEPLOY_DIR)


def _cmd_audit(argv: list[str]) -> int:
    args = _audit_parser().parse_args(argv)

    # Mutual exclusion. Default decoy when none specified.
    flags = sum(1 for f in (args.decoy, args.rampart, args.ghosts) if f)
    if flags > 1:
        output.error("Pass at most one of --decoy / --rampart / --ghosts")
        return 1

    if args.rampart:
        from .rampart.audit import run_rampart_audit
        return run_rampart_audit(DEPLOY_DIR)
    if args.ghosts:
        from .ghosts.audit import run_ghosts_audit
        return run_ghosts_audit(DEPLOY_DIR)

    # Default: --decoy
    from .decoy.audit import run_audit
    return run_audit(DEPLOY_DIR)


if __name__ == "__main__":
    signal.signal(signal.SIGINT, lambda *_: sys.exit(130))
    signal.signal(signal.SIGTERM, lambda *_: sys.exit(0))
    sys.exit(main())
