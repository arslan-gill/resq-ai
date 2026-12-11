"""
Routing and resource allocation.

Routing:   Dijkstra on the road graph per (depot, vehicle type). Trucks cannot
           use flooded edges; boats can use all edges but are slower.
           Fallback: straight-line distance x 1.35 detour factor (no flood
           awareness for edges, only node flags) — flagged as approximate.

Allocation: each located incident is either served as a whole by one
           (depot, vehicle-type) option or left unserved.
  * milp   — integer program solved with scipy.optimize.milp (HiGHS):
             maximise  sum_k v_k x_k
             s.t.      sum_{k in i} x_k <= 1                       (each incident once)
                       sum_{k at d} supply_{k,r} x_k <= inv_{d,r}  (stock per depot/resource)
                       sum_{k at d,v} vh_k x_k <= fleet_{d,v} * H  (vehicle-hours)
             v_k = class_weight * (1 + 0.05*min(people,20)) * (1 - 0.3*min(eta/H,1))
  * greedy — priority order, nearest feasible option (also the MILP fallback)
  * fcfs   — arrival order, nearest feasible option (baseline: how a
             first-come-first-served control room behaves)
"""
from __future__ import annotations

import heapq
import math
import time

import numpy as np

from .world import CLASS_WEIGHT, HORIZON_H, RESOURCES, VEHICLES, demand

LOAD_H = 0.25  # loading / handover time per trip


def dijkstra(n_nodes, adj, src):
    dist = [math.inf] * n_nodes
    dist[src] = 0.0
    pq = [(0.0, src)]
    while pq:
        d, u = heapq.heappop(pq)
        if d > dist[u]:
            continue
        for v, w in adj[u]:
            nd = d + w
            if nd < dist[v]:
                dist[v] = nd
                heapq.heappush(pq, (nd, v))
    return dist


def route_graph(wmap, depots, closed_edges=()):
    n = len(wmap["nodes"])
    closed = {tuple(sorted(e)) for e in closed_edges}
    out = {}
    for vt, spec in VEHICLES.items():
        adj = [[] for _ in range(n)]
        for e in wmap["edges"]:
            if tuple(sorted((e["a"], e["b"]))) in closed:
                continue
            if e["flooded"] and not spec["uses_flooded"]:
                continue
            h = e["km"] / spec["speed_kmh"]
            adj[e["a"]].append((e["b"], h)); adj[e["b"]].append((e["a"], h))
        for d in depots:
            dist = dijkstra(n, adj, d["node"])
            out.setdefault(d["id"], {})[vt] = [None if math.isinf(x) else round(x, 3) for x in dist]
    return {"method": "dijkstra_road_graph", "approximate": False, "hours": out}


def route_euclid(wmap, depots):
    nodes = wmap["nodes"]
    out = {}
    for vt, spec in VEHICLES.items():
        for d in depots:
            o = nodes[d["node"]]
            row = []
            for nd in nodes:
                if nd["flooded"] and not spec["uses_flooded"]:
                    row.append(None); continue
                km = math.hypot(nd["x"] - o["x"], nd["y"] - o["y"]) * 1.35
                row.append(round(km / spec["speed_kmh"], 3))
            out.setdefault(d["id"], {})[vt] = row
    return {"method": "euclidean_x1.35_fallback", "approximate": True, "hours": out}


def build_options(incidents, depots, routing):
    opts = []
    for inc in incidents:
        dem = demand(inc["needs"], inc["vulns"], inc["people"])
        if dem["weight"] == 0 and dem["seats"] == 0:
            continue
        for d in depots:
            for vt, spec in VEHICLES.items():
                if d["fleet"].get(vt, 0) <= 0:
                    continue
                t = routing["hours"][d["id"]][vt][inc["node"]]
                if t is None:
                    continue
                trips = max(1, math.ceil(dem["seats"] / spec["seats"]) if dem["seats"] else 0,
                            math.ceil(dem["weight"] / spec["cap"]) if dem["weight"] else 0)
                vh = trips * (2 * t + LOAD_H)
                if vh > d["fleet"][vt] * HORIZON_H:
                    continue
                eta = t + LOAD_H
                v = CLASS_WEIGHT[inc["cls"]] * (1 + 0.05 * min(inc["people"], 20)) * (1 - 0.3 * min(eta / HORIZON_H, 1))
                opts.append({"incident": inc["id"], "cls": inc["cls"], "people": inc["people"], "depot": d["id"],
                             "vehicle": vt, "trips": trips, "travel_h": t, "eta_h": round(eta, 3), "vh": round(vh, 3),
                             "supplies": dem["supplies"], "seats": dem["seats"], "value": round(v, 3)})
    return opts


