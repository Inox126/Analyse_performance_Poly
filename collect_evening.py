"""
Relevé du soir (21h) :
  1. cotes 1X2 Pinnacle de TOUT le football dont le coup d'envoi tombe d'ici la fin de demain (heure de Paris) ;
  2. cotes Polymarket (meilleur prix d'achat / de vente de chaque issue) des mêmes matchs ;
  3. rapprochement Pinnacle <-> Polymarket (équipes, type de compétition, compétition, coup d'envoi) ;
  4. enregistrement :
       data/matches.jsonl    calendrier des matchs rapprochés (une seule fois par match) -> sert au relevé de clôture
       data/snapshots.jsonl  cotes du soir de tous les matchs Pinnacle (matched = true/false)
       data/runs.jsonl       journal d'exécution

Usage :  python collect_evening.py            (écrit dans data/ ; refuse de tourner deux fois en 12 h, --force pour passer outre)
         python collect_evening.py --dry-run  (n'écrit rien)
"""
import argparse
import json
import re
import time
import unicodedata
from datetime import datetime, timedelta, timezone
from zoneinfo import ZoneInfo

import requests
from requests.adapters import HTTPAdapter
from urllib3.util.retry import Retry
from rapidfuzz import fuzz

import pinnacle_lib as pl
from config import *

parser = argparse.ArgumentParser()
parser.add_argument("--delay", type=float, default=0.5, help="Pause entre deux ligues Pinnacle (s)")
parser.add_argument("--days", type=int, default=1, help="Fenêtre : jusqu'à la fin du jour J+N, heure de Paris (défaut : demain)")
parser.add_argument("--dry-run", action="store_true", help="N'écrit aucun fichier")
parser.add_argument("--min-hours", type=float, default=12.0, help="Refuse de relancer si un relevé du soir date de moins de N heures (anti-doublon, défaut : 12)")
parser.add_argument("--force", action="store_true", help="Ignore la garde anti-doublon")
args = parser.parse_args()

t_start = time.perf_counter()

# ── Garde anti-doublon : deux déclencheurs (cron-job.org + cron GitHub de secours) ne doivent pas produire deux relevés ──
if not args.force and RUNS_FILE.exists():
    last_ev = None
    with RUNS_FILE.open(encoding="utf-8") as f:
        for line in f:
            try:
                r = json.loads(line)
                if r.get("run") == "evening":
                    last_ev = datetime.fromisoformat(r["ts"].replace("Z", "+00:00"))
            except Exception:
                pass
    if last_ev is not None:
        age = (datetime.now(timezone.utc) - last_ev).total_seconds() / 3600
        if age < args.min_hours:
            print(f"Relevé du soir déjà effectué il y a {age:.1f} h (< {args.min_hours:g} h) : rien à faire (--force pour forcer).")
            raise SystemExit(0)
tz = ZoneInfo(TZ_NAME)
now_utc = datetime.now(timezone.utc)
end_local = datetime.combine((now_utc.astimezone(tz) + timedelta(days=args.days)).date(), datetime.max.time(), tzinfo=tz)
end_utc = end_local.astimezone(timezone.utc)
print(f"=== Relevé du soir : {now_utc.astimezone(tz):%Y-%m-%d %H:%M} ({TZ_NAME}) -> matchs jusqu'au {end_local:%d/%m %H:%M} ===")

psess = requests.Session()
psess.mount("https://", HTTPAdapter(max_retries=Retry(total=3, backoff_factor=1.0, status_forcelist=(429, 500, 502, 503, 504))))

# ── 1. Pinnacle : tout le football ───────────────────────────────────────────
data = pl.scrape_all(delay=args.delay)
t_pin = time.perf_counter()
n_pin_total = sum(len(v) for v in data.values())

