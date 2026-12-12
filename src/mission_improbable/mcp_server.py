"""Stdio JSON-RPC 2.0 MCP server for Mission Improbable."""

from __future__ import annotations

import json
import sys
from typing import Any

from . import __version__
from .backends import BackendUnavailableError, export_pddl, ortools_available, solve_with_cp_sat
from .engine import (
    MissionSpec,
    build_demo_mission,
    compile_mission,
    explain_execution,
    run_and_repair_mission,
    schedule_mission,
    simulate_monte_carlo,
)
from .reports import execution_to_dict, execution_to_jsonld

TOOLS: list[dict[str, Any]] = [
    {
        "name": "mission_doctor",
        "description": "Check Mission Improbable engine readiness, Python version, and policy defaults.",
        "inputSchema": {"type": "object", "properties": {}, "additionalProperties": False},
    },
    {
        "name": "mission_check",
        "description": "Validate mission DAG acyclicity, resource envelopes, OR-branches, and reachability.",
        "inputSchema": {
            "type": "object",
            "properties": {"use_demo": {"type": "boolean", "default": True}},
        },
    },
    {
        "name": "mission_plan",
        "description": "Compute CPM critical path and RCPSP schedule for a mission.",
        "inputSchema": {
            "type": "object",
            "properties": {"use_demo": {"type": "boolean", "default": True}},
        },
    },
    {
        "name": "mission_simulate",
        "description": "Run seeded Monte Carlo makespan and deadline-hit simulation.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "trials": {"type": "integer", "default": 100},
                "seed": {"type": "integer", "default": 42},
            },
        },
    },
    {
        "name": "mission_run",
        "description": "Dry-run or execute a mission with automatic local subgraph repair on failure.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "dry_run": {"type": "boolean", "default": True},
                "inject_failure_step": {"type": "string", "default": "primary_api_ds"},
                "inject_failure_reason": {"type": "string", "default": "checksum_mismatch"},
            },
        },
    },
    {
        "name": "mission_explain",
        "description": "Return causal explanation of critical path and local subgraph repair decisions.",
        "inputSchema": {"type": "object", "properties": {}},
    },
    {
        "name": "mission_export",
        "description": "Export canonical JSON-LD mission execution dossier.",
        "inputSchema": {"type": "object", "properties": {}},
    },
    {
        "name": "mission_export_pddl",
        "description": "Export PDDL 2.1 domain and problem files for the demo mission DAG.",
        "inputSchema": {"type": "object", "properties": {}},
    },
    {
        "name": "mission_solve_cpsat",
        "description": "Solve the demo RCPSP instance with OR-Tools CP-SAT (optional solvers extra).",
        "inputSchema": {
            "type": "object",
            "properties": {
                "time_limit_seconds": {"type": "number", "default": 30.0},
            },
        },
    },
]


