"""
agentcore — a small, inspectable agent runtime.

Design (deliberately not an LLM message loop):
  * Tools declare the state keys they REQUIRE and PRODUCE, which agent owns
    them, a preference rank, an availability probe, and whether they are
    CONSEQUENTIAL (need human approval before running).
  * The Planner does goal regression (backward chaining) over those
    declarations. When several tools can produce a key it selects the most
    preferred *available, non-banned* one, and records the alternatives and
    why they were rejected.
  * The Runtime executes one step at a time, runs Checks (verifiers) on every
    key a step produced, and on an exception or a failed check it rolls the
    step back, bans that tool for this run and RE-PLANS from the current
    state. That is the recovery mechanism: it routes around failures by
    selecting a different tool, it does not retry blindly.
  * Consequential tools pause the run in status `awaiting_approval` until a
    human approves or rejects through the API.
  * Every decision is written to an append-only event log.
"""
from __future__ import annotations

import json
import time
import traceback
import uuid
from dataclasses import dataclass, field
from typing import Any, Callable, Optional


class PlanningError(Exception):
    pass


class ToolError(Exception):
    """Raised by a tool for an expected, explainable failure."""


@dataclass
class Tool:
    name: str
    agent: str
    requires: tuple
    produces: tuple
    fn: Callable[[dict, "RunContext"], dict]
    description: str = ""
    preference: int = 0                     # lower = preferred
    available: Optional[Callable[[dict], tuple]] = None   # (ok, reason)
    consequential: bool = False
    approval_summary: Optional[Callable[[dict], dict]] = None

    def is_available(self, config: dict) -> tuple:
        if self.available is None:
            return True, ""
        try:
            return self.available(config)
        except Exception as e:  # a broken probe means unavailable
            return False, f"availability probe error: {e}"


@dataclass
class Check:
    name: str
    key: str
    fn: Callable[[dict], list]              # returns list of violation strings
    severity: str = "error"                 # "error" triggers recovery
    agent: str = "Verifier"


class RunContext:
    def __init__(self, runtime: "Runtime", run: dict):
        self.runtime = runtime
        self.run = run
        self.config = run["config"]

    def log(self, agent: str, message: str, kind: str = "info", data: Any = None):
        self.runtime.store.add_event(self.run["id"], agent, kind, message, data)


class Planner:
    def __init__(self, tools: list):
        self.tools = tools

    def plan(self, goal: list, have: set, banned: set, config: dict) -> list:
        order: list = []
        decisions: dict = {}
        visiting: set = set()

        def produced(key):
            return key in have or any(key in t.produces for t in order)

        def need(key):
            if produced(key):
                return
            cands, rejected = [], {}
            for t in self.tools:
                if key not in t.produces:
                    continue
                if t.name in banned:
                    rejected[t.name] = "banned after failure in this run"
                    continue
                ok, why = t.is_available(config)
                if not ok:
                    rejected[t.name] = why or "unavailable"
                    continue
                cands.append(t)
            cands.sort(key=lambda t: t.preference)
            if not cands:
                raise PlanningError(f"no available tool can produce '{key}' (rejected: {rejected})")
            errs = []
            for t in cands:
                snapshot = list(order)
                if t.name in visiting:
                    errs.append(f"{t.name}: cycle")
                    continue
                visiting.add(t.name)
                try:
                    for r in t.requires:
                        need(r)
                    if t not in order:
                        order.append(t)
                    decisions[t.name] = {
                        "for_key": key,
                        "alternatives": [c.name for c in cands if c is not t],
                        "rejected": rejected,
                    }
                    return
                except PlanningError as e:
                    order[:] = snapshot
                    errs.append(f"{t.name}: {e}")
                finally:
                    visiting.discard(t.name)
            raise PlanningError(f"cannot produce '{key}': " + "; ".join(errs))

        for g in goal:
            need(g)
        return [
            {"tool": t.name, "agent": t.agent, "consequential": t.consequential,
             "requires": list(t.requires), "produces": list(t.produces),
             "description": t.description, **decisions.get(t.name, {})}
            for t in order
        ]