pin_all = []          # matchs Pinnacle dans la fenêtre, avec noms normalisés
for league, matches in data.items():
    for m in matches:
        if not (m["odds_home"] and m["odds_draw"] and m["odds_away"]):
            continue
        try:
            kick = datetime.fromisoformat(m["starts"].replace("Z", "+00:00"))
        except Exception:
            continue
        if not (now_utc <= kick <= end_utc):
            continue
        m["kick"] = kick
        m["home_n"] = "".join(ch for ch in unicodedata.normalize("NFKD", m["home"]) if not unicodedata.combining(ch)).lower()
        m["away_n"] = "".join(ch for ch in unicodedata.normalize("NFKD", m["away"]) if not unicodedata.combining(ch)).lower()
        lctx = league.replace("_", " ").lower()
        m["flags"] = {k for k, rx in FLAG_PATTERNS.items() if rx.search(f"{m['home_n']} | {m['away_n']} | {lctx}")}
        m["comps"] = {k for k, rx in COMP_PATTERNS.items() if rx.search(lctx)}
        pin_all.append(m)
print(f"  Pinnacle : {n_pin_total} matchs au total, {len(pin_all)} dans la fenêtre")

# ── 2. Polymarket : événements football de la fenêtre ────────────────────────
poly_events = {}
poly_error = ""
try:
    offset = 0
    while True:
        r = psess.get(f"{GAMMA}/events", headers=POLY_HEADERS, timeout=20, params={
            "tag_id": POLY_FOOTBALL_TAG, "active": "true", "closed": "false",
            "order": "startTime", "ascending": "true", "limit": 100, "offset": offset,
            "end_date_min": now_utc.strftime("%Y-%m-%dT%H:%M:%SZ"),
            "end_date_max": (end_utc + timedelta(days=1)).strftime("%Y-%m-%dT%H:%M:%SZ")})
        if r.status_code == 422:      # limite de pagination atteinte
            break
        r.raise_for_status()
        batch = r.json()
        if not batch:
            break
        for ev in batch:
            poly_events[ev["id"]] = ev
        offset += 100
        time.sleep(0.4)
except Exception as e:
    poly_error = str(e)
    print(f"  ERREUR Polymarket : {e} -> seules les cotes Pinnacle seront enregistrées")
poly_dt = datetime.now(timezone.utc)
poly_ts = poly_dt.strftime("%Y-%m-%dT%H:%M:%SZ")
print(f"  Polymarket : {len(poly_events)} événements")