def _fits(o, inv, vh):
    if vh[(o["depot"], o["vehicle"])] + 1e-9 < o["vh"]:
        return False
    return all(inv[o["depot"]][r] >= o["supplies"][r] for r in RESOURCES)


def _take(o, inv, vh):
    vh[(o["depot"], o["vehicle"])] -= o["vh"]
    for r in RESOURCES:
        inv[o["depot"]][r] -= o["supplies"][r]


def _budgets(depots):
    inv = {d["id"]: dict(d["inventory"]) for d in depots}
    vh = {(d["id"], vt): d["fleet"].get(vt, 0) * HORIZON_H for d in depots for vt in VEHICLES}
    return inv, vh


def sequential(incidents, depots, opts, order: str):
    inv, vh = _budgets(depots)
    by_inc = {}
    for o in opts:
        by_inc.setdefault(o["incident"], []).append(o)
    if order == "fcfs":
        seq = sorted(incidents, key=lambda i: i["t_min"])
    else:
        seq = sorted(incidents, key=lambda i: (-CLASS_WEIGHT[i["cls"]], -i["score"], i["t_min"]))
    chosen = []
    for inc in seq:
        for o in sorted(by_inc.get(inc["id"], []), key=lambda o: (o["eta_h"], o["vh"])):
            if _fits(o, inv, vh):
                _take(o, inv, vh); chosen.append(o); break
    return chosen


def milp(incidents, depots, opts, time_limit=10.0):
    from scipy.optimize import Bounds, LinearConstraint, milp as _milp
    if not opts:
        return []
    K = len(opts)
    c = -np.array([o["value"] for o in opts])
    rows, ub = [], []
    inc_ids = sorted({o["incident"] for o in opts})
    for iid in inc_ids:
        rows.append([1.0 if o["incident"] == iid else 0.0 for o in opts]); ub.append(1.0)
    for d in depots:
        for r in RESOURCES:
            row = [float(o["supplies"][r]) if o["depot"] == d["id"] else 0.0 for o in opts]
            if any(row):
                rows.append(row); ub.append(float(d["inventory"][r]))
        for vt in VEHICLES:
            row = [o["vh"] if (o["depot"] == d["id"] and o["vehicle"] == vt) else 0.0 for o in opts]
            if any(row):
                rows.append(row); ub.append(d["fleet"].get(vt, 0) * HORIZON_H)
    A = np.array(rows)
    res = _milp(c, constraints=LinearConstraint(A, -np.inf, np.array(ub)), integrality=np.ones(K),
                bounds=Bounds(0, 1), options={"time_limit": time_limit, "disp": False})
    if res.x is None:
        raise RuntimeError(f"MILP returned no solution: {res.message}")
    return [opts[k] for k in range(K) if res.x[k] > 0.5]


def summarize(incidents, chosen, opts):
    served = {o["incident"] for o in chosen}
    has_opt = {o["incident"] for o in opts}
    unserved = []
    for inc in incidents:
        if inc["id"] in served:
            continue
        reason = "no reachable depot/vehicle (or demand exceeds horizon)" if inc["id"] not in has_opt else "insufficient stock or vehicle-hours"
        unserved.append({"incident": inc["id"], "cls": inc["cls"], "people": inc["people"], "reason": reason,
                         "needs": inc["needs"], "node": inc["node"]})
    return unserved


def allocate(policy, incidents, depots, routing, time_limit=10.0):
    t0 = time.perf_counter()
    opts = build_options(incidents, depots, routing)
    if policy == "milp":
        chosen = milp(incidents, depots, opts, time_limit)
    elif policy in ("greedy", "fcfs"):
        chosen = sequential(incidents, depots, opts, policy)
    else:
        raise ValueError(policy)
    ms = (time.perf_counter() - t0) * 1000
    return {"policy": policy, "assignments": chosen, "unserved": summarize(incidents, chosen, opts),
            "n_options": len(opts), "solve_ms": round(ms, 2)}
