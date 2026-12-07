"""
Résultats des matchs : on lit la résolution des marchés Polymarket des matchs du calendrier
(le vainqueur après 90 minutes + arrêts de jeu, comme pour le 1X2 de Pinnacle).

Pour chaque match du calendrier commencé depuis plus de --min-hours heures et sans résultat :
  - si les 3 marchés (domicile / nul / extérieur) sont résolus : résultat = home / draw / away,
    ou "void" si aucun des trois n'est gagnant (match annulé ou reporté, remboursement 50/50) ;
  - sinon on réessaiera à la prochaine exécution, jusqu'à --give-up-days jours, puis "unresolved".
Les résultats sont ajoutés à data/results.jsonl.

Usage :  python fetch_results.py [--min-hours 3.5] [--give-up-days 7] [--dry-run]
"""
import argparse
import json
import time
from datetime import datetime, timezone

import requests
from requests.adapters import HTTPAdapter
from urllib3.util.retry import Retry

from config import *

parser = argparse.ArgumentParser()
parser.add_argument("--min-hours", type=float, default=3.5, help="Attendre N heures après le coup d'envoi (défaut : 3.5)")
parser.add_argument("--give-up-days", type=float, default=7.0, help="Abandonner après N jours sans résolution (défaut : 7)")
parser.add_argument("--dry-run", action="store_true", help="N'écrit aucun fichier")
args = parser.parse_args()

t_start = time.perf_counter()
now_utc = datetime.now(timezone.utc)
psess = requests.Session()
psess.mount("https://", HTTPAdapter(max_retries=Retry(total=3, backoff_factor=1.0, status_forcelist=(429, 500, 502, 503, 504))))

registered, final = {}, set()
if MATCHES_FILE.exists():
    with MATCHES_FILE.open(encoding="utf-8") as f:
        for line in f:
            try:
                rec = json.loads(line)
                registered[rec["match_id"]] = rec
            except Exception:
                pass
if RESULTS_FILE.exists():
    with RESULTS_FILE.open(encoding="utf-8") as f:
        for line in f:
            try:
                r = json.loads(line)
                if r.get("result") in ("home", "draw", "away", "void", "unresolved"):
                    final.add(r["match_id"])
            except Exception:
                pass

todo = []
for rec in registered.values():
    if rec["match_id"] in final:
        continue
    try:
        kick = datetime.fromisoformat(rec["kickoff"].replace("Z", "+00:00"))
    except Exception:
        continue
    age_h = (now_utc - kick).total_seconds() / 3600
    if age_h >= args.min_hours:
        todo.append((rec, age_h))
print(f"=== Résultats : {len(registered)} matchs au calendrier, {len(final)} déjà traités, {len(todo)} à vérifier ===")

rows = []
n_pending = n_err = 0
for rec, age_h in todo:
    ev = None
    try:
        r = psess.get(f"{GAMMA}/events/{rec['poly_event_id']}", headers=POLY_HEADERS, timeout=15)
        if r.status_code == 200:
            ev = r.json()
        else:                                      # repli : recherche par identifiant
            r = psess.get(f"{GAMMA}/events", headers=POLY_HEADERS, timeout=15, params={"id": rec["poly_event_id"]})
            r.raise_for_status()
            lst = r.json()
            ev = lst[0] if isinstance(lst, list) and lst else None
    except Exception as e:
        n_err += 1
        print(f"  ! {rec['home']} vs {rec['away']} : erreur API ({e})")
        continue
    if not ev:
        n_err += 1
        continue

    mk_by_id = {str(mk.get("id")): mk for mk in ev.get("markets", [])}
    yes_prices, resolved = {}, True
    for key, info in rec["markets"].items():
        mk = mk_by_id.get(str(info["market_id"]))
        if mk is None:
            resolved = False
            continue
        try:
            outs = [str(o).lower() for o in (json.loads(mk["outcomes"]) if isinstance(mk.get("outcomes"), str) else mk.get("outcomes"))]
            prices = json.loads(mk["outcomePrices"]) if isinstance(mk.get("outcomePrices"), str) else mk.get("outcomePrices")
            yes_prices[key] = float(prices[outs.index("yes")])
        except Exception:
            resolved = False
            continue
        # un prix proche de 1 pendant le match ne suffit pas : le marché doit être officiellement résolu
        if not (mk.get("closed") or str(mk.get("umaResolutionStatus", "")).lower() == "resolved"):
            resolved = False

    if resolved and len(yes_prices) == 3:
        winners = [k for k, p in yes_prices.items() if p >= 0.99]
        if len(winners) == 1:
            result = winners[0]
        elif len(winners) == 0:
            result = "void"
        else:
            print(f"  ! {rec['home']} vs {rec['away']} : résolution incohérente {yes_prices}")
            n_err += 1
            continue
        rows.append({"match_id": rec["match_id"], "result": result, "resolved_at": now_utc.strftime("%Y-%m-%dT%H:%M:%SZ"),
                     "source": "polymarket", "yes_prices": yes_prices})
        print(f"  {rec['home']} vs {rec['away']} : {result}")
    elif age_h > args.give_up_days * 24:
        rows.append({"match_id": rec["match_id"], "result": "unresolved", "resolved_at": now_utc.strftime("%Y-%m-%dT%H:%M:%SZ"),
                     "source": "polymarket", "yes_prices": yes_prices})
        print(f"  {rec['home']} vs {rec['away']} : non résolu après {age_h / 24:.0f} jours")
    else:
        n_pending += 1

t_total = time.perf_counter() - t_start
run = {"run": "results", "ts": now_utc.strftime("%Y-%m-%dT%H:%M:%SZ"), "checked": len(todo), "new_results": len(rows),
       "pending": n_pending, "errors": n_err, "seconds": round(t_total, 1)}
if args.dry_run:
    print(f"[dry-run] {len(rows)} résultats (rien n'est écrit)")
else:
    DATA_DIR.mkdir(parents=True, exist_ok=True)
    if rows:
        with RESULTS_FILE.open("a", encoding="utf-8") as f:
            for rec in rows:
                f.write(json.dumps(rec, ensure_ascii=False, separators=(",", ":")) + "\n")
    with RUNS_FILE.open("a", encoding="utf-8") as f:
        f.write(json.dumps(run, ensure_ascii=False, separators=(",", ":")) + "\n")
print(f"\nTerminé en {t_total:.0f} s : {len(rows)} nouveaux résultats, {n_pending} en attente, {n_err} erreurs")
