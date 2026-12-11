"""
Triage: free-text help request -> structured incident.

Two interchangeable extractors:
  * rule_extract  — deterministic keyword/regex extractor (English + Roman Urdu).
                    Always available. This is what all reported results use.
  * llm_extract   — optional; calls an OpenAI-compatible endpoint (e.g. a local
                    Ollama server). Only enabled when RESQ_LLM_BASE_URL is set.
                    Its output is schema-validated; invalid output raises, and
                    the runtime then recovers by switching to rule_extract.
"""
from __future__ import annotations

import difflib
import json
import os
import re
import urllib.request

from .world import priority

NUM = {"one": 1, "two": 2, "three": 3, "four": 4, "five": 5, "six": 6, "seven": 7, "eight": 8, "nine": 9, "ten": 10,
       "eleven": 11, "twelve": 12, "fifteen": 15, "twenty": 20, "a dozen": 12, "dozen": 12}
URDU_NUM = {"ek": 1, "do": 2, "teen": 3, "char": 4, "chaar": 4, "paanch": 5, "panch": 5, "chay": 6, "chhe": 6,
            "saat": 7, "aath": 8, "nau": 9, "das": 10, "bees": 20}
PEOPLE_WORDS = r"(people|persons|person|of us|family members|members|villagers|individuals|adults|souls|residents|log|afraad|bande|households?|families)"

NEED_KW = {
    "rescue": ["evacuat", "rescue", "send a boat", "need a boat", "send boat", "nikalo", "get us out", "airlift", "stranded", "lift us"],
    "medical": ["medical", "doctor", "dawai", "medicine", "first aid", "ambulance", "bleeding", "fracture", "broken",
                "fever", "insulin", "dialysis", "injur", "wound", "unconscious", "snake bite", "snakebite", "diarrh", "cholera"],
    "water": ["drinking water", "clean water", "peene ka pani", "water bottles", "thirsty", "pyas", "no water",
              "water to drink", "safe water"],
    "food": ["food", "khana", "ration", "hungry", "bhook", "nothing to eat", "flour", "atta", "milk for"],
    "shelter": ["shelter", "tent", "house collapsed", "roof collapsed", "homeless", "sar chupane", "nowhere to stay",
                "ghar gir", "sleeping in the open", "no roof"],
}
VULN_KW = {
    "elderly": ["grandmother", "grandfather", "elderly", "old man", "old woman", "buzurg", "aged", "nana", "nani", "dadi", "dada"],
    "child": ["child", "children", "infant", "baby", "bachay", "bacha", "bachi", "kids", "toddler", "newborn"],
    "pregnant": ["pregnant", "hamla", "expecting", "labour", "labor pain"],
    "disabled": ["wheelchair", "disabled", "cannot walk", "blind", "paralys", "mazoor"],
    "injured": ["broken", "bleeding", "injur", "fracture", "wound", "zakhmi", "hurt"],
    "chronic": ["insulin", "diabet", "dialysis", "heart patient", "asthma", "oxygen", "bp patient", "kidney"],
}
HAZ_KW = {
    "trapped": ["trapped", "cannot leave", "can't leave", "phanse", "stuck on", "on the roof", "roof top", "rooftop", "surrounded by water", "stranded"],
    "rising_water": ["rising", "barh raha", "level is going up", "water coming in", "water entering", "getting deeper"],
}
VALID_NEEDS = set(NEED_KW)
VALID_VULNS = set(VULN_KW)
VALID_HAZ = set(HAZ_KW)


def _has(text, kws):
    # prefix word-boundary match, so stems like "evacuat" work but "ration" does not match "operation"
    return any(re.search(r"\b" + re.escape(k), text) for k in kws)


def parse_people(text: str) -> tuple:
    t = text.lower()
    found = []
    nw = "|".join(sorted(map(re.escape, NUM), key=len, reverse=True))
    m = re.findall(rf"family of\s+(\d+|{nw})", t)
    found += [int(x) if x.isdigit() else NUM[x] for x in m]
    m = re.findall(rf"\b(?:we are|there are|hum)\s+(\d+|{nw})\b", t)
    found += [int(x) if x.isdigit() else NUM[x] for x in m]
    m = re.findall(rf"\b(\d+|{nw})\s+(?:\w+\s+){{0,2}}?{PEOPLE_WORDS}", t)
    for x, w in m:
        v = int(x) if x.isdigit() else NUM[x]
        if w in ("families", "households", "household"):   # bug fix: "family members" is not a family count
            v *= 5
        found.append(v)
    un = "|".join(URDU_NUM)
    m = re.findall(rf"\b({un})\s+(?:log|afraad|bande)\b", t)
    found += [URDU_NUM[x] for x in m]
    m = re.findall(r"\bme and (\d+|" + nw + r") others", t)
    found += [(int(x) if x.isdigit() else NUM[x]) + 1 for x in m]
    if "i am alone" in t or "akela" in t:
        found.append(1)
    found = [f for f in found if 0 < f <= 500]
    if not found:
        return 4, True   # default household size; flagged as an estimate
    return max(found), False


class Gazetteer:
    def __init__(self, nodes):
        self.nodes = nodes
        self.names = {n["name"].lower(): n["id"] for n in nodes}

    def resolve(self, text: str) -> tuple:
        t = text.lower()
        for name, nid in sorted(self.names.items(), key=lambda kv: -len(kv[0])):
            if re.search(r"\b" + re.escape(name) + r"\b", t):
                return nid, 1.0, "exact"
        toks = re.findall(r"[a-z0-9]+", t)
        best = (None, 0.0)
        for name, nid in self.names.items():
            k = len(name.split())
            for i in range(len(toks) - k + 1):
                cand = " ".join(toks[i:i + k])
                r = difflib.SequenceMatcher(None, cand, name).ratio()
                if r > best[1]:
                    best = (nid, r)
        if best[1] >= 0.86:
            return best[0], round(best[1], 3), "fuzzy"
        return None, round(best[1], 3), "unresolved"