def _handle_tool_call(name: str, args: dict[str, Any]) -> dict[str, Any]:
    spec: MissionSpec = build_demo_mission()
    if name == "mission_doctor":
        return {
            "status": "ok",
            "version": __version__,
            "python": sys.version.split()[0],
            "read_only_default": True,
        }
    if name == "mission_check":
        chk = compile_mission(spec)
        return {
            "valid": chk.valid,
            "plan_digest": chk.plan_digest,
            "active_steps": chk.active_steps,
            "fallback_branches": chk.fallback_branches,
            "errors": chk.errors,
        }
    if name == "mission_plan":
        sched = schedule_mission(spec)
        return {
            "makespan": sched.makespan,
            "total_cost": sched.total_cost,
            "critical_path": sched.critical_path,
            "feasible": sched.feasible,
            "violations": sched.violations,
        }
    if name == "mission_simulate":
        return simulate_monte_carlo(
            spec,
            n_trials=int(args.get("trials", 100)),
            seed=int(args.get("seed", 42)),
        )
    if name == "mission_run":
        step = args.get("inject_failure_step")
        reason = args.get("inject_failure_reason", "checksum_mismatch")
        inj = {step: reason} if step else None
        res = run_and_repair_mission(spec, dry_run=bool(args.get("dry_run", True)), inject_failures=inj)
        return execution_to_dict(res)
    if name == "mission_explain":
        res = run_and_repair_mission(spec, dry_run=True, inject_failures={"primary_api_ds": "checksum_mismatch"})
        return explain_execution(res)
    if name == "mission_export":
        res = run_and_repair_mission(spec, dry_run=True, inject_failures={"primary_api_ds": "checksum_mismatch"})
        return execution_to_jsonld(res)
    if name == "mission_export_pddl":
        exp = export_pddl(spec)
        return {
            "domain_name": exp.domain_name,
            "problem_name": exp.problem_name,
            "domain": exp.domain,
            "problem": exp.problem,
        }
    if name == "mission_solve_cpsat":
        if not ortools_available():
            ssgs = schedule_mission(spec)
            return {
                "available": False,
                "status": "UNAVAILABLE",
                "hint": "Install the optional solvers extra: pip install \"mission-improbable[solvers]\"",
                "ssgs_makespan": ssgs.makespan,
            }
        try:
            sched = solve_with_cp_sat(
                spec, time_limit_seconds=float(args.get("time_limit_seconds", 30.0))
            )
        except BackendUnavailableError as exc:
            return {"available": False, "status": "UNAVAILABLE", "hint": str(exc)}
        return {
            "available": True,
            "status": "SOLVED",
            "makespan": sched.makespan,
            "total_cost": sched.total_cost,
            "feasible": sched.feasible,
            "violations": sched.violations,
            "critical_path": sched.critical_path,
            "steps": {
                sid: {"start_t": s.start_t, "end_t": s.end_t}
                for sid, s in sched.steps.items()
            },
        }
    raise ValueError(f"Unknown tool: {name}")


def handle_jsonrpc_request(req: dict[str, Any]) -> dict[str, Any] | None:
    req_id = req.get("id")
    method = req.get("method", "")
    params = req.get("params") or {}

    if method == "notifications/initialized":
        return None
    if method == "ping":
        return {"jsonrpc": "2.0", "id": req_id, "result": {}}
    if method == "initialize":
        return {
            "jsonrpc": "2.0",
            "id": req_id,
            "result": {
                "protocolVersion": "2025-11-25",
                "capabilities": {"tools": {"listChanged": False}},
                "serverInfo": {"name": "mission-improbable", "version": __version__},
            },
        }
    if method == "tools/list":
        return {"jsonrpc": "2.0", "id": req_id, "result": {"tools": TOOLS}}
    if method == "tools/call":
        tool_name = params.get("name", "")
        tool_args = params.get("arguments") or {}
        try:
            payload = _handle_tool_call(tool_name, tool_args)
            return {
                "jsonrpc": "2.0",
                "id": req_id,
                "result": {
                    "content": [{"type": "text", "text": json.dumps(payload, indent=2)}],
                    "isError": False,
                },
            }
        except Exception as exc:
            return {
                "jsonrpc": "2.0",
                "id": req_id,
                "result": {
                    "content": [{"type": "text", "text": f"Error: {exc}"}],
                    "isError": True,
                },
            }

    return {
        "jsonrpc": "2.0",
        "id": req_id,
        "error": {"code": -32601, "message": f"Method not found: {method}"},
    }


def serve_stdio() -> int:
    for raw_line in sys.stdin:
        line = raw_line.strip()
        if not line:
            continue
        try:
            req = json.loads(line)
        except json.JSONDecodeError as exc:
            resp = {"jsonrpc": "2.0", "id": None, "error": {"code": -32700, "message": str(exc)}}
            sys.stdout.write(json.dumps(resp) + "\n")
            sys.stdout.flush()
            continue
        resp = handle_jsonrpc_request(req)
        if resp is not None:
            sys.stdout.write(json.dumps(resp) + "\n")
            sys.stdout.flush()
    return 0
