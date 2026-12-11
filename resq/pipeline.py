"""
ResQ-AI tool registry, verifiers and run orchestration.

Specialised agents (each owns tools with explicit contracts):
  Data Steward   validate_inputs                 -> inputs
  Triage Agent   triage_llm | triage_rules       -> reports
                 dedupe_and_geolocate            -> incidents, review_queue
  Routing Agent  route_road_graph | route_euclid -> routing
  Logistics      allocate_fcfs* | allocate_milp | allocate_greedy -> allocation
  Supply Agent   shortage_analysis               -> shortage_report
  Dispatch       dispatch_orders  [HUMAN APPROVAL] -> dispatch_log
  Comms          queue_notifications             -> notifications
(* only when the operator explicitly forces the FCFS baseline)
"""
from __future__ import annotations

import copy
import math

from .agentcore import Check, Runtime, Tool, ToolError
from .allocate import allocate, route_euclid, route_graph
from .triage import Gazetteer, dedupe, llm_configured, llm_extract, rule_extract, VALID_HAZ, VALID_NEEDS, VALID_VULNS
from .world import HORIZON_H, RESOURCES, VEHICLES

GOAL = ["shortage_report", "notifications"]


def faults(ctx):
    return set(ctx.config.get("faults", []))


# ------------------------------------------------------------------ tools
def t_validate(state, ctx):
    sc = copy.deepcopy(state["scenario"])
    n_nodes = len(sc["map"]["nodes"])
    fixes = []
    for d in sc["depots"]:
        if not (0 <= d["node"] < n_nodes):
            raise ToolError(f"depot {d['id']} references unknown node {d['node']}")
        for r in RESOURCES:
            v = d["inventory"].get(r, 0)
            try:
                iv = int(v)
            except (TypeError, ValueError):
                iv = 0
                fixes.append(f"{d['id']}.{r}: non-numeric stock '{v}' -> 0 (needs manual recount)")
            if iv < 0:
                fixes.append(f"{d['id']}.{r}: negative stock {iv} -> 0 (needs manual recount)")
                iv = 0
            d["inventory"][r] = iv
        for vt in VEHICLES:
            d["fleet"][vt] = max(0, int(d["fleet"].get(vt, 0)))
    seen, msgs = set(), []
    for m in sc["messages"]:
        if not m.get("text", "").strip():
            fixes.append(f"{m['id']}: empty message dropped"); continue
        if m["id"] in seen:
            fixes.append(f"{m['id']}: duplicate message id dropped"); continue
        seen.add(m["id"]); msgs.append(m)
    sc["messages"] = msgs
    return {"inputs": {"map": sc["map"], "depots": sc["depots"], "messages": msgs, "data_fixes": fixes},
            "_log": [f"Validated {len(msgs)} messages, {len(sc['depots'])} depots; {len(fixes)} data fix(es)"] + fixes[:5],
            "_metrics": {"messages": len(msgs), "fixes": len(fixes)}}


def _triage(state, ctx, fn):
    inp = state["inputs"]
    gaz = Gazetteer(inp["map"]["nodes"])
    reps = [fn(m, gaz) for m in inp["messages"]]
    by = {}
    for r in reps:
        by[r["cls"]] = by.get(r["cls"], 0) + 1
    return {"reports": reps, "_log": [f"Structured {len(reps)} reports: {by}"], "_metrics": {"reports": len(reps), **by}}


def t_triage_rules(state, ctx):
    return _triage(state, ctx, rule_extract)


def t_triage_llm(state, ctx):
    if "llm_failure" in faults(ctx):
        raise ToolError("LLM endpoint returned malformed output (injected fault)")
    return _triage(state, ctx, llm_extract)


