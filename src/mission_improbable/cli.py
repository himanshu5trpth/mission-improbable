"""Mission Improbable CLI entrypoint."""

from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path
from typing import Any

from . import __version__
from .backends import available_backends, export_pddl, schedule_with_optional_backend
from .engine import (
    MissionError,
    MissionSpec,
    build_demo_mission,
    compile_mission,
    explain_execution,
    run_and_repair_mission,
    simulate_monte_carlo,
)
from .mcp_server import serve_stdio
from .policy import ActionIntent, ApprovalGate, PolicyError, WorkspacePolicy
from .reports import format_report
from .storage import MissionStore


def _load_spec(config_path: str | None, policy: WorkspacePolicy, seed: int | None = None) -> MissionSpec:
    if config_path:
        resolved = policy.resolve_contained(config_path)
        if not resolved.exists():
            raise MissionError(f"Mission config file not found: {resolved}")
        data = json.loads(resolved.read_text(encoding="utf-8"))
        spec = MissionSpec.from_dict(data)
    else:
        spec = build_demo_mission()
    if seed is not None:
        spec.seed = seed
    return spec


def _emit(text: str, output_path: str | None, policy: WorkspacePolicy, quiet: bool) -> None:
    if output_path:
        resolved = policy.resolve_contained(output_path)
        resolved.parent.mkdir(parents=True, exist_ok=True)
        resolved.write_text(text, encoding="utf-8")
        if not quiet:
            print(f"Wrote dossier to {resolved}")
    else:
        print(text)


def _cmd_doctor(args: argparse.Namespace, policy: WorkspacePolicy) -> int:
    backends = available_backends()
    cpsat_state = (
        "available (solvers extra)" if backends["cpsat"] else "not installed (optional solvers extra)"
    )
    info = {
        "status": "nominal",
        "version": __version__,
        "python": sys.version.split()[0],
        "workspace_root": str(policy.root_dir),
        "read_only_default": policy.read_only,
        "ortools_cpsat": cpsat_state,
        "backends": backends,
        "message": "Pigeon headset calibrated. Checklists untangled. Ready to survive reality.",
    }
    if args.format == "json":
        _emit(json.dumps(info, indent=2), args.output, policy, args.quiet)
    else:
        lines = [
            f"mission-improbable v{__version__} // doctor",
            f"  Python:         {info['python']}",
            f"  Workspace Root: {info['workspace_root']}",
            f"  Read-Only Gate: {'ON (safe default)' if policy.read_only else 'OFF'}",
            f"  OR-Tools CP-SAT: {cpsat_state}",
            f"  Status:         {info['message']}",
        ]
        _emit("\n".join(lines), args.output, policy, args.quiet)
    return 0


def _cmd_inspect(args: argparse.Namespace, policy: WorkspacePolicy) -> int:
    spec = _load_spec(args.config, policy, args.seed)
    payload = {
        "mission_id": spec.mission_id,
        "title": spec.title,
        "goal": spec.goal,
        "plan_digest": spec.digest(),
        "budget": spec.budget,
        "deadline": spec.deadline,
        "steps": [s.step_id for s in spec.steps],
        "resources": [f"{r.name} ({r.kind}: {r.capacity} {r.unit})" for r in spec.resources],
        "acceptance_criteria": [a.criterion_id for a in spec.acceptance],
    }
    if args.format == "json":
        _emit(json.dumps(payload, indent=2), args.output, policy, args.quiet)
    else:
        lines = [
            f"Inspecting: {spec.title} ({spec.mission_id})",
            f"  Digest:   {payload['plan_digest'][:16]}...",
            f"  Budget:   {spec.budget} | Deadline: {spec.deadline}m",
            f"  Steps:    {', '.join(payload['steps'])}",
            f"  Resources:{', '.join(payload['resources'])}",
        ]
        _emit("\n".join(lines), args.output, policy, args.quiet)
    return 0


