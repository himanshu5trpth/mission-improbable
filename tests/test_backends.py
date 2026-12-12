"""Unit tests for the optional PDDL 2.1 exporter and OR-Tools CP-SAT backend."""

import os
import sys
import tempfile
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

from mission_improbable.backends import (
    BackendUnavailableError,
    available_backends,
    export_pddl,
    export_pddl_domain,
    export_pddl_problem,
    ortools_available,
    schedule_with_optional_backend,
    solve_with_cp_sat,
)
from mission_improbable.engine import (
    ActionSchema,
    DurationDist,
    MissionError,
    MissionSpec,
    ResourceSpec,
    build_demo_mission,
    schedule_mission,
)


def _balanced(text: str) -> bool:
    depth = 0
    for ch in text:
        if ch == "(":
            depth += 1
        elif ch == ")":
            depth -= 1
            if depth < 0:
                return False
    return depth == 0


def _large_mission(n: int = 60) -> MissionSpec:
    """Wide DAG: n parallel steps converging into one join step (RCPSP stress)."""
    resources = [
        ResourceSpec("worker", "renewable", 4.0, "slots"),
        ResourceSpec("quota", "consumable", 10000.0, "credits"),
    ]
    steps = [
        ActionSchema(
            step_id=f"task_{i:03d}",
            title=f"Parallel task {i}",
            phase="execute",
            preconditions=["ready"],
            effects=[f"done_{i:03d}"],
            duration=DurationDist(2.0, 3.0, 5.0),
            cost=1.0,
            resources={"worker": 2.0, "quota": 1.0},
        )
        for i in range(n)
    ]
    steps.append(
        ActionSchema(
            step_id="join",
            title="Join",
            phase="verify",
            preconditions=[f"done_{i:03d}" for i in range(n)],
            effects=["joined"],
            duration=DurationDist(1.0, 1.0, 1.0),
            cost=1.0,
            resources={"worker": 1.0},
        )
    )
    edges = [(f"task_{i:03d}", "join") for i in range(n)]
    return MissionSpec(
        mission_id="large-wide",
        title="Large wide mission",
        goal="Finish all parallel tasks.",
        initial_facts=["ready"],
        resources=resources,
        steps=steps,
        edges=edges,
        hyperedges=[],
        acceptance=[],
        budget=10000.0,
        deadline=10000.0,
        seed=1,
    )


