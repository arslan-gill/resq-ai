# ResQ-AI

Verified multi-agent planning for flood response.

ResQ-AI turns free-text help requests (SMS in English and Roman Urdu) into a dispatch plan for a flood control room. It extracts needs, head-count, vulnerabilities and hazards from each message, merges duplicate reports, computes flood-aware travel times for trucks and boats, and allocates depot stock and vehicle-hours with a priority-weighted integer program. Every plan is checked against hard constraints, and a duty officer must approve it before any order is issued.

**Status:** research prototype. All scenarios are synthetic. The system has not been deployed and is not intended for operational use.

![Operations console](docs/screenshots/console.png)

## Motivation

During a riverine flood a control room receives hundreds of unstructured messages. Many are duplicates, many are incomplete, and roads are cut off. Stock and boats are limited. A first-come-first-served (FCFS) policy sends scarce resources to whoever wrote first rather than to whoever is in the most danger. This project tests whether an automated planning pipeline, with verification at every step and a human approval gate, can do measurably better.

## Research question

Under scarce stock and flood-restricted mobility, does a verified, priority-weighted MILP allocator serve more critical incidents than FCFS and a priority-greedy heuristic, when its inputs come from automated text triage?

- **H1.** MILP achieves higher critical and class-weighted coverage than FCFS and greedy on paired scenarios.
- **H2.** The verify-and-replan loop produces a constraint-satisfying plan under injected tool failures.

## Results

12 seeded synthetic scenarios: stock at 40 / 70 / 100% of true demand, low and high flood extent, two sizes. Metrics are scored against ground-truth incidents, so triage errors count against the system. Full tables are in [`eval/results/RESULTS.md`](eval/results/RESULTS.md).

| Policy | Critical coverage | Critical served within 2 h | Class-weighted coverage | Verifier violations |
|---|---|---|---|---|
| FCFS (baseline) | 0.519 ± 0.158 | 0.392 | 0.525 ± 0.145 | 36 priority inversions |
| Priority greedy | 0.835 ± 0.138 | 0.728 | 0.791 ± 0.128 | 0 |
| MILP (ResQ-AI) | **0.862 ± 0.104** | **0.755** | **0.820 ± 0.103** | 0 |
| MILP on ground-truth incidents (reference) | 0.875 | 0.731 | 0.822 | - |

- **H1 against FCFS: supported.** MILP won all 12 scenarios on both metrics (Wilcoxon p = 0.0005), with mean gains of +0.34 critical coverage and +0.29 weighted coverage.
- **H1 against greedy: partly supported.** Weighted coverage improved by +0.029 (7 wins, 4 ties, 1 loss; p = 0.016). The +0.027 gain in critical coverage is not significant (p = 0.5). Most of the improvement over FCFS comes from prioritisation itself; optimisation adds a smaller gain on top.
- **H2: supported for the tested faults.** All 12 fault-injection runs (solver failure, routing outage, both together, corrupted inventory, malformed LLM output, forced FCFS) ended with zero constraint violations in the final plan.
- **Triage** (rule-based extractor) on 30 hand-written held-out messages: needs F1 0.870 (precision 1.00, recall 0.77), priority-class accuracy 0.80, location accuracy 1.00. Generated messages score higher (needs F1 0.978) because they share templates with the generator, so the held-out figure is the one to trust.
- **Duplicate detection:** pairwise precision 0.573, recall 1.000. The merge rule is too aggressive (see below).

## Architecture

Each agent owns tools with declared contracts (`requires` and `produces`). A goal-regression planner chains the tools and chooses among alternatives. Verifiers check every output, and a failure triggers rollback and re-planning. This is a deterministic planner, not an LLM chat loop.

| Agent | Tools (preferred, then fallback) | Output |
|---|---|---|
| Data Steward | `validate_inputs` | Cleaned inputs and a data-fix log |
| Triage | `triage_llm` (optional), `triage_rules`; `dedupe_and_geolocate` | Structured incidents and a human review queue |
| Routing | `route_road_graph` (flood-aware Dijkstra), `route_euclid` | Travel-time matrix |
| Logistics | `allocate_milp` (SciPy/HiGHS), `allocate_greedy` | Assignment plan |
| Supply | `shortage_analysis` | Unmet demand, resupply and fleet requests |
| Dispatch | `dispatch_orders` (requires human approval) | Persisted orders |
| Comms | `queue_notifications` | Outbox (messages are queued, not sent) |

**Verifiers** (`resq/pipeline.py`) check input integrity, triage schema, stock capacity, vehicle-hours, reachability (no truck on a flooded road), single assignment, priority inversion (an unserved critical or high incident that could be served by displacing one lower-priority incident), and that dispatch matches the approved plan.

**Recovery.** If a tool raises an error or a verifier rejects its output, the runtime rolls the state back, bans that tool for the run and re-plans with the next producer of the same state key. For example, a forced FCFS plan is rejected by the priority-inversion verifier and replaced by the MILP automatically.

