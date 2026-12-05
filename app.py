# -*- coding: utf-8 -*-
"""
BET SCOPE PRO V3 — moteur football strict
Données : football-data.org API v4
Modèles : Poisson indépendant + simulations Monte-Carlo dérivées des mêmes paramètres.
IMPORTANT :
- Aucune statistique manquante n'est remplacée par une valeur inventée.
- Pas de xG, blessures, corners, cotes ou compositions si le fournisseur ne les donne pas.
- Les marchés non calculables sont explicitement signalés.
- Les probabilités sont des estimations conditionnelles au modèle, pas des garanties.
"""

from __future__ import annotations

import math
import os
import time
from datetime import date, timedelta
from typing import Any, Dict, List, Optional, Tuple

import numpy as np
import pandas as pd
import requests
import streamlit as st

API_BASE = "https://api.football-data.org/v4"
TIMEOUT = 20
MIN_TEAM_MATCHES = 5
MIN_VENUE_MATCHES = 3
MAX_HISTORY = 20
MAX_GOALS = 10

st.set_page_config(page_title="BetScope Pro V3", page_icon="⚽", layout="wide")


# ----------------------------- API ---------------------------------

class DataProviderError(Exception):
    pass


class FootballDataClient:
    def __init__(self, token: str):
        self.session = requests.Session()
        self.session.headers.update({"X-Auth-Token": token.strip()})

    def get(self, path: str, params: Optional[dict] = None) -> dict:
        url = f"{API_BASE}{path}"
        try:
            response = self.session.get(url, params=params, timeout=TIMEOUT)
        except requests.RequestException as exc:
            raise DataProviderError(f"Erreur réseau : {exc}") from exc

        if response.status_code == 401:
            raise DataProviderError("Clé API refusée (401). Vérifie ton token football-data.org.")
        if response.status_code == 403:
            raise DataProviderError("Accès interdit (403) : cette ressource peut nécessiter un forfait supérieur.")
        if response.status_code == 429:
            raise DataProviderError("Limite API atteinte (429). Attends avant de relancer.")
        if response.status_code >= 400:
            detail = response.text[:400]
            raise DataProviderError(f"Erreur API {response.status_code} : {detail}")
        try:
            return response.json()
        except ValueError as exc:
            raise DataProviderError("Réponse API non JSON.") from exc

    def competitions(self) -> List[dict]:
        data = self.get("/competitions")
        return data.get("competitions", [])

    def matches_by_competition(self, code: str, start: date, end: date) -> List[dict]:
        data = self.get(
            f"/competitions/{code}/matches",
            {"dateFrom": start.isoformat(), "dateTo": end.isoformat()},
        )
        return data.get("matches", [])

    def team_history(self, team_id: int, start: date, end: date) -> List[dict]:
        data = self.get(
            f"/teams/{team_id}/matches",
            {
                "dateFrom": start.isoformat(),
                "dateTo": end.isoformat(),
                "status": "FINISHED",
                "limit": 100,
            },
        )
        return data.get("matches", [])


# ------------------------- DATA VALIDATION --------------------------

def valid_finished_match(m: dict) -> bool:
    score = m.get("score") or {}
    ft = score.get("fullTime") or {}
    return (
        m.get("status") == "FINISHED"
        and isinstance(ft.get("home"), int)
        and isinstance(ft.get("away"), int)
    )


def team_name(team: dict) -> str:
    return (team or {}).get("name") or "Équipe inconnue"


def extract_score(m: dict, period: str = "fullTime") -> Optional[Tuple[int, int]]:
    score = (m.get("score") or {}).get(period) or {}
    h, a = score.get("home"), score.get("away")
    if isinstance(h, int) and isinstance(a, int):
        return h, a
    return None


def match_date(m: dict) -> date:
    return date.fromisoformat(m["utcDate"][:10])


def clean_history(matches: List[dict], competition_code: str,
                  team_id: int) -> List[dict]:
    out = []
    for m in matches:
        if not valid_finished_match(m):
            continue
        comp = (m.get("competition") or {}).get("code")
        if comp and comp != competition_code:
            continue
        home_id = (m.get("homeTeam") or {}).get("id")
        away_id = (m.get("awayTeam") or {}).get("id")
        if team_id not in (home_id, away_id):
            continue
        if extract_score(m, "fullTime") is None:
            continue
        out.append(m)
    out.sort(key=lambda x: x.get("utcDate", ""), reverse=True)
    return out[:MAX_HISTORY]


