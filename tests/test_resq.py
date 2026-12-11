import os

import pytest
from fastapi.testclient import TestClient

from resq.agentcore import Check, Runtime, Tool, ToolError
from resq.allocate import allocate, route_graph
from resq.pipeline import GOAL, build_runtime, c_priority_inversion, c_stock, c_vehicle_hours, corrupt
from resq.store import Store
from resq.triage import Gazetteer, dedupe, parse_people, rule_extract
from resq.world import build_map, generate


# ---------------- agent runtime
def _tools(fail_a=False, bad_b=False):
    def a(s, c):
        if fail_a: raise ToolError("boom")
        return {"x": 1}
    return [
        Tool("a", "A", ("start",), ("x",), a, preference=0),
        Tool("a2", "A", ("start",), ("x",), lambda s, c: {"x": 2}, preference=1),
        Tool("b", "B", ("x",), ("y",), lambda s, c: {"y": -1 if bad_b else s["x"] * 10}),
        Tool("b2", "B", ("x",), ("y",), lambda s, c: {"y": 99}, preference=1),
        Tool("act", "C", ("y",), ("done",), lambda s, c: {"done": True}, consequential=True),
    ]


def test_planner_prefers_and_records_alternatives():
    rt = Runtime(_tools(), [], Store())
    run = rt.start(["done"], {"start": 1})
    assert run["status"] == "awaiting_approval"
    assert [s["tool"] for s in run["steps"]] == ["a", "b"]
    assert run["initial_plan"][0]["alternatives"] == ["a2"]


def test_recovery_switches_tool_on_exception():
    rt = Runtime(_tools(fail_a=True), [], Store())
    run = rt.start(["done"], {"start": 1})
    assert "a" in run["banned"] and run["state"]["x"] == 2 and run["recoveries"] == 1


def test_verifier_rejection_rolls_back_and_replans():
    chk = Check("y_positive", "y", lambda s: [] if s["y"] > 0 else ["negative"])
    rt = Runtime(_tools(bad_b=True), [chk], Store())
    run = rt.start(["done"], {"start": 1})
    assert run["state"]["y"] == 99 and "b" in run["banned"]


def test_approval_gate_blocks_until_decision_and_reject_stops():
    st = Store(); rt = Runtime(_tools(), [], st)
    run = rt.start(["done"], {"start": 1})
    assert "done" not in run["state"]
    run = rt.decide(run["id"], False, "tester", "no")
    assert run["status"] == "rejected" and "done" not in run["state"]
    with pytest.raises(ValueError):
        rt.decide(run["id"], True)


def test_planning_failure_when_no_tool_available():
    tools = [Tool("only", "A", ("start",), ("x",), lambda s, c: (_ for _ in ()).throw(ToolError("x")))]
    run = Runtime(tools, [], Store()).start(["x"], {"start": 1})
    assert run["status"] == "failed"


# ---------------- triage
GAZ = Gazetteer(build_map("high")["nodes"])


@pytest.mark.parametrize("text,n", [("Family of six at X", 6), ("We are 4 people", 4), ("hum 3 log hain", 3),
                                    ("6 family members stuck", 6), ("tents for 3 families", 15), ("help please", 4)])
def test_people(text, n):
    assert parse_people(text)[0] == n


def test_rule_extract_roman_urdu_and_fuzzy_location():
    r = rule_extract({"id": "M1", "t_min": 0, "text": "Cotton Factry ke paas 9 log phanse hue hain, pani barh raha hai, bachay"}, GAZ)
    assert r["needs"] == ["rescue"] and set(r["hazards"]) == {"trapped", "rising_water"} and "child" in r["vulns"]
    assert r["node"] is not None and r["cls"] == "critical"


def test_no_false_match_operation_vs_ration():
    r = rule_extract({"id": "M1", "t_min": 0, "text": "rescue operation ongoing at Chak 14, 5 people need evacuation"}, GAZ)
    assert "food" not in r["needs"]


def test_dedupe_merges_same_place_same_need():
    a = rule_extract({"id": "M1", "t_min": 0, "text": "We are 5 people at Chak 14, need drinking water"}, GAZ)
    b = rule_extract({"id": "M2", "t_min": 3, "text": "Chak 14 ke paas 5 log, peene ka pani nahi hai"}, GAZ)
    kept, merges = dedupe([a, b])
    assert len(kept) == 1 and len(merges) == 1


# ---------------- allocation + verifiers
def _prep(seed=5, scarcity=0.4):
    sc = generate(seed=seed, n_incidents=30, scarcity=scarcity, flood="high")
    reps = [rule_extract(m, Gazetteer(sc["map"]["nodes"])) for m in sc["messages"]]
    incs, _ = dedupe([r for r in reps if r["node"] is not None and "no_need_detected" not in r["flags"]])
    return sc, incs, route_graph(sc["map"], sc["depots"])