def _cmd_check(args: argparse.Namespace, policy: WorkspacePolicy) -> int:
    spec = _load_spec(args.config, policy, args.seed)
    chk = compile_mission(spec)
    payload = {
        "valid": chk.valid,
        "plan_digest": chk.plan_digest,
        "active_steps": chk.active_steps,
        "fallback_branches": chk.fallback_branches,
        "errors": chk.errors,
        "warnings": chk.warnings,
    }
    if args.format == "json":
        _emit(json.dumps(payload, indent=2), args.output, policy, args.quiet)
    else:
        status = "PASS (Reality check survived)" if chk.valid else "FAIL (Reality check rejected plan)"
        lines = [
            f"Reality Check: {status}",
            f"  Active DAG Steps ({len(chk.active_steps)}): {', '.join(chk.active_steps)}",
            f"  Fallback OR-Branches: {chk.fallback_branches}",
        ]
        for err in chk.errors:
            lines.append(f"  [ERROR] {err}")
        for warn in chk.warnings:
            lines.append(f"  [WARN]  {warn}")
        _emit("\n".join(lines), args.output, policy, args.quiet)
    return 0 if chk.valid else 2


def _cmd_plan(args: argparse.Namespace, policy: WorkspacePolicy) -> int:
    spec = _load_spec(args.config, policy, args.seed)
    solver = getattr(args, "solver", "auto") or "auto"
    sched = schedule_with_optional_backend(
        spec, backend=solver, time_limit_seconds=getattr(args, "time_limit", 30.0)
    )
    if args.format == "json":
        payload = {
            "solver": solver,
            "makespan": sched.makespan,
            "total_cost": sched.total_cost,
            "critical_path": sched.critical_path,
            "feasible": sched.feasible,
            "violations": sched.violations,
            "steps": {
                sid: {
                    "start_t": st.start_t,
                    "end_t": st.end_t,
                    "slack": st.slack,
                    "critical": st.critical,
                }
                for sid, st in sched.steps.items()
            },
        }
        _emit(json.dumps(payload, indent=2), args.output, policy, args.quiet)
    else:
        lines = [
            f"Plan B Factory // CPM & RCPSP Schedule ({spec.mission_id})",
            f"  Solver:        {solver}",
            f"  Makespan:      {sched.makespan}m (deadline: {spec.deadline}m)",
            f"  Total Cost:    {sched.total_cost} (budget: {spec.budget})",
            f"  Critical Path: {' -> '.join(sched.critical_path)}",
            f"  Feasible:      {sched.feasible}",
        ]
        for sid in sched.topo_order:
            st = sched.steps[sid]
            lines.append(f"    - {sid:<16} [{st.start_t:>4.1f}m .. {st.end_t:>4.1f}m] slack={st.slack:.1f}m")
        _emit("\n".join(lines), args.output, policy, args.quiet)
    return 0 if sched.feasible else 2


def _cmd_simulate(args: argparse.Namespace, policy: WorkspacePolicy) -> int:
    spec = _load_spec(args.config, policy, args.seed)
    sim = simulate_monte_carlo(spec, n_trials=args.trials, seed=args.seed)
    if args.format == "json":
        _emit(json.dumps(sim, indent=2), args.output, policy, args.quiet)
    else:
        lines = [
            f"Monte Carlo Simulation ({sim['trials']} trials, seed={sim['seed']})",
            f"  P50 Makespan:      {sim['p50_makespan']}m",
            f"  P90 Makespan:      {sim['p90_makespan']}m",
            f"  P95 Makespan:      {sim['p95_makespan']}m",
            f"  Deadline Hit Rate: {sim['deadline_hit_rate'] * 100:.1f}% (<= {sim['deadline']}m)",
        ]
        _emit("\n".join(lines), args.output, policy, args.quiet)
    return 0


def _cmd_approve(args: argparse.Namespace, policy: WorkspacePolicy) -> int:
    spec = _load_spec(args.config, policy, args.seed)
    intent = ApprovalGate.create_intent(
        action="run",
        target_path=str(policy.root_dir),
        plan_digest=spec.digest(),
        parameters={"mission_id": spec.mission_id},
        approved_by="operator",
    )
    out = json.dumps(intent.to_dict(), indent=2)
    _emit(out, args.output, policy, args.quiet)
    return 0


def _load_intent(approve_path: str | None, policy: WorkspacePolicy) -> ActionIntent | None:
    if not approve_path:
        return None
    resolved = policy.resolve_contained(approve_path)
    data = json.loads(resolved.read_text(encoding="utf-8"))
    return ActionIntent.from_dict(data)


