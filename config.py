"""Constantes communes aux scripts de collecte et d'analyse (aucune fonction)."""
import os
import re
from pathlib import Path

# Dossier des données (modifiable par variable d'environnement, utile pour les tests)
DATA_DIR = Path(os.environ.get("ODDS_DATA_DIR", "data"))
MATCHES_FILE = DATA_DIR / "matches.jsonl"        # calendrier : un enregistrement par match rapproché Pinnacle <-> Polymarket
SNAPSHOTS_FILE = DATA_DIR / "snapshots.jsonl"    # relevés de cotes (soir et clôture)
RESULTS_FILE = DATA_DIR / "results.jsonl"        # résultats des matchs (source : résolution Polymarket)
RUNS_FILE = DATA_DIR / "runs.jsonl"              # journal des exécutions (diagnostic de couverture)

TZ_NAME = "Europe/Paris"                         # fuseau utilisé pour « demain »

GAMMA = "https://gamma-api.polymarket.com"
CLOB = "https://clob.polymarket.com"
POLY_HEADERS = {"User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64; rv:150.0) Gecko/20100101 Firefox/150.0",
                "Accept": "application/json"}    # ne jamais envoyer les en-têtes Pinnacle (clé) à Polymarket
POLY_FOOTBALL_TAG = 100350

MIN_NAME_SCORE = 80          # seuil du matching fuzzy des noms d'équipes (inchangé)
MAX_KICKOFF_GAP_H = 36       # écart maximal de coup d'envoi entre Pinnacle et Polymarket

# Type de compétition détecté dans les noms d'équipes, la ligue Pinnacle et les infos Polymarket (titre, slug, tags).
# Deux événements ne sont rapprochés que s'ils ont exactement les mêmes marqueurs (ex. U19 != équipe première).
FLAG_PATTERNS = {
    "youth":   re.compile(r"\bu[ \-]?(?:1[5-9]|2[0-3])\b|\byouth\b|\bjuniors?\b|\bacademy\b|\bprimavera\b"),
    "women":   re.compile(r"\bwomen\b|\bwomens\b|\bfeminin\w*\b|\bladies\b|\bfemale\b|\(w\)|\bw(?=\s*\|)"),
    "reserve": re.compile(r"\breserves?\b|\bjong\b|\bcastilla\b|\b(?:ii|iii|b)(?=\s*\|)"),
}
# Compétitions identifiables : si les deux côtés en citent et qu'elles diffèrent, le rapprochement est refusé.
COMPETITIONS = {
    "ucl":          r"champions league|ucl",
    "uel":          r"europa league|uel",
    "uecl":         r"conference league|europa conf|uecl",
    "nations":      r"nations league",
    "worldcup":     r"world cup",
    "libertadores": r"libertadores",
    "sudamericana": r"sudamericana",
}
COMP_PATTERNS = {k: re.compile(r"\b(?:" + v + r")\b") for k, v in COMPETITIONS.items()}
