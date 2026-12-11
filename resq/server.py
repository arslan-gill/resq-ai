"""ResQ-AI FastAPI server.  Run:  uvicorn resq.server:app --port 8001"""
from __future__ import annotations

import json
import os
import subprocess
import sys
from pathlib import Path
from typing import Optional

from fastapi import FastAPI, HTTPException
from fastapi.responses import FileResponse, JSONResponse
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel, Field

from .pipeline import GOAL, build_runtime, corrupt
from .store import Store
from .triage import llm_configured
from .world import build_map, generate

ROOT = Path(__file__).resolve().parents[1]
STATIC = Path(__file__).parent / "static"
DB = os.environ.get("RESQ_DB", str(ROOT / "resq.db"))
store = Store(DB)
runtime = build_runtime(store)
app = FastAPI(title="ResQ-AI", version="1.0.0")


def heldout_scenario():
    base = generate(seed=2026, n_incidents=30, scarcity=0.6, flood="high")
    items = json.load(open(ROOT / "eval" / "triage_heldout.json"))["items"]
    base["messages"] = [{"id": f"M{i:03d}", "text": it["text"], "t_min": float(i * 3), "gt_incident": None}
                        for i, it in enumerate(items)]
    base["ground_truth"] = []
    return base


PRESETS = {
    "demo": {"label": "Riverine flood — 30 SMS reports (seed 2026, 60% stock)",
             "make": lambda: generate(seed=2026, n_incidents=30, scarcity=0.6, flood="high")},
    "severe": {"label": "Severe scarcity — 40 reports, 35% stock",
               "make": lambda: generate(seed=77, n_incidents=40, scarcity=0.35, flood="high")},
    "heldout": {"label": "Hand-written field SMS (30 held-out messages)", "make": heldout_scenario},
}


class RunRequest(BaseModel):
    preset: Optional[str] = "demo"
    seed: Optional[int] = None
    n_incidents: int = Field(30, ge=5, le=80)
    scarcity: float = Field(0.6, ge=0.1, le=1.5)
    flood: str = Field("high", pattern="^(none|low|high)$")
    policy: str = Field("auto", pattern="^(auto|greedy|fcfs)$")
    faults: list[str] = []
    corrupt_inventory: bool = False
    use_llm: bool = True


class Decision(BaseModel):
    approve: bool
    by: str = Field("duty officer", min_length=1, max_length=60)
    note: str = Field("", max_length=300)


def public_run(run):
    s = run["state"]
    out = {k: run.get(k) for k in ("id", "title", "status", "goal", "config", "banned", "approvals", "pending",
                                   "plan", "initial_plan", "steps", "recoveries", "created", "updated", "error")}
    sc = s.get("scenario", {})
    out["scenario"] = {"params": sc.get("params"), "seed": sc.get("seed"), "map": sc.get("map"),
                       "depots": (s.get("inputs") or sc).get("depots"), "n_messages": len(sc.get("messages", []))}
    for k in ("reports", "incidents", "review_queue", "routing_method", "allocation", "shortage_report", "dispatch_log", "notifications"):
        if k in s:
            out[k] = s[k]
    if "routing" in s:
        out["routing_method"] = {"method": s["routing"]["method"], "approximate": s["routing"]["approximate"]}
    if "inputs" in s:
        out["data_fixes"] = s["inputs"].get("data_fixes", [])
    return out


@app.get("/api/health")
def health():
    ok, why = llm_configured()
    return {"ok": True, "llm": {"configured": ok, "detail": why or os.environ.get("RESQ_LLM_MODEL", "llama3.1:8b")},
            "db": DB, "tools": [{"name": t.name, "agent": t.agent, "requires": t.requires, "produces": t.produces,
                                 "consequential": t.consequential, "description": t.description}
                                for t in runtime.tools.values()]}


@app.get("/api/presets")
def presets():
    return [{"id": k, "label": v["label"]} for k, v in PRESETS.items()] + [{"id": "custom", "label": "Custom generator…"}]


@app.post("/api/runs")
def create_run(req: RunRequest):
    if req.preset in PRESETS:
        scn = PRESETS[req.preset]["make"]()
        title = PRESETS[req.preset]["label"]
    else:
        seed = req.seed if req.seed is not None else 1
        scn = generate(seed=seed, n_incidents=req.n_incidents, scarcity=req.scarcity, flood=req.flood)
        title = f"Custom: seed {seed}, {req.n_incidents} incidents, stock {int(req.scarcity * 100)}%, flood {req.flood}"
    if req.corrupt_inventory:
        scn = corrupt(scn)
    allowed = {"solver_failure", "routing_down", "llm_failure"}
    cfg = {"faults": [f for f in req.faults if f in allowed], "use_llm": req.use_llm}
    if req.policy != "auto":
        cfg["policy"] = req.policy
    run = runtime.start(GOAL, {"scenario": scn}, cfg, title=title)
    return public_run(run)


@app.get("/api/runs")
def list_runs():
    return store.list_runs()


@app.get("/api/runs/{run_id}")
def get_run(run_id: str):
    run = store.get_run(run_id)
    if not run:
        raise HTTPException(404, "run not found")
    return public_run(run)


@app.get("/api/runs/{run_id}/events")
def events(run_id: str, after: int = 0):
    return store.events(run_id, after)


@app.post("/api/runs/{run_id}/decision")
def decide(run_id: str, d: Decision):
    try:
        run = runtime.decide(run_id, d.approve, d.by, d.note)
    except KeyError:
        raise HTTPException(404, "run not found")
    except ValueError as e:
        raise HTTPException(409, str(e))
    return public_run(run)


@app.get("/api/runs/{run_id}/records/{kind}")
def records(run_id: str, kind: str):
    if kind not in ("dispatch", "outbox"):
        raise HTTPException(400, "kind must be dispatch or outbox")
    return [r["body"] for r in store.records(kind=kind, run_id=run_id)][::-1]


@app.get("/api/eval")
def get_eval():
    p = ROOT / "eval" / "results" / "results.json"
    if not p.exists():
        return JSONResponse({"available": False}, status_code=200)
    return {"available": True, **json.loads(p.read_text())}


@app.post("/api/eval/run")
def run_eval():
    r = subprocess.run([sys.executable, "-m", "eval.run_eval"], cwd=ROOT, capture_output=True, text=True, timeout=600)
    if r.returncode != 0:
        raise HTTPException(500, r.stderr[-2000:])
    return get_eval()


app.mount("/static", StaticFiles(directory=STATIC), name="static")


@app.get("/")
def index():
    return FileResponse(STATIC / "index.html")


if __name__ == "__main__":
    import uvicorn
    uvicorn.run(app, host="127.0.0.1", port=int(os.environ.get("PORT", 8001)))
