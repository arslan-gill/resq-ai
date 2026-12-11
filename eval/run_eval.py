"""
ResQ-AI evaluation harness. Every number written to eval/results/ is produced
by running this script; nothing is hand-entered.

  python -m eval.run_eval            (from the project root)

Experiments
  E1 allocation policies on 12 seeded synthetic scenarios (FCFS, greedy, MILP,
     and MILP on ground-truth incidents as an upper bound)
  E2 triage extraction on (a) generated messages and (b) a 30-message
     hand-written held-out set
  E3 duplicate detection (pairwise precision / recall)
  E4 fault injection: does the agent runtime recover and still emit a
     verified plan?
"""
from __future__ import annotations

import itertools
import json
import os
import statistics as st
import sys
import time
from pathlib import Path

from scipy.stats import wilcoxon

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from resq.allocate import allocate, route_graph  # noqa: E402
from resq.pipeline import (GOAL, build_runtime, c_priority_inversion, c_reachability, c_single,  # noqa: E402
                           c_stock, c_vehicle_hours, corrupt)
from resq.store import Store  # noqa: E402
from resq.triage import Gazetteer, dedupe, rule_extract  # noqa: E402
from resq.world import CLASS_WEIGHT, NAMES, build_map, generate, priority  # noqa: E402

OUT = ROOT / "eval" / "results"
TIMELY_H = 2.0

SCENARIOS = []
for k, (sc, fl, rep) in enumerate(itertools.product([0.4, 0.7, 1.0], ["low", "high"], [0, 1])):
    SCENARIOS.append({"name": f"S{k + 1:02d}", "seed": 100 + k, "scarcity": sc, "flood": fl, "n_incidents": 28 + 6 * rep})


def gt_incidents(scn):
    first = {}
    for m in scn["messages"]:
        first.setdefault(m["gt_incident"], m)
    out = []
    for g in scn["ground_truth"]:
        out.append({**g, "msgs": [first[g["id"]]["id"]], "t_min": first[g["id"]]["t_min"]})
    return out


def metrics(chosen, incidents, scn):
    gt = {g["id"]: g for g in scn["ground_truth"]}
    m2gt = {m["id"]: m["gt_incident"] for m in scn["messages"]}
    inc = {i["id"]: i for i in incidents}
    served, eta = set(), {}
    for o in chosen:
        for mid in inc[o["incident"]]["msgs"]:
            g = m2gt.get(mid, mid if mid in gt else None)
            if g is None:
                g = o["incident"]
            served.add(g)
            eta[g] = min(eta.get(g, 9e9), o["eta_h"])
    crit = [g for g in gt.values() if g["cls"] == "critical"]
    wt = sum(CLASS_WEIGHT[g["cls"]] for g in gt.values())
    return {
        "critical_total": len(crit),
        "critical_coverage": round(sum(1 for g in crit if g["id"] in served) / max(1, len(crit)), 4),
        "critical_timely": round(sum(1 for g in crit if g["id"] in served and eta[g["id"]] <= TIMELY_H) / max(1, len(crit)), 4),
        "weighted_coverage": round(sum(CLASS_WEIGHT[gt[g]["cls"]] for g in served if g in gt) / wt, 4),
        "incidents_served": len(served & set(gt)),
        "people_served": sum(gt[g]["people"] for g in served if g in gt),
        "mean_eta_critical_h": round(st.mean([eta[g["id"]] for g in crit if g["id"] in served]), 3) if any(g["id"] in served for g in crit) else None,
    }


def violations(alloc, incidents, routing, depots):
    state = {"allocation": alloc, "incidents": incidents, "routing": routing, "inputs": {"depots": depots}}
    return {name: len(fn(state)) for name, fn in [("stock", c_stock), ("vehicle_hours", c_vehicle_hours),
                                                  ("reachability", c_reachability), ("single", c_single),
                                                  ("priority_inversion", c_priority_inversion)]}