def weighted_mean(values: List[float], dates: List[date], today: date) -> float:
    """Moyenne exponentiellement pondérée : poids déterminés par la récence."""
    if not values or len(values) != len(dates):
        raise ValueError("Échantillon vide ou incohérent.")
    ages = np.array([max(0, (today - d).days) for d in dates], dtype=float)
    weights = np.exp(-ages / 90.0)
    return float(np.average(np.array(values, dtype=float), weights=weights))


def venue_stats(history: List[dict], team_id: int, venue: str,
                today: date) -> dict:
    gf, ga, ds = [], [], []
    for m in history:
        is_home = (m.get("homeTeam") or {}).get("id") == team_id
        if venue == "HOME" and not is_home:
            continue
        if venue == "AWAY" and is_home:
            continue
        score = extract_score(m, "fullTime")
        if score is None:
            continue
        h, a = score
        gf.append(h if is_home else a)
        ga.append(a if is_home else h)
        ds.append(match_date(m))
    return {
        "n": len(gf),
        "gf": weighted_mean(gf, ds, today) if gf else None,
        "ga": weighted_mean(ga, ds, today) if ga else None,
        "dates": ds,
    }


def league_baseline(matches: List[dict], today: date) -> dict:
    home_goals, away_goals, ds = [], [], []
    for m in matches:
        if not valid_finished_match(m):
            continue
        s = extract_score(m)
        if s is None:
            continue
        home_goals.append(s[0])
        away_goals.append(s[1])
        ds.append(match_date(m))
    if len(ds) < 20:
        raise ValueError(
            f"Échantillon de championnat insuffisant : {len(ds)} matchs terminés, 20 requis."
        )
    return {
        "n": len(ds),
        "home": weighted_mean(home_goals, ds, today),
        "away": weighted_mean(away_goals, ds, today),
    }


# -------------------------- PROBABILITY -----------------------------

def poisson_pmf(k: int, lam: float) -> float:
    if lam < 0 or not math.isfinite(lam):
        raise ValueError("Paramètre de Poisson invalide.")
    return math.exp(-lam) * (lam ** k) / math.factorial(k)


def score_matrix(lam_home: float, lam_away: float,
                 max_goals: int = MAX_GOALS) -> np.ndarray:
    p_home = np.array([poisson_pmf(i, lam_home) for i in range(max_goals + 1)])
    p_away = np.array([poisson_pmf(i, lam_away) for i in range(max_goals + 1)])
    matrix = np.outer(p_home, p_away)
    total = matrix.sum()
    if total <= 0:
        raise ValueError("Matrice de scores invalide.")
    # Normalisation limitée à la grille affichée : les probabilités de queue
    # au-delà de MAX_GOALS sont donc absorbées par la normalisation.
    return matrix / total


def market_probabilities(matrix: np.ndarray) -> dict:
    n = matrix.shape[0]
    home_win = draw = away_win = 0.0
    btts = over15 = over25 = over35 = under25 = 0.0
    score_rows = []
    for h in range(n):
        for a in range(n):
            p = float(matrix[h, a])
            if h > a:
                home_win += p
            elif h == a:
                draw += p
            else:
                away_win += p
            if h > 0 and a > 0:
                btts += p
            if h + a >= 2:
                over15 += p
            if h + a >= 3:
                over25 += p
            if h + a >= 4:
                over35 += p
            if h + a <= 2:
                under25 += p
            score_rows.append((p, h, a))
    score_rows.sort(reverse=True)
    return {
        "1": home_win, "X": draw, "2": away_win,
        "BTTS Oui": btts, "BTTS Non": 1 - btts,
        "Over 1.5": over15, "Under 1.5": 1 - over15,
        "Over 2.5": over25, "Under 2.5": under25,
        "Over 3.5": over35, "Under 3.5": 1 - over35,
        "top_scores": score_rows[:8],
    }


