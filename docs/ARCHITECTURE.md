# ResQ-AI architecture

```
 SMS / messages ──► Data Steward ──► Triage Agent ──► Routing Agent ──► Logistics Agent ──► Supply Agent ──► [HUMAN] ──► Dispatch ──► Comms
                    validate_inputs  triage_llm|rules  road_graph|euclid  milp|greedy        shortage          approve/      orders      outbox
                                     dedupe_geolocate                      (fcfs if forced)   analysis          reject
                        │                 │                 │                  │                  │                              │
                        └──────────── Verifier checks after every step (error → rollback + ban + re-plan) ─────────────────────────┘
                                                 SQLite: runs · append-only events · dispatch/outbox records
```

## Agent runtime (`resq/agentcore.py`)

* **Tool contract:** `requires`, `produces`, `agent`, `preference`, `available(config)`, `consequential`.
* **Planner:** backward chaining from goal keys. For each missing key it tries producers in preference order, skipping tools that are unavailable (for example, no LLM configured) or banned. The plan records the chosen tool, its alternatives and the rejection reasons.
* **Runtime loop:** plan → take the first step → if it is consequential and not yet approved, pause → execute → run every `Check` whose key the step produced, on a *tentative* state → commit, or roll back, ban the tool and re-plan. The recovery budget is 5.
* **Why not an LLM orchestrator?** Planning over declared contracts is deterministic, testable and auditable: a professor can inspect why a tool was selected. An LLM is used where language understanding helps (optional triage), behind a schema validator and a fallback.

## Allocation model (`resq/allocate.py`)

Options `k = (incident i, depot d, vehicle v)` exist only if the destination is reachable for `v` and the whole demand fits in the horizon.

```
max  Σ_k v_k x_k        x_k ∈ {0,1}
s.t. Σ_{k∈i} x_k ≤ 1                                 ∀ incidents
     Σ_{k∈d} supply_{k,r} x_k ≤ stock_{d,r}          ∀ depots, resources
     Σ_{k∈(d,v)} vh_k x_k ≤ fleet_{d,v} · H           ∀ depots, vehicle types
v_k  = w_class · (1 + 0.05·min(people,20)) · (1 − 0.3·min(eta/H,1)),  w = 1000/100/10/1
vh_k = trips_k · (2·t_{d,v,i} + 0.25 h),  trips = max(⌈seats/seat_cap⌉, ⌈weight/cap⌉)
```

Solved with `scipy.optimize.milp` (HiGHS) with a 10 s time limit. A typical instance has around 150 binaries and solves in about 25 ms.

## Priority model (`resq/world.py`)

`score = max need base (rescue 5, medical 4, water 3, food/shelter 2) + hazards (trapped +2, rising water +2) + vulnerability (capped at +4) + 1 if ≥10 people`.
Classes: critical ≥ 9, high ≥ 6, medium ≥ 4, else low. This is a transparent, hand-designed rule, not a validated triage protocol.

## Data

* District: 36 nodes on a perturbed 6×6 grid (24×20 km) with a sinusoidal river. Flood extent "low" or "high" floods nodes and edges near the river.
* Messages: compositional templates with misspelled place names (10 %), missing locations (4 %) and duplicate re-worded reports (15 %), each with ground-truth labels.
* Held-out set: 30 hand-written messages (`eval/triage_heldout.json`).
