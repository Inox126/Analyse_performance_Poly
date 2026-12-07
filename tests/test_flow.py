"""
Test à blanc des trois scripts de collecte avec de fausses réponses d'API (aucun accès réseau).
Usage (depuis le dossier du projet) :  python tests/test_flow.py
"""
import json
import os
import re
import runpy
import sys
import tempfile
import time
from datetime import datetime, timedelta, timezone
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))
TMP = Path(tempfile.mkdtemp(prefix="odds_test_"))
os.environ["ODDS_DATA_DIR"] = str(TMP / "data")

import requests  # noqa: E402

STATE = {"kick": None, "closed": False}


def iso(dt):
    return dt.strftime("%Y-%m-%dT%H:%M:%SZ")


class R:
    def __init__(self, d, st=200):
        self._d, self.status_code = d, st

    def json(self):
        return self._d

    def raise_for_status(self):
        if self.status_code >= 400:
            raise requests.HTTPError(f"{self.status_code}")


def am(dec):
    return round((dec - 1) * 100) if dec >= 2 else round(-100 / (dec - 1))


def pin_matchup(mid, h, a, st):
    return {"id": mid, "type": "matchup", "isLive": False, "startTime": st,
            "participants": [{"alignment": "home", "name": h}, {"alignment": "away", "name": a}]}


def pin_market(mid, h, d, a):
    return {"type": "moneyline", "period": 0, "status": "open", "matchupId": mid,
            "prices": [{"designation": "home", "price": am(h)}, {"designation": "draw", "price": am(d)},
                       {"designation": "away", "price": am(a)}]}


def yn(mid, q, ask, bid, tok, kick, prices=None, closed=False):
    mk = {"id": mid, "sportsMarketType": "moneyline", "question": q, "groupItemTitle": q, "outcomes": '["Yes","No"]',
          "clobTokenIds": json.dumps([tok + "y", tok + "n"]), "bestAsk": ask, "bestBid": bid, "gameStartTime": kick,
          "volumeNum": 1234.5, "liquidityNum": 800.0, "lastTradePrice": (ask + bid) / 2}
    if prices:
        mk["outcomePrices"] = json.dumps(prices)
        mk["closed"] = closed
    return mk


def poly_event(kick, closed=False, winner="home"):
    pr = {k: (["1", "0"] if k == winner else ["0", "1"]) for k in ("home", "draw", "away")}
    return {"id": "ev1", "title": "RC Lens vs. FC Nantes", "slug": "fra-lens-nantes", "startTime": kick, "endDate": kick,
            "tags": [{"label": "Ligue 1", "slug": "ligue-1"}, {"label": "Soccer", "slug": "soccer"}],
            "markets": [yn("m1", "Will RC Lens win?", 0.44, 0.43, "t1", kick, pr["home"], closed),
                        yn("m2", "Will RC Lens vs. FC Nantes end in a draw?", 0.28, 0.27, "t2", kick, pr["draw"], closed),
                        yn("m3", "Will FC Nantes win?", 0.24, 0.23, "t3", kick, pr["away"], closed)]}


def fake_get(self, url, params=None, **kw):
    p = params or {}
    kick = STATE["kick"]
    if re.search(r"/sports/\d+/leagues", url):
        return R([{"id": 2036, "name": "Ligue 1", "group": "France", "matchupCount": 2},
                  {"id": 3001, "name": "Youth League", "group": "UEFA", "matchupCount": 1}])
    if url.endswith("/leagues/2036/matchups"):
        return R([pin_matchup(901, "RC Lens", "FC Nantes", kick),
                  pin_matchup(902, "Paris Saint-Germain", "Olympique Lyonnais", iso(datetime.now(timezone.utc) + timedelta(hours=22)))])
    if url.endswith("/leagues/3001/matchups"):
        return R([pin_matchup(911, "RC Lens U19", "FC Nantes U19", kick)])
    if url.endswith("/leagues/2036/markets/straight"):
        return R([pin_market(901, 2.0, 3.5, 4.0), pin_market(902, 1.6, 4.2, 5.5)])
    if url.endswith("/leagues/3001/markets/straight"):
        return R([pin_market(911, 1.5, 4.5, 6.0)])
    if url.endswith("/gamma-api.polymarket.com/events"):
        if p.get("offset", 0) > 0:
            return R([])
        return R([poly_event(kick)])
    m = re.search(r"/events/(\w+)$", url)
    if m:
        return R(poly_event(kick, closed=STATE["closed"], winner="draw"))
    if url.endswith("/book"):
        px = {"t1y": 0.44, "t2y": 0.28, "t3y": 0.24}.get(p.get("token_id"), 0.5)
        return R({"bids": [{"price": str(round(px - 0.01, 2)), "size": "120"}, {"price": str(round(px - 0.02, 2)), "size": "300"}],
                  "asks": [{"price": str(px), "size": "80"}, {"price": str(round(px + 0.01, 2)), "size": "500"}]})
    raise Exception("URL inattendue : " + url)


requests.Session.get = fake_get
time.sleep = lambda s: None


def run(script, *argv):
    sys.argv = [script, *argv]
    try:
        runpy.run_path(str(ROOT / script), run_name="__main__")
    except SystemExit as e:
        if e.code not in (0, None):
            raise


