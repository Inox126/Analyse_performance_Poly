"""
Analyse finale des données collectées (data/*.jsonl).

Questions posées :
  A. Qui est le plus proche de la vérité, Pinnacle ou Polymarket ? (log loss, Brier, RPS, calibration, test apparié)
     -> au relevé du soir (la veille) et à la clôture ; avec 3 méthodes de retrait de la marge de Pinnacle.
  B. Qui apprend de l'autre ? (part de l'écart du soir comblée par chaque bookmaker d'ici la clôture)
  C. La méthode « value bet : Polymarket moins cher que la proba juste de Pinnacle » est-elle rentable ?
     -> ROI réel (frais inclus), valeur par rapport à la cote de clôture (CLV), par seuil / prix / issue / ligue,
        avec intervalles de confiance par rééchantillonnage (bootstrap par match).
  D. Un écart repéré le soir vaut-il encore quelque chose à la clôture ? (CLV sur TOUS les prix, pas seulement les value bets)

Usage :  python analyze.py                         (données dans data/)
         python analyze.py --data data_sim         (jeu simulé, voir tests/simulate_data.py)
Sorties : affichage + reports/report_<date>.md, dataset.csv, bets.csv (+ graphiques si matplotlib est installé)
"""
import argparse
import json
import sys
from datetime import datetime
from pathlib import Path

import numpy as np
import pandas as pd

parser = argparse.ArgumentParser()
parser.add_argument("--data", default="data", help="Dossier des données (défaut : data)")
parser.add_argument("--fee", type=float, default=0.05, help="Taux de frais taker Polymarket (défaut : 0.05)")
parser.add_argument("--devig", default="power", choices=["prop", "power", "shin"],
                    help="Méthode de retrait de la marge de Pinnacle pour les value bets (défaut : power)")
parser.add_argument("--thresholds", default="0.02,0.03,0.05", help="Seuils de rentabilité nette testés, séparés par des virgules")
parser.add_argument("--main-threshold", type=float, default=0.03, help="Seuil des tableaux détaillés (défaut : 0.03)")
parser.add_argument("--max-gap", type=float, default=45.0, help="Écart maximal (minutes) entre le relevé de clôture et le coup d'envoi")
parser.add_argument("--max-spread", type=float, default=0.10, help="Écart achat/vente Polymarket maximal pour utiliser le prix milieu")
parser.add_argument("--bankroll", type=float, default=100.0, help="Portefeuille de départ de la simulation Kelly (unités)")
parser.add_argument("--kelly", type=float, default=0.25, help="Fraction de Kelly (défaut : 1/4)")
parser.add_argument("--max-pct", type=float, default=0.05, help="Mise max en part du portefeuille (défaut : 5 %%)")
parser.add_argument("--boot", type=int, default=2000, help="Nombre de rééchantillonnages bootstrap")
parser.add_argument("--seed", type=int, default=1)
parser.add_argument("--since", default=None,
                    help="Ne garder que les matchs à partir de cette date (AAAA-MM-JJ). Défaut : 2026-12-18 pour data/ "
                         "(début des relevés réguliers), aucun filtre pour un autre dossier. --since \"\" pour tout garder")
parser.add_argument("--max-desync", type=float, default=5.0, help="Écart maximal (minutes) entre les relevés Pinnacle et Polymarket d'un même match")
parser.add_argument("--min-price", type=float, default=0.15, help="Prix d'achat minimal des paris « filtré » et de la partie D (défaut : 0.15)")
parser.add_argument("--min-pts", type=float, default=1.5, help="Écart minimal proba juste − prix, en points, des paris « filtré » (défaut : 1.5)")
parser.add_argument("--min-n", type=int, default=30, help="Sous ce nombre d'observations, pas d'intervalle de confiance affiché (défaut : 30)")
parser.add_argument("--no-plots", action="store_true", help="Ne pas produire de graphiques")
args = parser.parse_args()
if args.since is None:
    args.since = "2026-12-18" if Path(args.data) == Path("data") else ""

np.seterr(invalid="ignore", divide="ignore")
rng = np.random.default_rng(args.seed)
DATA = Path(args.data)
OUT = ["home", "draw", "away"]
OUT_FR = {"home": "domicile", "draw": "nul", "away": "extérieur"}
thresholds = sorted(float(x) for x in args.thresholds.split(",") if x.strip())
lines = []                                  # rapport (affiché puis enregistré)

# ── Chargement ───────────────────────────────────────────────────────────────
matches, snaps, results = [], [], []
for fname, store in (("matches.jsonl", matches), ("snapshots.jsonl", snaps), ("results.jsonl", results)):
    path = DATA / fname
    if path.exists():
        with path.open(encoding="utf-8") as f:
            for line in f:
                line = line.strip()
                if not line:
                    continue
                try:
                    store.append(json.loads(line))
                except json.JSONDecodeError:
                    pass                                    # ligne tronquée (écriture interrompue) : ignorée
if not matches:
    sys.exit(f"Aucun match dans {DATA}/matches.jsonl : lance d'abord les collecteurs.")

res_by = {}
for r in results:
    res_by[r["match_id"]] = r                               # le dernier résultat écrase les précédents
