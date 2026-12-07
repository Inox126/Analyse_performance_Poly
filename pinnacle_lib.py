"""
Fonctions Pinnacle reprises de Pinnacle.py (football) : ligues, matchs, cotes 1X2.
Seules différences : session HTTP avec nouvelles tentatives, horodatage UTC, ligue et identifiant de ligue
ajoutés à chaque match, et possibilité de ne scraper que certaines ligues (relevé de clôture).
"""
import re
import time
import requests
from requests.adapters import HTTPAdapter
from urllib3.util.retry import Retry
from datetime import datetime, timezone

HEADERS = {
    "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64; rv:150.0) Gecko/20100101 Firefox/150.0",
    "Accept": "application/json",
    "Accept-Language": "fr,fr-FR;q=0.9,en-US;q=0.8,en;q=0.7",
    "Content-Type": "application/json",
    "Origin": "https://www.pinnacle.com",
    "Referer": "https://www.pinnacle.com/",
    "X-Api-Key": "CmX2KcMrXuFmNg6YFbmTxE0y9CIrOi0R",
    "X-Device-UUID": "5201bc68-b37e8925-1c75c9be-f30d3f79",
}

BASE_URL = "https://guest.api.arcadia.pinnacle.com/0.1"
SPORT_ID = 29                 # football
LAST_LEAGUE_IDS = {}          # ligues utilisées par le dernier appel de scrape_all {nom: id}

LEAGUE_IDS = {
    "ligue_1":          2036,
    "premier_league":   1980,
    "la_liga":          2196,
    "bundesliga":       1842,
    "serie_a":          2436,
    "champions_league": 2627,
    "liga_portugal":    2386,
    "ligue_2":          2037,
    "europa_league":    2630,
    "europa_conf":      214101,
    "serie_b":          2438,
    "d1_belgique":      1817,
    # "d1_ecosse":        ,
    "mls":              2663,
    "bundesliga_2":     1843,
    "championship":     1977,
    "k_league":       207551,
    "d1_suisse":        2517,
    "d1_norvege":       2331,
    "d1_suede":         1728,
    "d1_danemark":      1913,
    "d1_bresil":        1834,
    "eerste_divisie":   1929,
    "eredivisie":       1928,
    "bundesliga_austria": 1792,
    "chance_liga":      1891,
    "ekstraklasa":      2374,
    "HNL":              1880,
    "liga_I":           2395,
    "irlande":          2120,
    "finlande":         2024,
    "islande":          2102,
}

# Session avec nouvelles tentatives automatiques (erreurs réseau, 429 et 5xx)
SESSION = requests.Session()
SESSION.mount("https://", HTTPAdapter(max_retries=Retry(total=3, backoff_factor=1.0,
                                                        status_forcelist=(429, 500, 502, 503, 504))))

# ── Conversion cotes américaines → décimales ──────────────────────────────────

def american_to_decimal(american):
    if american is None:
        return None
    if american > 0:
        return round(american / 100 + 1, 4)
    else:
        return round(100 / abs(american) + 1, 4)


# ── Appels API ────────────────────────────────────────────────────────────────

def get_matchups(league_id):

    """Dict {matchup_id: {home, away, starts}} — prématch uniquement."""
    r = SESSION.get(f"{BASE_URL}/leagues/{league_id}/matchups", headers=HEADERS, timeout=10)
    r.raise_for_status()

    # Suffixes Pinnacle indiquant des marchés spéciaux à ignorer
    SPECIAL_SUFFIXES = ("(bookings)", "(corners)", "(offsides)", "(shots)", "(cards)")
    index = {}
    for m in r.json():
        if m.get("isLive") or m.get("type") != "matchup":
            continue
        participants = m.get("participants", [])
        home = next((p["name"] for p in participants if p.get("alignment") == "home"), "")
        away = next((p["name"] for p in participants if p.get("alignment") == "away"), "")
        # Ignorer les matchups de marchés spéciaux (cartons, corners, etc.)
        if any(home.lower().endswith(s) or away.lower().endswith(s) for s in SPECIAL_SUFFIXES):
            continue
        index[m["id"]] = {"home": home, "away": away, "starts": m.get("startTime", "")}
    return index