def t_dedupe(state, ctx):
    reps = state["reports"]
    located = [r for r in reps if r["node"] is not None and "no_need_detected" not in r["flags"]]
    review = [r for r in reps if r not in located]
    kept, merges = dedupe(located)
    return {"incidents": kept, "review_queue": review,
            "_log": [f"{len(reps)} reports -> {len(kept)} incidents ({len(merges)} duplicate(s) merged); "
                     f"{len(review)} sent to human review queue"] +
                    [f"Merged {m['merged']} into {m['kept']} (same location, overlapping needs)" for m in merges[:6]],
            "_metrics": {"incidents": len(kept), "merged": len(merges), "review": len(review)}}


def t_route_graph(state, ctx):
    if "routing_down" in faults(ctx):
        raise ToolError("road-network routing service unavailable (injected fault)")
    inp = state["inputs"]
    r = route_graph(inp["map"], inp["depots"], ctx.config.get("closed_edges", []))
    return {"routing": r, "_log": ["Computed flood-aware shortest paths for trucks (dry roads) and boats (all channels)"]}


def t_route_euclid(state, ctx):
    inp = state["inputs"]
    return {"routing": route_euclid(inp["map"], inp["depots"]),
            "_log": ["Using straight-line travel-time estimate; road closures are NOT modelled (approximate)"]}


def _alloc(policy):
    def fn(state, ctx):
        if policy == "milp" and "solver_failure" in faults(ctx):
            raise ToolError("MILP solver unavailable / timed out (injected fault)")
        a = allocate(policy, state["incidents"], state["inputs"]["depots"], state["routing"],
                     time_limit=float(ctx.config.get("solver_time_limit", 10)))
        served = len(a["assignments"])
        crit = sum(1 for o in a["assignments"] if o["cls"] == "critical")
        return {"allocation": a, "_log": [f"{policy.upper()} assigned {served}/{len(state['incidents'])} incidents "
                                          f"({crit} critical) from {a['n_options']} feasible options in {a['solve_ms']} ms"],
                "_metrics": {"served": served, "critical_served": crit, "solve_ms": a["solve_ms"]}}
    return fn


def t_shortage(state, ctx):
    a, deps = state["allocation"], state["inputs"]["depots"]
    inc = {i["id"]: i for i in state["incidents"]}
    from .world import demand
    used = {d["id"]: {r: 0 for r in RESOURCES} for d in deps}
    vh_used = {(d["id"], vt): 0.0 for d in deps for vt in VEHICLES}
    for o in a["assignments"]:
        for r in RESOURCES: used[o["depot"]][r] += o["supplies"][r]
        vh_used[(o["depot"], o["vehicle"])] += o["vh"]
    residual = {d["id"]: {r: d["inventory"][r] - used[d["id"]][r] for r in RESOURCES} for d in deps}
    unmet = {r: 0 for r in RESOURCES}
    unmet_seats = 0
    unmet_by_cls = {}
    for u in a["unserved"]:
        i = inc[u["incident"]]
        dm = demand(i["needs"], i["vulns"], i["people"])
        for r in RESOURCES: unmet[r] += dm["supplies"][r]
        unmet_seats += dm["seats"]
        unmet_by_cls[u["cls"]] = unmet_by_cls.get(u["cls"], 0) + 1
    tot_res = {r: sum(residual[d][r] for d in residual) for r in RESOURCES}
    recs = []
    for r in RESOURCES:
        gap = unmet[r] - tot_res[r]
        if unmet[r] and gap > 0:
            recs.append({"type": "external_resupply", "resource": r, "qty": gap,
                         "why": f"{unmet[r]} {r} units needed by unserved incidents, only {tot_res[r]} left across depots"})
    util = {f"{d}/{vt}": round(vh_used[(d, vt)] / max(1e-9, next(x for x in deps if x['id'] == d)["fleet"].get(vt, 0) * HORIZON_H), 2)
            for (d, vt) in vh_used if next(x for x in deps if x['id'] == d)["fleet"].get(vt, 0) > 0}
    sat = [k for k, v in util.items() if v >= 0.9]
    unreach = [u for u in a["unserved"] if u["reason"].startswith("no reachable")]
    if unmet_seats:
        boats_needed = math.ceil(unmet_seats / VEHICLES["boat"]["seats"] / 3)
        recs.append({"type": "fleet_request", "resource": "boat", "qty": boats_needed,
                     "why": f"{unmet_seats} people awaiting evacuation are not covered by the current plan"})
    if sat:
        recs.append({"type": "fleet_saturated", "resource": ",".join(sat), "qty": len(sat),
                     "why": "vehicle-hours ≥90% used; additional incidents in these areas cannot be absorbed"})
    rep = {"residual": residual, "unmet": unmet, "unmet_seats": unmet_seats, "unmet_by_class": unmet_by_cls,
           "fleet_utilisation": util, "unreachable": len(unreach), "recommendations": recs}
    return {"shortage_report": rep, "_log": [f"{len(a['unserved'])} incidents unserved; {len(recs)} supply recommendation(s)"] +
            [f"→ {x['type']}: {x['qty']} {x['resource']} — {x['why']}" for x in recs[:4]]}