def _cmd_demo_run_repair(args: argparse.Namespace, policy: WorkspacePolicy, mode: str) -> int:
    spec = _load_spec(args.config, policy, args.seed)
    inject: dict[str, str] | None = None
    if mode in ("demo", "repair"):
        inject = {"primary_api_ds": "checksum_mismatch"}
    if getattr(args, "inject_failure", None):
        step_id, _, reason = args.inject_failure.partition(":")
        inject = {step_id: reason or "checksum_mismatch"}

    dry_run = args.dry_run or (mode == "demo")
    intent = _load_intent(getattr(args, "approve", None), policy)
    store = MissionStore(":memory:" if dry_run else policy.resolve_contained(".mission_improbable/state.db"))
    try:
        res = run_and_repair_mission(
            spec,
            store=store,
            policy=policy,
            intent=intent,
            dry_run=dry_run,
            inject_failures=inject,
        )
    finally:
        store.close()

    rendered = format_report(res, fmt=args.format, no_color=args.no_color)
    _emit(rendered, args.output, policy, args.quiet)
    return 0 if res.status in ("COMPLETED", "REPAIRED_COMPLETED") else 2


def _cmd_explain(args: argparse.Namespace, policy: WorkspacePolicy) -> int:
    spec = _load_spec(args.config, policy, args.seed)
    res = run_and_repair_mission(
        spec,
        policy=policy,
        dry_run=True,
        inject_failures={"primary_api_ds": "checksum_mismatch"},
    )
    exp = explain_execution(res)
    if args.format == "json":
        _emit(json.dumps(exp, indent=2), args.output, policy, args.quiet)
    else:
        lines = [
            f"Causal Explanation // {exp['mission_id']} ({exp['status']})",
            f"  Critical Path: {' -> '.join(exp['critical_path'])}",
        ]
        for w in exp["why_critical"]:
            lines.append(f"    * {w}")
        if exp["repair_explanation"]:
            lines.append(f"  Repair Summary: {exp['repair_explanation']}")
        _emit("\n".join(lines), args.output, policy, args.quiet)
    return 0


def _cmd_verify(args: argparse.Namespace, policy: WorkspacePolicy) -> int:
    db_path = policy.resolve_contained(".mission_improbable/state.db")
    if not db_path.exists():
        spec = _load_spec(args.config, policy, args.seed)
        store = MissionStore(":memory:")
        res = run_and_repair_mission(
            spec,
            store=store,
            policy=policy,
            dry_run=True,
            inject_failures={"primary_api_ds": "checksum_mismatch"},
        )
        ok, count, msg = store.verify_chain(spec.mission_id)
        store.close()
    else:
        store = MissionStore(db_path)
        missions = store.list_missions()
        if not missions:
            store.close()
            _emit("No persisted missions found in state.db.", args.output, policy, args.quiet)
            return 1
        ok, count, msg = store.verify_chain(missions[0]["mission_id"])
        store.close()

    _emit(f"Verify: {'PASS' if ok else 'FAIL'} ({count} events) — {msg}", args.output, policy, args.quiet)
    return 0 if ok else 2


def _cmd_export(args: argparse.Namespace, policy: WorkspacePolicy) -> int:
    spec = _load_spec(args.config, policy, args.seed)
    res = run_and_repair_mission(
        spec,
        policy=policy,
        dry_run=True,
        inject_failures={"primary_api_ds": "checksum_mismatch"},
    )
    fmt = args.format if args.format != "text" else "jsonld"
    rendered = format_report(res, fmt=fmt, no_color=args.no_color)
    _emit(rendered, args.output, policy, args.quiet)
    return 0


def _parse_overrides(items: list[str] | None) -> dict[str, str]:
    overrides: dict[str, str] = {}
    for item in items or []:
        group, sep, step_id = item.partition("=")
        if not sep or not group or not step_id:
            raise MissionError(f"Invalid --override '{item}'; expected GROUP=STEP_ID.")
        overrides[group] = step_id
    return overrides


