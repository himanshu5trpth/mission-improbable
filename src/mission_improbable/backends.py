"""Optional backend adapters: PDDL 2.1 exporter and OR-Tools CP-SAT RCPSP solver.

The PDDL exporter uses only the standard library, so it is always available. It
maps a :class:`~mission_improbable.engine.MissionSpec` onto a PDDL 2.1 temporal
domain/problem pair:

* every active ``ActionSchema`` becomes a ``:durative-action`` whose fixed
  duration is the PERT expected duration (``DurationDist.expected``);
* symbolic preconditions and effects become ``fact-true`` conditions/effects,
  and DAG edges become ``step-done`` precedence conditions;
* renewable resources are tracked with a ``resource-usage`` fluent (increased
  at start, decreased at end, guarded by ``resource-capacity``), consumable
  resources with a ``resource-remaining`` fluent, and joint hyperedges with a
  per-hyperedge ``hyperedge-usage`` fluent guarded by ``hyperedge-limit``;
* the problem goal is the union of acceptance-criterion facts and the metric
  is ``minimize (total-time)``.

Inactive OR-branch alternatives (fallbacks) are excluded, matching
``schedule_mission`` semantics; pass ``overrides`` to export a repaired branch
selection instead.

The CP-SAT solver is optional: OR-Tools is imported lazily and is only needed
when the ``solvers`` extra is installed (``pip install
"mission-improbable[solvers]"``). When it is absent, requesting CP-SAT raises
:class:`BackendUnavailableError`; the ``"auto"`` dispatch falls back to the
built-in SSGS heuristic in ``engine.schedule_mission``.
"""

from __future__ import annotations

import re
from collections import defaultdict
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from .engine import (
    MissionError,
    MissionSpec,
    ScheduleResult,
    ScheduledStep,
    _active_steps_and_edges,
    _topological_sort,
    schedule_mission,
)

__all__ = [
    "BackendUnavailableError",
    "PddlExport",
    "available_backends",
    "export_pddl",
    "export_pddl_domain",
    "export_pddl_problem",
    "ortools_available",
    "schedule_with_cpsat",
    "schedule_with_optional_backend",
    "solve_rcpsp_with_cpsat",
    "solve_with_cp_sat",
    "write_pddl_files",
]


class BackendUnavailableError(MissionError):
    """Raised when an optional backend (OR-Tools CP-SAT) is not installed."""


# ---------------------------------------------------------------------------
# OR-Tools availability
# ---------------------------------------------------------------------------


def ortools_available() -> bool:
    """Return True when the optional ``ortools`` package can be imported."""
    try:
        import ortools  # noqa: F401
    except ImportError:
        return False
    return True


def available_backends() -> dict[str, bool]:
    """Report which scheduling/export backends are usable in this process."""
    return {"ssgs": True, "pddl": True, "cpsat": ortools_available()}


def _load_cp_model() -> Any:
    try:
        from ortools.sat.python import cp_model
    except ImportError as exc:
        raise BackendUnavailableError(
            "OR-Tools CP-SAT is not installed. Install the optional solvers "
            "extra: pip install \"mission-improbable[solvers]\" "
            "(or: pip install ortools)."
        ) from exc
    return cp_model


# ---------------------------------------------------------------------------
# Numeric scaling helpers (CP-SAT is integer-only)
# ---------------------------------------------------------------------------


def _scale_for(values: list[float]) -> int:
    """Smallest power-of-ten scale making every value integral (fallback 1000)."""
    for scale in (1, 10, 100, 1000, 10_000, 100_000, 1_000_000):
        if all(abs(v * scale - round(v * scale)) < 1e-6 for v in values if v):
            return scale
    return 1000


def _scaled(value: float, scale: int) -> int:
    return int(round(value * scale))


# ---------------------------------------------------------------------------
# OR-Tools CP-SAT RCPSP solver
# ---------------------------------------------------------------------------