**Human approval.** `dispatch_orders` is marked as consequential, so a run pauses in `awaiting_approval` with a summary of orders, people covered, unserved critical incidents and stock drawn per depot. Approval resumes the run; rejection stops it and records the approver and note. Nothing is written to the dispatch table before approval.

**Audit trail.** Every plan, re-plan, tool call, verification result, recovery and decision is appended to an SQLite event log and shown in the UI timeline.

The MILP formulation, priority model and data generator are described in [`docs/ARCHITECTURE.md`](docs/ARCHITECTURE.md).

## Getting started

Requires Python 3.10 or later. No paid API, GPU or internet connection is needed.

```bash
git clone https://github.com/arslan-gill/resq-ai.git
cd resq-ai
python -m venv .venv
source .venv/bin/activate        # Windows: .venv\Scripts\activate
pip install -r requirements.txt

pytest -q                        # 23 tests
python -m eval.run_eval          # about 5 s, regenerates eval/results/
uvicorn resq.server:app --port 8001
```

Then open http://127.0.0.1:8001.

### Optional LLM triage

Any OpenAI-compatible endpoint (for example a local Ollama server) can be used for triage:

```bash
export RESQ_LLM_BASE_URL=http://localhost:11434/v1
export RESQ_LLM_MODEL=llama3.1:8b
export RESQ_LLM_API_KEY=...      # only if the endpoint requires one
```

When configured, the planner prefers `triage_llm`. Its JSON output is schema-validated, and invalid output makes the runtime fall back to `triage_rules`. This path has only been tested against a local stub server. All reported results use the rule-based extractor.

## Demo walkthrough

1. **Overview.** The research question and KPI cards, loaded from `eval/results/results.json`.
2. **Operations console.** Choose the *Riverine flood* preset and click **Run agents**. Follow the plan chips, verifier panel and map (dashed rings mark unserved incidents, purple lines are boat routes).
3. **Incidents tab.** Shows each message's extraction, flags and assignment. The **Review queue** lists reports that could not be geolocated.
4. **Approval.** Add a note and click **Approve & dispatch**. Orders and outbox messages appear under **Dispatch & outbox**.
5. **Fault injection.** Run again with **MILP solver fails** and **Road-network service down** ticked. The timeline shows two failures, two bans and two re-plans.
6. **Forced baseline.** Run with **Force FCFS baseline**. The priority-inversion verifier rejects the plan and the planner switches to the MILP.
7. **Evaluation.** View the measured results or re-run the evaluation from the UI.

## Repository layout

```
resq/
  agentcore.py   planner, runtime, verification, recovery, approval gate
  pipeline.py    tools, verifiers and registry
  triage.py      rule extractor, optional LLM extractor, gazetteer, de-duplication
  allocate.py    Dijkstra routing; MILP, greedy and FCFS allocation
  world.py       synthetic district, flood model, message generator
  store.py       SQLite runs, events and records
  server.py      FastAPI application
  static/        web UI (no build step)
eval/            evaluation harness, held-out SMS set, results
tests/           pytest suite
docs/            architecture notes and screenshots
```

## Failure analysis

- **Triage recall gaps.** Phrases missing from the vocabulary ("stuck on top", "need boats", "can't carry him out", "transport to hospital", "antivenom", "milk") cause missed needs. The most serious case is a missed rescue need, which downgrades a critical incident. Precision was 1.0: the extractor misses information but does not invent it.
- **Over-merging duplicates.** The rule "same location, overlapping needs, head-count within ±2" merges different households in the same village. This leads to under-service and also inflates coverage, because one served merged incident is credited to two true incidents. It explains why the triaged pipeline can score above the ground-truth reference at 70% stock.
- **MILP versus greedy.** When stock is ample, greedy is often already optimal. The MILP helps mainly when stock and boat-hours are both binding.
- **One post-hoc fix.** A head-count bug ("6 family members" parsed as 6 families of 5) was found while inspecting held-out errors and fixed. No vocabulary was added from held-out errors, so the held-out set remains unseen.

## Limitations

- The generator and the scorer share the same priority model, and the class-weighted metric uses the same weights as the MILP objective. Critical coverage is the less circular metric.
- Planning uses a single 6-hour horizon with vehicle-hour budgets rather than a time-indexed vehicle routing problem. ETA is first arrival only.
- Each incident is served whole by one depot and vehicle type; there are no split deliveries.
- The flood is static within a run. New information is handled by starting a new run.
- No real SMS gateway, map service or inventory system is connected.

## Future work

1. Evaluation on real, de-identified disaster SMS with inter-annotator agreement, comparing rule-based, LLM and hybrid triage.
2. A learned duplicate detector (geo-temporal and semantic similarity) with calibrated thresholds and human confirmation.
3. Time-expanded vehicle routing with deadlines, and rolling-horizon re-planning as reports arrive.
4. Fairness constraints across villages and robustness to stock uncertainty.

## Author

Arslan Gill · [github.com/arslan-gill](https://github.com/arslan-gill) · [linkedin.com/in/arslan-gill](https://www.linkedin.com/in/arslan-gill)