def _cmd_export_pddl(args: argparse.Namespace, policy: WorkspacePolicy) -> int:
    spec = _load_spec(args.config, policy, args.seed)
    overrides = _parse_overrides(getattr(args, "override", None))
    export = export_pddl(spec, overrides=overrides)
    domain_out = getattr(args, "domain_out", None) or args.output
    problem_out = getattr(args, "problem_out", None)
    if domain_out is None and problem_out is None:
        if args.format == "json":
            payload = {
                "domain_name": export.domain_name,
                "problem_name": export.problem_name,
                "domain": export.domain,
                "problem": export.problem,
            }
            _emit(json.dumps(payload, indent=2), args.output, policy, args.quiet)
        else:
            text = (
                f";;; domain: {export.domain_name}\n{export.domain}"
                f";;; problem: {export.problem_name}\n{export.problem}"
            )
            _emit(text, args.output, policy, args.quiet)
        return 0
    domain_resolved = policy.resolve_contained(domain_out or "mission-domain.pddl")
    if problem_out:
        problem_resolved = policy.resolve_contained(problem_out)
    else:
        problem_resolved = domain_resolved.with_name(
            f"{domain_resolved.stem}-problem{domain_resolved.suffix or '.pddl'}"
        )
    domain_resolved.parent.mkdir(parents=True, exist_ok=True)
    problem_resolved.parent.mkdir(parents=True, exist_ok=True)
    domain_resolved.write_text(export.domain, encoding="utf-8")
    problem_resolved.write_text(export.problem, encoding="utf-8")
    if not args.quiet:
        print(f"Wrote PDDL domain to {domain_resolved}")
        print(f"Wrote PDDL problem to {problem_resolved}")
    return 0


def _cmd_install_host(args: argparse.Namespace, policy: WorkspacePolicy) -> int:
    host = args.host
    snippet = {
        "claude": {
            "plugin": "himanshu5trpth/mission-improbable",
            "command": "claude plugin add https://github.com/himanshu5trpth/mission-improbable",
        },
        "antigravity": {
            "marketplace": ".agents/plugins/marketplace.json",
            "mcpServers": {
                "mission-improbable": {
                    "command": "python",
                    "args": ["-m", "mission_improbable.cli", "mcp"],
                }
            },
        },
        "codex": {
            "skill": "skills/mission/SKILL.md",
            "cli": "mission --dry-run demo",
        },
    }[host]
    _emit(json.dumps(snippet, indent=2), args.output, policy, args.quiet)
    return 0