def solve_with_cp_sat(
    spec: MissionSpec,
    overrides: dict[str, str] | None = None,
    duration_override: dict[str, float] | None = None,
    time_limit_seconds: float | None = 30.0,
    workers: int | None = None,
) -> ScheduleResult:
    """Solve the active RCPSP instance optimally with OR-Tools CP-SAT.

    Precedence edges, renewable ``AddCumulative`` envelopes, consumable
    totals, and joint-hyperedge cumulative caps are modelled directly;
    the objective is minimum makespan. Deadline/budget stay soft, exactly
    as in ``schedule_mission``: they are reported as violations instead of
    making the model infeasible. Returns a ``ScheduleResult`` identical in
    shape to the SSGS one (CPM slack bounds included), so callers can swap
    solvers freely. Raises :class:`BackendUnavailableError` when OR-Tools
    is not installed and :class:`MissionError` when CP-SAT proves the
    instance infeasible or does not solve it within the time limit.
    """
    cp_model = _load_cp_model()

    active, active_edges = _active_steps_and_edges(spec, overrides=overrides)
    topo, cycle_nodes = _topological_sort(list(active.keys()), active_edges)
    if cycle_nodes is not None:
        raise MissionError(f"Cannot schedule cyclic graph: {cycle_nodes}")
    if not topo:
        return schedule_mission(spec, overrides=overrides, duration_override=duration_override)

    durations = {
        sid: (
            duration_override[sid]
            if duration_override and sid in duration_override
            else active[sid].duration.expected
        )
        for sid in topo
    }
    time_scale = _scale_for(list(durations.values()))
    sizes = {sid: max(0, _scaled(durations[sid], time_scale)) for sid in topo}
    horizon = sum(sizes.values())

    model = cp_model.CpModel()
    starts: dict[str, Any] = {}
    ends: dict[str, Any] = {}
    intervals: dict[str, Any] = {}
    for sid in topo:
        starts[sid] = model.NewIntVar(0, horizon, f"start_{sid}")
        ends[sid] = model.NewIntVar(0, horizon, f"end_{sid}")
        # NewIntervalVar links start/size/end; a fixed-size interval would
        # create its own unlinked end variable.
        new_interval = getattr(model, "NewIntervalVar", None) or model.new_interval_var
        intervals[sid] = new_interval(starts[sid], sizes[sid], ends[sid], f"interval_{sid}")

    for u, v in active_edges:
        model.Add(ends[u] <= starts[v])

    res_map = {r.name: r for r in spec.resources}
    # Per-resource integer scales (capacities/demands/limits may be fractional).
    resource_scales: dict[str, int] = {}
    for r in spec.resources:
        values = [r.capacity]
        values += [active[sid].resources.get(r.name, 0.0) for sid in topo]
        values += [h.max_concurrent_demand for h in spec.hyperedges if h.resource == r.name]
        resource_scales[r.name] = _scale_for(values)

    for r in spec.resources:
        scale = resource_scales[r.name]
        demands = {
            sid: _scaled(active[sid].resources.get(r.name, 0.0), scale) for sid in topo
        }
        if r.kind == "renewable":
            ivs = [intervals[sid] for sid in topo if demands[sid] > 0]
            if ivs:
                model.AddCumulative(ivs, [demands[sid] for sid in topo if demands[sid] > 0],
                                    _scaled(r.capacity, scale))
        elif r.kind == "consumable":
            model.Add(sum(demands.values()) <= _scaled(r.capacity, scale))

    for h in spec.hyperedges:
        if h.resource not in res_map:
            continue  # compile_mission reports this; solver skips unknown envelopes
        scale = resource_scales[h.resource]
        members = [sid for sid in h.step_ids if sid in active]
        ivs, dems = [], []
        for sid in members:
            d = _scaled(active[sid].resources.get(h.resource, 0.0), scale)
            if d > 0:
                ivs.append(intervals[sid])
                dems.append(d)
        if ivs:
            model.AddCumulative(ivs, dems, _scaled(h.max_concurrent_demand, scale))

    makespan_var = model.NewIntVar(0, horizon, "makespan")
    model.AddMaxEquality(makespan_var, list(ends.values()))
    model.Minimize(makespan_var)

    solver = cp_model.CpSolver()
    if time_limit_seconds is not None:
        solver.parameters.max_time_in_seconds = float(time_limit_seconds)
    if workers is not None and hasattr(solver.parameters, "num_search_workers"):
        solver.parameters.num_search_workers = int(workers)
    status = solver.Solve(model)
    try:
        status_name = solver.StatusName(status)
    except Exception:  # pragma: no cover - older/newer ortools spellings
        status_name = str(status)
    if status not in (cp_model.OPTIMAL, cp_model.FEASIBLE):
        limit = f" within {time_limit_seconds}s" if time_limit_seconds is not None else ""
        raise MissionError(
            f"OR-Tools CP-SAT found no feasible RCPSP schedule (status={status_name})"
            f"{limit}; check consumable totals and per-step resource demands "
            "against capacities (see compile_mission)."
        )

    scheduled_intervals = {
        sid: (
            round(solver.Value(starts[sid]) / time_scale, 4),
            round(solver.Value(ends[sid]) / time_scale, 4),
        )
        for sid in topo
    }
    return _schedule_result_from_intervals(spec, active, topo, active_edges, durations, scheduled_intervals)