def half_time_lambdas(home_history: List[dict], away_history: List[dict],
                      home_id: int, away_id: int, today: date) -> Optional[Tuple[float, float]]:
    """Estimation HT seulement si les scores de mi-temps sont réellement disponibles."""
    h_for, h_against, h_dates = [], [], []
    a_for, a_against, a_dates = [], [], []

    for m in home_history:
        if (m.get("homeTeam") or {}).get("id") != home_id:
            continue
        ht = extract_score(m, "halfTime")
        if ht is not None:
            h_for.append(ht[0]); h_against.append(ht[1]); h_dates.append(match_date(m))
    for m in away_history:
        if (m.get("awayTeam") or {}).get("id") != away_id:
            continue
        ht = extract_score(m, "halfTime")
        if ht is not None:
            a_for.append(ht[1]); a_against.append(ht[0]); a_dates.append(match_date(m))

    if min(len(h_for), len(a_for)) < MIN_VENUE_MATCHES:
        return None
    # Moyennes séparées domicile/extérieur. Le taux est calculé sur les scores
    # de mi-temps effectivement fournis par l'API.
    lh = (weighted_mean(h_for, h_dates, today) +
          weighted_mean(a_against, a_dates, today)) / 2
    la = (weighted_mean(a_for, a_dates, today) +
          weighted_mean(h_against, h_dates, today)) / 2
    return max(0.01, lh), max(0.01, la)


def htft_probabilities(ht_matrix: np.ndarray, ft_matrix: np.ndarray) -> dict:
    """Approximation HT/FT indépendante conditionnelle aux taux HT/FT."""
    # Matrice conjointe approchée : HT et buts de seconde période indépendants.
    # Les buts de seconde période = max(0, FT-HT) n'est pas modélisé ici.
    # Pour éviter une fausse précision, la fonction n'est pas utilisée pour
    # publier des probabilités HT/FT sans modèle conjoint validé.
    return {}



def period_team_rates(history: List[dict], team_id: int, venue: str,
                      period: str, today: date) -> Optional[Tuple[float, float, int]]:
    """Buts marqués/encaissés sur une période, uniquement depuis scores HT/FT présents."""
    gf, ga, ds = [], [], []
    for m in history:
        is_home = (m.get("homeTeam") or {}).get("id") == team_id
        if venue == "HOME" and not is_home:
            continue
        if venue == "AWAY" and is_home:
            continue
        ht = extract_score(m, "halfTime")
        ft = extract_score(m, "fullTime")
        if ht is None or ft is None:
            continue
        if period == "HT":
            h_goals, a_goals = ht
        else:
            h_goals, a_goals = ft[0] - ht[0], ft[1] - ht[1]
            if h_goals < 0 or a_goals < 0:
                continue
        gf.append(h_goals if is_home else a_goals)
        ga.append(a_goals if is_home else h_goals)
        ds.append(match_date(m))
    if len(gf) < MIN_VENUE_MATCHES:
        return None
    return (
        weighted_mean(gf, ds, today),
        weighted_mean(ga, ds, today),
        len(gf),
    )