# ── 3. Rapprochement ─────────────────────────────────────────────────────────
pairs = {}            # match_id -> {"key", "m", "ev", "mkts"}
n_incomplete = 0
for ev in poly_events.values():
    title = ev.get("title", "")
    if "more markets" in title.lower():
        continue
    parts = re.split(r"\s+(?:vs\.?|@)\s+", title.split(":")[-1].strip(), flags=re.I)
    if len(parts) != 2:
        continue
    poly_home, poly_away = [
        "".join(ch for ch in unicodedata.normalize("NFKD", p.strip()) if not unicodedata.combining(ch)).lower()
        for p in parts]

    # Contexte Polymarket (titre, slug, tags) : type de compétition et compétition
    poly_ctx = " ".join([title, str(ev.get("slug", "")), str(ev.get("seriesSlug", "")),
                         " ".join(f"{t.get('label', '')} {t.get('slug', '')}" for t in (ev.get("tags") or []) if isinstance(t, dict))])
    poly_ctx = "".join(ch for ch in unicodedata.normalize("NFKD", poly_ctx) if not unicodedata.combining(ch)).lower().replace("-", " ").replace("_", " ")
    poly_flags = {k for k, rx in FLAG_PATTERNS.items() if rx.search(f"{poly_home} | {poly_away} | {poly_ctx}")}
    poly_comps = {k for k, rx in COMP_PATTERNS.items() if rx.search(poly_ctx)}
    try:
        kick_txt = (ev["markets"][0].get("gameStartTime") or ev.get("startTime")).replace(" ", "T").replace("Z", "+00:00")
        if kick_txt.endswith("+00"):
            kick_txt += ":00"
        dt_poly = datetime.fromisoformat(kick_txt)
    except Exception:
        dt_poly = None

    best, best_key = None, (0, 0, 0)
    for m in pin_all:
        try:
            gap = abs((dt_poly - m["kick"]).total_seconds())
        except Exception:
            gap = 0
        if gap > MAX_KICKOFF_GAP_H * 3600:
            continue
        s_direct = (fuzz.token_set_ratio(m["home_n"], poly_home) + fuzz.token_set_ratio(m["away_n"], poly_away)) / 2
        s_swap = (fuzz.token_set_ratio(m["home_n"], poly_away) + fuzz.token_set_ratio(m["away_n"], poly_home)) / 2
        score = max(s_direct, s_swap)
        if score < MIN_NAME_SCORE:
            continue
        if m["flags"] != poly_flags or (m["comps"] and poly_comps and not (m["comps"] & poly_comps)):
            continue            # mêmes équipes mais autre compétition (jeunes, féminin, réserves, autre coupe)
        r_direct = (fuzz.ratio(m["home_n"], poly_home) + fuzz.ratio(m["away_n"], poly_away)) / 2
        r_swap = (fuzz.ratio(m["home_n"], poly_away) + fuzz.ratio(m["away_n"], poly_home)) / 2
        key_cmp = (score, r_direct if s_direct >= s_swap else r_swap, -gap)
        if key_cmp > best_key:
            best, best_key = m, key_cmp
    if best is None:
        continue

    # Marchés OUI/NON de l'événement : un par issue (domicile / nul / extérieur)
    mkts = {}
    for mk in ev.get("markets", []):
        if mk.get("sportsMarketType") != "moneyline":
            continue
        try:
            outs = json.loads(mk["outcomes"]) if isinstance(mk.get("outcomes"), str) else mk.get("outcomes")
            raw = mk.get("clobTokenIds")
            tokens = json.loads(raw) if isinstance(raw, str) else raw
            outs_n = [str(o).lower() for o in outs]
        except Exception:
            continue
        if set(outs_n) != {"yes", "no"} or not tokens or len(tokens) != 2:
            continue
        q = "".join(ch for ch in unicodedata.normalize(
            "NFKD", mk.get("question", "") + " " + (mk.get("groupItemTitle") or "")) if not unicodedata.combining(ch)).lower()
        if "draw" in q or "tie" in q or "nul" in q:
            key = "draw"
        elif fuzz.partial_ratio(best["home_n"], q) >= fuzz.partial_ratio(best["away_n"], q):
            key = "home"
        else:
            key = "away"
        yes_i = outs_n.index("yes")
        b, a = mk.get("bestBid"), mk.get("bestAsk")
        # bestBid/bestAsk de Gamma concernent la 1re issue ; si "Yes" est la 2e, on passe au complémentaire
        if yes_i == 0:
            yes_bid, yes_ask = (float(b) if b is not None else None), (float(a) if a is not None else None)
        else:
            yes_bid, yes_ask = (1 - float(a) if a is not None else None), (1 - float(b) if b is not None else None)
        mkts[key] = {"market_id": str(mk.get("id")), "yes_token": tokens[yes_i], "no_token": tokens[1 - yes_i],
                     "bid": yes_bid, "ask": yes_ask,
                     "last": float(mk["lastTradePrice"]) if mk.get("lastTradePrice") is not None else None,
                     "vol": mk.get("volumeNum"), "liq": mk.get("liquidityNum")}
    if not all(k in mkts for k in ("home", "draw", "away")):
        n_incomplete += 1
        continue

    mid = f"pin_{best['matchup_id']}"
    if mid not in pairs or best_key > pairs[mid]["key"]:        # un match Pinnacle <-> un seul événement
        pairs[mid] = {"key": best_key, "m": best, "ev": ev, "mkts": mkts}