# Friendly aliases matching the "solvers" extra / CP-SAT naming.
solve_rcpsp_with_cpsat = solve_with_cp_sat
schedule_with_cpsat = solve_with_cp_sat


def schedule_with_optional_backend(
    spec: MissionSpec,
    backend: str = "auto",
    overrides: dict[str, str] | None = None,
    duration_override: dict[str, float] | None = None,
    time_limit_seconds: float | None = 30.0,
    cpsat_min_steps: int = 50,
    workers: int | None = None,
) -> ScheduleResult:
    """Dispatch to SSGS or CP-SAT.

    ``backend="ssgs"``/``"heuristic"`` always uses the built-in heuristic;
    ``"cpsat"``/``"cp-sat"``/``"ortools"`` requires OR-Tools; ``"auto"``
    uses CP-SAT only when it is installed and the active instance has at
    least ``cpsat_min_steps`` steps (large instances where the exact solver
    pays off), otherwise SSGS.
    """
    normalized = backend.strip().lower()
    if normalized in ("ssgs", "heuristic", "builtin"):
        return schedule_mission(spec, overrides=overrides, duration_override=duration_override)
    if normalized in ("cpsat", "cp-sat", "ortools"):
        return solve_with_cp_sat(
            spec,
            overrides=overrides,
            duration_override=duration_override,
            time_limit_seconds=time_limit_seconds,
            workers=workers,
        )
    if normalized == "auto":
        active, _ = _active_steps_and_edges(spec, overrides=overrides)
        if len(active) >= cpsat_min_steps and ortools_available():
            return solve_with_cp_sat(
                spec,
                overrides=overrides,
                duration_override=duration_override,
                time_limit_seconds=time_limit_seconds,
                workers=workers,
            )
        return schedule_mission(spec, overrides=overrides, duration_override=duration_override)
    raise ValueError(f"Unknown backend '{backend}'. Choose from: auto, ssgs, cpsat.")