def htft_distribution(home_history: List[dict], away_history: List[dict],
                      home_id: int, away_id: int, today: date) -> Optional[dict]:
    """Distribution HT/FT par Poisson indépendant HT et seconde période."""
    h_ht = period_team_rates(home_history, home_id, "HOME", "HT", today)
    a_ht = period_team_rates(away_history, away_id, "AWAY", "HT", today)
    h_2h = period_team_rates(home_history, home_id, "HOME", "2H", today)
    a_2h = period_team_rates(away_history, away_id, "AWAY", "2H", today)
    if any(x is None for x in (h_ht, a_ht, h_2h, a_2h)):
        return None

    # Attaque d'une équipe et défense adverse sont combinées à poids égal.
    l_h_ht = max(0.01, (h_ht[0] + a_ht[1]) / 2)
    l_a_ht = max(0.01, (a_ht[0] + h_ht[1]) / 2)
    l_h_2h = max(0.01, (h_2h[0] + a_2h[1]) / 2)
    l_a_2h = max(0.01, (a_2h[0] + h_2h[1]) / 2)

    probs = {f"{x}/{y}": 0.0 for x in ("1", "X", "2") for y in ("1", "X", "2")}
    pmfs = [
        [poisson_pmf(k, lam) for k in range(MAX_GOALS + 1)]
        for lam in (l_h_ht, l_a_ht, l_h_2h, l_a_2h)
    ]
    for hh, ph in enumerate(pmfs[0]):
        for ha, pa in enumerate(pmfs[1]):
            ht_outcome = "1" if hh > ha else ("X" if hh == ha else "2")
            for sh, psh in enumerate(pmfs[2]):
                for sa, psa in enumerate(pmfs[3]):
                    ft_h, ft_a = hh + sh, ha + sa
                    ft_outcome = "1" if ft_h > ft_a else ("X" if ft_h == ft_a else "2")
                    probs[f"{ht_outcome}/{ft_outcome}"] += ph * pa * psh * psa

    total = sum(probs.values())
    if total <= 0:
        return None
    probs = {k: v / total for k, v in probs.items()}
    return {
        "probabilities": probs,
        "samples": {
            "home_HT": h_ht[2], "away_HT": a_ht[2],
            "home_2H": h_2h[2], "away_2H": a_2h[2],
        },
        "lambdas": (l_h_ht, l_a_ht, l_h_2h, l_a_2h),
    }


def monte_carlo(lam_home: float, lam_away: float,
                n_sim: int = 50000, seed: int = 2026) -> dict:
    rng = np.random.default_rng(seed)
    h = rng.poisson(lam_home, n_sim)
    a = rng.poisson(lam_away, n_sim)
    return {
        "simulations": n_sim,
        "home_win": float(np.mean(h > a)),
        "draw": float(np.mean(h == a)),
        "away_win": float(np.mean(h < a)),
        "btts": float(np.mean((h > 0) & (a > 0))),
        "over25": float(np.mean((h + a) >= 3)),
    }


def estimate_lambdas(home_stats: dict, away_stats: dict,
                     baseline: dict) -> Tuple[float, float]:
    required = (home_stats["gf"], home_stats["ga"],
                away_stats["gf"], away_stats["ga"],
                baseline["home"], baseline["away"])
    if any(x is None or not math.isfinite(float(x)) for x in required):
        raise ValueError("Statistiques manquantes : lambda non calculable.")
    if baseline["home"] <= 0 or baseline["away"] <= 0:
        raise ValueError("Moyenne du championnat invalide.")
    home_attack = home_stats["gf"] / baseline["home"]
    away_defence = away_stats["ga"] / baseline["home"]
    away_attack = away_stats["gf"] / baseline["away"]
    home_defence = home_stats["ga"] / baseline["away"]
    lam_home = baseline["home"] * home_attack * away_defence
    lam_away = baseline["away"] * away_attack * home_defence
    return max(0.01, lam_home), max(0.01, lam_away)


def percent(p: float) -> str:
    return f"{100*p:.1f} %"


# ------------------------------ UI ----------------------------------

st.title("⚽ BetScope Pro V3")
st.caption("Moteur probabiliste strict — aucune donnée manquante n'est inventée.")

with st.sidebar:
    st.header("Configuration")
    token = st.text_input(
        "Clé API football-data.org",
        value=os.getenv("FOOTBALL_DATA_TOKEN", ""),
        type="password",
        help="Crée une clé sur football-data.org. Elle n'est pas enregistrée par l'application.",
    )
    today = date.today()
    match_day = st.date_input("Date des matchs", value=today)
    lookback_days = st.selectbox("Historique à examiner", [180, 270, 365, 540], index=2)
    st.caption("Historique maximal utilisé par équipe : 20 matchs.")
    st.caption("Seuils stricts : 5 matchs par équipe et 3 dans le lieu correspondant.")

if not token:
    st.info("Entre ta clé API football-data.org dans la barre latérale pour charger les compétitions.")
    st.markdown(
        "Documentation : [football-data.org](https://www.football-data.org/documentation/quickstart)"
    )
    st.stop()

client = FootballDataClient(token)

try:
    competitions = client.competitions()
except DataProviderError as exc:
    st.error(str(exc))
    st.stop()