snap_eve, snap_cls = {}, {}
n_desync = 0
for s in snaps:
    if not s.get("matched"):
        continue
    if s.get("pin_ts") and s.get("poly_ts"):
        desync = abs((datetime.fromisoformat(s["poly_ts"].replace("Z", "+00:00"))
                      - datetime.fromisoformat(s["pin_ts"].replace("Z", "+00:00"))).total_seconds()) / 60
        if desync > args.max_desync:
            n_desync += 1                                   # cotes relevées à des moments trop différents : faux écarts
            continue
    mid = s["match_id"]
    if s["kind"] == "evening":
        if mid not in snap_eve or s["snap_ts"] > snap_eve[mid]["snap_ts"]:
            snap_eve[mid] = s                               # dernier relevé du soir
    elif s["kind"] == "close":
        m2k = s.get("mins_to_kickoff")
        if m2k is None or not (0 < m2k <= args.max_gap):
            continue
        if mid not in snap_cls or m2k < snap_cls[mid]["mins_to_kickoff"]:
            snap_cls[mid] = s                               # relevé de clôture le plus proche du coup d'envoi

rows = []
for m in matches:
    mid = m["match_id"]
    if args.since and m["kickoff"] < args.since:
        continue
    r = res_by.get(mid)
    row = {"match_id": mid, "league": m["league"], "home": m["home"], "away": m["away"], "kickoff": m["kickoff"],
           "result": r["result"] if r else None}
    for tag, sn in (("eve", snap_eve.get(mid)), ("cls", snap_cls.get(mid))):
        row[f"mins_{tag}"] = sn["mins_to_kickoff"] if sn else np.nan
        for o in OUT:
            row[f"pin_{tag}_{o}"] = sn["pin"].get(o) if sn and sn.get("pin") else np.nan
            q = sn["poly"].get(o) if sn and sn.get("poly") else None
            row[f"bid_{tag}_{o}"] = q.get("bid") if q else np.nan
            row[f"ask_{tag}_{o}"] = q.get("ask") if q else np.nan
    rows.append(row)
ds = pd.DataFrame(rows)
if ds.empty:
    sys.exit("Aucun match après filtrage (--since ?).")
numeric = [c for c in ds.columns if c.startswith(("mins_", "pin_", "bid_", "ask_"))]
ds[numeric] = ds[numeric].apply(pd.to_numeric, errors="coerce")
n = len(ds)
known = ds["result"].isin(OUT).to_numpy()
Y = np.zeros((n, 3))
for j, o in enumerate(OUT):
    Y[:, j] = (ds["result"] == o).to_numpy()

# ── Probabilités : Pinnacle (3 méthodes de retrait de la marge) et Polymarket (prix milieu) ──
PIN, POLY, QBID, QASK = {}, {}, {}, {}
for tag in ("eve", "cls"):
    O = ds[[f"pin_{tag}_{o}" for o in OUT]].to_numpy(float)
    BID = ds[[f"bid_{tag}_{o}" for o in OUT]].to_numpy(float)
    ASK = ds[[f"ask_{tag}_{o}" for o in OUT]].to_numpy(float)
    res = {k: np.full((n, 3), np.nan) for k in ("prop", "power", "shin")}
    for i in range(n):
        odds = O[i]
        if np.isnan(odds).any() or (odds <= 1.0).any():
            continue
        pi = 1.0 / odds
        B = pi.sum()
        res["prop"][i] = pi / B                                   # proportionnel
        if B <= 1.000001:                                         # pas de marge : rien à retirer
            res["power"][i] = res["shin"][i] = pi / B
            continue
        lo, hi = 1.0, 20.0                                        # méthode « power » : somme(pi^k) = 1
        for _ in range(80):
            k = (lo + hi) / 2
            if (pi ** k).sum() > 1:
                lo = k
            else:
                hi = k
        p = pi ** ((lo + hi) / 2)
        res["power"][i] = p / p.sum()
        lo, hi = 0.0, 0.99                                        # méthode de Shin
        for _ in range(80):
            z = (lo + hi) / 2
            p = (np.sqrt(z * z + 4 * (1 - z) * pi * pi / B) - z) / (2 * (1 - z))
            if p.sum() > 1:
                lo = z
            else:
                hi = z
        res["shin"][i] = p / p.sum()
    for k in res:
        PIN[(tag, k)] = res[k]
    mid = (BID + ASK) / 2
    ok = (np.isfinite(BID).all(1) & np.isfinite(ASK).all(1) & (BID > 0).all(1) & (ASK < 1).all(1)
          & (ASK > BID).all(1) & ((ASK - BID) <= args.max_spread).all(1))
    P = np.full((n, 3), np.nan)
    P[ok] = mid[ok] / mid[ok].sum(1, keepdims=True)
    POLY[tag] = P
    QBID[tag], QASK[tag] = BID, ASK
pin_name = f"Pinnacle ({args.devig})"
TAGS = (("eve", "relevé du soir (veille du match)"), ("cls", "clôture (juste avant le coup d'envoi)"))

lines.append(f"# Rapport d'analyse — {datetime.now():%Y-%m-%d %H:%M}")
lines.append(f"Données : {DATA}/ | frais Polymarket {args.fee:.1%} | retrait de marge utilisé pour les value bets : {args.devig}")

# ── 0. Couverture ────────────────────────────────────────────────────────────
lines.append("\n## 0. Couverture des données")
lines.append(f"- Période : {'matchs à partir du ' + args.since if args.since else 'toutes les données'} | "
             f"relevés écartés car Pinnacle et Polymarket à plus de {args.max_desync:g} min d'écart (toutes dates) : {n_desync}")