def _schedule_result_from_intervals(
    spec: MissionSpec,
    active: dict[str, Any],
    topo: list[str],
    active_edges: list[tuple[str, str]],
    durations: dict[str, float],
    scheduled_intervals: dict[str, tuple[float, float]],
) -> ScheduleResult:
    """Build a ScheduleResult (CPM bounds, peaks, violations) around given times."""
    preds: dict[str, list[str]] = defaultdict(list)
    succs: dict[str, list[str]] = defaultdict(list)
    for u, v in active_edges:
        preds[v].append(u)
        succs[u].append(v)

    es: dict[str, float] = {}
    ef: dict[str, float] = {}
    for sid in topo:
        es[sid] = max((ef[p] for p in preds[sid]), default=0.0)
        ef[sid] = round(es[sid] + durations[sid], 4)
    cpm_makespan = max(ef.values(), default=0.0)
    ls: dict[str, float] = {}
    lf: dict[str, float] = {}
    for sid in reversed(topo):
        lf[sid] = min((ls[c] for c in succs[sid]), default=cpm_makespan)
        ls[sid] = round(lf[sid] - durations[sid], 4)
    slack = {sid: round(ls[sid] - es[sid], 4) for sid in topo}
    critical_path = [sid for sid in topo if abs(slack[sid]) <= 1e-6]

    res_map = {r.name: r for r in spec.resources}
    makespan = round(max((end for (_, end) in scheduled_intervals.values()), default=0.0), 3)
    total_cost = round(sum(active[sid].cost for sid in topo), 3)

    peak_util: dict[str, float] = {r.name: 0.0 for r in spec.resources}
    consumable_used: dict[str, float] = {
        r.name: 0.0 for r in spec.resources if r.kind == "consumable"
    }
    for pt in sorted({s for s, _ in scheduled_intervals.values()}):
        usage_pt: dict[str, float] = defaultdict(float)
        for sid, (st, en) in scheduled_intervals.items():
            if st <= pt < en:
                for rname, qty in active[sid].resources.items():
                    if rname in res_map and res_map[rname].kind == "renewable":
                        usage_pt[rname] += qty
        for rname, used in usage_pt.items():
            peak_util[rname] = max(peak_util[rname], used)
    for sid in topo:
        for rname, qty in active[sid].resources.items():
            if rname in consumable_used:
                consumable_used[rname] += qty
                peak_util[rname] = consumable_used[rname]

    violations: list[str] = []
    if total_cost > spec.budget + 1e-9:
        violations.append(f"Total cost {total_cost} exceeds budget {spec.budget}.")
    if makespan > spec.deadline + 1e-9:
        violations.append(f"Makespan {makespan}m exceeds deadline {spec.deadline}m.")
    for rname, used in consumable_used.items():
        cap = res_map[rname].capacity
        if used > cap + 1e-9:
            violations.append(f"Consumable resource '{rname}' usage {used} exceeds capacity {cap}.")

    scheduled_steps: dict[str, ScheduledStep] = {}
    for sid in topo:
        st, en = scheduled_intervals[sid]
        s = active[sid]
        scheduled_steps[sid] = ScheduledStep(
            step_id=sid,
            title=s.title,
            phase=s.phase,
            start_t=st,
            end_t=en,
            duration_t=durations[sid],
            cost=s.cost,
            es=es[sid],
            ef=ef[sid],
            ls=ls[sid],
            lf=lf[sid],
            slack=slack[sid],
            critical=(sid in critical_path),
            is_fallback=s.is_fallback,
            branch_group=s.branch_group,
            resources=dict(s.resources),
        )

    return ScheduleResult(
        active_step_ids=topo,
        topo_order=topo,
        steps=scheduled_steps,
        critical_path=critical_path,
        makespan=makespan,
        total_cost=total_cost,
        peak_utilization=peak_util,
        consumable_used=consumable_used,
        feasible=len(violations) == 0,
        violations=violations,
    )


# ---------------------------------------------------------------------------
# PDDL 2.1 exporter
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class PddlExport:
    """A generated PDDL domain/problem pair plus their declared names."""

    domain: str
    problem: str
    domain_name: str
    problem_name: str


class _SymbolMap:
    """Deterministic raw-name -> PDDL-symbol mapping with collision suffixes."""

    def __init__(self, fallback_prefix: str) -> None:
        self._prefix = fallback_prefix
        self._by_raw: dict[str, str] = {}
        self._used: set[str] = set()

    def symbol(self, raw: str) -> str:
        raw = str(raw)
        if raw in self._by_raw:
            return self._by_raw[raw]
        sym = re.sub(r"[^a-zA-Z0-9_-]", "-", raw).strip("-") or self._prefix
        if sym[0].isdigit():
            sym = f"{self._prefix}-{sym}"
        base, n = sym, 2
        while sym in self._used:
            sym = f"{base}-{n}"
            n += 1
        self._by_raw[raw] = sym
        self._used.add(sym)
        return sym


def _num(value: float) -> str:
    f = float(value)
    if f == int(f):
        return str(int(f))
    return ("%.6f" % f).rstrip("0")


def _comment(text: str) -> str:
    return " ".join(text.split()).replace(";", ",")


@dataclass
class _PddlContext:
    spec: MissionSpec
    active: dict[str, Any]
    active_edges: list[tuple[str, str]]
    topo: list[str]
    preds: dict[str, list[str]]
    hyperedges: list[Any]  # hyperedges restricted to active steps (non-empty)
    facts: list[str]
    step_sym: _SymbolMap
    resource_sym: _SymbolMap
    fact_sym: _SymbolMap
    hyperedge_sym: _SymbolMap
    domain_name: str


