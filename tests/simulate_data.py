"""
Génère un jeu de données SIMULÉ (même format que les collecteurs) pour tester analyze.py avant d'avoir de vraies données.

Hypothèses de la simulation (modifiables par arguments) :
  - la vraie probabilité de chaque issue est connue du simulateur ;
  - Pinnacle = vraie proba + petit bruit (plus petit à la clôture), avec une marge de 3 % qui pèse davantage sur les outsiders ;
  - Polymarket = vraie proba + bruit plus grand le soir ; à la clôture il se rapproche de Pinnacle ;
  - les résultats sont tirés au sort selon les vraies probas.
Par défaut c'est le monde que ta méthode suppose (Pinnacle plus précis, Polymarket en retard) : l'analyse doit y trouver
Pinnacle meneur, un CLV positif et un ROI positif.
Monde inverse (Polymarket plus précis, la méthode doit perdre) :  --pin-noise 0.09 --poly-noise 0.02

"""
import argparse
import json
from datetime import datetime, timedelta, timezone
from pathlib import Path

import numpy as np

parser = argparse.ArgumentParser()
parser.add_argument("--n", type=int, default=1500, help="Nombre de matchs simulés")
parser.add_argument("--out", default="data_sim", help="Dossier de sortie")
parser.add_argument("--seed", type=int, default=7)
parser.add_argument("--pin-noise", type=float, default=0.03, help="Bruit de Pinnacle (log-proba)")
parser.add_argument("--poly-noise", type=float, default=0.07, help="Bruit de Polymarket le soir (log-proba)")
parser.add_argument("--margin", type=float, default=0.03, help="Marge de Pinnacle")
parser.add_argument("--void", type=float, default=0.01, help="Part de matchs annulés")
args = parser.parse_args()

rng = np.random.default_rng(args.seed)
out = Path(args.out)
out.mkdir(parents=True, exist_ok=True)
LEAGUES = ["ligue_1", "premier_league", "la_liga", "bundesliga", "serie_a", "eredivisie", "liga_portugal", "championship"]
OUTS = ["home", "draw", "away"]
t0 = datetime.now(timezone.utc) - timedelta(days=75)

matches, snaps, results = [], [], []
for i in range(args.n):
    d = rng.normal(0, 0.8)
    pdraw = float(np.clip(0.28 - 0.05 * abs(d) + rng.normal(0, 0.02), 0.12, 0.34))
    ph = (1 - pdraw) / (1 + np.exp(-d))
    t = np.array([ph, pdraw, 1 - pdraw - ph])                       # vraies probabilités
    result = str(rng.choice(OUTS, p=t))

    noisy = t * np.exp(rng.normal(0, args.pin_noise * 1.3, 3)); pin_eve = noisy / noisy.sum()
    noisy = t * np.exp(rng.normal(0, args.pin_noise, 3));       pin_cls = noisy / noisy.sum()
    noisy = t * np.exp(rng.normal(0, args.poly_noise, 3));      poly_eve = noisy / noisy.sum()
    poly_cls = 0.55 * poly_eve + 0.45 * pin_cls

    kick = t0 + timedelta(days=float(rng.uniform(0, 70)), hours=float(rng.uniform(-6, 6)))
    kick_txt = kick.strftime("%Y-%m-%dT%H:%M:%SZ")
    mid = f"pin_{100000 + i}"
    league = LEAGUES[i % len(LEAGUES)]
    matches.append({"match_id": mid, "pin_matchup_id": 100000 + i, "league": league, "league_id": 1, "home": f"Equipe H{i}",
                    "away": f"Equipe A{i}", "kickoff": kick_txt, "poly_event_id": f"ev{i}", "poly_slug": f"sim-{i}",
                    "poly_title": f"Equipe H{i} vs. Equipe A{i}", "name_score": 100.0,
                    "markets": {o: {"market_id": f"m{i}{o[0]}", "yes_token": f"t{i}{o[0]}y", "no_token": f"t{i}{o[0]}n"} for o in OUTS},
                    "registered_at": kick_txt})
    for kind, pin_p, poly_p, mins in (("evening", pin_eve, poly_eve, float(rng.uniform(180, 1500))),
                                      ("close", pin_cls, poly_cls, float(rng.uniform(3, 28)))):
        q = pin_p ** 0.96; q = q / q.sum()                          # la marge pèse plus sur les outsiders
        odds = 1 / (q * (1 + args.margin))
        ts = (kick - timedelta(minutes=mins)).strftime("%Y-%m-%dT%H:%M:%SZ")
        quotes = {o: {"bid": round(float(np.clip(poly_p[j] - 0.01, 0.01, 0.98)), 3),
                      "ask": round(float(np.clip(poly_p[j] + 0.01, 0.02, 0.99)), 3)} for j, o in enumerate(OUTS)}
        snaps.append({"kind": kind, "match_id": mid, "matched": True, "league": league, "home": f"Equipe H{i}",
                      "away": f"Equipe A{i}", "kickoff": kick_txt, "pin_ts": ts, "poly_ts": ts, "snap_ts": ts,
                      "mins_to_kickoff": round(mins, 1),
                      "pin": {o: round(float(odds[j]), 3) for j, o in enumerate(OUTS)}, "poly": quotes})
    results.append({"match_id": mid, "result": "void" if rng.random() < args.void else result,
                    "resolved_at": kick_txt, "source": "simulation"})

for name, rows in (("matches.jsonl", matches), ("snapshots.jsonl", snaps), ("results.jsonl", results)):
    with (out / name).open("w", encoding="utf-8") as f:
        for rec in rows:
            f.write(json.dumps(rec, separators=(",", ":")) + "\n")
print(f"{args.n} matchs simulés écrits dans {out}/")
