"""
Crée (ou met à jour) les tâches cron-job.org qui déclenchent les workflows GitHub à l'heure exacte (fuseau Europe/Paris).

Par défaut : simulation (n'envoie rien). Ajoute --apply pour créer les tâches.
  GITHUB_TOKEN     jeton fine-grained du dépôt, droit « Actions : Read and write »
  CRONJOB_API_KEY  clé API (cron-job.org > Settings > API)

Usage :  python setup_cronjobs.py --repo Inox126/odds_lab [--ref main] [--close-every 10] [--apply]

Tâches : evening.yml tous les jours à 21:00 · close.yml toutes les N min · results.yml à 06:30 · health.yml à 08:00.
Ré-exécuter avec --apply recrée des tâches : supprime d'abord les anciennes dans cron-job.org.
"""
import argparse
import json
import os

import requests

parser = argparse.ArgumentParser()
parser.add_argument("--repo", required=True)
parser.add_argument("--ref", default="main")
parser.add_argument("--tz", default="Europe/Paris")
parser.add_argument("--close-every", type=int, default=10, choices=[1, 2, 3, 5, 10, 15, 20, 30], help="Période du relevé de clôture en minutes (défaut : 10)")
parser.add_argument("--apply", action="store_true")
args = parser.parse_args()

gh_token = os.environ.get("GITHUB_TOKEN", "")
api_key = os.environ.get("CRONJOB_API_KEY", "")
if args.apply and not (gh_token and api_key):
    raise SystemExit("GITHUB_TOKEN et CRONJOB_API_KEY sont nécessaires avec --apply.")

taches = [
    ("evening.yml", "odds-lab evening 21h", [21], [0]),
    ("close.yml", f"odds-lab close /{args.close_every}min", [-1], list(range(0, 60, args.close_every))),
    ("results.yml", "odds-lab results 06h30", [6], [30]),
    ("health.yml", "odds-lab health 08h", [8], [0]),
]
for wf, titre, hours, minutes in taches:
    job = {"job": {
        "url": f"https://api.github.com/repos/{args.repo}/actions/workflows/{wf}/dispatches",
        "enabled": True, "title": titre, "saveResponses": True, "requestMethod": 1,
        "extendedData": {
            "headers": {"Authorization": f"Bearer {gh_token or '<GITHUB_TOKEN>'}", "Accept": "application/vnd.github+json",
                        "X-GitHub-Api-Version": "2022-11-28", "Content-Type": "application/json", "User-Agent": "odds-lab-cron"},
            "body": json.dumps({"ref": args.ref})},
        "schedule": {"timezone": args.tz, "expiresAt": 0, "hours": hours, "mdays": [-1], "months": [-1], "wdays": [-1], "minutes": minutes},
    }}
    if not args.apply:
        shown = json.loads(json.dumps(job))
        shown["job"]["extendedData"]["headers"]["Authorization"] = "Bearer ***"
        print(f"[simulation] {titre}: {json.dumps(shown['job']['schedule'])}")
        continue
    r = requests.put("https://api.cron-job.org/jobs", headers={"Authorization": f"Bearer {api_key}", "Content-Type": "application/json"},
                     data=json.dumps(job), timeout=20)
    print(f"{titre}: HTTP {r.status_code} {r.text[:150]}")
    if r.status_code != 200:
        raise SystemExit("Échec : vérifie la clé API.")
    import time; time.sleep(0.3)      # limite : 5 requêtes par seconde
if not args.apply:
    print("\nSimulation terminée : relance avec --apply pour créer les tâches.")