def _pddl_context(spec: MissionSpec, overrides: dict[str, str] | None) -> _PddlContext:
    active, active_edges = _active_steps_and_edges(spec, overrides=overrides)
    topo, cycle_nodes = _topological_sort(list(active.keys()), active_edges)
    if cycle_nodes is not None:
        raise MissionError(f"Cannot export cyclic mission to PDDL: {cycle_nodes}")

    preds: dict[str, list[str]] = defaultdict(list)
    for u, v in active_edges:
        preds[v].append(u)

    hyperedges = [
        h for h in spec.hyperedges if any(sid in active for sid in h.step_ids)
    ]

    fact_set = set(spec.initial_facts)
    for step in active.values():
        fact_set.update(step.preconditions)
        fact_set.update(step.effects)
    for crit in spec.acceptance:
        fact_set.update(crit.required_facts)

    step_sym = _SymbolMap("step")
    for sid in topo:
        step_sym.symbol(sid)
    resource_sym = _SymbolMap("resource")
    for r in spec.resources:
        resource_sym.symbol(r.name)
    fact_sym = _SymbolMap("fact")
    facts = sorted(fact_set)
    for f in facts:
        fact_sym.symbol(f)
    hyperedge_sym = _SymbolMap("hyperedge")
    for h in hyperedges:
        hyperedge_sym.symbol(h.edge_id)

    mission_sym = _SymbolMap("mission").symbol(spec.mission_id)
    return _PddlContext(
        spec=spec,
        active=active,
        active_edges=active_edges,
        topo=topo,
        preds=dict(preds),
        hyperedges=hyperedges,
        facts=facts,
        step_sym=step_sym,
        resource_sym=resource_sym,
        fact_sym=fact_sym,
        hyperedge_sym=hyperedge_sym,
        domain_name=mission_sym,
    )


def export_pddl_domain(
    spec: MissionSpec, overrides: dict[str, str] | None = None
) -> str:
    """Export the temporal (durative-action) PDDL 2.1 domain for ``spec``."""
    return _export_pddl(spec, overrides).domain


def export_pddl_problem(
    spec: MissionSpec, overrides: dict[str, str] | None = None
) -> str:
    """Export the PDDL 2.1 problem (objects are the domain constants)."""
    return _export_pddl(spec, overrides).problem


def export_pddl(
    spec: MissionSpec, overrides: dict[str, str] | None = None
) -> PddlExport:
    """Export both files; see module docstring for the encoding."""
    return _export_pddl(spec, overrides)


def write_pddl_files(
    spec: MissionSpec,
    domain_path: str | Path,
    problem_path: str | Path,
    overrides: dict[str, str] | None = None,
) -> tuple[Path, Path]:
    """Write domain/problem files to explicit paths (containment is caller's job)."""
    export = export_pddl(spec, overrides=overrides)
    domain_p, problem_p = Path(domain_path), Path(problem_path)
    domain_p.write_text(export.domain, encoding="utf-8")
    problem_p.write_text(export.problem, encoding="utf-8")
    return domain_p, problem_p


def _export_pddl(spec: MissionSpec, overrides: dict[str, str] | None) -> PddlExport:
    ctx = _pddl_context(spec, overrides)
    domain = _render_domain(ctx)
    problem = _render_problem(ctx)
    return PddlExport(
        domain=domain,
        problem=problem,
        domain_name=ctx.domain_name,
        problem_name=f"{ctx.domain_name}-problem",
    )