usable = [c for c in competitions if c.get("code")]
if not usable:
    st.error("Aucune compétition avec code disponible pour cette clé API.")
    st.stop()

comp_options = {f'{c["name"]} ({c["code"]})': c["code"] for c in usable}
selected_label = st.selectbox("Compétition", list(comp_options.keys()))
comp_code = comp_options[selected_label]

try:
    day_matches = client.matches_by_competition(
        comp_code, match_day, match_day
    )
except DataProviderError as exc:
    st.error(str(exc))
    st.stop()

if not day_matches:
    st.warning("Aucun match retourné pour cette compétition et cette date.")
    st.stop()

match_options = {}
for m in day_matches:
    ht = team_name(m.get("homeTeam"))
    at = team_name(m.get("awayTeam"))
    status = m.get("status", "INCONNU")
    label = f"{ht} — {at} | {status}"
    match_options[label] = m

selected_match_label = st.selectbox("Sélectionne le match", list(match_options.keys()))
match = match_options[selected_match_label]

home = match.get("homeTeam") or {}
away = match.get("awayTeam") or {}
home_id, away_id = home.get("id"), away.get("id")

c1, c2, c3 = st.columns(3)
c1.metric("Domicile", team_name(home))
c2.metric("Statut", match.get("status", "Inconnu"))
c3.metric("Extérieur", team_name(away))

if not home_id or not away_id:
    st.error("Identifiants d'équipes absents de la réponse API.")
    st.stop()

if match.get("status") == "FINISHED":
    st.info(f"Match terminé : {match.get('score', {}).get('fullTime')}")
    st.caption("Ce moteur est destiné à l'analyse pré-match. Sélectionne un match à venir.")
    st.stop()

start_date = match_day - timedelta(days=lookback_days)
with st.spinner("Récupération des historiques et vérification des données…"):
    try:
        comp_history = client.matches_by_competition(comp_code, start_date, match_day)
        home_raw = client.team_history(home_id, start_date, match_day)
        away_raw = client.team_history(away_id, start_date, match_day)
    except DataProviderError as exc:
        st.error(str(exc))
        st.stop()

home_hist = clean_history(home_raw, comp_code, home_id)
away_hist = clean_history(away_raw, comp_code, away_id)
baseline_matches = [
    m for m in comp_history
    if valid_finished_match(m)
]

st.subheader("Contrôle de qualité des données")
q1, q2, q3 = st.columns(3)
q1.metric("Matchs terminés du championnat", len(baseline_matches))
q2.metric(f"Historique {team_name(home)}", len(home_hist))
q3.metric(f"Historique {team_name(away)}", len(away_hist))

if len(home_hist) < MIN_TEAM_MATCHES or len(away_hist) < MIN_TEAM_MATCHES:
    st.error(
        "PRÉDICTION REFUSÉE : au moins 5 matchs terminés vérifiables par équipe sont requis."
    )
    st.stop()

today_for_weights = match_day
home_home = venue_stats(home_hist, home_id, "HOME", today_for_weights)
away_away = venue_stats(away_hist, away_id, "AWAY", today_for_weights)

v1, v2 = st.columns(2)
with v1:
    st.write(f"**{team_name(home)} — à domicile**")
    st.write(f"Matchs : {home_home['n']} | Buts marqués pondérés : {home_home['gf']} | Encaissés : {home_home['ga']}")
with v2:
    st.write(f"**{team_name(away)} — à l'extérieur**")
    st.write(f"Matchs : {away_away['n']} | Buts marqués pondérés : {away_away['gf']} | Encaissés : {away_away['ga']}")

if home_home["n"] < MIN_VENUE_MATCHES or away_away["n"] < MIN_VENUE_MATCHES:
    st.error(
        "PRÉDICTION REFUSÉE : moins de 3 matchs vérifiables dans la configuration domicile/extérieur requise."
    )
    st.stop()

try:
    baseline = league_baseline(baseline_matches, today_for_weights)
    lam_h, lam_a = estimate_lambdas(home_home, away_away, baseline)
except ValueError as exc:
    st.error(f"PRÉDICTION REFUSÉE : {exc}")
    st.stop()