print(f"  Rapprochés : {len(pairs)} matchs ({n_incomplete} événements écartés car marchés incomplets)")

# ── 4. Enregistrement ────────────────────────────────────────────────────────
known_ids = set()
if MATCHES_FILE.exists():
    with MATCHES_FILE.open(encoding="utf-8") as f:
        for line in f:
            try:
                known_ids.add(json.loads(line)["match_id"])
            except Exception:
                pass

new_matches, snaps = [], []
for m in pin_all:
    mid = f"pin_{m['matchup_id']}"
    kick_txt = m["kick"].astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
    pin_dt = datetime.fromisoformat(m["scraped_at"].replace("Z", "+00:00"))
    base = {"kind": "evening", "match_id": mid, "league": m["league"], "home": m["home"], "away": m["away"],
            "kickoff": kick_txt, "pin_ts": m["scraped_at"],
            "pin": {"home": m["odds_home"], "draw": m["odds_draw"], "away": m["odds_away"]}}
    pair = pairs.get(mid)
    if pair is None:
        base.update({"matched": False, "snap_ts": m["scraped_at"], "poly_ts": None,
                     "mins_to_kickoff": round((m["kick"] - pin_dt).total_seconds() / 60, 1), "poly": None})
    else:
        ev, mkts = pair["ev"], pair["mkts"]
        base.update({"matched": True, "snap_ts": poly_ts, "poly_ts": poly_ts,
                     "mins_to_kickoff": round((m["kick"] - poly_dt).total_seconds() / 60, 1),
                     "poly": {k: {"bid": v["bid"], "ask": v["ask"], "last": v["last"], "vol": v["vol"], "liq": v["liq"]}
                              for k, v in mkts.items()}})
        if mid not in known_ids:
            new_matches.append({"match_id": mid, "pin_matchup_id": m["matchup_id"], "league": m["league"],
                                "league_id": m["league_id"], "home": m["home"], "away": m["away"], "kickoff": kick_txt,
                                "poly_event_id": str(ev.get("id")), "poly_slug": ev.get("slug"), "poly_title": ev.get("title"),
                                "name_score": round(pair["key"][0], 1),
                                "markets": {k: {"market_id": v["market_id"], "yes_token": v["yes_token"], "no_token": v["no_token"]}
                                            for k, v in mkts.items()},
                                "registered_at": poly_ts})
    snaps.append(base)

t_total = time.perf_counter() - t_start
run = {"run": "evening", "ts": poly_ts, "pin_total": n_pin_total, "pin_window": len(pin_all), "poly_events": len(poly_events),
       "matched": len(pairs), "new_matches": len(new_matches), "incomplete": n_incomplete, "poly_error": poly_error,
       "seconds": round(t_total, 1)}

if args.dry_run:
    print(f"  [dry-run] {len(new_matches)} nouveaux matchs, {len(snaps)} relevés (rien n'est écrit)")
    for s in [x for x in snaps if x["matched"]][:3]:
        print("   ", json.dumps(s, ensure_ascii=False)[:300])
else:
    DATA_DIR.mkdir(parents=True, exist_ok=True)
    if new_matches:
        with MATCHES_FILE.open("a", encoding="utf-8") as f:
            for rec in new_matches:
                f.write(json.dumps(rec, ensure_ascii=False, separators=(",", ":")) + "\n")
    if snaps:
        with SNAPSHOTS_FILE.open("a", encoding="utf-8") as f:
            for rec in snaps:
                f.write(json.dumps(rec, ensure_ascii=False, separators=(",", ":")) + "\n")
    with RUNS_FILE.open("a", encoding="utf-8") as f:
        f.write(json.dumps(run, ensure_ascii=False, separators=(",", ":")) + "\n")

print(f"\nTerminé en {int(t_total // 60)} min {t_total % 60:.0f} s : {len(snaps)} relevés Pinnacle "
      f"({len(pairs)} avec Polymarket), {len(new_matches)} nouveaux matchs au calendrier")