class PddlExporterTests(unittest.TestCase):
    def test_domain_structure_and_temporal_actions(self) -> None:
        domain = export_pddl_domain(build_demo_mission())
        self.assertTrue(_balanced(domain))
        self.assertIn("(define (domain demo-benchmark-42)", domain)
        self.assertIn(":durative-actions", domain)
        self.assertIn(":fluents", domain)
        # One durative action per active step; inactive fallback excluded.
        self.assertEqual(domain.count("(:durative-action "), 7)
        self.assertIn("(:durative-action primary_api_ds", domain)
        self.assertNotIn("(:durative-action mirror_local_ds", domain)
        self.assertIn(":duration (= ?duration (task-duration primary_api_ds))", domain)

    def test_domain_resource_envelopes_and_hyperedge(self) -> None:
        domain = export_pddl_domain(build_demo_mission())
        # Renewable envelope guard + usage increase/decrease.
        self.assertIn("(resource-capacity gpu_worker)", domain)
        self.assertIn("(increase (resource-usage gpu_worker)", domain)
        self.assertIn("(decrease (resource-usage gpu_worker)", domain)
        # Consumable envelope.
        self.assertIn("(resource-remaining api_quota)", domain)
        self.assertIn("(decrease (resource-remaining api_quota)", domain)
        # Joint hyperedge fluent, guard and limit.
        self.assertIn("(hyperedge-usage gpu_cap_guard)", domain)
        self.assertIn("(hyperedge-limit gpu_cap_guard)", domain)
        # Precedence + symbolic preconditions/effects preserved.
        self.assertIn("(at start (step-done lit_fetch))", domain)
        self.assertIn("(at start (fact-true protocol_loaded))", domain)
        self.assertIn("(at end (fact-true dataset_verified))", domain)
        self.assertIn("(at end (step-done primary_api_ds))", domain)

    def test_problem_init_goal_and_metric(self) -> None:
        problem = export_pddl_problem(build_demo_mission())
        self.assertTrue(_balanced(problem))
        self.assertIn("(define (problem demo-benchmark-42-problem)", problem)
        self.assertIn("(:domain demo-benchmark-42)", problem)
        self.assertIn("(fact-true mission_brief_ready)", problem)
        self.assertIn("(= (resource-capacity gpu_worker) 2)", problem)
        self.assertIn("(= (resource-remaining api_quota) 50)", problem)
        self.assertIn("(= (resource-usage gpu_worker) 0)", problem)
        self.assertIn("(= (task-duration lit_fetch) 6)", problem)
        self.assertIn("(= (hyperedge-limit gpu_cap_guard) 2)", problem)
        # Acceptance facts form the goal.
        self.assertIn("(fact-true replication_verified)", problem)
        self.assertIn("(:metric minimize (total-time))", problem)

    def test_export_pair_and_override_selects_fallback(self) -> None:
        exp = export_pddl(
            build_demo_mission(), overrides={"dataset_source": "mirror_local_ds"}
        )
        self.assertEqual(exp.domain_name, "demo-benchmark-42")
        self.assertEqual(exp.problem_name, "demo-benchmark-42-problem")
        self.assertIn("(:durative-action mirror_local_ds", exp.domain)
        self.assertNotIn("(:durative-action primary_api_ds", exp.domain)
        self.assertIn("(= (task-duration mirror_local_ds)", exp.problem)

    def test_export_is_deterministic(self) -> None:
        spec = build_demo_mission()
        self.assertEqual(export_pddl(spec), export_pddl(spec))


class CpSatTests(unittest.TestCase):
    def test_missing_ortools_raises_actionable_error(self) -> None:
        if ortools_available():
            self.skipTest("ortools is installed in this environment")
        with self.assertRaises(BackendUnavailableError) as ctx:
            solve_with_cp_sat(build_demo_mission())
        self.assertIn("[solvers]", str(ctx.exception))
        # BackendUnavailableError stays a MissionError for existing handlers.
        self.assertIsInstance(ctx.exception, MissionError)

    @unittest.skipUnless(ortools_available(), "requires the optional solvers extra")
    def test_cpsat_matches_or_beats_ssgs_on_demo(self) -> None:
        spec = build_demo_mission()
        ssgs = schedule_mission(spec)
        cp = solve_with_cp_sat(spec, time_limit_seconds=10.0)
        self.assertTrue(cp.feasible, cp.violations)
        self.assertLessEqual(cp.makespan, ssgs.makespan + 1e-9)
        self.assertEqual(cp.total_cost, ssgs.total_cost)
        # Every interval has its modelled duration and respects precedence.
        for sid, st in cp.steps.items():
            self.assertAlmostEqual(st.end_t - st.start_t, st.duration_t, places=3)
        for u, v in spec.edges:
            if u in cp.steps and v in cp.steps:
                self.assertLessEqual(cp.steps[u].end_t, cp.steps[v].start_t + 1e-9)
        # Renewable envelope respected at every start point.
        for pt in {s.start_t for s in cp.steps.values()}:
            usage = sum(
                s.resources.get("gpu_worker", 0.0)
                for s in cp.steps.values()
                if s.start_t <= pt < s.end_t
            )
            self.assertLessEqual(usage, 2.0 + 1e-9)

    @unittest.skipUnless(ortools_available(), "requires the optional solvers extra")
    def test_cpsat_large_instance(self) -> None:
        spec = _large_mission(30)
        ssgs = schedule_mission(spec)
        cp = solve_with_cp_sat(spec, time_limit_seconds=5.0)
        self.assertTrue(cp.feasible, cp.violations)
        self.assertLessEqual(cp.makespan, ssgs.makespan + 1e-9)
        # 30 tasks x 3m on 2-at-a-time workers => join cannot start before 45m.
        self.assertGreaterEqual(cp.steps["join"].start_t, 45.0 - 1e-9)

    def test_auto_dispatch_falls_back_without_ortools(self) -> None:
        spec = build_demo_mission()
        auto = schedule_with_optional_backend(spec, backend="auto")
        self.assertEqual(auto.makespan, schedule_mission(spec).makespan)

    @unittest.skipUnless(ortools_available(), "requires the optional solvers extra")
    def test_auto_dispatch_uses_cpsat_for_large_instances(self) -> None:
        spec = _large_mission(10)
        auto = schedule_with_optional_backend(
            spec, backend="auto", cpsat_min_steps=5, time_limit_seconds=10.0
        )
        direct = solve_with_cp_sat(spec, time_limit_seconds=10.0)
        self.assertEqual(auto.makespan, direct.makespan)

    def test_unknown_backend_rejected(self) -> None:
        with self.assertRaises(ValueError):
            schedule_with_optional_backend(build_demo_mission(), backend="magic")

    def test_available_backends_shape(self) -> None:
        backends = available_backends()
        self.assertTrue(backends["ssgs"])
        self.assertTrue(backends["pddl"])
        self.assertEqual(backends["cpsat"], ortools_available())


