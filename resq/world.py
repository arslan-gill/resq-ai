"""
Synthetic flood-response world: district road network, flood model, depots,
and a seeded generator of free-text help requests with ground-truth labels.

Everything here is SYNTHETIC. The district, landmarks and messages are
invented; they are designed to be plausible for a riverine flood in South
Asia (mixed English / Roman-Urdu SMS), not to represent any real event.
"""
from __future__ import annotations

import math
import random

NAMES = [
    "Mirpur Kalan", "Basti Noor", "Goth Allah Bux", "Chak 14", "Rahimabad", "Kotla Pathan",
    "Old Canal Bridge", "Sabzi Mandi", "Railway Phatak", "Pir Wali Shrine", "Jamia Masjid Chowk", "Girls High School",
    "Basic Health Unit", "Tehsil Office", "Bus Adda", "Sugar Mill Colony", "Dera Sultan", "Mauza Khokhar",
    "Ghanta Ghar", "Nehar Wali Basti", "Talab Sarai", "Fauji Colony", "Mohalla Qasaban", "Dhoke Ratta",
    "Kacha Pakka", "Pul Bagar", "Chah Miran", "Shah Jamal", "Wapda Grid", "Tibba Mor",
    "Ali Pur Bypass", "Bhatta Chowk", "Cotton Factory", "Kot Sabzal", "Darya Khan Ghat", "Chowk Azam",
]

RESOURCES = ["water", "food", "med", "shelter"]
WEIGHT = {"water": 1, "food": 2, "med": 1, "shelter": 3}
VEHICLES = {
    "truck": {"speed_kmh": 30.0, "cap": 120, "seats": 20, "uses_flooded": False},
    "boat": {"speed_kmh": 10.0, "cap": 30, "seats": 8, "uses_flooded": True},
}
HORIZON_H = 6.0
NEED_BASE = {"rescue": 5, "medical": 4, "water": 3, "food": 2, "shelter": 2}
VULN_W = {"elderly": 1, "child": 1, "pregnant": 2, "disabled": 1, "injured": 2, "chronic": 2}
HAZ_W = {"trapped": 2, "rising_water": 2}
CLASS_WEIGHT = {"critical": 1000.0, "high": 100.0, "medium": 10.0, "low": 1.0}


def river_y(x: float) -> float:
    return 10.0 + 3.0 * math.sin(x / 4.0)


def dist_to_river(x: float, y: float) -> float:
    best = 1e9
    for i in range(0, 241):
        rx = i / 10.0
        best = min(best, math.hypot(x - rx, y - river_y(rx)))
    return best


def build_map(flood: str = "high", seed: int = 7) -> dict:
    """6x6 perturbed grid over a 24x20 km area, with a river through the middle."""
    rng = random.Random(seed)
    width = {"none": 0.0, "low": 2.2, "high": 4.2}[flood]
    nodes = []
    for r in range(6):
        for c in range(6):
            x = c * 4.6 + rng.uniform(-0.8, 0.8) + 0.5
            y = r * 3.8 + rng.uniform(-0.7, 0.7) + 0.5
            d = dist_to_river(x, y)
            nodes.append({"id": r * 6 + c, "name": NAMES[r * 6 + c], "x": round(x, 2), "y": round(y, 2),
                          "flood_depth_m": round(max(0.0, (width - d) * 0.6), 2) if width else 0.0})
    for n in nodes:
        n["flooded"] = n["flood_depth_m"] > 0
    edges = []
    def add(a, b):
        na, nb = nodes[a], nodes[b]
        L = math.hypot(na["x"] - nb["x"], na["y"] - nb["y"]) * rng.uniform(1.05, 1.3)
        mx, my = (na["x"] + nb["x"]) / 2, (na["y"] + nb["y"]) / 2
        fl = na["flooded"] or nb["flooded"] or (width > 0 and dist_to_river(mx, my) < width * 0.8)
        edges.append({"a": a, "b": b, "km": round(L, 2), "flooded": bool(fl)})
    for r in range(6):
        for c in range(6):
            i = r * 6 + c
            if c < 5: add(i, i + 1)
            if r < 5: add(i, i + 6)
            if r < 5 and c < 5 and rng.random() < 0.25: add(i, i + 7)
    return {"nodes": nodes, "edges": edges, "flood": flood}