def _render_domain(ctx: _PddlContext) -> str:
    spec = ctx.spec
    res_map = {r.name: r for r in spec.resources}
    lines: list[str] = [
        f";; PDDL 2.1 domain generated by mission-improbable from mission "
        f"'{_comment(spec.mission_id)}' (digest {spec.digest()[:16]}...).",
        f";; Active steps: {len(ctx.topo)}; inactive fallback steps are excluded "
        f"(pass overrides to export a repaired branch selection).",
        f"(define (domain {ctx.domain_name})",
        "  (:requirements :typing :durative-actions :fluents)",
        "  (:types step resource fact hyperedge)",
    ]

    # Constants: every step/resource/fact/hyperedge is a domain constant so the
    # per-step durative actions below can reference their own objects.
    const_groups: list[str] = []
    if ctx.topo:
        const_groups.append(
            " ".join(ctx.step_sym.symbol(s) for s in ctx.topo) + " - step"
        )
    if spec.resources:
        const_groups.append(
            " ".join(ctx.resource_sym.symbol(r.name) for r in spec.resources) + " - resource"
        )
    if ctx.facts:
        const_groups.append(" ".join(ctx.fact_sym.symbol(f) for f in ctx.facts) + " - fact")
    if ctx.hyperedges:
        const_groups.append(
            " ".join(ctx.hyperedge_sym.symbol(h.edge_id) for h in ctx.hyperedges) + " - hyperedge"
        )
    if const_groups:
        lines.append("  (:constants")
        for group in const_groups:
            lines.append(f"    {group}")
        lines.append("  )")

    lines += [
        "  (:predicates",
        "    (step-done ?t - step)",
        "    (fact-true ?f - fact)",
        "  )",
        "  (:functions",
        "    (task-duration ?t - step)",
        "    (task-cost ?t - step)",
        "    (resource-capacity ?r - resource)",
        "    (resource-usage ?r - resource)   ; renewable envelope in use",
        "    (resource-remaining ?r - resource) ; consumable envelope left",
        "    (resource-demand ?t - step ?r - resource)",
        "    (hyperedge-usage ?h - hyperedge)",
        "    (hyperedge-limit ?h - hyperedge)",
        "    (hyperedge-demand ?h - hyperedge ?t - step)",
        "    (mission-cost)",
        "  )",
    ]

    for sid in ctx.topo:
        step = ctx.active[sid]
        s_sym = ctx.step_sym.symbol(sid)
        dur = step.duration
        lines.append(
            f"  ;; {sid}: {_comment(step.title)} "
            f"[branch_group={step.branch_group}, fallback={step.is_fallback}, "
            f"duration min/mode/max={_num(dur.min_t)}/{_num(dur.mode_t)}/{_num(dur.max_t)}, "
            f"expected={_num(dur.expected)}]"
        )
        lines.append(f"  (:durative-action {s_sym}")
        lines.append("    :parameters ()")
        lines.append(f"    :duration (= ?duration (task-duration {s_sym}))")
        lines.append("    :condition (and")
        for f in step.preconditions:
            lines.append(f"      (at start (fact-true {ctx.fact_sym.symbol(f)}))")
        for p in sorted(ctx.preds.get(sid, [])):
            lines.append(f"      (at start (step-done {ctx.step_sym.symbol(p)}))")
        for rname in sorted(step.resources):
            qty = step.resources[rname]
            if qty <= 0 or rname not in res_map:
                continue
            r_sym = ctx.resource_sym.symbol(rname)
            if res_map[rname].kind == "consumable":
                lines.append(
                    f"      (at start (>= (resource-remaining {r_sym}) "
                    f"(resource-demand {s_sym} {r_sym})))"
                )
            else:
                lines.append(
                    f"      (at start (<= (+ (resource-usage {r_sym}) "
                    f"(resource-demand {s_sym} {r_sym})) (resource-capacity {r_sym})))"
                )
        for h in ctx.hyperedges:
            if sid not in h.step_ids:
                continue
            if step.resources.get(h.resource, 0.0) <= 0:
                continue
            h_sym = ctx.hyperedge_sym.symbol(h.edge_id)
            lines.append(
                f"      (at start (<= (+ (hyperedge-usage {h_sym}) "
                f"(hyperedge-demand {h_sym} {s_sym})) (hyperedge-limit {h_sym})))"
            )
        lines.append(
            f"      (at start (<= (+ (mission-cost) (task-cost {s_sym})) {_num(spec.budget)}))"
        )
        lines.append("    )")
        lines.append("    :effect (and")
        for rname in sorted(step.resources):
            qty = step.resources[rname]
            if qty <= 0 or rname not in res_map:
                continue
            r_sym = ctx.resource_sym.symbol(rname)
            if res_map[rname].kind == "consumable":
                lines.append(
                    f"      (at start (decrease (resource-remaining {r_sym}) "
                    f"(resource-demand {s_sym} {r_sym})))"
                )
            else:
                lines.append(
                    f"      (at start (increase (resource-usage {r_sym}) "
                    f"(resource-demand {s_sym} {r_sym})))"
                )
                lines.append(
                    f"      (at end (decrease (resource-usage {r_sym}) "
                    f"(resource-demand {s_sym} {r_sym})))"
                )
        for h in ctx.hyperedges:
            if sid not in h.step_ids:
                continue
            if step.resources.get(h.resource, 0.0) <= 0:
                continue
            h_sym = ctx.hyperedge_sym.symbol(h.edge_id)
            lines.append(
                f"      (at start (increase (hyperedge-usage {h_sym}) "
                f"(hyperedge-demand {h_sym} {s_sym})))"
            )
            lines.append(
                f"      (at end (decrease (hyperedge-usage {h_sym}) "
                f"(hyperedge-demand {h_sym} {s_sym})))"
            )
        lines.append(f"      (at start (increase (mission-cost) (task-cost {s_sym})))")
        for f in step.effects:
            lines.append(f"      (at end (fact-true {ctx.fact_sym.symbol(f)}))")
        lines.append(f"      (at end (step-done {s_sym}))")
        lines.append("    )")
        lines.append("  )")

    lines.append(")")
    return "\n".join(lines) + "\n"


