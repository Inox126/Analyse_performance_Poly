"""
Relevé de clôture : cotes Pinnacle et Polymarket juste avant le coup d'envoi.

À lancer très souvent (toutes les 5 à 10 minutes). À chaque exécution :
  - on lit le calendrier data/matches.jsonl (rempli par collect_evening.py) ;
  - pour les matchs qui commencent dans moins de --window minutes (30 par défaut), on relève les cotes
    Pinnacle (uniquement les ligues concernées, donc très rapide) et les carnets d'ordres Polymarket ;
  - chaque relevé est ajouté à data/snapshots.jsonl (kind = "close"). Un match peut avoir plusieurs relevés de
    clôture : l'analyse retient le dernier avant le coup d'envoi.
S'il n'y a aucun match dans la fenêtre, le script se termine en quelques secondes sans rien écrire.

Usage :  python collect_close.py [--window 30] [--dry-run]
"""
import argparse
import json
import time
from datetime import datetime, timedelta, timezone

import requests
from requests.adapters import HTTPAdapter
from urllib3.util.retry import Retry

import pinnacle_lib as pl
from config import *

parser = argparse.ArgumentParser()
parser.add_argument("--window", type=float, default=30.0, help="Relevé des matchs commençant dans moins de N minutes (défaut : 30)")
parser.add_argument("--delay", type=float, default=0.3, help="Pause entre deux ligues Pinnacle (s)")
parser.add_argument("--min-gap", type=float, default=3.0, help="Pas de nouveau relevé d'un match si le précédent date de moins de N minutes (défaut : 3)")
parser.add_argument("--dry-run", action="store_true", help="N'écrit aucun fichier")
args = parser.parse_args()

t_start = time.perf_counter()
now_utc = datetime.now(timezone.utc)

# ── Matchs à relever : ceux du calendrier qui commencent bientôt ─────────────
registered = {}
if MATCHES_FILE.exists():
    with MATCHES_FILE.open(encoding="utf-8") as f:
        for line in f:
            try:
                rec = json.loads(line)
                registered[rec["match_id"]] = rec
            except Exception:
                pass

cands = []
for rec in registered.values():
    try:
        kick = datetime.fromisoformat(rec["kickoff"].replace("Z", "+00:00"))
    except Exception:
        continue
    mins = (kick - now_utc).total_seconds() / 60
    if -2 <= mins <= args.window + 15:           # marge de 15 min : un coup d'envoi peut avoir été avancé
        cands.append(rec)
print(f"=== Relevé de clôture {now_utc:%Y-%m-%d %H:%M} UTC : {len(registered)} matchs au calendrier, {len(cands)} à surveiller ===")
if not cands:
    print("Rien à faire.")
    raise SystemExit(0)

# ── Dédoublonnage : déclenchements rapprochés (cron-job.org + secours GitHub) ──
last_close = {}
if SNAPSHOTS_FILE.exists():
    with SNAPSHOTS_FILE.open(encoding="utf-8") as f:
        for line in f:
            if '"kind":"close"' not in line:
                continue
            try:
                r = json.loads(line)
                last_close[r["match_id"]] = datetime.fromisoformat(r["snap_ts"].replace("Z", "+00:00"))
            except Exception:
                pass
n_dup = 0
fresh = []
for rec in cands:
    t_prev = last_close.get(rec["match_id"])
    if t_prev is not None and (now_utc - t_prev).total_seconds() < args.min_gap * 60:
        n_dup += 1
    else:
        fresh.append(rec)
cands = fresh
if not cands:
    print(f"Tous les matchs ont déjà un relevé de moins de {args.min_gap:g} min ({n_dup}) : rien à faire.")
    raise SystemExit(0)

psess = requests.Session()
psess.mount("https://", HTTPAdapter(max_retries=Retry(total=3, backoff_factor=1.0, status_forcelist=(429, 500, 502, 503, 504))))

# ── Pinnacle : uniquement les ligues concernées ──────────────────────────────
leagues = {rec["league"]: rec["league_id"] for rec in cands}
data = pl.scrape_all(league_ids=leagues, delay=args.delay)
current = {}
for league, matches in data.items():
    for m in matches:
        current[m["matchup_id"]] = m