class Runtime:
    def __init__(self, tools: list, checks: list, store, max_recoveries: int = 5):
        self.tools = {t.name: t for t in tools}
        self.checks = checks
        self.store = store
        self.planner = Planner(tools)
        self.max_recoveries = max_recoveries

    # ---------- public API ----------
    def start(self, goal: list, state: dict, config: Optional[dict] = None, title: str = "") -> dict:
        run = {
            "id": uuid.uuid4().hex[:10],
            "title": title,
            "goal": list(goal),
            "status": "running",
            "state": dict(state),
            "config": dict(config or {}),
            "banned": [],
            "approvals": {},
            "pending": None,
            "plan": [],
            "steps": [],
            "recoveries": 0,
            "created": time.time(),
            "updated": time.time(),
        }
        self.store.save_run(run)
        self.store.add_event(run["id"], "Orchestrator", "start", f"Run started with goal {goal}", {"config": run["config"]})
        return self._loop(run)

    def decide(self, run_id: str, approve: bool, by: str = "operator", note: str = "") -> dict:
        run = self.store.get_run(run_id)
        if run is None:
            raise KeyError(run_id)
        if run["status"] != "awaiting_approval" or not run["pending"]:
            raise ValueError(f"run {run_id} is not awaiting approval (status={run['status']})")
        tool = run["pending"]["tool"]
        run["approvals"][tool] = {"approved": approve, "by": by, "note": note, "at": time.time()}
        self.store.add_event(run_id, "Human", "approval" if approve else "rejection",
                             f"{by} {'APPROVED' if approve else 'REJECTED'} '{tool}'" + (f": {note}" if note else ""))
        run["pending"] = None
        if not approve:
            run["status"] = "rejected"
            self.store.save_run(run)
            return run
        run["status"] = "running"
        return self._loop(run)

    # ---------- core loop ----------
    def _loop(self, run: dict) -> dict:
        ctx = RunContext(self, run)
        last_plan_sig = None
        while True:
            state = run["state"]
            have = {k for k in state.keys()}
            if all(g in have for g in run["goal"]):
                run["status"] = "completed"
                self.store.add_event(run["id"], "Orchestrator", "done", "Goal satisfied; run completed")
                break
            try:
                plan = self.planner.plan(run["goal"], have, set(run["banned"]), run["config"])
            except PlanningError as e:
                run["status"] = "failed"
                run["error"] = str(e)
                self.store.add_event(run["id"], "Planner", "error", f"Planning failed: {e}")
                break
            sig = [p["tool"] for p in plan]
            progressed = last_plan_sig is not None and sig == last_plan_sig[1:]
            if sig != last_plan_sig and not progressed:
                kind = ("plan" if not run["steps"] else "resume") if last_plan_sig is None else "replan"
                verb = {"plan": "Planned", "resume": "Resumed with", "replan": "Re-planned"}[kind]
                self.store.add_event(run["id"], "Planner", kind,
                                     f"{verb} {len(plan)} remaining step(s): " + " → ".join(sig), {"plan": plan})
                if kind == "plan":
                    run["initial_plan"] = plan
            if sig != last_plan_sig:
                run["plan"] = plan
            last_plan_sig = sig
            step = plan[0]
            tool = self.tools[step["tool"]]

            if tool.consequential:
                ap = run["approvals"].get(tool.name)
                if not ap:
                    summary = tool.approval_summary(state) if tool.approval_summary else {}
                    run["status"] = "awaiting_approval"
                    run["pending"] = {"tool": tool.name, "agent": tool.agent, "summary": summary}
                    self.store.add_event(run["id"], tool.agent, "approval_request",
                                         f"'{tool.name}' is consequential; waiting for human approval", summary)
                    break

            ok = self._execute(run, tool, ctx)
            if not ok:
                run["recoveries"] += 1
                if tool.name not in run["banned"]:
                    run["banned"].append(tool.name)
                if run["recoveries"] > self.max_recoveries:
                    run["status"] = "failed"
                    run["error"] = "recovery budget exhausted"
                    self.store.add_event(run["id"], "Orchestrator", "error", "Recovery budget exhausted; stopping")
                    break
                self.store.add_event(run["id"], "Orchestrator", "recovery",
                                     f"Banned '{tool.name}' for this run; re-planning around it")
        run["updated"] = time.time()
        self.store.save_run(run)
        return run

    def _execute(self, run: dict, tool: Tool, ctx: RunContext) -> bool:
        t0 = time.perf_counter()
        self.store.add_event(run["id"], tool.agent, "tool_call", f"Calling {tool.name}", {"requires": list(tool.requires)})
        rec = {"tool": tool.name, "agent": tool.agent, "started": time.time()}
        try:
            out = tool.fn(run["state"], ctx)
            missing = [k for k in tool.produces if k not in out]
            if missing:
                raise ToolError(f"tool did not produce {missing}")
        except Exception as e:
            ms = (time.perf_counter() - t0) * 1000
            rec.update(status="error", ms=round(ms, 2), error=str(e))
            run["steps"].append(rec)
            self.store.add_event(run["id"], tool.agent, "error", f"{tool.name} failed: {e}",
                                 {"trace": traceback.format_exc(limit=3)})
            return False

        # verify on a tentative state, roll back on error-level violations
        tentative = dict(run["state"])
        for k in tool.produces:
            tentative[k] = out[k]
        errors, warnings, results = [], [], []
        for c in self.checks:
            if c.key not in tool.produces:
                continue
            try:
                v = c.fn(tentative)
            except Exception as e:
                v = [f"check crashed: {e}"]
            results.append({"check": c.name, "severity": c.severity, "passed": not v, "violations": v[:20], "n": len(v)})
            (errors if c.severity == "error" else warnings).extend(f"[{c.name}] {x}" for x in v)
        ms = (time.perf_counter() - t0) * 1000
        rec.update(ms=round(ms, 2), checks=results, metrics=out.get("_metrics", {}))
        if results:
            self.store.add_event(run["id"], "Verifier", "verify",
                                 f"{len(results)} check(s) on {tool.name}: "
                                 f"{sum(r['passed'] for r in results)} passed, {sum(not r['passed'] for r in results)} flagged",
                                 {"results": results})
        if errors:
            rec["status"] = "rejected_by_verifier"
            run["steps"].append(rec)
            self.store.add_event(run["id"], "Verifier", "error",
                                 f"Output of {tool.name} rejected ({len(errors)} violation(s)); rolling back", {"violations": errors[:20]})
            return False
        for w in warnings[:10]:
            self.store.add_event(run["id"], "Verifier", "warning", w)
        run["state"] = tentative
        rec["status"] = "ok"
        run["steps"].append(rec)
        for m in out.get("_log", []):
            self.store.add_event(run["id"], tool.agent, "info", m)
        self.store.add_event(run["id"], tool.agent, "tool_result", f"{tool.name} finished in {ms:.1f} ms",
                             {"metrics": out.get("_metrics", {})})
        return True
