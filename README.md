<p align="center">
  <img src="assets/logo.png" width="220" alt="Mission Improbable mascot: navy-and-coral pigeon wearing a mission-control headset and untangling a checklist clipboard"/>
</p>

<h1 align="center">Mission Improbable</h1>

<p align="center"><em>Plans are easy. Surviving reality is harder.</em></p>

<p align="center">
  <a href="LICENSE"><img src="https://img.shields.io/badge/License-MIT-blue.svg" alt="MIT License"/></a>
  <a href="https://github.com/himanshu5trpth/mission-improbable/releases"><img src="https://img.shields.io/badge/Release-v0.1.0-coral.svg" alt="Release v0.1.0"/></a>
  <a href=".claude-plugin/plugin.json"><img src="https://img.shields.io/badge/Platforms-Claude%20%7C%20Antigravity%20%7C%20Codex%20%7C%20CLI-2ec4b6.svg" alt="Supported Platforms"/></a>
  <a href=".github/workflows/ci.yml"><img src="https://github.com/himanshu5trpth/mission-improbable/actions/workflows/ci.yml/badge.svg" alt="CI Status"/></a>
</p>

**Mission Improbable** is a neurosymbolic mission planner, resource-constrained project scheduler (CPM + RCPSP), and local subgraph repair engine for agent workflows and research campaigns. It compiles goals, measurable acceptance criteria, and typed `ActionSchema` templates into a verified directed acyclic graph (DAG) with disjunctive fallback branches, schedules every step against renewable and consumable resource envelopes, and recovers from mid-run failures without discarding valid completed milestones.

### Why it matters and who benefits

Most workflow runners fail in one of two ways: they either crash on the first broken API call and throw away 40 minutes of completed work, or they blindly retry and burn through quota and deadlines.

- **Researchers and students**: Replicate multi-stage experiments, preserve completed ingestion and parsing stages when an upstream dataset mirror fails checksum, and export verifiable JSON-LD provenance receipts.
- **Software and ML engineers**: Validate dependency graphs before spending compute, quantify deadline risk with seeded Monte Carlo simulations, and inspect Plan-Diff repair dossiers.
- **Agent builders**: Expose deterministic planning, scheduling, and repair tools over stdio MCP (JSON-RPC 2.0) with read-only defaults and digest-bound `ActionIntent` approvals.

## How it works

<p align="center">
  <img src="assets/overview.png" width="880" alt="Quick overview diagram showing Mission Brief, Reality Check, Plan B Factory, Safety and Run, Mission Receipts, and the Local Subgraph Repair loop"/>
</p>

1. **Mission Brief & Reality Check**: Compiles goals, `ActionSchema` preconditions/effects, resource capacities, and acceptance criteria into a DAG + OR-branch graph, rejecting cycles and unreachable goals before execution starts.
2. **Plan B Factory**: Computes the Critical Path Method (CPM) slack bounds and a deterministic RCPSP schedule respecting renewable slots, consumable quotas, and joint-resource hyperedges.
3. **Moving Goalposts & Mission Receipts**: Executes steps transactionally, halts safely on `UNKNOWN_EXTERNAL_OUTCOME`, or performs local subgraph repair on recoverable failures while logging every state transition in a SHA-256 hash-chained SQLite WAL store.

## See it run

<p align="center">
  <img src="assets/demo.gif" width="860" alt="Animated walkthrough of Mission Improbable CLI and dark-mode HTML Gantt Repair Dossier"/>
</p>

Full terminal transcript: [assets/demo-transcript.txt](assets/demo-transcript.txt)

## Platform packages

| Platform | Discovery / Entry | Manifest / Skill Path |
| --- | --- | --- |
| **Claude** | `/mission` or plugin marketplace | [.claude-plugin/plugin.json](.claude-plugin/plugin.json), [.claude-plugin/marketplace.json](.claude-plugin/marketplace.json) |
| **Antigravity** | Marketplace + MCP stdio server | [.agents/plugins/marketplace.json](.agents/plugins/marketplace.json), [plugin.json](plugin.json) |
| **ChatGPT / Codex** | Native skill instructions + CLI | [skills/mission/SKILL.md](skills/mission/SKILL.md), [skills/mission-improbable/SKILL.md](skills/mission-improbable/SKILL.md) |
| **CLI / Direct ZIP** | `mission` / `mission.cmd` | [mission](mission), [mission.cmd](mission.cmd), [pyproject.toml](pyproject.toml) |

## Install

### Claude
```bash
claude plugin add https://github.com/himanshu5trpth/mission-improbable
```

### Antigravity
Add the repository or point Antigravity to `.agents/plugins/marketplace.json` and `plugin.json`, or run the MCP server directly:
```bash
python -m mission_improbable.cli mcp
```

### ChatGPT / Codex
Clone the repository and load `skills/mission/SKILL.md`, or run the standalone CLI:
```bash
git clone https://github.com/himanshu5trpth/mission-improbable.git
cd mission-improbable
./mission --dry-run demo
```

### Local pip install
```bash
pip install git+https://github.com/himanshu5trpth/mission-improbable.git
mission --version
```

### Direct ZIP download
Download the archive from GitHub, extract it, and run `mission.cmd --help` (Windows) or `./mission --help` (macOS/Linux). Requires Python 3.11+ with zero mandatory third-party packages.

## Quick start