n_void = int((ds["result"] == "void").sum())
n_pend = int(ds["result"].isna().sum())
n_eve = int((np.isfinite(PIN[("eve", "prop")]).all(1) & np.isfinite(POLY["eve"]).all(1)).sum())
n_cls = int((np.isfinite(PIN[("cls", "prop")]).all(1) & np.isfinite(POLY["cls"]).all(1)).sum())
lines.append(f"- Matchs au calendrier : {n} (du {ds['kickoff'].min()[:10]} au {ds['kickoff'].max()[:10]})")
lines.append(f"- Avec résultat exploitable : {int(known.sum())} | annulés/non résolus : {n_void + int((ds['result'] == 'unresolved').sum())} | résultat en attente : {n_pend}")
lines.append(f"- Relevé du soir complet (Pinnacle + Polymarket exploitable) : {n_eve} | relevé de clôture complet : {n_cls}")
if ds["mins_cls"].notna().any():
    lines.append(f"- Relevé de clôture : médiane {ds['mins_cls'].median():.0f} min avant le coup d'envoi, "
                 f"{(ds['mins_cls'] <= 15).sum()} matchs à moins de 15 min")
if known.sum() < 100:
    lines.append("- ⚠ Moins de 100 matchs avec résultat : les comparaisons ci-dessous sont indicatives, pas concluantes.")