def e1_allocation():
    rows = []
    for s in SCENARIOS:
        scn = generate(seed=s["seed"], n_incidents=s["n_incidents"], scarcity=s["scarcity"], flood=s["flood"])
        gaz = Gazetteer(scn["map"]["nodes"])
        reps = [rule_extract(m, gaz) for m in scn["messages"]]
        located = [r for r in reps if r["node"] is not None and "no_need_detected" not in r["flags"]]
        incs, _ = dedupe(located)
        routing = route_graph(scn["map"], scn["depots"])
        row = {"scenario": s["name"], **{k: s[k] for k in ("seed", "scarcity", "flood", "n_incidents")}, "policies": {}}
        for pol in ["fcfs", "greedy", "milp"]:
            a = allocate(pol, incs, scn["depots"], routing)
            row["policies"][pol] = {**metrics(a["assignments"], incs, scn), "solve_ms": a["solve_ms"],
                                    "violations": violations(a, incs, routing, scn["depots"])}
        gi = gt_incidents(scn)
        a = allocate("milp", gi, scn["depots"], routing)
        row["policies"]["milp_gt_triage"] = {**metrics(a["assignments"], gi, scn), "solve_ms": a["solve_ms"]}
        # full agent pipeline end-to-end (auto-approved by the harness, recorded as such)
        rt = build_runtime(Store())
        t0 = time.perf_counter()
        run = rt.start(GOAL, {"scenario": scn}, {"use_llm": False}, title=s["name"])
        if run["status"] == "awaiting_approval":
            run = rt.decide(run["id"], True, by="eval-harness (auto-approve)")
        row["agent_pipeline"] = {"status": run["status"], "ms": round((time.perf_counter() - t0) * 1000, 1),
                                 "tools": [x["tool"] for x in run["steps"] if x["status"] == "ok"],
                                 "recoveries": run["recoveries"]}
        rows.append(row)
        print(f"  {s['name']} sc={s['scarcity']} flood={s['flood']}: " + ", ".join(
            f"{p}={v['weighted_coverage']:.3f}/{v['critical_coverage']:.2f}" for p, v in row["policies"].items()))
    return rows


def agg(rows):
    pols = ["fcfs", "greedy", "milp", "milp_gt_triage"]
    keys = ["critical_coverage", "critical_timely", "weighted_coverage", "people_served", "solve_ms"]
    out = {}
    for p in pols:
        out[p] = {}
        for k in keys:
            vals = [r["policies"][p][k] for r in rows]
            out[p][k] = {"mean": round(st.mean(vals), 4), "std": round(st.pstdev(vals), 4)}
        if p != "milp_gt_triage":
            out[p]["total_violations"] = {k: sum(r["policies"][p]["violations"][k] for r in rows)
                                          for k in rows[0]["policies"][p]["violations"]}
    tests = {}
    for base in ["fcfs", "greedy"]:
        for k in ["weighted_coverage", "critical_coverage"]:
            a = [r["policies"]["milp"][k] for r in rows]
            b = [r["policies"][base][k] for r in rows]
            diffs = [x - y for x, y in zip(a, b)]
            wins = sum(d > 1e-9 for d in diffs); ties = sum(abs(d) <= 1e-9 for d in diffs); losses = len(diffs) - wins - ties
            try:
                p = float(wilcoxon(a, b, zero_method="zsplit").pvalue) if any(abs(d) > 1e-9 for d in diffs) else 1.0
            except ValueError:
                p = 1.0
            tests[f"milp_vs_{base}:{k}"] = {"mean_diff": round(st.mean(diffs), 4), "wins": wins, "ties": ties,
                                            "losses": losses, "wilcoxon_p": round(p, 5)}
    by_scar = {}
    for sc in sorted({r["scarcity"] for r in rows}):
        rr = [r for r in rows if r["scarcity"] == sc]
        by_scar[str(sc)] = {p: round(st.mean(r["policies"][p]["weighted_coverage"] for r in rr), 4) for p in pols}
    return {"policies": out, "tests": tests, "weighted_coverage_by_scarcity": by_scar}


def prf(tp, fp, fn):
    p = tp / (tp + fp) if tp + fp else 0.0
    r = tp / (tp + fn) if tp + fn else 0.0
    return {"precision": round(p, 4), "recall": round(r, 4), "f1": round(2 * p * r / (p + r), 4) if p + r else 0.0}


def score_triage(pairs, nodes_by_name):
    c = {f: [0, 0, 0] for f in ["needs", "vulns", "hazards"]}
    people_exact = loc = cls = 0
    errors = []
    for pred, gt in pairs:
        for f in c:
            P, G = set(pred[f]), set(gt[f])
            c[f][0] += len(P & G); c[f][1] += len(P - G); c[f][2] += len(G - P)
        people_exact += pred["people"] == gt["people"]
        gnode = nodes_by_name.get(gt["place"].lower()) if gt.get("place") else gt.get("node")
        loc += pred["node"] == gnode
        gcls = priority(gt["needs"], gt["vulns"], gt["hazards"], gt["people"])[1]
        cls += pred["cls"] == gcls
        if pred["cls"] != gcls or set(pred["needs"]) != set(gt["needs"]):
            errors.append({"text": pred["text"], "pred": {k: pred[k] for k in ("people", "needs", "vulns", "hazards", "cls")},
                           "gt": {**{k: gt[k] for k in ("people", "needs", "vulns", "hazards")}, "cls": gcls}})
    n = len(pairs)
    return {"n": n, **{f + "_" + k: v for f in c for k, v in prf(*c[f]).items()},
            "people_exact": round(people_exact / n, 4), "location_acc": round(loc / n, 4),
            "priority_class_acc": round(cls / n, 4), "errors": errors}