```bash
# 1. Verify runtime and read-only safety defaults
mission doctor

# 2. Run the built-in benchmark replication demo (mid-run checksum failure + local repair)
mission --dry-run demo

# 3. Export an interactive dark-mode HTML Gantt & Plan-Diff Repair Dossier
mission --dry-run --format html --output dossier.html demo

# 4. Run Monte Carlo makespan percentiles (200 deterministic trials)
mission simulate --trials 200 --seed 42

# 5. Inspect causal explanation and verify hash-chained event log
mission explain
mission verify
```

## Detailed workflow

<p align="center">
  <img src="assets/architecture.png" width="900" alt="Full component architecture diagram showing Input and Brief, Neurosymbolic Core, Safety and Execution, Storage and Outputs, and Legend"/>
</p>

### 1. Input & Brief (`MissionSpec`)
A mission is defined by `initial_facts`, `ResourceSpec` capacities (`renewable` or `consumable`), typed `ActionSchema` steps (preconditions, effects, PERT duration distribution, cost, compensation hook, and optional `branch_group` + `is_fallback`), `JointHyperedge` concurrency caps, and `AcceptanceCriterion` receipts.

### 2. Neurosymbolic Core (`engine.py`)
- **Compiler (`compile_mission`)**: Runs Kahn's topological sort to catch dependency cycles, verifies resource existence and capacity bounds, and checks symbolic forward reachability of every acceptance criterion.
- **CPM & RCPSP Scheduler (`schedule_mission`)**: Computes earliest/latest start-finish bounds and slack, then runs a deterministic Serial Schedule Generation Scheme (SSGS) honoring renewable/consumable limits and joint hyperedges.
- **Local Subgraph Repair (`run_and_repair_mission`)**: When a primary step fails mid-run (for example, `primary_api_ds` failing checksum), completed upstream milestones stay intact, the failed branch swaps to its approved `is_fallback=True` alternative (`mirror_local_ds`), the repaired subgraph is re-validated and re-scheduled, and a `PlanDiff` is recorded.

### 3. Safety & Execution (`policy.py`)
- **Read-only by default**: Mutating runs require `--dry-run` or a SHA-256 digest-bound `ActionIntent` minted via `mission approve`.
- **Workspace containment**: `WorkspacePolicy.resolve_contained` blocks path traversal (`..`) and external file writes.
- **No guessing on ambiguity**: `UNKNOWN_EXTERNAL_OUTCOME` halts execution cleanly and records a diagnostic event.

### 4. Storage & Outputs (`storage.py`, `reports.py`)
- **SQLite WAL Hash-Chain**: Every event is appended with `prev_hash` and `event_hash` (`SHA-256`) so `mission verify` detects any log tampering.
- **Formats**: `text`, `json`, `jsonld` (PROV-O compatible), `markdown`, and `html` (self-contained dark-mode interactive SVG Gantt & Plan-Diff Repair Dossier).

## Commands and options

### Global flags
- `--help`, `--version`
- `--config <path>`: Custom `MissionSpec` JSON inside workspace
- `--output <path>`, `-o`: Write output to a contained workspace file
- `--format {text,json,jsonld,markdown,html}`, `-f`: Output format
- `--dry-run`: Simulate without mutating workspace state
- `--no-color`: Disable ANSI terminal colors
- `--verbose`, `-v` / `--quiet`, `-q`
- `--seed <int>`: Deterministic PRNG seed override
- `--trials <int>`: Monte Carlo trial count (default `200`)
- `--inject-failure <STEP_ID:REASON>`: Inject failure for testing repair
- `--approve <path>`: Path to digest-bound `ActionIntent` JSON

### Subcommands
`doctor`, `demo`, `inspect`, `check`, `plan`, `simulate`, `approve`, `run`, `repair`, `explain`, `verify`, `export`, `export-pddl`, `mcp`, `install-host {claude,antigravity,codex}`

## Optional backends: PDDL 2.1 export and OR-Tools CP-SAT

The PDDL exporter (`mission_improbable.backends`, standard library only) compiles a `MissionSpec` DAG, its resource envelopes, joint hyperedges, and temporal `ActionSchema`s into PDDL 2.1 domain/problem files. Each active step becomes a `:durative-action` with renewable/consumable fluent guards; the problem goal is the union of acceptance facts and the metric is `minimize (total-time)`.

```bash
# Print both files, or write them to contained workspace paths
mission export-pddl
mission export-pddl --domain-out domain.pddl --problem-out problem.pddl
# Export a repaired OR-branch selection instead of the primary steps
mission export-pddl --override dataset_source=mirror_local_ds
```

Large RCPSP instances can be solved exactly with OR-Tools CP-SAT when the optional `solvers` extra is installed. Without it, core commands keep working on the built-in SSGS heuristic.

```bash
pip install "mission-improbable[solvers]"
mission plan --solver cpsat --time-limit 60   # exact CP-SAT (errors if OR-Tools is missing)
mission plan --solver auto                    # CP-SAT for instances with 50+ steps when installed, else SSGS
mission doctor                                # reports OR-Tools availability
```

The same adapters are exposed in Python (`export_pddl`, `solve_with_cp_sat`, `schedule_with_optional_backend`) and as MCP tools (`mission_export_pddl`, `mission_solve_cpsat`).

## Testing

```bash
python -m unittest discover -s tests -v
```

## License

MIT License. Copyright (c) 2026 Himanshu Tripathi. See [LICENSE](LICENSE).