def get_markets(league_id):
    """Liste brute de tous les marchés de la ligue."""
    r = SESSION.get(f"{BASE_URL}/leagues/{league_id}/markets/straight", headers=HEADERS, timeout=10)
    r.raise_for_status()
    return r.json()

# ── Parsing ───────────────────────────────────────────────────────────────────

def parse_moneyline(markets, matchups):
    """Filtre les marchés 1X2, match entier (period=0), ouverts."""
    results = []
    for market in markets:
        if (market.get("type") != "moneyline"
                or market.get("period") != 0
                or market.get("status") != "open"
                or market.get("isAlternate")):
            continue

        matchup = matchups.get(market.get("matchupId"))
        if not matchup:
            continue

        prices = {p["designation"]: p["price"] for p in market.get("prices", [])}

        results.append({
            "source":     "pinnacle",
            "matchup_id": market["matchupId"],
            "home":       matchup["home"],
            "away":       matchup["away"],
            "starts":     matchup["starts"],
            "cutoff_at":  market.get("cutoffAt", ""),
            "odds_home":  american_to_decimal(prices.get("home")),
            "odds_draw":  american_to_decimal(prices.get("draw")),
            "odds_away":  american_to_decimal(prices.get("away")),
            "scraped_at": datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
        })
    return results


# ── Pipeline ──────────────────────────────────────────────────────────────────

def scrape_league(league_name, league_id):
    matchups = get_matchups(league_id)
    markets  = get_markets(league_id)
    results  = parse_moneyline(markets, matchups)
    for res in results:
        res["league"] = league_name
        res["league_id"] = league_id
    return results


def scrape_all(league_ids=None, delay=1.5):
    global LAST_LEAGUE_IDS
    if league_ids is None:
        # Découverte de toutes les ligues de football ayant des matchs (sport 29)
        league_ids = {}
        known = {v: k for k, v in LEAGUE_IDS.items()}   # garde tes noms actuels (ligue_1, ...)
        SKIP_WORDS = ("specials", "futures", "corners", "bookings", "offsides", "shots", "cards")
        try:
            r = SESSION.get(f"{BASE_URL}/sports/{SPORT_ID}/leagues", params={"all": "false"}, headers=HEADERS, timeout=10)
            r.raise_for_status()
            for lg in r.json():
                if not lg.get("matchupCount"):
                    continue
                if any(w in lg.get("name", "").lower() for w in SKIP_WORDS):
                    continue
                name = known.get(lg["id"]) or re.sub(
                    r"[^a-z0-9]+", "_", f"{lg.get('group', '')}_{lg.get('name', '')}".lower()).strip("_")
                if name in league_ids:
                    name = f"{name}_{lg['id']}"          # évite les collisions de noms
                league_ids[name] = lg["id"]
        except Exception as e:
            print(f"  ERREUR découverte des ligues ({e}) -> liste LEAGUE_IDS utilisée")
            league_ids = LEAGUE_IDS
    LAST_LEAGUE_IDS = dict(league_ids)
    all_results = {}
    n = len(league_ids)
    for i, (name, lid) in enumerate(league_ids.items(), 1):
        if i == 1 or i % 20 == 0 or i == n:
            print(f"  Pinnacle : {i}/{n} ligues", flush=True)
        try:
            all_results[name] = scrape_league(name, lid)
        except requests.HTTPError as e:
            print(f"  ERREUR {e.response.status_code if e.response is not None else '?'} pour {name}")
        except Exception as e:
            print(f"  ERREUR pour {name}: {e}")
        time.sleep(delay)
    return all_results