def priority(needs, vulns, hazards, people) -> tuple:
    if not needs:
        base = 1
    else:
        base = max(NEED_BASE[n] for n in needs)
    score = base + sum(HAZ_W[h] for h in hazards) + min(4, sum(VULN_W[v] for v in vulns)) + (1 if people >= 10 else 0)
    cls = "critical" if score >= 9 else "high" if score >= 6 else "medium" if score >= 4 else "low"
    return score, cls


def demand(needs, vulns, people) -> dict:
    d = {r: 0 for r in RESOURCES}
    seats = 0
    if "rescue" in needs:
        seats = people
        if "medical" in needs or "injured" in vulns or "chronic" in vulns:
            d["med"] = 1
    else:
        if "water" in needs: d["water"] = people
        if "food" in needs: d["food"] = math.ceil(people / 5)
        if "medical" in needs: d["med"] = 1 + (1 if "injured" in vulns else 0)
        if "shelter" in needs: d["shelter"] = math.ceil(people / 5)
    return {"supplies": d, "seats": seats, "weight": sum(WEIGHT[r] * v for r, v in d.items())}


# ---------------------------------------------------------------- message templates
NUMW = {1: "one", 2: "two", 3: "three", 4: "four", 5: "five", 6: "six", 7: "seven", 8: "eight", 9: "nine", 10: "ten",
        11: "eleven", 12: "twelve"}
OPEN = ["We are {n} people", "Family of {w}", "{n} villagers here", "hum {n} log hain", "There are {n} of us",
        "{w} family members stuck", "Me and {m} others"]
LOC = ["near {p}", "at {p}", "{p} ke paas", "close to {p}", "in {p}"]
NEED_T = {
    "rescue": ["need evacuation", "please send a boat to evacuate us", "need rescue urgently", "hamein yahan se nikalo"],
    "medical": ["need medical help", "need a doctor", "dawai chahiye", "need first aid"],
    "water": ["no clean drinking water", "need drinking water", "peene ka pani nahi hai"],
    "food": ["out of food since yesterday", "need food", "khana khatam ho gaya"],
    "shelter": ["our house collapsed, need tents", "need shelter", "sar chupane ki jagah nahi"],
}
VULN_T = {
    "elderly": ["my grandmother is 80", "elderly people with us", "buzurg hain saath"],
    "child": ["small children with us", "there is an infant", "bachay bhi hain"],
    "pregnant": ["a pregnant woman is here", "my wife is pregnant"],
    "disabled": ["one wheelchair user", "a disabled person cannot walk"],
    "injured": ["one man has a broken leg", "someone is bleeding badly"],
    "chronic": ["diabetic needs insulin", "dialysis patient with us"],
}
HAZ_T = {"trapped": ["trapped on the roof", "cannot leave the house", "phanse hue hain"],
         "rising_water": ["water is rising fast", "pani barh raha hai"]}


def _misspell(name: str, rng) -> str:
    vow = [i for i, ch in enumerate(name) if ch in "aeiou" and i > 1]
    if not vow:
        return name
    i = rng.choice(vow)
    return name[:i] + name[i + 1:]


def _compose(gt, place, rng) -> str:
    n = gt["people"]
    op = rng.choice(OPEN)
    if "{w}" in op and n not in NUMW:
        op = "We are {n} people"
    if "{m}" in op:
        op = op.replace("{m}", str(n - 1)) if n > 1 else "I am alone"
    parts = [op.format(n=n, w=NUMW.get(n, n))]
    if place:
        parts.append(rng.choice(LOC).format(p=place))
    frags = []
    for h in gt["hazards"]:
        frags.append(rng.choice(HAZ_T[h]))
    for x in gt["needs"]:
        if x == "medical" and "injured" in gt["vulns"] and rng.random() < 0.5:
            continue  # implied by injury phrase
        frags.append(rng.choice(NEED_T[x]))
    for v in gt["vulns"]:
        frags.append(rng.choice(VULN_T[v]))
    rng.shuffle(frags)
    text = " ".join(parts) + ". " + ", ".join(frags) + "."
    if rng.random() < 0.3:
        text += rng.choice([" Please help.", " Jaldi madad karein.", " Phone battery low.", " Urgent!!"])
    return text[0].upper() + text[1:]