def approval_summary(state):
    a = state["allocation"]
    by = {}
    for o in a["assignments"]:
        by[o["cls"]] = by.get(o["cls"], 0) + 1
    draw = {}
    for o in a["assignments"]:
        for r in RESOURCES:
            draw.setdefault(o["depot"], {r: 0 for r in RESOURCES})[r] += o["supplies"][r]
    return {"policy": a["policy"], "dispatches": len(a["assignments"]), "served_by_class": by,
            "unserved_critical": sum(1 for u in a["unserved"] if u["cls"] == "critical"),
            "people_covered": sum(o["people"] for o in a["assignments"]), "stock_drawn": draw,
            "routing": state["routing"]["method"], "review_queue": len(state.get("review_queue", []))}


def t_dispatch(state, ctx):
    a = state["allocation"]
    approval = ctx.run["approvals"].get("dispatch_orders", {})
    log = []
    for n, o in enumerate(sorted(a["assignments"], key=lambda o: (-{"critical": 3, "high": 2, "medium": 1, "low": 0}[o["cls"]], o["eta_h"]))):
        order = {"order_id": f"{ctx.run['id']}-{n:03d}", **o, "approved_by": approval.get("by"), "status": "issued"}
        ctx.runtime.store.add_record(ctx.run["id"], "dispatch", order)
        log.append(order)
    return {"dispatch_log": log, "_log": [f"Issued {len(log)} dispatch orders (approved by {approval.get('by')})"]}


def t_notify(state, ctx):
    inc = {i["id"]: i for i in state["incidents"]}
    out = []
    for o in state["dispatch_log"]:
        i = inc[o["incident"]]
        what = "evacuation team" if o["seats"] else "relief supplies"
        txt = (f"ResQ: {what} dispatched by {o['vehicle']} from {o['depot']}, ETA ~{round(o['eta_h'] * 60)} min. "
               f"Ref {o['order_id']}. Stay where you are if safe.")
        for mid in i["msgs"]:
            rec = {"to_message": mid, "text": txt, "status": "queued — no SMS gateway configured"}
            ctx.runtime.store.add_record(ctx.run["id"], "outbox", rec)
            out.append(rec)
    return {"notifications": out, "_log": [f"Queued {len(out)} confirmation messages in the outbox (not sent: no gateway)"]}


# ------------------------------------------------------------------ verifiers
def c_inputs(state):
    v = []
    for d in state["inputs"]["depots"]:
        for r in RESOURCES:
            if not isinstance(d["inventory"][r], int) or d["inventory"][r] < 0:
                v.append(f"{d['id']}.{r} invalid stock {d['inventory'][r]}")
    return v


def c_triage_schema(state):
    v = []
    for r in state["reports"]:
        if not set(r["needs"]) <= VALID_NEEDS or not set(r["vulns"]) <= VALID_VULNS or not set(r["hazards"]) <= VALID_HAZ:
            v.append(f"{r['id']} has labels outside schema")
        if not isinstance(r["people"], int) or r["people"] <= 0 or r["people"] > 500:
            v.append(f"{r['id']} implausible head-count {r['people']}")
    return v