matrix = score_matrix(lam_h, lam_a)
markets = market_probabilities(matrix)
mc = monte_carlo(lam_h, lam_a)

st.subheader("Estimation des buts")
x1, x2, x3 = st.columns(3)
x1.metric(f"Buts attendus — {team_name(home)}", f"{lam_h:.2f}")
x2.metric(f"Buts attendus — {team_name(away)}", f"{lam_a:.2f}")
x3.metric("Total attendu", f"{lam_h + lam_a:.2f}")

st.caption(
    "Les buts attendus sont issus des moyennes domicile/extérieur pondérées et "
    "de la moyenne du championnat. Ils ne sont pas des xG fournis par un fournisseur."
)

st.subheader("Marchés calculables par le modèle")
prob_rows = [
    ("Victoire domicile (1)", markets["1"]),
    ("Match nul (X)", markets["X"]),
    ("Victoire extérieur (2)", markets["2"]),
    ("BTTS — Oui", markets["BTTS Oui"]),
    ("BTTS — Non", markets["BTTS Non"]),
    ("Over 1.5", markets["Over 1.5"]),
    ("Under 1.5", markets["Under 1.5"]),
    ("Over 2.5", markets["Over 2.5"]),
    ("Under 2.5", markets["Under 2.5"]),
    ("Over 3.5", markets["Over 3.5"]),
    ("Under 3.5", markets["Under 3.5"]),
]
prob_df = pd.DataFrame(
    [{"Marché": name, "Probabilité modèle": percent(p)} for name, p in prob_rows]
)
st.dataframe(prob_df, use_container_width=True, hide_index=True)

st.subheader("Scores exacts les plus probables")
score_df = pd.DataFrame(
    [{"Score": f"{h}-{a}", "Probabilité modèle": percent(p)}
     for p, h, a in markets["top_scores"]]
)
st.dataframe(score_df, use_container_width=True, hide_index=True)

st.subheader("Mi-temps / fin de match")
htft = htft_distribution(home_hist, away_hist, home_id, away_id, today_for_weights)
if htft is None:
    st.warning(
        "HT/FT non calculé : au moins 3 matchs avec scores HT et FT vérifiables "
        "sont requis pour chaque équipe dans son lieu correspondant."
    )
else:
    htft_df = pd.DataFrame([
        {"Combinaison HT/FT": k, "Probabilité modèle": percent(v)}
        for k, v in sorted(htft["probabilities"].items(),
                           key=lambda item: item[1], reverse=True)
    ])
    st.dataframe(htft_df, use_container_width=True, hide_index=True)
    st.caption(
        "Modèle HT/2e période : Poisson indépendant appliqué aux buts observés "
        "dans chaque période. Échantillons : " + str(htft["samples"])
    )

st.subheader("Marchés non publiés : données insuffisantes")
unavailable = [
    ("Corners Over/Under",
     "Le flux football-data.org utilisé ici ne fournit pas les statistiques de corners."),
    ("xG / xGA",
     "Non fournis par cette source dans les données exploitées. Les buts réels ne sont pas renommés xG."),
    ("Blessures / suspensions / compositions",
     "Non disponibles dans ce flux. Aucun joueur n'est déclaré absent ou titulaire sans source dédiée."),
    ("Cotes 1xBet et valeur du pari",
     "Aucune cote de ton compte 1xBet n'est accessible via cette clé. Saisis une cote vérifiée pour une comparaison distincte."),
]
for title, detail in unavailable:
    with st.expander(title):
        st.warning(detail)

st.subheader("Contrôle Monte-Carlo")
st.write(
    f"50 000 simulations dérivées des mêmes paramètres Poisson : "
    f"1 = {percent(mc['home_win'])}, X = {percent(mc['draw'])}, "
    f"2 = {percent(mc['away_win'])}, BTTS = {percent(mc['btts'])}, "
    f"Over 2.5 = {percent(mc['over25'])}."
)
st.caption(
    "Monte-Carlo vérifie le comportement numérique du modèle ; ce n'est pas une source "
    "indépendante et cela n'améliore pas la qualité des données."
)