snaps = []
n_absent = n_out = n_poly_fail = 0
for rec in cands:
    m = current.get(rec["pin_matchup_id"])
    if m is None or not (m["odds_home"] and m["odds_draw"] and m["odds_away"]):
        n_absent += 1                      # match déjà commencé (live), suspendu ou retiré par Pinnacle
        print(f"  - {rec['home']} vs {rec['away']} : absent de Pinnacle (en cours, reporté ou retiré)")
        continue
    try:
        kick = datetime.fromisoformat(m["starts"].replace("Z", "+00:00"))
    except Exception:
        continue
    mins_pin = (kick - now_utc).total_seconds() / 60
    if not (0 < mins_pin <= args.window):
        n_out += 1                         # hors fenêtre (coup d'envoi décalé) : relevé ignoré
        continue

    # ── Polymarket : meilleur prix d'achat / de vente de chaque issue (carnet d'ordres) ──
    quotes = {}
    for key in ("home", "draw", "away"):
        tok = rec["markets"][key]["yes_token"]
        quotes[key] = None
        try:
            rb = psess.get(f"{CLOB}/book", params={"token_id": tok}, headers=POLY_HEADERS, timeout=10)
            rb.raise_for_status()
            bk = rb.json()
            bids = [(float(b["price"]), float(b["size"])) for b in bk.get("bids", [])]
            asks = [(float(a["price"]), float(a["size"])) for a in bk.get("asks", [])]
            q = {"bid": None, "ask": None, "bid_size": None, "ask_size": None}
            if bids:
                best_bid = max(p for p, s in bids)
                q["bid"], q["bid_size"] = best_bid, round(sum(s for p, s in bids if p == best_bid), 2)
            if asks:
                best_ask = min(p for p, s in asks)
                q["ask"], q["ask_size"] = best_ask, round(sum(s for p, s in asks if p == best_ask), 2)
            quotes[key] = q
        except Exception as e:
            n_poly_fail += 1
            print(f"  ! carnet Polymarket indisponible ({rec['home']} vs {rec['away']}, {key}) : {e}")
    poly_dt = datetime.now(timezone.utc)
    poly_ts = poly_dt.strftime("%Y-%m-%dT%H:%M:%SZ")
    kick_txt = kick.astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
    snap = {"kind": "close", "match_id": rec["match_id"], "matched": True, "league": rec["league"],
            "home": rec["home"], "away": rec["away"], "kickoff": kick_txt,
            "pin_ts": m["scraped_at"], "poly_ts": poly_ts, "snap_ts": poly_ts,
            "mins_to_kickoff": round((kick - poly_dt).total_seconds() / 60, 1),
            "pin": {"home": m["odds_home"], "draw": m["odds_draw"], "away": m["odds_away"]},
            "poly": quotes}
    if abs((kick - datetime.fromisoformat(rec["kickoff"].replace("Z", "+00:00"))).total_seconds()) > 600:
        snap["kickoff_changed"] = True     # coup d'envoi modifié depuis le relevé du soir
    snaps.append(snap)
    print(f"  + {rec['home']} vs {rec['away']} : coup d'envoi dans {snap['mins_to_kickoff']:.0f} min "
          f"(Pinnacle {m['odds_home']}/{m['odds_draw']}/{m['odds_away']})")

t_total = time.perf_counter() - t_start
run = {"run": "close", "ts": now_utc.strftime("%Y-%m-%dT%H:%M:%SZ"), "candidates": len(cands), "captured": len(snaps),
       "duplicates": n_dup, "absent": n_absent, "out_of_window": n_out, "poly_fail": n_poly_fail, "seconds": round(t_total, 1)}

if args.dry_run:
    print(f"[dry-run] {len(snaps)} relevés (rien n'est écrit)")
elif snaps:
    DATA_DIR.mkdir(parents=True, exist_ok=True)
    with SNAPSHOTS_FILE.open("a", encoding="utf-8") as f:
        for rec in snaps:
            f.write(json.dumps(rec, ensure_ascii=False, separators=(",", ":")) + "\n")
    with RUNS_FILE.open("a", encoding="utf-8") as f:
        f.write(json.dumps(run, ensure_ascii=False, separators=(",", ":")) + "\n")
print(f"\nTerminé en {t_total:.0f} s : {len(snaps)} relevés de clôture ({n_absent} absents, {n_out} hors fenêtre)")