def _render_problem(ctx: _PddlContext) -> str:
    spec = ctx.spec
    problem_name = f"{ctx.domain_name}-problem"
    lines: list[str] = [
        f";; PDDL 2.1 problem generated by mission-improbable for mission "
        f"'{_comment(spec.mission_id)}' (budget {_num(spec.budget)}, "
        f"deadline {_num(spec.deadline)}).",
        ";; Objects are the constants declared in the domain; unlisted "
        "resource/hyperedge demands are 0.",
        f"(define (problem {problem_name})",
        f"  (:domain {ctx.domain_name})",
        "  (:init",
    ]
    for f in spec.initial_facts:
        lines.append(f"    (fact-true {ctx.fact_sym.symbol(f)})")
    for r in spec.resources:
        r_sym = ctx.resource_sym.symbol(r.name)
        lines.append(f"    (= (resource-capacity {r_sym}) {_num(r.capacity)})")
        lines.append(f"    (= (resource-remaining {r_sym}) {_num(r.capacity)})")
        lines.append(f"    (= (resource-usage {r_sym}) 0)")
    for sid in ctx.topo:
        step = ctx.active[sid]
        s_sym = ctx.step_sym.symbol(sid)
        lines.append(f"    (= (task-duration {s_sym}) {_num(step.duration.expected)})")
        lines.append(f"    (= (task-cost {s_sym}) {_num(step.cost)})")
        for rname in sorted(step.resources):
            qty = step.resources[rname]
            if qty > 0:
                lines.append(
                    f"    (= (resource-demand {s_sym} {ctx.resource_sym.symbol(rname)}) {_num(qty)})"
                )
    for h in ctx.hyperedges:
        h_sym = ctx.hyperedge_sym.symbol(h.edge_id)
        lines.append(f"    (= (hyperedge-limit {h_sym}) {_num(h.max_concurrent_demand)})")
        lines.append(f"    (= (hyperedge-usage {h_sym}) 0)")
        for sid in ctx.topo:
            if sid not in h.step_ids:
                continue
            qty = ctx.active[sid].resources.get(h.resource, 0.0)
            if qty > 0:
                lines.append(
                    f"    (= (hyperedge-demand {h_sym} {ctx.step_sym.symbol(sid)}) {_num(qty)})"
                )
    lines.append("    (= (mission-cost) 0)")
    lines.append("  )")

    goal_facts: list[str] = []
    seen: set[str] = set()
    for crit in spec.acceptance:
        for req in crit.required_facts:
            if req not in seen:
                seen.add(req)
                goal_facts.append(req)
    lines.append("  (:goal (and")
    if goal_facts:
        for f in goal_facts:
            lines.append(f"    (fact-true {ctx.fact_sym.symbol(f)})")
    elif ctx.topo:
        lines.append(f"    (step-done {ctx.step_sym.symbol(ctx.topo[-1])})")
    lines.append("  ))")
    lines.append("  (:metric minimize (total-time))")
    lines.append(")")
    return "\n".join(lines) + "\n"