st.subheader("État des modèles complémentaires")
model_status = pd.DataFrame([
    {"Modèle": "Poisson", "État": "Actif", "Raison": "Paramètres calculés à partir des scores vérifiés."},
    {"Modèle": "HT/FT", "État": "Conditionnel", "Raison": "Calculé seulement si les scores HT et FT sont assez nombreux."},
    {"Modèle": "Monte-Carlo", "État": "Actif", "Raison": "Simulation des paramètres Poisson."},
    {"Modèle": "Dixon-Coles", "État": "Désactivé", "Raison": "Le paramètre de correction doit être calibré sur un historique suffisant."},
    {"Modèle": "Régression logistique", "État": "Désactivé", "Raison": "Nécessite un jeu d'entraînement et une validation hors échantillon."},
    {"Modèle": "XGBoost", "État": "Désactivé", "Raison": "Nécessite des variables fiables, assez d'observations et une validation temporelle."},
    {"Modèle": "Calibration", "État": "Non disponible", "Raison": "Aucun historique indépendant de prédictions BetScope n'a encore été fourni."},
])
st.dataframe(model_status, use_container_width=True, hide_index=True)

st.subheader("Cotes : comparaison facultative")
st.caption("Saisis uniquement les cotes que tu vois réellement dans ton compte bookmaker.")
odds_cols = st.columns(3)
odd1 = odds_cols[0].number_input("Cote 1", min_value=0.0, value=0.0, step=0.01)
oddx = odds_cols[1].number_input("Cote X", min_value=0.0, value=0.0, step=0.01)
odd2 = odds_cols[2].number_input("Cote 2", min_value=0.0, value=0.0, step=0.01)

if odd1 > 1 and oddx > 1 and odd2 > 1:
    raw = np.array([1/odd1, 1/oddx, 1/odd2], dtype=float)
    implied = raw / raw.sum()  # retrait proportionnel de la marge
    odds_df = pd.DataFrame([
        {"Issue": "1", "Probabilité modèle": percent(markets["1"]),
         "Probabilité cote sans marge": percent(float(implied[0])),
         "Écart modèle - marché (points)": round(100*(markets["1"]-implied[0]), 1)},
        {"Issue": "X", "Probabilité modèle": percent(markets["X"]),
         "Probabilité cote sans marge": percent(float(implied[1])),
         "Écart modèle - marché (points)": round(100*(markets["X"]-implied[1]), 1)},
        {"Issue": "2", "Probabilité modèle": percent(markets["2"]),
         "Probabilité cote sans marge": percent(float(implied[2])),
         "Écart modèle - marché (points)": round(100*(markets["2"]-implied[2]), 1)},
    ])
    st.dataframe(odds_df, use_container_width=True, hide_index=True)
else:
    st.info("Comparaison des cotes en attente : renseigne les trois cotes 1X2 réelles.")

# Export transparent des résultats et des données d'audit
audit = {
    "match": selected_match_label,
    "competition": comp_code,
    "date": match_day.isoformat(),
    "source": "football-data.org API v4",
    "history_days": lookback_days,
    "home_history_count": len(home_hist),
    "away_history_count": len(away_hist),
    "league_finished_count": len(baseline_matches),
    "home_venue_sample": home_home["n"],
    "away_venue_sample": away_away["n"],
    "lambda_home": lam_h,
    "lambda_away": lam_a,
    "probabilities": {k: v for k, v in markets.items() if k != "top_scores"},
    "top_scores": [{"score": f"{h}-{a}", "probability": p}
                   for p, h, a in markets["top_scores"]],
    "limitations": [
        "xG/xGA non fournis",
        "corners non fournis",
        "blessures et compositions non fournies",
        "HT/FT non publié faute de modèle conjoint validé",
        "Monte-Carlo utilise les mêmes paramètres que Poisson",
    ],
}
st.download_button(
    "Télécharger le rapport JSON",
    data=pd.Series(audit).to_json(force_ascii=False, indent=2),
    file_name="betscope_v3_rapport.json",
    mime="application/json",
)

st.divider()
st.caption(
    "BetScope Pro V3 — outil d'analyse statistique, pas une garantie de gain. "
    "Une probabilité de modèle n'est pas un taux de réussite assuré. "
    "Ne mise que ce que tu peux te permettre de perdre."
)
