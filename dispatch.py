"""
Déclenche un workflow GitHub (workflow_dispatch) : sert à tester ton jeton avant de configurer cron-job.org.

Usage :  GITHUB_TOKEN=github_pat_... python dispatch.py evening.yml --repo Inox126/odds_lab [--ref main]
Fichiers possibles : evening.yml, close.yml, results.yml, health.yml
Réponse attendue : 204 (aucun contenu) = déclenché. Ensuite : onglet Actions du dépôt.
"""
import argparse
import os

import requests

parser = argparse.ArgumentParser()
parser.add_argument("workflow", help="nom du fichier, ex. evening.yml")
parser.add_argument("--repo", required=True, help="propriétaire/dépôt, ex. Inox126/odds_lab")
parser.add_argument("--ref", default="main", help="branche par défaut du dépôt (main ou master)")
args = parser.parse_args()

token = os.environ.get("GITHUB_TOKEN")
if not token:
    raise SystemExit("Variable d'environnement GITHUB_TOKEN absente.")
url = f"https://api.github.com/repos/{args.repo}/actions/workflows/{args.workflow}/dispatches"
h = {"Authorization": f"Bearer {token}", "Accept": "application/vnd.github+json", "X-GitHub-Api-Version": "2022-11-28"}
r = requests.post(url, headers=h, json={"ref": args.ref}, timeout=20)
print(r.status_code, r.text[:300])
if r.status_code == 204:
    print("OK : workflow déclenché.")
else:
    conseils = {
        401: "jeton invalide ou expiré.",
        403: "le jeton n'a pas le droit « Actions : Read and write » sur CE dépôt.",
        404: "dépôt, fichier du workflow ou jeton introuvable : le fichier doit être dans .github/workflows/ sur la branche par défaut, "
             "et le jeton doit avoir accès au dépôt (un 404 cache souvent un problème de droits).",
        422: "branche (--ref) inexistante ou workflow sans « workflow_dispatch ».",
    }
    print("Piste :", conseils.get(r.status_code, "voir le message ci-dessus."))
    raise SystemExit(1)