class CliBackendTests(unittest.TestCase):
    def test_export_pddl_writes_contained_files(self) -> None:
        from mission_improbable.cli import main as cli_main

        prev_cwd = os.getcwd()
        with tempfile.TemporaryDirectory() as tmp:
            try:
                os.chdir(tmp)
                rc = cli_main(
                    [
                        "--no-color",
                        "export-pddl",
                        "--domain-out",
                        "mission-domain.pddl",
                        "--problem-out",
                        "mission-problem.pddl",
                        "--override",
                        "dataset_source=mirror_local_ds",
                    ]
                )
                self.assertEqual(rc, 0)
                domain = Path(tmp, "mission-domain.pddl").read_text(encoding="utf-8")
                problem = Path(tmp, "mission-problem.pddl").read_text(encoding="utf-8")
            finally:
                os.chdir(prev_cwd)
        self.assertIn("(:durative-action mirror_local_ds", domain)
        self.assertTrue(_balanced(problem))

    def test_plan_auto_solver_without_ortools_requirement(self) -> None:
        from mission_improbable.cli import main as cli_main

        self.assertEqual(cli_main(["--no-color", "plan", "--solver", "auto"]), 0)
        self.assertEqual(cli_main(["--no-color", "plan", "--solver", "ssgs"]), 0)

    @unittest.skipUnless(ortools_available(), "requires the optional solvers extra")
    def test_plan_cpsat_solver(self) -> None:
        from mission_improbable.cli import main as cli_main

        self.assertEqual(
            cli_main(["--no-color", "plan", "--solver", "cpsat", "--time-limit", "10"]), 0
        )

    def test_mcp_pddl_and_cpsat_tools(self) -> None:
        import json

        from mission_improbable.mcp_server import handle_jsonrpc_request

        pddl_resp = handle_jsonrpc_request(
            {"jsonrpc": "2.0", "id": 1, "method": "tools/call",
             "params": {"name": "mission_export_pddl", "arguments": {}}}
        )
        assert pddl_resp is not None
        payload = json.loads(pddl_resp["result"]["content"][0]["text"])
        self.assertIn("(:durative-action lit_fetch", payload["domain"])

        cpsat_resp = handle_jsonrpc_request(
            {"jsonrpc": "2.0", "id": 2, "method": "tools/call",
             "params": {"name": "mission_solve_cpsat", "arguments": {"time_limit_seconds": 10}}}
        )
        assert cpsat_resp is not None
        cp_payload = json.loads(cpsat_resp["result"]["content"][0]["text"])
        if ortools_available():
            self.assertTrue(cp_payload["available"], cp_payload)
            self.assertGreater(cp_payload["makespan"], 0)
        else:
            self.assertFalse(cp_payload["available"])
            self.assertIn("ssgs_makespan", cp_payload)


if __name__ == "__main__":
    unittest.main()