def rule_extract(msg: dict, gaz: Gazetteer) -> dict:
    t = " " + msg["text"].lower() + " "
    needs = {k for k, kws in NEED_KW.items() if _has(t, kws)}
    vulns = {k for k, kws in VULN_KW.items() if _has(t, kws)}
    hazards = {k for k, kws in HAZ_KW.items() if _has(t, kws)}
    # "water" alone is ambiguous in a flood ("water is rising"); only count explicit drinking-water phrases
    for age in re.findall(r"\b(\d{1,3})\s*(?:years? old|yrs?|saal)", t):
        a = int(age)
        if a >= 60: vulns.add("elderly")
        elif a <= 5: vulns.add("child")
    if "trapped" in hazards and not needs:
        needs.add("rescue")
    if "injured" in vulns:
        needs.add("medical")
    people, est = parse_people(msg["text"])
    node, conf, how = gaz.resolve(msg["text"])
    return _finish(msg, needs, vulns, hazards, people, est, node, conf, how, "rule_extract")


def _finish(msg, needs, vulns, hazards, people, est, node, conf, how, extractor):
    score, cls = priority(needs, vulns, hazards, people)
    flags = []
    if est: flags.append("people_count_estimated")
    if node is None: flags.append("location_unresolved")
    elif how == "fuzzy": flags.append(f"location_fuzzy_match({conf})")
    if not needs: flags.append("no_need_detected")
    return {"id": "R" + msg["id"][1:], "msgs": [msg["id"]], "text": msg["text"], "t_min": msg["t_min"],
            "node": node, "loc_conf": conf, "people": people, "needs": sorted(needs), "vulns": sorted(vulns),
            "hazards": sorted(hazards), "score": score, "cls": cls, "flags": flags, "extractor": extractor}


# ---------------------------------------------------------------- optional LLM extractor
LLM_PROMPT = """Extract a JSON object from this flood help request. Keys:
people (int), needs (subset of ["rescue","medical","water","food","shelter"]),
vulns (subset of ["elderly","child","pregnant","disabled","injured","chronic"]),
hazards (subset of ["trapped","rising_water"]), place (string or null).
Return ONLY JSON. Message: """


def llm_configured() -> tuple:
    url = os.environ.get("RESQ_LLM_BASE_URL")
    if not url:
        return False, "RESQ_LLM_BASE_URL not set (no LLM configured)"
    return True, ""


def llm_extract(msg: dict, gaz: Gazetteer, timeout: float = 20.0) -> dict:
    base = os.environ["RESQ_LLM_BASE_URL"].rstrip("/")
    model = os.environ.get("RESQ_LLM_MODEL", "llama3.1:8b")
    body = json.dumps({"model": model, "temperature": 0,
                       "messages": [{"role": "user", "content": LLM_PROMPT + msg["text"]}]}).encode()
    req = urllib.request.Request(base + "/chat/completions", data=body, headers={
        "Content-Type": "application/json", "Authorization": "Bearer " + os.environ.get("RESQ_LLM_API_KEY", "none")})
    with urllib.request.urlopen(req, timeout=timeout) as r:
        content = json.loads(r.read())["choices"][0]["message"]["content"]
    m = re.search(r"\{.*\}", content, re.S)
    if not m:
        raise ValueError("LLM returned no JSON object")
    d = json.loads(m.group(0))
    needs, vulns, haz = set(d.get("needs", [])), set(d.get("vulns", [])), set(d.get("hazards", []))
    if not needs <= VALID_NEEDS or not vulns <= VALID_VULNS or not haz <= VALID_HAZ:
        raise ValueError(f"LLM output outside schema: {d}")
    people = int(d.get("people") or 0)
    est = people <= 0
    if est:
        people = 4
    place = d.get("place")
    node, conf, how = gaz.resolve(place) if place else gaz.resolve(msg["text"])
    return _finish(msg, needs, vulns, haz, people, est, node, conf, how, "llm_extract")


# ---------------------------------------------------------------- de-duplication
def dedupe(reports: list, people_tol: int = 2, need_overlap: float = 0.5) -> tuple:
    """Merge reports that refer to the same incident: same resolved location,
    overlapping needs (Jaccard >= need_overlap) and similar head-count."""
    kept, merges = [], []
    for r in sorted(reports, key=lambda x: x["t_min"]):
        if r["node"] is None:
            kept.append(r); continue
        hit = None
        for k in kept:
            if k["node"] != r["node"]:
                continue
            a, b = set(k["needs"]), set(r["needs"])
            j = len(a & b) / max(1, len(a | b))
            if j >= need_overlap and abs(k["people"] - r["people"]) <= people_tol:
                hit = k; break
        if hit is None:
            kept.append(dict(r)); continue
        hit["msgs"] = hit["msgs"] + r["msgs"]
        hit["needs"] = sorted(set(hit["needs"]) | set(r["needs"]))
        hit["vulns"] = sorted(set(hit["vulns"]) | set(r["vulns"]))
        hit["hazards"] = sorted(set(hit["hazards"]) | set(r["hazards"]))
        hit["people"] = max(hit["people"], r["people"])
        hit["score"], hit["cls"] = priority(hit["needs"], hit["vulns"], hit["hazards"], hit["people"])
        hit["flags"] = sorted(set(hit["flags"]) | {"merged_duplicate"})
        merges.append({"kept": hit["id"], "merged": r["id"], "node": r["node"]})
    return kept, merges