def generate(seed: int = 1, n_incidents: int = 30, scarcity: float = 0.7, flood: str = "high",
             dup_rate: float = 0.15, misspell_rate: float = 0.1, missing_loc_rate: float = 0.04,
             boats_per_depot: int = 2, trucks_per_depot: int = 3) -> dict:
    rng = random.Random(seed)
    wmap = build_map(flood)
    nodes = wmap["nodes"]
    dry = [n for n in nodes if not n["flooded"]]
    flooded = [n for n in nodes if n["flooded"]]
    depot_nodes = []
    for target in [(3, 2), (20, 18), (12, 1)]:   # spread depots over dry ground
        best = min(dry, key=lambda n: (n["x"] - target[0]) ** 2 + (n["y"] - target[1]) ** 2 + (1e6 if n in depot_nodes else 0))
        depot_nodes.append(best)

    incidents = []
    for i in range(n_incidents):
        at_flood = flooded and rng.random() < 0.6
        node = rng.choice(flooded if at_flood else dry)
        people = max(1, int(rng.choice([1, 2, 3, 4, 5, 6, 6, 7, 8, 9, 12, 15, 25])))
        needs = set()
        hazards = set()
        if node["flooded"] and rng.random() < 0.65:
            needs.add("rescue")
            if rng.random() < 0.6: hazards.add("trapped")
            if rng.random() < 0.5: hazards.add("rising_water")
        else:
            for nd, p in [("water", 0.6), ("food", 0.55), ("medical", 0.25), ("shelter", 0.3)]:
                if rng.random() < p: needs.add(nd)
            if not needs: needs.add(rng.choice(["water", "food"]))
        vulns = set(v for v, p in [("elderly", 0.25), ("child", 0.35), ("pregnant", 0.07), ("disabled", 0.06),
                                   ("injured", 0.12), ("chronic", 0.1)] if rng.random() < p)
        if "injured" in vulns: needs.add("medical")
        score, cls = priority(needs, vulns, hazards, people)
        incidents.append({"id": f"I{i:03d}", "node": node["id"], "people": people, "needs": sorted(needs),
                          "vulns": sorted(vulns), "hazards": sorted(hazards), "score": score, "cls": cls})

    messages = []
    t = 0.0
    for inc in incidents:
        t += rng.expovariate(1 / 4.0)  # minutes between reports
        place = nodes[inc["node"]]["name"]
        loc_ok = True
        if rng.random() < missing_loc_rate:
            place, loc_ok = None, False
        elif rng.random() < misspell_rate:
            place = _misspell(place, rng)
        messages.append({"id": f"M{len(messages):03d}", "text": _compose(inc, place, rng), "t_min": round(t, 1),
                         "gt_incident": inc["id"], "gt_dup_of": None, "gt_location_given": loc_ok})
    # duplicates: a second report about an existing incident, re-worded
    n_dup = int(round(dup_rate * n_incidents))
    for inc in rng.sample(incidents, n_dup):
        t_dup = next(m["t_min"] for m in messages if m["gt_incident"] == inc["id"]) + rng.uniform(5, 60)
        first = next(m["id"] for m in messages if m["gt_incident"] == inc["id"])
        messages.append({"id": f"M{len(messages):03d}", "text": _compose(inc, nodes[inc["node"]]["name"], rng),
                         "t_min": round(t_dup, 1), "gt_incident": inc["id"], "gt_dup_of": first, "gt_location_given": True})
    messages.sort(key=lambda m: m["t_min"])

    # inventory sized as a fraction (`scarcity`) of true total demand
    tot = {r: 0 for r in RESOURCES}
    for inc in incidents:
        d = demand(inc["needs"], inc["vulns"], inc["people"])
        for r in RESOURCES: tot[r] += d["supplies"][r]
    depots = []
    shares = [0.45, 0.35, 0.20]
    for k, dn in enumerate(depot_nodes):
        inv = {r: int(math.floor(tot[r] * scarcity * shares[k] + rng.uniform(0, 2))) for r in RESOURCES}
        depots.append({"id": f"D{k}", "name": ["District Relief HQ", "Camp Sugar Mill", "BHU Store"][k] + f" ({dn['name']})",
                       "node": dn["id"], "inventory": inv,
                       "fleet": {"truck": trucks_per_depot if k < 2 else 2, "boat": boats_per_depot if k != 2 else 1}})
    return {"seed": seed, "params": {"n_incidents": n_incidents, "scarcity": scarcity, "flood": flood, "dup_rate": dup_rate,
                                     "misspell_rate": misspell_rate, "missing_loc_rate": missing_loc_rate},
            "map": wmap, "depots": depots, "messages": messages, "ground_truth": incidents, "horizon_h": HORIZON_H}