def e2_triage():
    nodes = build_map("high")["nodes"]
    nb = {n["name"].lower(): n["id"] for n in nodes}
    gaz = Gazetteer(nodes)
    held = json.load(open(ROOT / "eval" / "triage_heldout.json"))["items"]
    pairs = [(rule_extract({"id": f"H{i:03d}", "text": h["text"], "t_min": 0}, gaz), h) for i, h in enumerate(held)]
    heldout = score_triage(pairs, nb)
    pairs = []
    for s in SCENARIOS:
        scn = generate(seed=s["seed"], n_incidents=s["n_incidents"], scarcity=s["scarcity"], flood=s["flood"])
        g = {x["id"]: x for x in scn["ground_truth"]}
        gz = Gazetteer(scn["map"]["nodes"])
        for m in scn["messages"]:
            pairs.append((rule_extract(m, gz), {**g[m["gt_incident"]], "place": None}))
    gen = score_triage(pairs, nb)
    gen["errors"] = gen["errors"][:15]
    return {"heldout_handwritten": heldout, "generated_in_distribution": gen}


def e3_dedupe():
    tp = fp = fn = 0
    for s in SCENARIOS:
        scn = generate(seed=s["seed"], n_incidents=s["n_incidents"], scarcity=s["scarcity"], flood=s["flood"])
        gz = Gazetteer(scn["map"]["nodes"])
        reps = [rule_extract(m, gz) for m in scn["messages"]]
        located = [r for r in reps if r["node"] is not None]
        incs, _ = dedupe(located)
        m2gt = {m["id"]: m["gt_incident"] for m in scn["messages"]}
        cluster = {mid: i["id"] for i in incs for mid in i["msgs"]}
        mids = list(cluster)
        for a, b in itertools.combinations(mids, 2):
            same_pred = cluster[a] == cluster[b]
            same_gt = m2gt[a] == m2gt[b]
            tp += same_pred and same_gt; fp += same_pred and not same_gt; fn += (not same_pred) and same_gt
    return {"pairs": {"tp": tp, "fp": fp, "fn": fn}, **prf(tp, fp, fn)}


def e4_faults():
    res = []
    os.environ.setdefault("RESQ_LLM_BASE_URL", "")
    cases = [("solver_failure", {"faults": ["solver_failure"]}),
             ("routing_down", {"faults": ["routing_down"]}),
             ("solver+routing_down", {"faults": ["solver_failure", "routing_down"]}),
             ("corrupt_inventory", {}),
             ("llm_malformed_output", {"faults": ["llm_failure"]}),
             ("forced_fcfs_baseline", {"policy": "fcfs"})]
    for (name, cfg), seed in itertools.product(cases, [201, 202]):
        scn = generate(seed=seed, n_incidents=30, scarcity=0.5, flood="high")
        if name == "corrupt_inventory":
            scn = corrupt(scn)
        prev = os.environ.get("RESQ_LLM_BASE_URL")
        if name == "llm_malformed_output":
            os.environ["RESQ_LLM_BASE_URL"] = "http://127.0.0.1:9/v1"   # configured but injected to fail
        else:
            os.environ.pop("RESQ_LLM_BASE_URL", None)
        st_ = Store()
        rt = build_runtime(st_)
        run = rt.start(GOAL, {"scenario": scn}, cfg)
        if run["status"] == "awaiting_approval":
            run = rt.decide(run["id"], True, by="eval-harness (auto-approve)")
        if prev is not None:
            os.environ["RESQ_LLM_BASE_URL"] = prev
        ok_steps = [x["tool"] for x in run["steps"] if x["status"] == "ok"]
        failed = [f"{x['tool']}:{x['status']}" for x in run["steps"] if x["status"] != "ok"]
        final_alloc_ok = run["status"] == "completed"
        viol = None
        if final_alloc_ok:
            s = run["state"]
            viol = sum(violations(s["allocation"], s["incidents"], s["routing"], s["inputs"]["depots"]).values())
        res.append({"case": name, "seed": seed, "status": run["status"], "recoveries": run["recoveries"],
                    "failed_steps": failed, "fallbacks_used": [t for t in ok_steps if t in ("route_euclid", "allocate_greedy", "allocate_milp", "triage_rules")],
                    "data_fixes": len(run["state"]["inputs"]["data_fixes"]) if "inputs" in run["state"] else None,
                    "final_plan_violations": viol})
    os.environ.pop("RESQ_LLM_BASE_URL", None)
    return res


