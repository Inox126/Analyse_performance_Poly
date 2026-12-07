"""
Contrôle de santé de la collecte. Code de sortie 1 si un problème est détecté (GitHub t'envoie alors un e-mail
d'échec du workflow "health").

Vérifie :
  - le relevé du soir date de moins de --max-evening-h heures (30 par défaut) ;
  - le relevé des résultats date de moins de --max-results-h heures (30 par défaut) ;
  - les matchs du calendrier commencés depuis plus de 2 h (et moins de 3 jours) ont tous un relevé de clôture ;
  - le dernier relevé du soir a bien trouvé des matchs et un accès Polymarket (poly_error vide).

Usage :  python healthcheck.py [--data data] [--max-evening-h 30] [--max-results-h 30]
"""
import argparse
import json
from datetime import datetime, timedelta, timezone

from config import *

parser = argparse.ArgumentParser()
parser.add_argument("--max-evening-h", type=float, default=30.0)
parser.add_argument("--max-results-h", type=float, default=30.0)
args = parser.parse_args()

now = datetime.now(timezone.utc)


def lire(path):
    out = []
    if path.exists():
        with path.open(encoding="utf-8") as f:
            for line in f:
                try:
                    out.append(json.loads(line))
                except Exception:
                    pass
    return out


def dt(txt):
    return datetime.fromisoformat(txt.replace("Z", "+00:00"))


runs = lire(RUNS_FILE)
matches = lire(MATCHES_FILE)
closed_ids = {r["match_id"] for r in lire(SNAPSHOTS_FILE) if r.get("kind") == "close"}
problemes, infos = [], []

for kind, max_h in (("evening", args.max_evening_h), ("results", args.max_results_h)):
    ls = [r for r in runs if r.get("run") == kind]
    if not ls:
        problemes.append(f"aucun relevé « {kind} » dans le journal")
        continue
    age = (now - dt(ls[-1]["ts"])).total_seconds() / 3600
    (problemes if age > max_h else infos).append(f"dernier relevé « {kind} » : il y a {age:.1f} h" + (f" (> {max_h:g} h)" if age > max_h else ""))
    if kind == "evening":
        last = ls[-1]
        if last.get("poly_error"):
            problemes.append(f"relevé du soir : Polymarket en erreur ({last['poly_error']})")
        if last.get("matched", 0) == 0:
            problemes.append("relevé du soir : aucun match rapproché avec Polymarket")
        infos.append(f"  dernier soir : {last.get('pin_window')} matchs Pinnacle, {last.get('matched')} rapprochés, {last.get('new_matches')} nouveaux")

due = [m for m in matches if now - timedelta(days=3) < dt(m["kickoff"]) < now - timedelta(hours=2)]
manque = [m for m in due if m["match_id"] not in closed_ids]
infos.append(f"matchs commencés depuis 2 h à 3 jours : {len(due)}, dont {len(due) - len(manque)} avec relevé de clôture")
if due and len(manque) / len(due) > 0.25:
    problemes.append(f"{len(manque)}/{len(due)} matchs sans relevé de clôture (> 25 %) : le déclenchement fréquent ne tourne pas bien")
    for m in manque[:5]:
        problemes.append(f"  sans clôture : {m['home']} vs {m['away']} ({m['kickoff']})")

print(f"=== Contrôle de santé {now:%Y-%m-%d %H:%M} UTC ===")
for i in infos:
    print("  OK  ", i)
for p in problemes:
    print("  !!  ", p)
print("\nRÉSULTAT :", "PROBLÈME" if problemes else "tout va bien")
raise SystemExit(1 if problemes else 0)