def build_parser() -> argparse.ArgumentParser:
    common = argparse.ArgumentParser(add_help=False)
    common.add_argument("--config", default=argparse.SUPPRESS, help="Path to custom MissionSpec JSON inside workspace.")
    common.add_argument("--output", "-o", default=argparse.SUPPRESS, help="Write report output to a contained workspace file.")
    common.add_argument(
        "--format",
        "-f",
        choices=["text", "json", "jsonld", "markdown", "html"],
        default=argparse.SUPPRESS,
        help="Output format (default: text).",
    )
    common.add_argument("--verbose", "-v", action="store_true", default=argparse.SUPPRESS, help="Enable verbose diagnostics.")
    common.add_argument("--quiet", "-q", action="store_true", default=argparse.SUPPRESS, help="Suppress status banners.")
    common.add_argument("--dry-run", action="store_true", default=argparse.SUPPRESS, help="Simulate without mutating workspace state.")
    common.add_argument("--no-color", action="store_true", default=argparse.SUPPRESS, help="Disable ANSI terminal colors.")
    common.add_argument("--seed", type=int, default=argparse.SUPPRESS, help="Deterministic PRNG seed override.")
    common.add_argument("--trials", type=int, default=argparse.SUPPRESS, help="Monte Carlo trial count (default: 200).")
    common.add_argument("--inject-failure", default=argparse.SUPPRESS, help="Inject failure as STEP_ID:REASON (e.g. primary_api_ds:checksum_mismatch).")
    common.add_argument("--approve", default=argparse.SUPPRESS, help="Path to digest-bound ActionIntent JSON for live execution.")
    common.add_argument("--solver", choices=["auto", "ssgs", "cpsat"], default=argparse.SUPPRESS, help="Scheduling backend for plan: auto, ssgs (built-in heuristic), or cpsat (OR-Tools, optional).")
    common.add_argument("--time-limit", type=float, default=argparse.SUPPRESS, help="CP-SAT time limit in seconds (default: 30).")

    parser = argparse.ArgumentParser(
        prog="mission",
        description="Mission Improbable — neurosymbolic planner, RCPSP scheduler, and local subgraph repair engine.",
    )
    parser.add_argument("--version", action="version", version=f"mission-improbable {__version__}")
    parser.add_argument("--config", default=None, help="Path to custom MissionSpec JSON inside workspace.")
    parser.add_argument("--output", "-o", default=None, help="Write report output to a contained workspace file.")
    parser.add_argument(
        "--format",
        "-f",
        choices=["text", "json", "jsonld", "markdown", "html"],
        default="text",
        help="Output format (default: text).",
    )
    parser.add_argument("--verbose", "-v", action="store_true", help="Enable verbose diagnostics.")
    parser.add_argument("--quiet", "-q", action="store_true", help="Suppress status banners.")
    parser.add_argument("--dry-run", action="store_true", help="Simulate without mutating workspace state.")
    parser.add_argument("--no-color", action="store_true", help="Disable ANSI terminal colors.")
    parser.add_argument("--seed", type=int, default=None, help="Deterministic PRNG seed override.")
    parser.add_argument("--trials", type=int, default=200, help="Monte Carlo trial count (default: 200).")
    parser.add_argument("--inject-failure", default=None, help="Inject failure as STEP_ID:REASON (e.g. primary_api_ds:checksum_mismatch).")
    parser.add_argument("--approve", default=None, help="Path to digest-bound ActionIntent JSON for live execution.")
    parser.add_argument("--solver", choices=["auto", "ssgs", "cpsat"], default="auto", help="Scheduling backend for plan: auto, ssgs (built-in heuristic), or cpsat (OR-Tools, optional).")
    parser.add_argument("--time-limit", type=float, default=30.0, help="CP-SAT time limit in seconds (default: 30).")

    sub = parser.add_subparsers(dest="command", required=True)
    for name, help_txt in [
        ("doctor", "Check runtime readiness and policy defaults."),
        ("demo", "Run the built-in benchmark replication + mid-run repair demo."),
        ("inspect", "Inspect mission brief, digest, resources, and acceptance criteria."),
        ("check", "Run reality check: DAG acyclicity, resources, and symbolic reachability."),
        ("plan", "Compute CPM critical path and deterministic RCPSP schedule."),
        ("simulate", "Run seeded Monte Carlo makespan & deadline-hit simulation."),
        ("approve", "Mint a digest-bound ActionIntent JSON for live execution."),
        ("run", "Execute mission (requires --dry-run or --approve ActionIntent)."),
        ("repair", "Execute with mid-run failure and local subgraph repair."),
        ("explain", "Explain critical path and local subgraph repair decisions."),
        ("verify", "Verify SQLite hash-chained event log integrity."),
        ("export", "Export mission dossier (defaults to JSON-LD)."),
        ("export-pddl", "Export PDDL 2.1 domain/problem files for the mission DAG."),
        ("mcp", "Start stdio JSON-RPC 2.0 MCP server."),
    ]:
        p = sub.add_parser(name, parents=[common], help=help_txt)
        if name == "export-pddl":
            p.add_argument("--domain-out", default=None, help="Write PDDL domain to this contained workspace path.")
            p.add_argument("--problem-out", default=None, help="Write PDDL problem to this contained workspace path.")
            p.add_argument("--override", action="append", default=[], metavar="GROUP=STEP_ID", help="Select an OR-branch step (repeatable), e.g. dataset_source=mirror_local_ds.")
    ih = sub.add_parser("install-host", parents=[common], help="Print host integration config for claude, antigravity, or codex.")
    ih.add_argument("host", choices=["claude", "antigravity", "codex"])
    return parser


def main(argv: list[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    policy = WorkspacePolicy(root_dir=Path.cwd(), read_only=True)

    try:
        cmd = args.command
        if cmd == "doctor":
            return _cmd_doctor(args, policy)
        if cmd == "inspect":
            return _cmd_inspect(args, policy)
        if cmd == "check":
            return _cmd_check(args, policy)
        if cmd == "plan":
            return _cmd_plan(args, policy)
        if cmd == "simulate":
            return _cmd_simulate(args, policy)
        if cmd == "approve":
            return _cmd_approve(args, policy)
        if cmd in ("demo", "run", "repair"):
            return _cmd_demo_run_repair(args, policy, cmd)
        if cmd == "explain":
            return _cmd_explain(args, policy)
        if cmd == "verify":
            return _cmd_verify(args, policy)
        if cmd == "export":
            return _cmd_export(args, policy)
        if cmd == "export-pddl":
            return _cmd_export_pddl(args, policy)
        if cmd == "mcp":
            return serve_stdio()
        if cmd == "install-host":
            return _cmd_install_host(args, policy)
        parser.print_help()
        return 1
    except (MissionError, PolicyError, ValueError) as exc:
        print(f"Error: {exc}", file=sys.stderr)
        return 2


if __name__ == "__main__":
    raise SystemExit(main())