# ── A. Précision des probabilités ────────────────────────────────────────────
lines.append("\n## A. Qui est le plus proche de la vérité ?")
lines.append("Scores plus BAS = meilleurs. Log loss = −log(proba donnée à l'issue réalisée) ; Brier = erreur quadratique ; RPS = erreur sur la probabilité cumulée (domicile < nul < extérieur).")
verdict_acc = []
LL = {}
acc_frames = {}
for tag, tag_name in TAGS:
    srcs = {"Pinnacle (prop)": PIN[(tag, "prop")], "Pinnacle (power)": PIN[(tag, "power")],
            "Pinnacle (shin)": PIN[(tag, "shin")], "Polymarket (prix milieu)": POLY[tag]}
    mask = known.copy()
    for P in srcs.values():
        mask &= np.isfinite(P).all(1)
    nm = int(mask.sum())
    lines.append(f"\n### {tag_name} — {nm} matchs comparables")
    if nm < 5:
        lines.append("Pas assez de matchs comparables.")
        continue
    tab = []
    for name, P in srcs.items():
        Pm, Ym = P[mask], Y[mask]
        ll = -np.log(np.clip((Pm * Ym).sum(1), 1e-6, 1))
        br = ((Pm - Ym) ** 2).sum(1)
        cp, cy = np.cumsum(Pm, 1), np.cumsum(Ym, 1)
        rps = 0.5 * ((cp[:, 0] - cy[:, 0]) ** 2 + (cp[:, 1] - cy[:, 1]) ** 2)
        LL[(tag, name)] = ll
        tab.append({"Source": name, "Log loss": ll.mean(), "± ES": ll.std(ddof=1) / np.sqrt(nm), "Brier": br.mean(), "RPS": rps.mean()})
    acc_frames[tag] = tab
    lines.append("```\n" + pd.DataFrame(tab).to_string(index=False, float_format="{:.4f}".format) + "\n```")

    # Test apparié : Pinnacle (méthode choisie) contre Polymarket, sur les mêmes matchs
    d = LL[(tag, pin_name)] - LL[(tag, "Polymarket (prix milieu)")]
    M = d.reshape(-1, 1)
    bs = np.empty((args.boot, 1))
    step = max(1, int(2e7 // max(1, M.size)))
    for c0 in range(0, args.boot, step):
        c1 = min(args.boot, c0 + step)
        idx = rng.integers(0, nm, size=(c1 - c0, nm))
        bs[c0:c1] = M[idx].sum(axis=1)
    bm = bs[:, 0] / nm
    lo, hi = np.percentile(bm, [2.5, 97.5])
    pval = min(1.0, 2 * min((bm <= 0).mean(), (bm >= 0).mean()) + 1.0 / args.boot)
    lines.append(f"Différence de log loss (Pinnacle − Polymarket) : {d.mean():+.4f}  IC95 % [{lo:+.4f} ; {hi:+.4f}]  p≈{pval:.3f}  "
                 f"(négatif = Pinnacle plus précis)")
    if hi < 0:
        txt = "Pinnacle est significativement plus proche de la vérité"
    elif lo > 0:
        txt = "Polymarket est significativement plus proche de la vérité"
    else:
        txt = "pas de différence significative de précision"
    verdict_acc.append(f"{tag_name} : {txt} (Δ log loss {d.mean():+.4f}, N={nm})")

    # Quand les deux divergent nettement (>= 3 points), qui a raison ?
    gap = np.abs(PIN[(tag, args.devig)][mask] - POLY[tag][mask]).max(1)
    big = gap >= 0.03
    if big.sum() >= 20:
        dd = d[big]
        se = dd.std(ddof=1) / np.sqrt(big.sum())
        lines.append(f"Quand l'écart atteint 3 points ou plus ({int(big.sum())} matchs) : Δ log loss {dd.mean():+.4f} ± {1.96 * se:.4f} "
                     f"-> {'Pinnacle' if dd.mean() < 0 else 'Polymarket'} a plus souvent raison")

    # Biais par issue : proba moyenne annoncée contre fréquence observée
    bias = []
    for name, P in srcs.items():
        Pm, Ym = P[mask], Y[mask]
        for j, o in enumerate(OUT):
            bias.append({"Source": name, "Issue": OUT_FR[o], "Proba moy. annoncée %": 100 * Pm[:, j].mean(), "Fréquence observée %": 100 * Ym[:, j].mean()})
    bdf = pd.DataFrame(bias).pivot(index="Source", columns="Issue", values=["Proba moy. annoncée %", "Fréquence observée %"])
    lines.append("Biais par issue (annoncé vs observé) — un retrait de marge qui surestime le nul / les outsiders apparaît ici :")
    lines.append("```\n" + bdf.to_string(float_format="{:.1f}".format) + "\n```")

# Calibration (toutes issues confondues)
cal_tag = "cls" if "cls" in acc_frames else ("eve" if "eve" in acc_frames else None)
if cal_tag:
    edges = [0, 0.05, 0.10, 0.15, 0.20, 0.30, 0.40, 0.50, 0.60, 0.70, 0.80, 1.0001]
    mask = known & np.isfinite(PIN[(cal_tag, args.devig)]).all(1) & np.isfinite(POLY[cal_tag]).all(1)
    cal = []
    for name, P in ((pin_name, PIN[(cal_tag, args.devig)]), ("Polymarket", POLY[cal_tag])):
        x, y = P[mask].ravel(), Y[mask].ravel()
        b = np.digitize(x, edges) - 1
        for k in range(len(edges) - 1):
            sel = b == k
            if sel.sum() >= 10:
                cal.append({"Source": name, "Tranche de proba": f"{edges[k]:.2f}-{min(edges[k + 1], 1):.2f}", "N": int(sel.sum()),
                            "Annoncée %": 100 * x[sel].mean(), "Observée %": 100 * y[sel].mean()})
    if cal:
        lines.append(f"\n### Calibration ({'clôture' if cal_tag == 'cls' else 'soir'}, toutes issues, tranches ≥ 10 observations)")
        lines.append("```\n" + pd.DataFrame(cal).to_string(index=False, float_format="{:.1f}".format) + "\n```")

# ── A bis. Pondération optimale entre les deux sources ───────────────────────
lines.append("\n## A bis. Combien de poids donner à Pinnacle (le reste à Polymarket) ?")
lines.append("Poids w qui minimise le log loss de la moyenne w·Pinnacle + (1−w)·Polymarket. w proche de 1 = Polymarket n'apporte rien de plus que Pinnacle.")
grid = np.linspace(0, 1, 21)
for tag, tag_name in TAGS:
    mask = known & np.isfinite(PIN[(tag, args.devig)]).all(1) & np.isfinite(POLY[tag]).all(1)
    nm = int(mask.sum())
    if nm < 30:
        lines.append(f"- {tag_name} : pas assez de matchs ({nm})")
        continue
    pa = (PIN[(tag, args.devig)][mask] * Y[mask]).sum(1)
    pb = (POLY[tag][mask] * Y[mask]).sum(1)
    M = -np.log(np.clip(grid[None, :] * pa[:, None] + (1 - grid[None, :]) * pb[:, None], 1e-6, 1))
    w_star = grid[M.mean(0).argmin()]
    bs = np.empty((args.boot, M.shape[1]))
    step = max(1, int(2e7 // max(1, M.size)))
    for c0 in range(0, args.boot, step):
        c1 = min(args.boot, c0 + step)
        idx = rng.integers(0, nm, size=(c1 - c0, nm))
        bs[c0:c1] = M[idx].sum(axis=1)
    wb = grid[bs.argmin(axis=1)]
    lo, hi = np.percentile(wb, [2.5, 97.5])
    lines.append(f"- {tag_name} : w* = {w_star:.2f}  IC95 % [{lo:.2f} ; {hi:.2f}]  (N={nm})")

# ── B. Qui apprend de l'autre ? ──────────────────────────────────────────────
lines.append("\n## B. Qui rejoint l'autre entre le soir et la clôture ?")
lines.append("Écart du soir = proba Pinnacle − proba Polymarket. On mesure la part de cet écart comblée par chaque source d'ici la clôture "
             "(1 = écart entièrement comblé, 0 = aucun mouvement dans ce sens).")
mask = (np.isfinite(PIN[("eve", args.devig)]).all(1) & np.isfinite(POLY["eve"]).all(1)
        & np.isfinite(PIN[("cls", args.devig)]).all(1) & np.isfinite(POLY["cls"]).all(1))
nm = int(mask.sum())
verdict_lead = ""
if nm < 30:
    lines.append(f"Pas assez de matchs avec relevé du soir et de clôture ({nm}).")
else:
    gap = PIN[("eve", args.devig)][mask] - POLY["eve"][mask]
    mv_poly = POLY["cls"][mask] - POLY["eve"][mask]
    mv_pin = PIN[("cls", args.devig)][mask] - PIN[("eve", args.devig)][mask]
    M = np.column_stack([(gap * mv_poly).sum(1), (-gap * mv_pin).sum(1), (gap ** 2).sum(1)])
    bs = np.empty((args.boot, 3))
    step = max(1, int(2e7 // max(1, M.size)))
    for c0 in range(0, args.boot, step):
        c1 = min(args.boot, c0 + step)
        idx = rng.integers(0, nm, size=(c1 - c0, nm))
        bs[c0:c1] = M[idx].sum(axis=1)
    b_poly, b_pin = M[:, 0].sum() / M[:, 2].sum(), M[:, 1].sum() / M[:, 2].sum()
    lo_poly, hi_poly = np.percentile(bs[:, 0] / bs[:, 2], [2.5, 97.5])
    lo_pin, hi_pin = np.percentile(bs[:, 1] / bs[:, 2], [2.5, 97.5])
    lines.append(f"- Polymarket rejoint Pinnacle : {b_poly:.2f}  IC95 % [{lo_poly:.2f} ; {hi_poly:.2f}]")
    lines.append(f"- Pinnacle rejoint Polymarket : {b_pin:.2f}  IC95 % [{lo_pin:.2f} ; {hi_pin:.2f}]")
    lines.append(f"- Écart absolu moyen : soir {np.abs(gap).mean() * 100:.2f} pts -> clôture "
                 f"{np.abs(PIN[('cls', args.devig)][mask] - POLY['cls'][mask]).mean() * 100:.2f} pts  (N={nm})")
    if lo_poly > hi_pin:
        verdict_lead = "Polymarket se rapproche de Pinnacle bien plus que l'inverse : Pinnacle mène, ce qui soutient l'idée de s'appuyer sur lui"
    elif lo_pin > hi_poly:
        verdict_lead = "Pinnacle se rapproche de Polymarket bien plus que l'inverse : Polymarket mène, ce qui contredit la méthode"
    else:
        verdict_lead = "pas de meneur net entre le soir et la clôture"
    lines.append(f"-> {verdict_lead}.")

# ── C. La méthode des value bets est-elle rentable ? ─────────────────────────
lines.append("\n## C. Test de la méthode « value bets Polymarket vs Pinnacle »")
lines.append(f"Chaque pari rejoue ton détecteur : prix d'achat Polymarket (OUI = meilleur prix vendeur, NON = 1 − meilleur prix acheteur), "
             f"proba juste Pinnacle ({args.devig}), rentabilité nette de frais ({args.fee:.0%}) >= seuil. "
             "ROI = profit / mise avec une mise unitaire (indépendant du Kelly). "
             "CLV = valeur du pari par rapport à la proba juste de Pinnacle à la clôture : si elle est positive, tu as obtenu un meilleur prix que le marché final.")
cand_frames = []
for scen, tag in (("soir", "eve"), ("cloture", "cls")):
    P, Pc = PIN[(tag, args.devig)], PIN[("cls", args.devig)]
    BID, ASK = QBID[tag], QASK[tag]
    for side in ("OUI", "NON"):
        if side == "OUI":
            price, pf, hit, pcl = ASK, P, (Y == 1), Pc
        else:
            price, pf, hit, pcl = 1 - BID, 1 - P, (Y == 0), 1 - Pc
        G = (1 - args.fee * (1 - price)) / price                   # cote nette de frais
        edge = pf * G - 1
        valid = known[:, None] & np.isfinite(price) & (price > 0) & (price < 1) & np.isfinite(pf)
        ii, jj = np.nonzero(valid)
        cand_frames.append(pd.DataFrame({
            "scen": scen, "match_id": ds["match_id"].to_numpy()[ii], "kickoff": ds["kickoff"].to_numpy()[ii],
            "league": ds["league"].to_numpy()[ii], "outcome": np.array(OUT)[jj], "side": side,
            "price": price[ii, jj], "p_fair": pf[ii, jj], "G": G[ii, jj], "edge": edge[ii, jj], "hit": hit[ii, jj],
            "clv": (pcl[ii, jj] * G[ii, jj] - 1) if scen == "soir" else np.nan}))
cand = pd.concat(cand_frames, ignore_index=True) if cand_frames else pd.DataFrame()
bets_out = pd.DataFrame()
verdict_strat = []
sub_main = pd.DataFrame()
if cand.empty or cand["edge"].max() < min(thresholds):
    lines.append("Aucun pari n'atteint les seuils avec les données actuelles.")
else:
    cand["profit"] = np.where(cand["hit"], cand["G"] - 1, -1.0)
    tab = []
    for scen in ("soir", "cloture"):
        for mode in ("retenu", "filtré", "toutes"):
            for thr in thresholds:
                sub = cand[(cand["scen"] == scen) & (cand["edge"] >= thr)]
                if mode == "filtré":
                    sub = sub[(sub["price"] >= args.min_price) & (100 * (sub["p_fair"] - sub["price"]) >= args.min_pts)]
                if mode != "toutes" and len(sub):
                    sub = sub.loc[sub.groupby("match_id")["price"].idxmax()]      # comme ton script : cote la plus faible
                if scen == "soir" and mode == "retenu" and abs(thr - args.main_threshold) < 1e-9:
                    sub_main = sub.copy()
                row = {"Scénario": scen, "Paris": mode, "Seuil %": 100 * thr, "N paris": len(sub),
                       "N matchs": sub["match_id"].nunique() if len(sub) else 0}
                if len(sub) < 5:
                    tab.append(row)
                    continue
                g = sub.assign(clv0=sub["clv"].fillna(0.0), clvn=sub["clv"].notna().astype(float), one=1.0).groupby("match_id")[["profit", "one", "clv0", "clvn"]].sum()
                M = g.to_numpy()
                nmatch = M.shape[0]
                bs = np.empty((args.boot, 4))
                step = max(1, int(2e7 // max(1, M.size)))
                for c0 in range(0, args.boot, step):
                    c1 = min(args.boot, c0 + step)
                    idx = rng.integers(0, nmatch, size=(c1 - c0, nmatch))
                    bs[c0:c1] = M[idx].sum(axis=1)
                roi = M[:, 0].sum() / M[:, 1].sum()
                rb = bs[:, 0] / bs[:, 1]
                lo, hi = np.percentile(rb, [2.5, 97.5])
                row.update({"Cote moy.": (1 / sub["price"]).mean(), "Rentab. prévue %": 100 * sub["edge"].mean(),
                            "Taux réussite %": 100 * sub["hit"].mean(), "ROI %": 100 * roi})
                if nmatch >= args.min_n:                   # sur peu de paris, le bootstrap ignore les gros gains absents de l'échantillon
                    row.update({"IC95 bas": 100 * lo, "IC95 haut": 100 * hi})
                # Probabilité d'un ROI aussi bas ou pire, par simulation des résultats : si l'edge est nul, puis si l'edge prévu est réel.
                # Un seul tirage par match : les paris d'un même match gagnent ou perdent ensemble.
                code = pd.factorize(sub["match_id"])[0]
                gg_, pp_ = sub["G"].to_numpy(), sub["p_fair"].to_numpy()
                low_nul = low_edge = 0
                n_sim = 10 * args.boot
                step = max(1, int(2e7 // len(sub)))
                for c0 in range(0, n_sim, step):
                    c1 = min(n_sim, c0 + step)
                    u = rng.random((c1 - c0, nmatch))[:, code]
                    low_nul += int((((u < 1 / gg_) * gg_).mean(1) - 1 <= roi + 1e-9).sum())
                    low_edge += int((((u < pp_) * gg_).mean(1) - 1 <= roi + 1e-9).sum())
                row.update({"P si edge nul %": 100 * low_nul / n_sim, "P si edge réel %": 100 * low_edge / n_sim, "N CLV": int(M[:, 3].sum())})
                if M[:, 3].sum() > 0:
                    clv = M[:, 2].sum() / M[:, 3].sum()
                    cb = bs[:, 2] / np.where(bs[:, 3] > 0, bs[:, 3], np.nan)
                    clo, chi = np.nanpercentile(cb, [2.5, 97.5])
                    row.update({"CLV %": 100 * clv, "CLV>0 %": 100 * (sub["clv"].dropna() > 0).mean()})
                    if (M[:, 3] > 0).sum() >= args.min_n:
                        row.update({"CLV bas": 100 * clo, "CLV haut": 100 * chi})
                tab.append(row)
                if scen == "soir" and mode == "retenu" and abs(thr - args.main_threshold) < 1e-9:
                    verdict_strat = [row, g]
    cols = ["Scénario", "Paris", "Seuil %", "N paris", "N matchs", "Cote moy.", "Rentab. prévue %", "Taux réussite %", "ROI %", "IC95 bas", "IC95 haut",
            "P si edge nul %", "P si edge réel %", "N CLV", "CLV %", "CLV bas", "CLV haut", "CLV>0 %"]
    tdf = pd.DataFrame(tab).reindex(columns=cols)
    tdf["N CLV"] = tdf["N CLV"].map(lambda v: "-" if pd.isna(v) else f"{v:.0f}")
    lines.append("```\n" + tdf.to_string(index=False, float_format="{:.2f}".format, na_rep="-") + "\n```")
    lines.append(f"« filtré » = comme « retenu », mais prix d'achat >= {args.min_price:.2f} et écart proba juste − prix >= {args.min_pts:g} points. "
                 "« P si edge nul / réel » = probabilité d'obtenir un ROI aussi bas ou pire si la méthode ne vaut rien / si la rentabilité prévue est vraie : "
                 "les deux élevées = l'échantillon ne permet pas de trancher. « N CLV » = paris ayant un relevé de clôture, seuls comptés dans le CLV. "
                 f"Pas d'intervalle affiché sous {args.min_n} matchs ; détails masqués sous 5 paris.")
    lines.append("« retenu » = un pari par match, la cote la plus faible parmi ceux qui passent le seuil (comme ton script) ; "
                 "« toutes » = tous les paris qui passent le seuil. IC95 = intervalle de confiance par bootstrap sur les matchs.")

    # Simulation de portefeuille (Kelly fractionné sur la cote nette) sur les paris « retenu » du soir
    if len(sub_main) >= 5:
        sim = sub_main.sort_values("kickoff")
        bank = args.bankroll
        peak, mdd = bank, 0.0
        curve = []
        for r in sim.itertuples():
            f = (r.p_fair * r.G - 1) / (r.G - 1)
            stake = bank * min(args.kelly * f, args.max_pct)
            bank += stake * (r.G - 1) if r.hit else -stake
            peak = max(peak, bank)
            mdd = max(mdd, 1 - bank / peak)
            curve.append(bank)
        lines.append(f"\nSimulation de portefeuille (paris « retenu » du soir, seuil {args.main_threshold:.0%}, Kelly {args.kelly:.2f}, "
                     f"mise max {args.max_pct:.0%}) : {args.bankroll:.0f} -> {bank:.1f} unités sur {len(sim)} paris, "
                     f"pire baisse depuis un sommet {mdd:.0%}.")
        sim_curve = curve

        # Découpages du seuil principal : où la méthode gagne ou perd
        lines.append(f"\n### Découpage des paris « retenu » du soir (seuil {args.main_threshold:.0%})")
        sm = sub_main.copy()
        sm["Prix d'achat"] = pd.cut(sm["price"], [0, 0.25, 0.5, 0.75, 1.0], labels=["< 0.25", "0.25-0.50", "0.50-0.75", "> 0.75"])
        sm["Rentab. prévue"] = pd.cut(sm["edge"], [0, 0.03, 0.05, 0.08, 10], labels=["< 3 %", "3-5 %", "5-8 %", "> 8 %"], right=False)
        sm["Issue"] = sm["outcome"].map(OUT_FR)
        sm["Côté"] = sm["side"]
        top_leagues = sm["league"].value_counts().head(8).index
        sm["Ligue"] = np.where(sm["league"].isin(top_leagues), sm["league"], "autres")
        for col in ("Prix d'achat", "Rentab. prévue", "Issue", "Côté", "Ligue"):
            gg = sm.groupby(col, observed=True).agg(N=("profit", "size"), ROI=("profit", "mean"), Reussite=("hit", "mean"), N_CLV=("clv", "count"), CLV=("clv", "mean")).reset_index()
            gg["ROI"] *= 100
            gg["Reussite"] *= 100
            gg["CLV"] *= 100
            gg = gg.rename(columns={"ROI": "ROI %", "Reussite": "Réussite %", "N_CLV": "N CLV", "CLV": "CLV %"})
            gg["Fiabilité"] = np.where(gg["N"] < 30, "N faible", "")
            lines.append("```\n" + gg.to_string(index=False, float_format="{:.1f}".format, na_rep="-") + "\n```")
    bets_out = cand[(cand["edge"] >= min(thresholds))]

# ── D. L'écart du soir vaut-il encore quelque chose à la clôture ? ───────────
lines.append("\n## D. CLV sur tous les prix du soir (pas seulement les value bets)")
lines.append(f"Chaque achat possible le soir (OUI et NON, 3 issues, prix entre {args.min_price:.2f} et {1 - args.min_price:.2f}), même non rentable, est comparé à la clôture, "
             "frais et écart achat/vente compris. Aucun résultat de match n'est nécessaire. Si la méthode marche, le CLV doit monter avec la rentabilité prévue "
             "et devenir positif dans les dernières tranches, face aux DEUX clôtures : celle de Pinnacle seule est indulgente, car ses erreurs du soir peuvent y persister.")
verdict_clv = ""
all_frames = []
for side in ("OUI", "NON"):
    if side == "OUI":
        price, pf, pcl, ppo = QASK["eve"], PIN[("eve", args.devig)], PIN[("cls", args.devig)], POLY["cls"]
    else:
        price, pf, pcl, ppo = 1 - QBID["eve"], 1 - PIN[("eve", args.devig)], 1 - PIN[("cls", args.devig)], 1 - POLY["cls"]
    G = (1 - args.fee * (1 - price)) / price
    valid = (np.isfinite(price) & (price >= args.min_price) & (price <= 1 - args.min_price) & np.isfinite(pf) & np.isfinite(pcl) & np.isfinite(ppo)
             & np.isfinite(POLY["eve"]))                     # POLY du soir : exclut les carnets à écart achat/vente trop large
    ii, jj = np.nonzero(valid)
    all_frames.append(pd.DataFrame({"match": ii, "edge": (pf * G - 1)[ii, jj], "clv_pin": (pcl * G - 1)[ii, jj], "clv_poly": (ppo * G - 1)[ii, jj]}))
allp = pd.concat(all_frames, ignore_index=True)
if allp["match"].nunique() < args.min_n:
    lines.append(f"Pas assez de matchs avec relevé du soir et de clôture ({allp['match'].nunique()}).")
else:
    allp["Rentab. prévue"] = pd.cut(allp["edge"], [-10, -0.06, -0.04, -0.02, 0, 0.02, 10], right=False,
                                    labels=["< -6 %", "-6 à -4 %", "-4 à -2 %", "-2 à 0 %", "0 à 2 %", ">= 2 %"])
    tab = []
    for lab, sub in allp.groupby("Rentab. prévue", observed=True):
        g = sub.assign(one=1.0).groupby("match")[["clv_pin", "clv_poly", "one"]].sum()
        M = g.to_numpy()
        nmatch = M.shape[0]
        row = {"Rentab. prévue": lab, "N prix": len(sub), "N matchs": nmatch, "Prévue %": 100 * sub["edge"].mean(),
               "CLV Pinnacle %": 100 * sub["clv_pin"].mean(), "CLV Polymarket %": 100 * sub["clv_poly"].mean()}
        if nmatch >= args.min_n:
            bs = np.empty((args.boot, 3))
            step = max(1, int(2e7 // max(1, M.size)))
            for c0 in range(0, args.boot, step):
                c1 = min(args.boot, c0 + step)
                idx = rng.integers(0, nmatch, size=(c1 - c0, nmatch))
                bs[c0:c1] = M[idx].sum(axis=1)
            for k, nom in ((0, "Pin"), (1, "Poly")):
                row[f"{nom} bas"], row[f"{nom} haut"] = 100 * np.percentile(bs[:, k] / bs[:, 2], [2.5, 97.5])
        tab.append(row)
    ddf = pd.DataFrame(tab).reindex(columns=["Rentab. prévue", "N prix", "N matchs", "Prévue %", "CLV Pinnacle %", "Pin bas", "Pin haut",
                                             "CLV Polymarket %", "Poly bas", "Poly haut"])
    lines.append("```\n" + ddf.to_string(index=False, float_format="{:.2f}".format, na_rep="-") + "\n```")
    pos = allp[allp["edge"] >= 0]
    n_pos = pos["match"].nunique()
    verdict_clv = (f"{len(pos)} prix du soir rentables après frais sur {len(allp)} ({n_pos} matchs sur {allp['match'].nunique()})")
    if n_pos:
        verdict_clv += f", CLV {100 * pos['clv_pin'].mean():+.1f} % face à Pinnacle et {100 * pos['clv_poly'].mean():+.1f} % face à Polymarket"
    if n_pos < args.min_n:
        verdict_clv += " ; trop peu de matchs pour conclure"

# ── Verdict ──────────────────────────────────────────────────────────────────
lines.append("\n## Verdict")
for v in verdict_acc:
    lines.append(f"- Précision — {v}.")
if verdict_lead:
    lines.append(f"- Meneur — {verdict_lead}.")
if verdict_strat:
    row, g = verdict_strat
    npar = int(row["N paris"])
    lines.append(f"- Méthode (paris « retenu » du soir, seuil {args.main_threshold:.0%}) : {npar} paris, ROI {row.get('ROI %', np.nan):+.1f} % "
                 + (f"[{row['IC95 bas']:+.1f} ; {row['IC95 haut']:+.1f}]" if "IC95 bas" in row else "(intervalle non fiable)") + f", rentabilité prévue {row.get('Rentab. prévue %', np.nan):+.1f} %.")
    clv_ok = "CLV bas" in row                                # CLV interprétable : assez de paris avec relevé de clôture
    if clv_ok:
        lines.append(f"  CLV moyen {row['CLV %']:+.1f} % [{row['CLV bas']:+.1f} ; {row['CLV haut']:+.1f}] sur {row['N CLV']} paris.")
    else:
        lines.append(f"  CLV non interprétable : {row.get('N CLV', 0)} pari(s) avec relevé de clôture (minimum {args.min_n}).")
    if npar < 300:
        sigma = np.sqrt((sub_main["G"] - 1).mean())        # écart-type du profit par unité misée, moyenné sur les cotes réelles des paris
        need = int((1.96 * sigma / max(args.main_threshold, 1e-9)) ** 2)
        lines.append(f"  ⚠ Échantillon insuffisant ({npar} paris) : aucune conclusion ferme. Pour confirmer un edge net de {args.main_threshold:.0%} "
                     f"à partir du seul ROI il faudrait de l'ordre de {need} paris ; le CLV converge bien plus vite.")
    elif clv_ok:
        if row["CLV bas"] > 0:
            lines.append("  -> CLV significativement positif : les prix obtenus battent la clôture de Pinnacle, signe d'un avantage réel sur ce type de paris.")
        elif row["CLV haut"] < 0:
            lines.append("  -> CLV significativement négatif : les prix obtenus sont moins bons que la clôture de Pinnacle. Les écarts détectés sont surtout du bruit "
                         "ou des retards de Pinnacle sur Polymarket : la méthode n'est pas validée.")
        else:
            lines.append("  -> CLV non significatif : pas de preuve d'avantage, ni d'inconvénient, avec ces données.")
else:
    lines.append(f"- Méthode : pas assez de paris au seuil principal pour conclure ({len(sub_main)}).")
if verdict_clv:
    lines.append(f"- CLV sur tous les prix (partie D) : {verdict_clv}.")

# ── Sorties ──────────────────────────────────────────────────────────────────
report = "\n".join(lines)
print(report)
outdir = Path("reports")
outdir.mkdir(exist_ok=True)
stamp = datetime.now().strftime("%Y%m%d_%H%M")
(outdir / f"report_{stamp}.md").write_text(report, encoding="utf-8")
ds.to_csv(outdir / "dataset.csv", index=False)
if not bets_out.empty:
    bets_out.to_csv(outdir / "bets.csv", index=False)
if not args.no_plots:
    try:
        import matplotlib
        matplotlib.use("Agg")
        import matplotlib.pyplot as plt
        fig, ax = plt.subplots(1, 2, figsize=(11, 4.2))
        if cal_tag and cal:
            cdf = pd.DataFrame(cal)
            for name, gdf in cdf.groupby("Source"):
                ax[0].plot(gdf["Annoncée %"], gdf["Observée %"], marker="o", label=name)
            ax[0].plot([0, 100], [0, 100], "k--", lw=0.8)
            ax[0].set_xlabel("Probabilité annoncée (%)")
            ax[0].set_ylabel("Fréquence observée (%)")
            ax[0].set_title("Calibration")
            ax[0].legend()
        if len(sub_main) >= 5:
            ax[1].plot(range(1, len(sim_curve) + 1), sim_curve)
            ax[1].axhline(args.bankroll, color="k", lw=0.8, ls="--")
            ax[1].set_xlabel("Paris (ordre chronologique)")
            ax[1].set_ylabel("Portefeuille (unités)")
            ax[1].set_title("Simulation Kelly — paris retenus du soir")
        fig.tight_layout()
        fig.savefig(outdir / f"charts_{stamp}.png", dpi=120)
        print(f"\nGraphiques : {outdir / f'charts_{stamp}.png'}")
    except ImportError:
        print("\n(matplotlib non installé : pas de graphiques)")
print(f"\nRapport enregistré : {outdir / f'report_{stamp}.md'}  |  {outdir / 'dataset.csv'}" + (f"  |  {outdir / 'bets.csv'}" if not bets_out.empty else ""))