def read(name):
    p = TMP / "data" / name
    return [json.loads(x) for x in p.read_text(encoding="utf-8").splitlines() if x.strip()] if p.exists() else []


ok = True


def check(label, cond, detail=""):
    global ok
    ok = ok and cond
    print(("  OK   " if cond else "  ÉCHEC") + f" {label} {detail}")


now = datetime.now(timezone.utc)
print("\n##### 1. Relevé du soir")
STATE["kick"] = iso(now + timedelta(hours=20))
run("collect_evening.py")
m, s = read("matches.jsonl"), read("snapshots.jsonl")
check("1 match enregistré au calendrier", len(m) == 1, f"({len(m)})")
check("rapproché avec la Ligue 1 et pas la Youth League", m and m[0]["league"] == "ligue_1" and m[0]["pin_matchup_id"] == 901)
check("3 relevés Pinnacle (dont 1 rapproché)", len(s) == 3 and sum(x["matched"] for x in s) == 1, f"({len(s)})")
mt = [x for x in s if x["matched"]][0]
check("cotes Polymarket des 3 issues", set(mt["poly"]) == {"home", "draw", "away"} and mt["poly"]["home"]["ask"] == 0.44)
check("minutes avant coup d'envoi ~ 1200", 1100 < mt["mins_to_kickoff"] < 1300, f"({mt['mins_to_kickoff']})")

print("\n##### 2a. Garde anti-doublon : relance immédiate sans --force")
run("collect_evening.py")
check("relance refusée (3 relevés seulement)", len(read("snapshots.jsonl")) == 3)

print("\n##### 2. Deuxième relevé du soir avec --force (pas de doublon au calendrier)")
run("collect_evening.py", "--force")
m, s = read("matches.jsonl"), read("snapshots.jsonl")
check("calendrier inchangé (1 match)", len(m) == 1)
check("relevés ajoutés (6)", len(s) == 6)

print("\n##### 3. Relevé de clôture : rien dans la fenêtre")
run("collect_close.py")
check("aucun relevé de clôture", not [x for x in read("snapshots.jsonl") if x["kind"] == "close"])

print("\n##### 4. Relevé de clôture : coup d'envoi dans 15 minutes")
kick = iso(datetime.now(timezone.utc) + timedelta(minutes=15))
STATE["kick"] = kick
lines = (TMP / "data" / "matches.jsonl").read_text(encoding="utf-8").splitlines()
rec = json.loads(lines[0])
rec["kickoff"] = kick
(TMP / "data" / "matches.jsonl").write_text(json.dumps(rec) + "\n", encoding="utf-8")
run("collect_close.py", "--window", "30")
cl = [x for x in read("snapshots.jsonl") if x["kind"] == "close"]
check("1 relevé de clôture", len(cl) == 1, f"({len(cl)})")
check("carnet Polymarket : meilleur achat 0.44 / vente 0.43", cl and cl[0]["poly"]["home"]["ask"] == 0.44 and cl[0]["poly"]["home"]["bid"] == 0.43)
check("tailles au meilleur prix", cl and cl[0]["poly"]["home"]["ask_size"] == 80.0 and cl[0]["poly"]["home"]["bid_size"] == 120.0)
check("minutes avant coup d'envoi ~ 15", cl and 13 < cl[0]["mins_to_kickoff"] < 16, f"({cl[0]['mins_to_kickoff'] if cl else None})")
run("collect_close.py", "--window", "30")
check("relance immédiate : pas de doublon de clôture", len([x for x in read("snapshots.jsonl") if x["kind"] == "close"]) == 1)

print("\n##### 5. Résultats : match terminé mais marchés pas encore résolus")
past = iso(datetime.now(timezone.utc) - timedelta(hours=5))
STATE["kick"] = past
rec["kickoff"] = past
(TMP / "data" / "matches.jsonl").write_text(json.dumps(rec) + "\n", encoding="utf-8")
STATE["closed"] = False
run("fetch_results.py")
check("aucun résultat tant que non résolu", not read("results.jsonl"))

print("\n##### 6. Résultats : marchés résolus (nul)")
STATE["closed"] = True
run("fetch_results.py")
rs = read("results.jsonl")
check("résultat = draw", len(rs) == 1 and rs[0]["result"] == "draw", f"({rs})")
run("fetch_results.py")
check("pas de doublon au second passage", len(read("results.jsonl")) == 1)

print("\n##### 7. Contrôle de santé")
os.environ["ODDS_DATA_DIR"] = str(TMP / "data")
try:
    run("healthcheck.py")
    check("santé : un match sans clôture n'est pas alarmant ici (clôture présente)", True)
except SystemExit:
    check("santé OK attendu", False)
except Exception as e:
    check("santé : exécution", False, str(e))

runs = read("runs.jsonl")
check("journal d'exécution (soir x2, clôture, résultats x3 même sans nouveau résultat)", [r["run"] for r in runs] == ["evening", "evening", "close", "results", "results", "results"], f"({[r['run'] for r in runs]})")
print("\n" + ("TOUS LES TESTS PASSENT" if ok else "AU MOINS UN TEST ÉCHOUE"))
print(f"(données de test dans {TMP})")
sys.exit(0 if ok else 1)