def c_triage_flags(state):
    return [f"{r['id']}: {', '.join(r['flags'])}" for r in state["reports"] if any(f.startswith("location_unresolved") or f == "no_need_detected" for f in r["flags"])]


def c_routing_approx(state):
    return ["travel times are straight-line estimates; flooded roads not modelled — verify routes before dispatch"] if state["routing"]["approximate"] else []


def _depots(state):
    return {d["id"]: d for d in state["inputs"]["depots"]}


def c_stock(state):
    deps, v = _depots(state), []
    use = {}
    for o in state["allocation"]["assignments"]:
        for r in RESOURCES:
            use[(o["depot"], r)] = use.get((o["depot"], r), 0) + o["supplies"][r]
    for (d, r), q in use.items():
        if q > deps[d]["inventory"][r]:
            v.append(f"{d} over-drawn on {r}: {q} > {deps[d]['inventory'][r]}")
    return v


def c_vehicle_hours(state):
    deps, v, use = _depots(state), [], {}
    for o in state["allocation"]["assignments"]:
        use[(o["depot"], o["vehicle"])] = use.get((o["depot"], o["vehicle"]), 0) + o["vh"]
    for (d, vt), h in use.items():
        cap = deps[d]["fleet"].get(vt, 0) * HORIZON_H
        if h > cap + 1e-6:
            v.append(f"{d}/{vt} needs {h:.1f} vehicle-hours > {cap:.1f} available")
    return v


def c_reachability(state):
    v, inc = [], {i["id"]: i for i in state["incidents"]}
    for o in state["allocation"]["assignments"]:
        t = state["routing"]["hours"][o["depot"]][o["vehicle"]][inc[o["incident"]]["node"]]
        if t is None:
            v.append(f"{o['incident']} assigned {o['vehicle']} from {o['depot']} but destination is unreachable")
    return v


def c_single(state):
    seen, v = set(), []
    for o in state["allocation"]["assignments"]:
        if o["incident"] in seen:
            v.append(f"{o['incident']} assigned twice")
        seen.add(o["incident"])
    return v


RANK = {"critical": 3, "high": 2, "medium": 1, "low": 0}


def c_priority_inversion(state):
    """An unserved higher-priority incident that could have been served by
    displacing ONE served lower-priority incident at the same depot/vehicle."""
    from .allocate import build_options
    a = state["allocation"]
    deps = _depots(state)
    opts = build_options(state["incidents"], list(deps.values()), state["routing"])
    by_inc = {}
    for o in opts:
        by_inc.setdefault(o["incident"], []).append(o)
    inv = {d: dict(deps[d]["inventory"]) for d in deps}
    vh = {(d, vt): deps[d]["fleet"].get(vt, 0) * HORIZON_H for d in deps for vt in VEHICLES}
    for o in a["assignments"]:
        vh[(o["depot"], o["vehicle"])] -= o["vh"]
        for r in RESOURCES: inv[o["depot"]][r] -= o["supplies"][r]
    v = []
    for u in a["unserved"]:
        if RANK[u["cls"]] < 2:
            continue
        for ou in by_inc.get(u["incident"], []):
            for j in a["assignments"]:
                if RANK[j["cls"]] >= RANK[u["cls"]] or j["depot"] != ou["depot"]:
                    continue
                ok_stock = all(inv[ou["depot"]][r] + j["supplies"][r] >= ou["supplies"][r] for r in RESOURCES)
                free = vh[(ou["depot"], ou["vehicle"])] + (j["vh"] if j["vehicle"] == ou["vehicle"] else 0)
                if ok_stock and free + 1e-9 >= ou["vh"]:
                    v.append(f"{u['cls']} {u['incident']} unserved while {j['cls']} {j['incident']} served from {j['depot']}; swap feasible")
                    break
            else:
                continue
            break
    return v