def write_md(R):
    a = R["allocation_summary"]["policies"]
    L = ["# ResQ-AI — Evaluation results", "",
         f"Generated by `python -m eval.run_eval` on {R['generated_at']}. All scenarios are synthetic (see README).", "",
         "## E1 · Allocation policies (12 scenarios, ground-truth-scored)", "",
         "| Policy | Critical coverage | Critical ≤2h | Weighted coverage | People served | Solve ms | Verifier violations |",
         "|---|---|---|---|---|---|---|"]
    for p, v in a.items():
        viol = sum(v["total_violations"].values()) if "total_violations" in v else "–"
        L.append(f"| {p} | {v['critical_coverage']['mean']:.3f} ± {v['critical_coverage']['std']:.3f} | "
                 f"{v['critical_timely']['mean']:.3f} | {v['weighted_coverage']['mean']:.3f} ± {v['weighted_coverage']['std']:.3f} | "
                 f"{v['people_served']['mean']:.1f} | {v['solve_ms']['mean']:.1f} | {viol} |")
    L += ["", "`milp_gt_triage` = MILP run on ground-truth incidents (perfect triage) — a *reference*, not a strict upper bound: when de-duplication wrongly merges two true incidents, serving the merged incident is credited to both, which can let the triaged pipeline score above it (see README, failure analysis).", "",
          "### Paired tests (MILP vs baseline, per scenario)", "", "| Comparison | Mean diff | W/T/L | Wilcoxon p |", "|---|---|---|---|"]
    for k, t in R["allocation_summary"]["tests"].items():
        L.append(f"| {k} | {t['mean_diff']:+.4f} | {t['wins']}/{t['ties']}/{t['losses']} | {t['wilcoxon_p']} |")
    L += ["", "### Weighted coverage by scarcity (stock as fraction of true demand)", "", "| Scarcity | FCFS | Greedy | MILP | MILP (GT triage) |", "|---|---|---|---|---|"]
    for sc, v in R["allocation_summary"]["weighted_coverage_by_scarcity"].items():
        L.append(f"| {sc} | {v['fcfs']:.3f} | {v['greedy']:.3f} | {v['milp']:.3f} | {v['milp_gt_triage']:.3f} |")
    L += ["", "## E2 · Triage extraction", "", "| Set | n | Needs F1 | Vulns F1 | Hazards F1 | People exact | Location acc | Priority-class acc |", "|---|---|---|---|---|---|---|---|"]
    for k, v in R["triage"].items():
        L.append(f"| {k} | {v['n']} | {v['needs_f1']:.3f} | {v['vulns_f1']:.3f} | {v['hazards_f1']:.3f} | {v['people_exact']:.3f} | {v['location_acc']:.3f} | {v['priority_class_acc']:.3f} |")
    d = R["dedupe"]
    L += ["", "## E3 · Duplicate detection (pairwise)", "", f"Precision {d['precision']:.3f}, recall {d['recall']:.3f}, F1 {d['f1']:.3f} (TP {d['pairs']['tp']}, FP {d['pairs']['fp']}, FN {d['pairs']['fn']}).", "",
          "## E4 · Fault injection and recovery", "", "| Case | Seed | Status | Recoveries | Failed / rejected steps | Final-plan violations |", "|---|---|---|---|---|---|"]
    for f in R["faults"]:
        L.append(f"| {f['case']} | {f['seed']} | {f['status']} | {f['recoveries']} | {', '.join(f['failed_steps']) or '–'} | {f['final_plan_violations']} |")
    L += ["", "## Held-out triage errors (for failure analysis)", ""]
    for e in R["triage"]["heldout_handwritten"]["errors"]:
        L.append(f"- “{e['text']}” → predicted {e['pred']['needs']} / {e['pred']['cls']}; expected {e['gt']['needs']} / {e['gt']['cls']}")
    (OUT / "RESULTS.md").write_text("\n".join(L) + "\n")


def main():
    OUT.mkdir(parents=True, exist_ok=True)
    t0 = time.time()
    print("E1 allocation…"); rows = e1_allocation()
    print("E2 triage…"); tri = e2_triage()
    print("E3 dedupe…"); dd = e3_dedupe()
    print("E4 faults…"); fl = e4_faults()
    R = {"generated_at": time.strftime("%Y-%m-%d %H:%M:%S"), "runtime_s": round(time.time() - t0, 1),
         "scenarios": rows, "allocation_summary": agg(rows), "triage": tri, "dedupe": dd, "faults": fl}
    (OUT / "results.json").write_text(json.dumps(R, indent=2))
    write_md(R)
    print(json.dumps({"summary": R["allocation_summary"]["policies"], "tests": R["allocation_summary"]["tests"]}, indent=1)[:3000])
    print("triage heldout:", {k: v for k, v in tri["heldout_handwritten"].items() if k != "errors"})
    print("triage generated:", {k: v for k, v in tri["generated_in_distribution"].items() if k != "errors"})
    print("dedupe:", dd)
    for f in fl: print("fault:", f)
    print(f"done in {R['runtime_s']} s -> {OUT}")


if __name__ == "__main__":
    main()