@pytest.mark.parametrize("policy", ["milp", "greedy", "fcfs"])
def test_hard_constraints_hold_for_all_policies(policy):
    sc, incs, rt = _prep()
    a = allocate(policy, incs, sc["depots"], rt)
    state = {"allocation": a, "incidents": incs, "routing": rt, "inputs": {"depots": sc["depots"]}}
    assert c_stock(state) == [] and c_vehicle_hours(state) == []


def test_trucks_never_assigned_to_flooded_nodes():
    sc, incs, rt = _prep()
    nodes = sc["map"]["nodes"]; by = {i["id"]: i for i in incs}
    for o in allocate("milp", incs, sc["depots"], rt)["assignments"]:
        if o["vehicle"] == "truck":
            assert not nodes[by[o["incident"]]["node"]]["flooded"]


def test_milp_has_no_priority_inversions_and_beats_fcfs():
    sc, incs, rt = _prep()
    m = allocate("milp", incs, sc["depots"], rt); f = allocate("fcfs", incs, sc["depots"], rt)
    st = lambda a: {"allocation": a, "incidents": incs, "routing": rt, "inputs": {"depots": sc["depots"]}}
    assert c_priority_inversion(st(m)) == []
    val = lambda a: sum(o["value"] for o in a["assignments"])
    assert val(m) >= val(f)


# ---------------- end-to-end
def test_pipeline_recovers_from_combined_faults_and_corrupt_data():
    rt = build_runtime(Store())
    run = rt.start(GOAL, {"scenario": corrupt(generate(seed=9))}, {"faults": ["solver_failure", "routing_down"]})
    assert run["status"] == "awaiting_approval"
    assert set(run["banned"]) == {"allocate_milp", "route_road_graph"}
    assert len(run["state"]["inputs"]["data_fixes"]) == 2
    run = rt.decide(run["id"], True, "tester")
    assert run["status"] == "completed" and len(run["state"]["notifications"]) >= len(run["state"]["dispatch_log"])


def test_api_flow(tmp_path, monkeypatch):
    monkeypatch.setenv("RESQ_DB", str(tmp_path / "t.db"))
    import importlib, resq.server as srv
    importlib.reload(srv)
    c = TestClient(srv.app)
    assert c.get("/api/health").json()["ok"]
    r = c.post("/api/runs", json={"preset": "demo"}).json()
    assert r["status"] == "awaiting_approval" and r["pending"]["tool"] == "dispatch_orders"
    assert c.get(f"/api/runs/{r['id']}/records/dispatch").json() == []
    r2 = c.post(f"/api/runs/{r['id']}/decision", json={"approve": True, "by": "tester"}).json()
    assert r2["status"] == "completed"
    assert len(c.get(f"/api/runs/{r['id']}/records/dispatch").json()) == len(r2["dispatch_log"])
    assert c.post(f"/api/runs/{r['id']}/decision", json={"approve": True}).status_code == 409
    assert c.post("/api/runs", json={"preset": "custom", "n_incidents": 2}).status_code == 422


# ---------------- optional LLM path, exercised against a local stub (NOT a real model)
def _stub(reply):
    import http.server, json, threading
    class H(http.server.BaseHTTPRequestHandler):
        def do_POST(self):
            self.rfile.read(int(self.headers["Content-Length"]))
            body = json.dumps({"choices": [{"message": {"content": reply}}]}).encode()
            self.send_response(200); self.send_header("Content-Type", "application/json"); self.end_headers(); self.wfile.write(body)
        def log_message(self, *a): pass
    s = http.server.HTTPServer(("127.0.0.1", 0), H)
    threading.Thread(target=s.serve_forever, daemon=True).start()
    return s


def test_llm_tool_used_when_configured_and_valid(monkeypatch):
    s = _stub('{"people": 5, "needs": ["water"], "vulns": [], "hazards": [], "place": "Chak 14"}')
    monkeypatch.setenv("RESQ_LLM_BASE_URL", f"http://127.0.0.1:{s.server_port}/v1")
    run = build_runtime(Store()).start(GOAL, {"scenario": generate(seed=3, n_incidents=6)}, {})
    assert "triage_llm" in [x["tool"] for x in run["steps"] if x["status"] == "ok"]
    assert all(r["extractor"] == "llm_extract" for r in run["state"]["reports"])
    s.shutdown()


def test_llm_schema_violation_falls_back_to_rules(monkeypatch):
    s = _stub('{"people": 5, "needs": ["pizza"]}')
    monkeypatch.setenv("RESQ_LLM_BASE_URL", f"http://127.0.0.1:{s.server_port}/v1")
    run = build_runtime(Store()).start(GOAL, {"scenario": generate(seed=3, n_incidents=6)}, {})
    assert "triage_llm" in run["banned"]
    assert all(r["extractor"] == "rule_extract" for r in run["state"]["reports"])
    s.shutdown()