def c_dispatch_matches(state):
    a = {(o["incident"], o["depot"], o["vehicle"]) for o in state["allocation"]["assignments"]}
    d = {(o["incident"], o["depot"], o["vehicle"]) for o in state["dispatch_log"]}
    return [] if a == d else [f"dispatch differs from approved plan: {len(a ^ d)} mismatched orders"]


# ------------------------------------------------------------------ registry
def build_runtime(store) -> Runtime:
    tools = [
        Tool("validate_inputs", "Data Steward", ("scenario",), ("inputs",), t_validate,
             "Schema/integrity checks on depots, stock and messages; repairs and flags bad records"),
        Tool("triage_llm", "Triage Agent", ("inputs",), ("reports",), t_triage_llm,
             "LLM extraction via OpenAI-compatible endpoint (optional)", preference=0,
             available=lambda cfg: (False, "disabled for this run") if cfg.get("use_llm") is False else llm_configured()),
        Tool("triage_rules", "Triage Agent", ("inputs",), ("reports",), t_triage_rules,
             "Deterministic English/Roman-Urdu extractor (needs, head-count, vulnerability, hazards, gazetteer geocoding)", preference=1),
        Tool("dedupe_and_geolocate", "Triage Agent", ("reports",), ("incidents", "review_queue"), t_dedupe,
             "Merge duplicate reports; route unlocatable / empty reports to human review"),
        Tool("route_road_graph", "Routing Agent", ("inputs",), ("routing",), t_route_graph,
             "Flood-aware Dijkstra per depot and vehicle type", preference=0),
        Tool("route_euclid", "Routing Agent", ("inputs",), ("routing",), t_route_euclid,
             "Straight-line fallback estimate", preference=1),
        Tool("allocate_fcfs", "Logistics Agent", ("incidents", "routing"), ("allocation",), _alloc("fcfs"),
             "First-come-first-served baseline (only when forced by operator)", preference=-1,
             available=lambda cfg: (cfg.get("policy") == "fcfs", "not requested")),
        Tool("allocate_milp", "Logistics Agent", ("incidents", "routing"), ("allocation",), _alloc("milp"),
             "Priority-weighted integer program (HiGHS via SciPy)", preference=0,
             available=lambda cfg: (cfg.get("policy") != "greedy", "operator selected greedy")),
        Tool("allocate_greedy", "Logistics Agent", ("incidents", "routing"), ("allocation",), _alloc("greedy"),
             "Priority-ordered greedy heuristic (fallback)", preference=1),
        Tool("shortage_analysis", "Supply Agent", ("allocation", "incidents", "inputs"), ("shortage_report",), t_shortage,
             "Unmet demand, residual stock, fleet saturation and resupply requests"),
        Tool("dispatch_orders", "Dispatch Agent", ("allocation", "shortage_report"), ("dispatch_log",), t_dispatch,
             "Issue dispatch orders to depots", consequential=True, approval_summary=approval_summary),
        Tool("queue_notifications", "Comms Agent", ("dispatch_log",), ("notifications",), t_notify,
             "Queue SMS confirmations to requesters (outbox only)"),
    ]
    checks = [
        Check("inputs_integrity", "inputs", c_inputs),
        Check("triage_schema", "reports", c_triage_schema),
        Check("triage_needs_review", "reports", c_triage_flags, severity="warning"),
        Check("routing_is_approximate", "routing", c_routing_approx, severity="warning"),
        Check("stock_capacity", "allocation", c_stock),
        Check("vehicle_hours", "allocation", c_vehicle_hours),
        Check("reachability", "allocation", c_reachability),
        Check("single_assignment", "allocation", c_single),
        Check("priority_inversion", "allocation", c_priority_inversion),
        Check("dispatch_matches_plan", "dispatch_log", c_dispatch_matches),
    ]
    return Runtime(tools, checks, store)


def corrupt(scenario):
    sc = copy.deepcopy(scenario)
    sc["depots"][0]["inventory"]["water"] = -40
    sc["depots"][1]["inventory"]["food"] = "N/A"
    return sc
