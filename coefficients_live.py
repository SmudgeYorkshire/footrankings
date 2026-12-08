"""
Live UEFA country-coefficient computation logic, shared by coefficients.py
(the Coefficients page) and country_ranking_simulator.py (the predicted
final ranking, built on top of these real, already-known numbers).

Split out from coefficients.py so this reusable logic can be imported
without pulling in that file's top-level page-rendering code (st.markdown/
st.dataframe calls and live API fetches that run immediately on import) --
see coefficients.py's own module docstring for the full UEFA Annex D
methodology this implements.
"""

import math
import os
import re
import unicodedata

import streamlit as st
import pandas as pd
from pathlib import Path

from config import LEAGUES, EUROPEAN_COMPETITIONS, CURRENT_EURO_SEASON
from api_football_fetcher import ApiFootballClient
from simulator import exact_position_bounds
from coefficients_baseline import (
    COUNTRY_BASELINE, COUNTRY_NAME_FIXUP, CLUB_COUNTRY_OVERRIDE,
)
from club_coefficients_baseline import CLUB_BASELINE, CLUB_BASELINE_ALIASES
from club_coefficients import CLUB_ALIASES
from qualifying_bracket import CONFIRMED_LEAGUE_PHASE

# D.5(b) floor — the worst possible league-phase-ranking bonus (rank 36),
# guaranteed to every club that secures a League Phase spot regardless of
# how the phase itself goes. Only non-zero for the Champions League.
_SECURED_LP_FLOOR = {"Champions League": 6.0, "Europa League": 0.0, "Conference League": 0.0}

_API_KEY = os.getenv("API_FOOTBALL_KEY", "")
_SEASON = CURRENT_EURO_SEASON  # config.py's one shared value -- see its own comment

# Exact strRound text that counts at the halved qualifying rate (D.3).
# Everything else that's a real match round (League Stage onward, incl. the
# Round-of-16 knockout play-off round) counts at full rate. The Play-off
# round's own name isn't consistent across competitions -- Champions/Europa
# League use "Play-offs", Conference League uses "Playoff round" -- so both
# spellings need to be in this set, or Conference League Play-off matches
# silently fall through to the full (non-qualifying) rate and get double
# -counted.
_PLAYOFF_ROUND_NAMES = frozenset({"Play-offs", "Playoff round"})
_QUALIFYING_ROUNDS = {
    "1st Qualifying Round", "2nd Qualifying Round", "3rd Qualifying Round",
} | _PLAYOFF_ROUND_NAMES
_QUAL_POINTS = (1.0, 0.5)   # (win, draw)
_FULL_POINTS = (2.0, 1.0)

# D.5(a): bonus points per knockout stage reached, by competition.
_BONUS_PER_STAGE = {"Champions League": 1.5, "Europa League": 1.0, "Conference League": 0.5}

# D.4.1a/D.4.2a/D.4.3a -- confirmed 2026-12-01 against UEFA's own official
# explainer (uefa.com/nationalassociations/uefarankings/club/about/), after
# kassiesa.net showed a materially different number for several clubs than
# this site's own per-leg sum: a club ELIMINATED in qualifying/play-offs
# (i.e. one that never reaches ANY competition's League Phase this season)
# does NOT get its individual qualifying legs' win/draw/loss points summed
# at all -- it gets a single FLAT award based on the DEEPEST round it
# reached, regardless of which competition's bracket that round was
# nominally under (a club cascading Champions League -> Europa League ->
# Conference League qualifying is still one continuous journey for this
# purpose). Verified against 3 real clubs: Shamrock Rovers (eliminated in
# a play-off round, after cascading through 2 competitions -- 2.500, not
# the 3.500 summing every leg gave), Ararat-Armenia and Levski Sofia (both
# reached a League Phase after cascading -- see _LEAGUE_PHASE_GUARANTEED_
# MIN below for why their qualifying points don't matter at all once that
# happens).
_ELIMINATION_AWARD_ROUND_DEPTH = {
    "1st Qualifying Round": 1, "2nd Qualifying Round": 2, "3rd Qualifying Round": 3,
}  # the Play-off round (either spelling) is depth 4 -- see _round_depth
_ELIMINATION_AWARD_BY_DEPTH = {1: 1.0, 2: 1.5, 3: 2.0, 4: 2.5}

# D.4.2c/D.4.3c -- a club that DOES reach a League Phase (in its original
# competition or a lower one after cascading) has ALL its qualifying/
# play-off points discarded entirely -- not even the flat award above,
# nothing -- replaced by its real League Phase match points, floored at a
# guaranteed minimum specific to each competition. Explicitly NOT applied
# to the Champions League (no guaranteed minimum exists there) and
# explicitly NOT part of the association/country coefficient calculation
# (confirmed on the same UEFA page) -- club-level only.
_LEAGUE_PHASE_GUARANTEED_MIN = {"Champions League": 0.0, "Europa League": 3.0, "Conference League": 2.5}


def _round_depth(round_str: str) -> int | None:
    """1-4 for a qualifying/play-off round (see _ELIMINATION_AWARD_BY_
    DEPTH), None for anything else (League Stage, knockout rounds, or an
    unrecognized label)."""
    if round_str in _ELIMINATION_AWARD_ROUND_DEPTH:
        return _ELIMINATION_AWARD_ROUND_DEPTH[round_str]
    if round_str in _PLAYOFF_ROUND_NAMES:
        return 4
    return None


def _club_league_phase_comp(key: str) -> dict[str, str]:
    """{club: comp_name} for whichever ONE of the 3 competitions a club
    has reached the League Phase in this season (has a League Stage
    round fixture, played or still scheduled -- reaching the League
    Phase publishes its full fixture list immediately, so this is known
    well before any of those games are actually played)."""
    result: dict[str, str] = {}
    for comp_name in EUROPEAN_COMPETITIONS:
        played, remaining = _fetch_comp_fixtures(comp_name, key)
        for f in played + remaining:
            if _is_league_stage(f.get("strRound", "")):
                for side in ("strHomeTeam", "strAwayTeam"):
                    t = f.get(side)
                    if t:
                        result.setdefault(t, comp_name)
    return result


def _deepest_elimination_round(key: str) -> dict[str, int]:
    """{club: depth (1-4)} for every club whose LAST fully-decided
    qualifying/play-off tie this season (across all 3 competitions, since
    a club cascading down competitions is still the same continuous
    qualifying journey for this purpose) ended in defeat -- i.e.
    genuinely eliminated, not merely awaiting its next tie. A club that
    WON its deepest completed tie (whether its next one hasn't been
    decided yet, or it went on to reach a League Phase) is deliberately
    NOT included here -- see _club_league_phase_comp for that case, and
    "still awaiting its next tie" correctly contributes nothing yet
    either way (nothing in UEFA's own rules is final until an outcome
    is)."""
    deepest: dict[str, tuple[int, bool]] = {}  # club -> (depth, lost_it)
    for comp_name in EUROPEAN_COMPETITIONS:
        played, remaining = _fetch_comp_fixtures(comp_name, key)
        played_ids = {f.get("idEvent") for f in played}
        by_round: dict[int, list[dict]] = {}
        for f in played + remaining:
            depth = _round_depth(f.get("strRound", ""))
            if depth is not None:
                by_round.setdefault(depth, []).append(f)
        for depth, fixtures in by_round.items():
            for legs in _group_ties(fixtures):
                winner, loser = _tie_result(legs, played_ids)
                if winner is None:
                    continue
                for club, lost in ((winner, False), (loser, True)):
                    if not club:
                        continue
                    prev = deepest.get(club)
                    if prev is None or depth >= prev[0]:
                        deepest[club] = (depth, lost)
    return {club: depth for club, (depth, lost) in deepest.items() if lost}

# UEFA Article 18.01's real League Phase tiebreak order (no head-to-head --
# confirmed live 2026-11-25 against documents.uefa.com). Must stay in sync
# with european.py's own _LEAGUE_PHASE_TIEBREAKERS -- duplicated rather than
# imported since european.py is a Streamlit page script that fetches live
# data and renders UI at import time (same reason this module exists
# separately from coefficients.py in the first place, see module docstring).
_EUROPEAN_TIEBREAKERS = ["gd", "gf", "away_gf", "wins", "away_wins"]


@st.cache_data(ttl=86_400, show_spinner=False)
def _load_club_country_map() -> dict[str, str]:
    """{club or alias name: country}, sourced from every domestic league's ratings CSV.

    A handful of names are used by clubs in two different countries (e.g.
    "Arsenal" is both the English club and a Belarusian one) — silently
    letting whichever league happened to load last win would misattribute
    points. Any name that maps to more than one country is dropped from the
    auto-built map entirely rather than guessed at; known, currently-relevant
    collisions are resolved explicitly via CLUB_COUNTRY_OVERRIDE instead.
    """
    name_countries: dict[str, set[str]] = {}
    for cfg in LEAGUES.values():
        country = COUNTRY_NAME_FIXUP.get(cfg.get("country", ""), cfg.get("country", ""))
        csv_path = Path("ratings") / f"{cfg.get('tsdb_id', cfg['id'])}.csv"
        if not csv_path.exists():
            continue
        df = pd.read_csv(csv_path, dtype=str)
        if "team" not in df.columns:
            continue
        for _, row in df.iterrows():
            for col in ("team", "alias"):
                name = str(row.get(col, "")).strip()
                if name and name.lower() != "nan":
                    name_countries.setdefault(name, set()).add(country)

    mapping = {name: next(iter(countries)) for name, countries in name_countries.items()
               if len(countries) == 1}
    mapping.update(CLUB_COUNTRY_OVERRIDE)
    return mapping


@st.cache_data(ttl=60, show_spinner=False)
def _fetch_comp_fixtures(comp_name: str, key: str):
    cid = EUROPEAN_COMPETITIONS[comp_name]["id"]
    client = ApiFootballClient(api_key=key)
    return client.get_fixtures(cid, _SEASON)


def _round_points(round_str: str) -> tuple[float, float]:
    return _QUAL_POINTS if round_str in _QUALIFYING_ROUNDS else _FULL_POINTS


def _group_ties(fixtures: list[dict]) -> list[list[dict]]:
    tie_map: dict[frozenset, list[dict]] = {}
    for f in fixtures:
        key = frozenset({f.get("strHomeTeam", ""), f.get("strAwayTeam", "")})
        tie_map.setdefault(key, []).append(f)
    return [sorted(legs, key=lambda x: x.get("dateEvent", "")) for legs in tie_map.values()]


def _tie_result(legs: list[dict], played_ids: set) -> tuple[str | None, str | None]:
    """(winner, loser) once a tie (1 or 2 legs) is decided, else (None, None).
    D.7: penalty shootouts don't count for POINTS (a shootout-decided leg
    still scores as a draw), but they do decide who advances — so an
    aggregate tie falls back to the deciding leg's penalty score, which
    API-Football reports separately from the goal score."""
    legs = sorted(legs, key=lambda x: x.get("dateEvent", ""))
    leg1 = legs[0]
    leg2 = legs[1] if len(legs) > 1 else None
    t1, t2 = leg1.get("strHomeTeam", ""), leg1.get("strAwayTeam", "")
    l1_played = leg1.get("idEvent") in played_ids
    l2_played = leg2 is not None and leg2.get("idEvent") in played_ids

    def _pens(leg, home_team, away_team):
        ph, pa = leg.get("intPenaltyHome"), leg.get("intPenaltyAway")
        if ph is None or pa is None:
            return None, None
        return (home_team, away_team) if ph > pa else (away_team, home_team)

    if leg2 is not None and l1_played and l2_played:
        agg1 = int(leg1.get("intHomeScore") or 0) + int(leg2.get("intAwayScore") or 0)
        agg2 = int(leg1.get("intAwayScore") or 0) + int(leg2.get("intHomeScore") or 0)
        if agg1 > agg2: return t1, t2
        if agg2 > agg1: return t2, t1
        winner, loser = _pens(leg2, t2, t1)  # leg2: t2 home, t1 away
        return (winner, loser) if winner else (None, None)
    if leg2 is None and l1_played:
        h, a = int(leg1.get("intHomeScore") or 0), int(leg1.get("intAwayScore") or 0)
        if h > a: return t1, t2
        if a > h: return t2, t1
        winner, loser = _pens(leg1, t1, t2)
        return (winner, loser) if winner else (None, None)
    return None, None


def _is_league_stage(round_str: str) -> bool:
    s = round_str.lower()
    return "league stage" in s or "league phase" in s


def _classify_knockout_round(round_str: str) -> str | None:
    """R16 / QF / SF / FINAL / KPO (the Round-of-16 knockout play-off round
    among 9th-24th), or None if this isn't a knockout-stage round at all."""
    s = round_str.strip().lower()
    if "quarter" in s:
        return "QF"
    if "semi" in s:
        return "SF"
    if s == "final":
        return "FINAL"
    if "round of 16" in s:
        return "R16"
    if "knockout" in s and "play" in s:
        return "KPO"
    return None


def _league_phase_table(lp_played: list[dict], lp_remaining: list[dict] = ()) -> dict[str, dict]:
    """{club: {strTeam, intPoints, intGoalDifference, intGoalsFor}} --
    exact_position_bounds-ready shape, built from played League Stage
    fixtures (lp_remaining is only consulted to seed a zero row for a
    club that's been drawn into the League Phase but hasn't played a
    fixture yet). Shared by _final_league_phase_standings (the fully-
    concluded case) and _live_league_phase_bounds (the in-progress one)
    so the accumulation logic -- and its tiebreak-relevant GD/GF fields
    -- only lives in one place."""
    teams: dict[str, dict] = {}

    def _ensure(t: str) -> None:
        teams.setdefault(t, {"strTeam": t, "intPoints": 0, "intGoalDifference": 0, "intGoalsFor": 0})

    for f in lp_remaining:
        _ensure(f.get("strHomeTeam", ""))
        _ensure(f.get("strAwayTeam", ""))
    for f in lp_played:
        home, away = f.get("strHomeTeam", ""), f.get("strAwayTeam", "")
        hs, aws = int(f.get("intHomeScore") or 0), int(f.get("intAwayScore") or 0)
        _ensure(home)
        _ensure(away)
        teams[home]["intGoalsFor"] += hs
        teams[home]["intGoalDifference"] += hs - aws
        teams[away]["intGoalsFor"] += aws
        teams[away]["intGoalDifference"] += aws - hs
        if hs > aws:
            teams[home]["intPoints"] += 3
        elif aws > hs:
            teams[away]["intPoints"] += 3
        else:
            teams[home]["intPoints"] += 1
            teams[away]["intPoints"] += 1
    return teams


@st.cache_data(ttl=60, show_spinner=False)
def _final_league_phase_standings(comp_name: str, key: str) -> list[dict] | None:
    """Full 36-club League Stage table, sorted points/GD/GF. Returns None
    until every League Stage match has been played — the ranking bonus
    (D.5b) is only meaningful once the phase is actually complete."""
    played, remaining = _fetch_comp_fixtures(comp_name, key)
    lp_played = [f for f in played if _is_league_stage(f.get("strRound", ""))]
    lp_remaining = [f for f in remaining if _is_league_stage(f.get("strRound", ""))]
    if not lp_played or lp_remaining:
        return None

    table = _league_phase_table(lp_played)
    return sorted(
        (
            {"club": t["strTeam"], "pts": t["intPoints"], "gd": t["intGoalDifference"], "gf": t["intGoalsFor"]}
            for t in table.values()
        ),
        key=lambda r: (-r["pts"], -r["gd"], -r["gf"]),
    )


def _league_phase_bounds_from_fixtures(
    comp_name: str, lp_played: list[dict], lp_remaining: list[dict],
) -> dict[str, tuple[int, int]] | None:
    """Raw (uncached) exact_position_bounds computation for a GIVEN
    played/remaining split of a competition's League Stage fixtures --
    not necessarily today's real one. Shared by _live_league_phase_
    bounds (today's real split) and _bonus_added_this_week (an earlier
    snapshot with this week's own results reverted back to "remaining",
    to see how much a club's bonus moved from this week's results
    specifically). With lp_remaining empty this converges to the exact
    final rank (zero uncertainty left), so it also works unmodified for
    an already-fully-concluded League Phase -- no special-casing needed
    for that split either."""
    if not lp_played and not lp_remaining:
        return None
    standings = list(_league_phase_table(lp_played, lp_remaining).values())
    return exact_position_bounds(standings, lp_remaining, lp_played, _EUROPEAN_TIEBREAKERS)


@st.cache_data(ttl=60, show_spinner=False)
def _live_league_phase_bounds(comp_name: str, key: str) -> dict[str, tuple[int, int]] | None:
    """{club: (best, worst)} via the same exact_position_bounds engine as
    european.py's own Current Standings Best/Worst columns -- None if
    this competition's League Phase either hasn't published a fixture
    list yet, or has already fully concluded (in which case the real
    final rank from _final_league_phase_standings should be used
    directly instead; this function explicitly defers to it).

    This is what lets a club's credited D.5 bonus tighten PROGRESSIVELY
    as its mathematically-guaranteed range narrows over the season,
    rather than jumping straight from a flat "just made the League
    Phase" floor to the real value only once the entire 36-club phase
    has finished for everyone (the gap the user caught live 2026-11-25,
    reporting Real Madrid getting no bonus credit update despite a
    result that narrowed their range -- see _compute_secured_league_
    phase_bonus and _compute_round_reached_bonus, which both consume
    this)."""
    if _final_league_phase_standings(comp_name, key):
        return None
    played, remaining = _fetch_comp_fixtures(comp_name, key)
    lp_played = [f for f in played if _is_league_stage(f.get("strRound", ""))]
    lp_remaining = [f for f in remaining if _is_league_stage(f.get("strRound", ""))]
    return _league_phase_bounds_from_fixtures(comp_name, lp_played, lp_remaining)


def _combined_live_bonus(comp_name: str, bounds: dict[str, tuple[int, int]] | None) -> dict[str, float]:
    """D.5(a) top-8 + D.5(b) ranking bonus per club, from an already-
    computed bounds dict (whichever snapshot it came from -- today's
    real one, or a past/hypothetical one)."""
    if not bounds:
        return {}
    per_stage = _BONUS_PER_STAGE[comp_name]
    out: dict[str, float] = {}
    for club, (_best, worst) in bounds.items():
        out[club] = _league_phase_bonus(worst, comp_name)
        if worst <= 8:
            out[club] += per_stage
    return out


@st.cache_data(ttl=60, show_spinner=False)
def _bonus_added_this_week(key: str, week_start: str) -> dict[str, float]:
    """{club: D.5(a)+D.5(b) bonus points GAINED this week} -- the delta
    between each club's live combined bonus now and what it would have
    been with this week's own League Stage results reverted back to
    "remaining" (so purely a measure of what THIS week's results, taken
    together, locked in). Needed because these two bonus types don't
    attach to one single deciding fixture the way a Play-off/knockout
    tie's bonus does (see _tie_bonus_this_week, which covers those,
    scoped to rounds OUTSIDE the League Stage so there's no overlap
    with this) -- a club's guaranteed range can tighten from the
    COMBINED effect of a whole week's League Stage results, not just
    one of them, so there's no single row to credit it against.

    Purely additive context for the "This Week" tab's own display --
    does NOT feed the season-long total (that's _compute_secured_
    league_phase_bonus/_compute_round_reached_bonus's job, already live
    every day of the season, not just this week's slice of it)."""
    bonus: dict[str, float] = {}
    for comp_name in EUROPEAN_COMPETITIONS:
        played, remaining = _fetch_comp_fixtures(comp_name, key)
        lp_played = [f for f in played if _is_league_stage(f.get("strRound", ""))]
        lp_remaining = [f for f in remaining if _is_league_stage(f.get("strRound", ""))]
        if not lp_played and not lp_remaining:
            continue

        before_played = [f for f in lp_played if f.get("dateEvent", "") < week_start]
        reverted = [f for f in lp_played if f.get("dateEvent", "") >= week_start]
        before_remaining = lp_remaining + reverted

        after = _combined_live_bonus(
            comp_name, _league_phase_bounds_from_fixtures(comp_name, lp_played, lp_remaining))
        before = _combined_live_bonus(
            comp_name, _league_phase_bounds_from_fixtures(comp_name, before_played, before_remaining))

        for club, amount in after.items():
            delta = amount - before.get(club, 0.0)
            if delta > 1e-9:
                bonus[club] = bonus.get(club, 0.0) + delta
    return bonus


def _league_phase_bonus(rank: int, comp_name: str) -> float:
    """D.5(b): sliding-scale bonus by final League Phase rank."""
    if rank <= 0:
        return 0.0
    if comp_name == "Champions League":
        return 6.0 if rank > 25 else round(12.0 - 0.25 * (rank - 1), 3)
    if comp_name == "Europa League":
        return 0.0 if rank > 25 else round(6.0 - 0.25 * (rank - 1), 3)
    if comp_name == "Conference League":
        if rank > 25:
            return 0.0
        if rank <= 9:
            return round(4.0 - 0.25 * (rank - 1), 3)
        return round(2.0 - 0.125 * (rank - 9), 3)
    return 0.0


@st.cache_data(ttl=60, show_spinner=False)
def _compute_league_phase_bonus_points(key: str) -> dict[str, float]:
    """{club: bonus points} from D.5(b), for competitions whose League Phase
    has fully concluded."""
    bonus: dict[str, float] = {}
    for comp_name in EUROPEAN_COMPETITIONS:
        standings = _final_league_phase_standings(comp_name, key)
        if not standings:
            continue
        for i, row in enumerate(standings, start=1):
            bonus[row["club"]] = bonus.get(row["club"], 0.0) + _league_phase_bonus(i, comp_name)
    return bonus


@st.cache_data(ttl=60, show_spinner=False)
def _compute_secured_league_phase_bonus(key: str) -> dict[str, float]:
    """Every club already in a League Phase gets its mathematically-
    GUARANTEED-minimum D.5(b) bonus credited live, via each club's own
    Worst reachable rank from _live_league_phase_bounds (the same exact_
    position_bounds engine as european.py's own Best/Worst columns) --
    this TIGHTENS PROGRESSIVELY as results narrow a club's range over the
    season, not just once at "made the League Phase" (a flat floor) and
    again only once the whole phase concludes for every club. Caught live
    2026-11-25: the old version only ever credited the flat worst-of-36
    floor (6.000 for the Champions League, 0.000 -- i.e. nothing -- for
    the other two) the moment a club secured a spot at all, so a club
    that had mathematically clinched a much better bracket (say, a
    Champions League club locked into the top half, or ANY Europa/
    Conference League club at all, since their old floor was always
    zero) got no credit for it until the entire phase finished.

    Falls back to the old flat floor only for the brief pre-draw window
    where a club is confirmed into the League Phase but its fixture list
    doesn't exist yet to compute an exact bound from -- the previous
    confirmed-entrant/Play-off-winner logic, unchanged. Once a
    competition's League Phase actually concludes, _compute_league_
    phase_bonus_points takes over with the real final-rank value (always
    >= whatever this credited while still in progress, since Worst can
    only ever tighten toward the true result -- see exact_position_
    bounds' own docstring), so there's no double-counting."""
    bonus: dict[str, float] = {}
    for comp_name in EUROPEAN_COMPETITIONS:
        if _final_league_phase_standings(comp_name, key):
            continue  # real per-rank bonus already applies instead

        live_bounds = _live_league_phase_bounds(comp_name, key)
        if live_bounds is not None:
            for club, (_best, worst) in live_bounds.items():
                bonus[club] = _league_phase_bonus(worst, comp_name)
            continue

        floor = _SECURED_LP_FLOOR.get(comp_name, 0.0)
        if floor <= 0.0:
            continue  # nothing to credit pre-draw for Europa/Conference League anyway

        secured: set[str] = {club for club, _c, _f in CONFIRMED_LEAGUE_PHASE.get(comp_name, [])}
        played, remaining = _fetch_comp_fixtures(comp_name, key)
        played_ids = {f.get("idEvent") for f in played}
        po_fixtures = [f for f in played + remaining if f.get("strRound") in _PLAYOFF_ROUND_NAMES]
        for legs in _group_ties(po_fixtures):
            winner, _loser = _tie_result(legs, played_ids)
            if winner:
                secured.add(winner)

        for club in secured:
            bonus[club] = floor
    return bonus


@st.cache_data(ttl=60, show_spinner=False)
def _compute_round_reached_bonus(key: str) -> dict[str, float]:
    """{club: bonus points} from D.5(a) — reaching R16 (via League Phase
    top 8 or winning the knockout play-off round), QF, SF, or the Final.

    The KPO/R16/QF/SF tie-winner credits below were already live (a tie's
    winner is known the moment it's decided). The top-8-direct-to-R16
    credit used to be the odd one out, only ever applied once the WHOLE
    League Phase had finished for every club (_final_league_phase_
    standings) -- caught live 2026-11-25 alongside the same gap in D.5(b)
    (see _compute_secured_league_phase_bonus's own docstring). Now credits
    it early too, the moment a club's Worst reachable rank is provably
    <= 8 (via _live_league_phase_bounds -- it genuinely cannot drop out
    of a direct Round-of-16 spot anymore, regardless of how the rest of
    the League Phase plays out), mutually exclusive with the final-
    standings credit via the same "once the real answer exists, stop
    using the live one" guard _live_league_phase_bounds already applies."""
    bonus: dict[str, float] = {}

    def credit(club, amount):
        if club:
            bonus[club] = bonus.get(club, 0.0) + amount

    for comp_name, per_stage in _BONUS_PER_STAGE.items():
        played, remaining = _fetch_comp_fixtures(comp_name, key)
        played_ids = {f.get("idEvent") for f in played}
        rounds_map: dict[str, list] = {}
        for f in played + remaining:
            cls = _classify_knockout_round(f.get("strRound", ""))
            if cls:
                rounds_map.setdefault(cls, []).append(f)

        lp_standings = _final_league_phase_standings(comp_name, key)
        if lp_standings:
            for row in lp_standings[:8]:
                credit(row["club"], per_stage)              # reached R16 directly
        else:
            live_bounds = _live_league_phase_bounds(comp_name, key)
            if live_bounds:
                for club, (_best, worst) in live_bounds.items():
                    if worst <= 8:
                        credit(club, per_stage)              # mathematically locked into the top 8

        if "KPO" in rounds_map:
            for legs in _group_ties(rounds_map["KPO"]):
                winner, _ = _tie_result(legs, played_ids)
                credit(winner, per_stage)                    # reached R16 via play-off

        for stage in ("R16", "QF", "SF"):                    # winner reaches the NEXT stage
            for legs in _group_ties(rounds_map.get(stage, [])):
                winner, _ = _tie_result(legs, played_ids)
                credit(winner, per_stage)
    return bonus


def _club_league_phase_match_points(key: str) -> dict[str, float]:
    """Real League Phase match points per club (full rate, 2/1/0) --
    raw, not yet floored at the per-competition guaranteed minimum (see
    _LEAGUE_PHASE_GUARANTEED_MIN) and not cached on its own since both
    callers below already cache around it."""
    points: dict[str, float] = {}
    for comp_name in EUROPEAN_COMPETITIONS:
        played, _ = _fetch_comp_fixtures(comp_name, key)
        for f in played:
            if not _is_league_stage(f.get("strRound", "")):
                continue
            hs, aws = f.get("intHomeScore"), f.get("intAwayScore")
            if hs in (None, "") or aws in (None, ""):
                continue
            hs, aws = int(hs), int(aws)
            home, away = f.get("strHomeTeam", ""), f.get("strAwayTeam", "")
            if hs > aws:
                points[home] = points.get(home, 0.0) + 2.0
            elif aws > hs:
                points[away] = points.get(away, 0.0) + 2.0
            else:
                points[home] = points.get(home, 0.0) + 1.0
                points[away] = points.get(away, 0.0) + 1.0
    return points


@st.cache_data(ttl=60, show_spinner=False)
def _compute_live_club_points(key: str) -> dict[str, float]:
    """Total points earned by each CLUB this season — D.4 match points
    (per the rules below, NOT a plain sum of every fixture's own win/
    draw/loss) plus both D.5 bonus types. The per-club breakdown feeding
    both the country coefficient (aggregated below) and the Predicted
    Club Coefficients tab (coefficients.py).

    D.4 match points are NOT "every qualifying leg's own result, summed,
    at a halved rate" the way this function (and the country-level
    calculation) used to assume -- confirmed live 2026-12-01 against
    UEFA's own official explainer (uefa.com/nationalassociations/
    uefarankings/club/about/), after kassiesa.net showed materially
    different numbers for several clubs:

      - A club that reaches a League Phase this season (in its original
        competition or a lower one after cascading) has ALL its
        qualifying/play-off points discarded entirely (D.4.2c/D.4.3c)
        -- its match-point contribution is PURELY its real League Phase
        points, floored at that competition's guaranteed minimum (see
        _LEAGUE_PHASE_GUARANTEED_MIN).
      - A club that's eliminated in qualifying/play-offs WITHOUT ever
        reaching a League Phase gets a single FLAT award based on the
        deepest round it reached (_ELIMINATION_AWARD_BY_DEPTH), not a
        sum of its individual leg results.
      - A club still mid-tie (not yet eliminated, not yet in a League
        Phase) contributes nothing from qualifying yet -- nothing is
        final until an outcome is.

    This is CLUB-level only -- the association/country coefficient
    calculation has no such tables (confirmed on the same UEFA page: its
    own country explainer uses plain per-match points throughout, and
    explicitly excludes the guaranteed minimum), so country_ranking_
    simulator.real_points_from_played and this module's own country-
    level weekly/daily aggregations are correctly UNCHANGED."""
    points: dict[str, float] = {}

    def add(club, amount):
        if club:
            points[club] = points.get(club, 0.0) + amount

    league_phase_comp = _club_league_phase_comp(key)
    league_phase_raw = _club_league_phase_match_points(key)
    for club, comp_name in league_phase_comp.items():
        floor = _LEAGUE_PHASE_GUARANTEED_MIN.get(comp_name, 0.0)
        add(club, max(league_phase_raw.get(club, 0.0), floor))

    for club, depth in _deepest_elimination_round(key).items():
        if club in league_phase_comp:
            continue  # all qualifying/play-off points discarded once a League Phase is reached
        add(club, _ELIMINATION_AWARD_BY_DEPTH.get(depth, 0.0))

    for club, amount in _compute_round_reached_bonus(key).items():
        add(club, amount)
    for club, amount in _compute_league_phase_bonus_points(key).items():
        add(club, amount)
    for club, amount in _compute_secured_league_phase_bonus(key).items():
        add(club, amount)

    return points


@st.cache_data(ttl=60, show_spinner=False)
def _compute_pre_league_phase_club_points(key: str) -> dict[str, float]:
    """Real D.4 points a club has earned toward its season coefficient
    from being ELIMINATED in qualifying/play-offs (the flat award by
    deepest round reached -- see _compute_live_club_points' own
    docstring for the full story), for clubs that never reach a League
    Phase. 0.0 (i.e. absent) for a club that DOES reach a League Phase
    this season -- ALL its qualifying/play-off points are discarded once
    that happens, matching what predicted_additional's own full-season
    League-Phase simulation already accounts for -- additive, not
    overlapping, unlike using _compute_live_club_points's full total
    here would be."""
    league_phase_comp = _club_league_phase_comp(key)
    return {
        club: _ELIMINATION_AWARD_BY_DEPTH.get(depth, 0.0)
        for club, depth in _deepest_elimination_round(key).items()
        if club not in league_phase_comp
    }


@st.cache_data(ttl=60, show_spinner=False)
def club_five_year_current_points(key: str) -> dict[str, float]:
    """{canonical CLUB_BASELINE club name: real 5-year total RIGHT NOW} --
    22/23-25/26 (frozen baseline) + this season's own points already
    earned, with every live club name canonicalized first (see
    _canonical_club_name) so a club's real total isn't silently split
    across two mismatched spellings. The lighter-weight half of what
    predicted_club_coefficients() below computes -- no Monte Carlo
    projection, just the real standing, for callers that don't need
    the simulated rest-of-season part (e.g. club_coefficients_2027.
    get_coeff_2027, 2027/28 seeding)."""
    current_raw = _compute_live_club_points(key)
    current: dict[str, float] = {}
    for club, pts in current_raw.items():
        canon = _canonical_club_name(club)
        current[canon] = current.get(canon, 0.0) + pts
    return {
        club: sum(CLUB_BASELINE.get(club, {}).values()) + current.get(club, 0.0)
        for club in set(CLUB_BASELINE) | set(current)
    }


@st.cache_data(ttl=60, show_spinner=False)
def _compute_country_match_points(key: str) -> dict[str, float]:
    """Every club's plain per-match points this season (D.3: halved rate
    in qualifying/play-off rounds, full rate in the League Phase) —
    EVERY round summed directly, with no qualifying-discard and no
    guaranteed-minimum floor. Those two are genuine CLUB-only D.4 rules
    (see _compute_live_club_points' own docstring) — country/association-
    level coefficients have no such table at all, confirmed on the
    official UEFA country page (uefa.com/nationalassociations/
    uefarankings/country/about/): plain accumulated per-match points
    throughout, no exceptions.

    Added 2026-12-08 as a real regression fix: _compute_live_raw_points
    used to be a thin aggregation over _compute_live_club_points (the
    CLUB-level D.4 total) directly — that was fine before the D.4
    methodology rewrite (both levels used plain per-leg summing back
    then), but once club-level correctly started discarding a club's real
    qualifying points entirely once it reaches a League Phase (and
    flooring its League Phase total at a per-competition guaranteed
    minimum), the country aggregation silently inherited both club-only
    rules too. Confirmed live: Portugal's real total undercounted by
    exactly the qualifying-phase points Benfica and Braga had already
    earned before reaching their League Phases (discarded club-side,
    which is correct there, but wrongly carried through to the country
    total too, which should never discard them)."""
    points: dict[str, float] = {}

    def add(club, amount):
        if club:
            points[club] = points.get(club, 0.0) + amount

    for comp_name in EUROPEAN_COMPETITIONS:
        played, _ = _fetch_comp_fixtures(comp_name, key)
        for f in played:
            hs, aws = f.get("intHomeScore"), f.get("intAwayScore")
            if hs in (None, "") or aws in (None, ""):
                continue
            hs, aws = int(hs), int(aws)
            win_pts, draw_pts = _round_points(f.get("strRound", ""))
            home, away = f.get("strHomeTeam", ""), f.get("strAwayTeam", "")
            if hs > aws:
                add(home, win_pts)
            elif aws > hs:
                add(away, win_pts)
            else:
                add(home, draw_pts)
                add(away, draw_pts)
    return points


@st.cache_data(ttl=60, show_spinner=False)
def _compute_live_raw_points(key: str) -> dict[str, float]:
    """Total points earned by each country's clubs this season — match
    points (country-level rule: _compute_country_match_points, NOT the
    club-level D.4 total — see that function's own docstring) plus both
    bonus types (D.5 bonus genuinely applies identically at both club and
    country level, unlike D.4's qualifying-discard/guaranteed-minimum
    floor, which are club-only) — NOT yet divided by clubs entered."""
    club_country = _load_club_country_map()
    points: dict[str, float] = {}

    def add_all(per_club: dict[str, float]) -> None:
        for club, amount in per_club.items():
            country = club_country.get(club)
            if country:
                points[country] = points.get(country, 0.0) + amount

    add_all(_compute_country_match_points(key))
    add_all(_compute_round_reached_bonus(key))
    add_all(_compute_league_phase_bonus_points(key))
    add_all(_compute_secured_league_phase_bonus(key))
    return points


def _coefficients_from_raw(raw: dict[str, float]) -> dict[str, float]:
    """D.3: country coefficient = total points / clubs entered, truncated
    (not rounded) to 3 decimals."""
    result: dict[str, float] = {}
    for country, pts in raw.items():
        entered = COUNTRY_BASELINE.get(country, {}).get("clubs_entered", 0)
        if entered > 0:
            result[country] = math.floor(pts / entered * 1000 + 1e-9) / 1000
    return result


@st.cache_data(ttl=60, show_spinner=False)
def _compute_live_coefficients(key: str) -> dict[str, float]:
    return _coefficients_from_raw(_compute_live_raw_points(key))


@st.cache_data(ttl=60, show_spinner=False)
def _compute_todays_raw_points(key: str, today_str: str) -> dict[str, float]:
    """Match points only (no bonus events expected on a single day at this
    stage of the season) earned specifically on today_str — used to back out
    a "yesterday" snapshot for rank-change tracking without having to
    re-run every bonus calculation with a date filter."""
    club_country = _load_club_country_map()
    points: dict[str, float] = {}

    def add(club, amount):
        country = club_country.get(club)
        if country:
            points[country] = points.get(country, 0.0) + amount

    for comp_name in EUROPEAN_COMPETITIONS:
        played, _ = _fetch_comp_fixtures(comp_name, key)
        for f in played:
            if f.get("dateEvent", "") != today_str:
                continue
            hs, aws = f.get("intHomeScore"), f.get("intAwayScore")
            if hs in (None, "") or aws in (None, ""):
                continue
            hs, aws = int(hs), int(aws)
            win_pts, draw_pts = _round_points(f.get("strRound", ""))
            home, away = f.get("strHomeTeam", ""), f.get("strAwayTeam", "")
            if hs > aws:
                add(home, win_pts)
            elif aws > hs:
                add(away, win_pts)
            else:
                add(home, draw_pts)
                add(away, draw_pts)
    return points


@st.cache_data(ttl=60, show_spinner=False)
def _compute_ecl_eliminations(key: str) -> list[dict]:
    """Every Conference League club knocked out so far this season (aggregate
    loss, no further competition to drop into) — one entry per elimination,
    with the date of the decisive leg so callers can scope to a date range.

    Only the Qualifying/Play-off rounds and the genuine knockout rounds
    (R16/QF/SF/Final) are tie-elimination rounds -- losing one of those
    really does end the club's season. The League Phase is NOT: each
    matchday pairs a club with a different opponent, so _group_ties's own
    frozenset({home, away}) grouping (built for two-legged knockout ties)
    sees each individual League Phase match as its own one-off "tie" and
    _tie_result would happily call its loser eliminated -- confirmed live
    2026-11-05 as a real bug (several clubs mid-League-Phase, merely having
    lost one match, were wrongly shown as eliminated). League Phase
    survival is decided by the final table, not any single result, so it's
    excluded here entirely; this function only ever reports a TRUE knockout."""
    club_country = _load_club_country_map()
    played, remaining = _fetch_comp_fixtures("Conference League", key)
    played_ids = {f.get("idEvent") for f in played}
    rounds_map: dict[str, list] = {}
    for f in played + remaining:
        round_name = f.get("strRound", "")
        if _is_league_stage(round_name):
            continue
        rounds_map.setdefault(round_name, []).append(f)

    eliminations: list[dict] = []
    for round_name, fixtures in rounds_map.items():
        for legs in _group_ties(fixtures):
            _winner, loser = _tie_result(legs, played_ids)
            if loser:
                country = club_country.get(loser)
                if country:
                    eliminations.append({
                        "country": country, "club": loser, "round": round_name,
                        "date": legs[-1].get("dateEvent", ""),
                    })
    return eliminations


def _build_ranking_df(live_override: dict[str, float] | None = None) -> pd.DataFrame:
    from flags import flag_url as _flag_url
    live = live_override if live_override is not None else _compute_live_coefficients(_API_KEY)
    ecl_eliminations = _compute_ecl_eliminations(_API_KEY)
    ecl_out: dict[str, int] = {}
    for e in ecl_eliminations:
        ecl_out[e["country"]] = ecl_out.get(e["country"], 0) + 1
    rows = []
    all_countries = set(COUNTRY_BASELINE) | set(live)
    for country in all_countries:
        base = COUNTRY_BASELINE.get(country, {
            "22/23": 0.0, "23/24": 0.0, "24/25": 0.0, "25/26": 0.0,
            "clubs_entered": 0, "clubs_active": 0,
        })
        if base["clubs_entered"] == 0:
            # Suspended (no clubs entered this season, e.g. Russia) — UEFA
            # carries the last computed coefficient forward rather than
            # scoring 0, since there's nothing to divide by.
            current = base["25/26"]
        else:
            current = round(live.get(country, 0.0), 3)
        total = round(base["22/23"] + base["23/24"] + base["24/25"] + base["25/26"] + current, 3)
        # "clubs_entered" (fixed at season start) minus every Conference
        # League elimination this site has tracked live — not kassiesa's own
        # "clubs_active" baseline, which turned out to be stale for some
        # countries (e.g. showed Wales at 4/4 active weeks after 3 of its 4
        # clubs had already been eliminated).
        active = max(0, base["clubs_entered"] - ecl_out.get(country, 0))
        rows.append({
            "Flag": _flag_url(country),
            "Country": country,
            "22/23": base["22/23"], "23/24": base["23/24"],
            "24/25": base["24/25"], "25/26": base["25/26"],
            "26/27": current,
            "5-Year Total": total,
            "Clubs": f"{active}/{base['clubs_entered']}" if base["clubs_entered"] else "0",
            # D.8 tiebreak: most recent season in which coefficients differ
            "_sort": (total, current, base["25/26"], base["24/25"], base["23/24"], base["22/23"]),
        })
    df = pd.DataFrame(rows).sort_values("_sort", ascending=False).drop(columns=["_sort"]).reset_index(drop=True)
    df.insert(0, "Rank", df.index + 1)
    return df


@st.cache_data(ttl=3_600, show_spinner=False)
def country_floor_2027() -> dict[str, float]:
    """{country: 20% of its live 5-year total} -- Method 5's own floor
    rule (a club with no individual history, or whose own total falls
    below this, inherits this value instead). Derived straight from
    _build_ranking_df's own "5-Year Total" column, so it's never stale
    the way a frozen snapshot would be -- confirmed exact-match against
    kassiesa.net's own displayed country-floor column, 2026-11-14
    (England 21.537, Hungary 5.862, both to the decimal)."""
    df = _build_ranking_df()
    return {row["Country"]: round(row["5-Year Total"] * 0.20, 3) for _, row in df.iterrows()}


@st.cache_data(ttl=3_600, show_spinner=False)
def predicted_country_ranking() -> tuple[pd.DataFrame, list[str], list[dict], dict[str, str]]:
    """Raw (pred_table, warnings, simulated_club_points, club_country) from
    country_ranking_simulator.project_country_predicted_ranking -- the
    Monte Carlo projection of every association's rest-of-season across
    all three UEFA club competitions (n_sim=30_000, matching european.py's
    own League Stage Predictions and the sitewide domestic-league standard
    -- genuinely expensive: every remaining fixture, every association,
    but now via cached_league_phase_simulation's shared cache, so it's a
    one-time cost per real change, not per page view). The SINGLE shared,
    cached
    source for: coefficients.py's own "Predicted Final Ranking", "Predicted
    Race for an extra Champions League spot", and "Predicted Club
    Coefficients" tabs, european_2027_28.py's Permutation Info tab
    (_predicted_extra_cl_spot_race_top10), and eps_bonus_recipients() below.

    Confirmed as a real cause of slow page loads 2026-10-13: before this,
    THREE independent copies of this same expensive simulation existed --
    coefficients.py's own inline call had no caching at all (re-ran on
    every single page view/rerun), and european_2027_28.py's own
    @st.cache_data copy was keyed to a different function object than this
    module's, so visiting one page could never warm the cache for the
    other -- st.cache_data caches by the exact function called, not by
    what it computes, so two differently-named wrappers around the
    identical computation are two separate cache entries. One shared copy
    here means whichever of these pages is visited first warms it for all
    of them, and a reload within the hour costs nothing."""
    from club_coefficients import get_coeff
    from qualifying_projection import _project_league_phase_field, _resolve_field_ratings, _load_combined_ratings
    from country_ranking_simulator import project_country_predicted_ranking

    pred_ratings_df = _load_combined_ratings()
    return project_country_predicted_ranking(
        project_league_phase_field=_project_league_phase_field,
        resolve_field_ratings=_resolve_field_ratings,
        ratings_df=pred_ratings_df,
        get_coeff=get_coeff,
        api_key=_API_KEY,
        n_sim=30_000,
    )


def eps_bonus_recipients(n: int = 2) -> list[str]:
    """Top `n` countries by PROJECTED final-season coefficient -- the
    countries genuinely predicted to receive next season's European
    Performance Spot bonus Champions League place. Changed 2026-10-13 from
    an earlier version that used standings-so-far (today's actual points
    banked) after being told that's the wrong metric: a current-standings
    race can flip from week to week purely from fixture scheduling (who's
    played more games so far), not real strength, while the predicted-
    final-standings race is the one that actually decides the award, and
    the one that's actually been showing England+Germany, not whichever
    pair happens to be ahead on games-played mid-week.

    Still used by coefficients.py's own "Race for an extra Champions
    League spot" tabs and european_2027_28.py's Permutation Info tab, to
    show who's CURRENTLY leading the race -- but no longer auto-applied to
    football_rankings.py's Status column (removed 2026-10-19): the
    2027/28 access list's default doesn't assume an EPS bonus for anyone,
    so that belongs in access_list_permutations_2027_28.py as an explicit
    permutation instead, same as any other access-list change."""
    pred_table, _warnings, _club_points, _club_country = predicted_country_ranking()
    eligible = pred_table[(pred_table["clubs"] > 0) & pred_table["season_mean_rank"].notna()]
    return eligible.sort_values("mean_season_coeff", ascending=False).index[:n].tolist()


# club_coefficients.CLUB_ALIASES (built for a smaller, different purpose --
# cup-tiebreaker lookups) doesn't cover every club this site has ever seen
# in a European fixture; club_coefficients_baseline.CLUB_BASELINE_ALIASES
# fills in the ones it misses where the difference is a genuine spelling/
# translation variant (e.g. "FK Crvena Zvezda" vs "Red Star Belgrade").
# Anything neither dict covers falls through to a normalized match here --
# diacritics and common club-name tokens (FC/SC/NK/etc., and the Nordic
# ø/æ/å letters NFKD doesn't decompose on its own) stripped, then compared
# as a sorted token set so word reordering doesn't matter either. Confirmed
# live 2026-11-09 against every club with a real current-season fixture:
# 224/225 resolved this way, the one miss (Rīgas FS) genuinely has no
# 22/23-25/26 European history to find.
_BASELINE_SUFFIX_TOKENS = {
    "fc", "cf", "afc", "sc", "ac", "cd", "ud", "sd", "ca", "sk", "fk", "bk", "if", "aif", "ik", "se",
    "nk", "hnk", "ks", "ss", "us", "as", "rc", "ff", "vsc", "kv", "fa", "fs", "ta", "1907", "1999",
    "03", "1923", "1948", "il", "osc", "agf", "msk", "dac",
}
_BASELINE_EXTRA_CHARS = {"ø": "o", "Ø": "o", "æ": "ae", "Æ": "ae", "å": "a", "Å": "a", "ı": "i", "ğ": "g", "ş": "s"}


def _normalize_for_baseline(name: str) -> str:
    name = "".join(_BASELINE_EXTRA_CHARS.get(c, c) for c in name)
    name = unicodedata.normalize("NFKD", name)
    name = "".join(c for c in name if not unicodedata.combining(c))
    name = name.lower()
    name = re.sub(r"[^a-z0-9]+", " ", name)
    tokens = [t for t in name.split() if t not in _BASELINE_SUFFIX_TOKENS]
    return " ".join(sorted(tokens))


_NORMALIZED_BASELINE_INDEX: dict[str, list[str]] = {}
for _name in CLUB_BASELINE:
    _NORMALIZED_BASELINE_INDEX.setdefault(_normalize_for_baseline(_name), []).append(_name)


def _canonical_club_name(club: str) -> str:
    """Resolves `club` to its CLUB_BASELINE key, or returns it unchanged if
    no match is found anywhere (a club genuinely new to Europe this season
    has no prior history to resolve against). Tiered resolution, cheapest/
    most-certain first; see the module-level comment above
    _normalize_for_baseline for why a single shared normalizer still isn't
    enough on its own.

    Also doubles as this module's own club-name DEDUP key: _compute_live_
    club_points and predicted_country_ranking's simulation pull team names
    from different underlying sources that don't always agree on a given
    club's exact spelling (confirmed live 2026-11-09: "Bayern Munich" vs
    "Bayern München" split one real club's points across two separate
    rows, silently undercounting both -- a pre-existing bug, not
    introduced here, just made obvious by this function's own 5-year
    context making the split rows' mismatched totals impossible to miss).
    predicted_club_coefficients() below canonicalizes every club name
    through this same function before merging, so the exact spelling a
    club happened to arrive under no longer matters."""
    if club in CLUB_BASELINE:
        return club
    alias = CLUB_BASELINE_ALIASES.get(club) or CLUB_ALIASES.get(club)
    if alias and alias in CLUB_BASELINE:
        return alias
    low = club.lower()
    for k in CLUB_BASELINE:
        if k.lower() == low:
            return k
    for ak, av in CLUB_ALIASES.items():
        if ak.lower() == low and av in CLUB_BASELINE:
            return av
    candidates = _NORMALIZED_BASELINE_INDEX.get(_normalize_for_baseline(club))
    if candidates and len(candidates) == 1:
        return candidates[0]
    return club


@st.cache_data(ttl=3_600, show_spinner=False)
def predicted_club_coefficients() -> tuple[pd.DataFrame, list[str]]:
    """(table, warnings) -- per-club current + predicted season coefficient
    points, built from the exact same cached simulation predicted_country_
    ranking() already runs (a cache hit here, not a second expensive
    simulation) plus _compute_live_club_points() for the real/current side,
    plus club_coefficients_baseline.CLUB_BASELINE for the frozen 22/23-25/26
    5-year history (resolved per club via _canonical_club_name above).

    Columns: country, five_yr_rank (rank by five_yr_current, ties broken by
    club name), current_points (this season, 26/27, real/already earned --
    every round, including any bonus already credited), five_yr_current
    (22/23-25/26 baseline + current_points -- the club's real UEFA 5-year
    standing as of right now), predicted_additional (mean over n_sim of
    simulated remaining 26/27 points -- 0.0 for a club with no further
    fixtures, e.g. already eliminated, since such a club simply never
    appears in any of the simulated per-club point arrays), predicted_total
    (pre_league_phase_points + predicted_additional -- NOT current_points +
    predicted_additional, see below), five_yr_predicted (22/23-25/26
    baseline + predicted_total -- the projected 5-year standing once this
    season finishes), reached_league_phase (False once a club is eliminated
    in qualifying/play-offs without reaching any League Phase -- a settled
    fact for the whole season, not a simulation guess, since this site's own
    predicted_total/five_yr_predicted for such a club are already final and
    equal to current_points/five_yr_current; callers should display those as
    "X" rather than a number for any row where this is False). Sorted by
    five_yr_current descending, matching kassiesa.net's own "5-Year Club
    Ranking" ordering rather than this
    season alone.

    predicted_total is deliberately NOT current_points + predicted_
    additional: predicted_additional comes from cached_league_phase_
    simulation, which replays EVERY League Phase match as a FULL SEASON
    total (real results injected for whichever are already played, the
    rest simulated) -- current_points (_compute_live_club_points, every
    round INCLUDING League Phase, plus bonus) already covers that same
    ground, so adding both would double-count every League Phase match
    already played, and any bonus already credited, a second time.
    Confirmed as a real bug live 2026-11-30 (Shakhtar Donetsk: 9.000
    real points, bound for Champions League elimination, showing an
    inflated 20.287 predicted total) -- the exact same bug country_
    ranking_simulator.real_points_from_played's own docstring documents
    fixing at the country level back on 2026-10-13, just never applied
    here. predicted_total instead starts from _compute_pre_league_phase_
    club_points -- which, since 2026-12-01, is 0.0 for any club that
    reaches a League Phase (see _compute_live_club_points' own docstring
    for the full D.4 story: qualifying/play-off points are discarded
    entirely once that happens, not summed) and the flat elimination
    award for one that doesn't -- additive with predicted_additional
    rather than overlapping it, and also floored at the same per-
    competition guaranteed minimum current_points itself gets.

    warnings is passed straight through from predicted_country_ranking --
    same meaning (a competition whose League Phase field isn't fully known
    yet, so clubs still in that competition's qualifying rounds show
    predicted_additional=0.0 rather than a fabricated number)."""
    _pred_table, warnings, simulated_club_points, club_country = predicted_country_ranking()
    current_raw = _compute_live_club_points(_API_KEY)
    qualifying_raw = _compute_pre_league_phase_club_points(_API_KEY)
    league_phase_comp_raw = _club_league_phase_comp(_API_KEY)

    predicted_raw: dict[str, float] = {}
    for comp_points in simulated_club_points:
        for club, arr in comp_points.items():
            predicted_raw[club] = predicted_raw.get(club, 0.0) + float(arr.mean())

    # Canonicalize every raw club name BEFORE merging -- current_raw and
    # predicted_raw pull team names from different underlying sources that
    # don't always agree on a given club's exact spelling (see
    # _canonical_club_name's own docstring). Without this, the same real
    # club's points silently split across two rows instead of summing.
    current: dict[str, float] = {}
    qualifying: dict[str, float] = {}
    country_by_canonical: dict[str, str] = {}
    for club, pts in current_raw.items():
        canon = _canonical_club_name(club)
        current[canon] = current.get(canon, 0.0) + pts
        if club_country.get(club):
            country_by_canonical.setdefault(canon, club_country[club])
    for club, pts in qualifying_raw.items():
        canon = _canonical_club_name(club)
        qualifying[canon] = qualifying.get(canon, 0.0) + pts
    league_phase_comp: dict[str, str] = {}
    for club, comp_name in league_phase_comp_raw.items():
        league_phase_comp[_canonical_club_name(club)] = comp_name
    predicted_additional: dict[str, float] = {}
    for club, pts in predicted_raw.items():
        canon = _canonical_club_name(club)
        predicted_additional[canon] = predicted_additional.get(canon, 0.0) + pts
        if club_country.get(club):
            country_by_canonical.setdefault(canon, club_country[club])

    clubs = set(current) | set(predicted_additional)
    rows = []
    for club in clubs:
        cur = current.get(club, 0.0)
        pred_add = predicted_additional.get(club, 0.0)
        pred_total = qualifying.get(club, 0.0) + pred_add
        # D.4.2c/D.4.3c's guaranteed minimum (see _compute_live_club_
        # points' own docstring) applies to the PROJECTED League Phase
        # total too, not just the real one -- the simulation itself
        # doesn't know about this floor, so apply it here rather than
        # risk a predicted total that undershoots what's actually
        # guaranteed.
        floor = _LEAGUE_PHASE_GUARANTEED_MIN.get(league_phase_comp.get(club, ""), 0.0)
        if floor:
            pred_total = max(pred_total, floor)
        baseline = CLUB_BASELINE.get(club, {})
        baseline_sum = sum(baseline.get(s, 0.0) for s in ("22/23", "23/24", "24/25", "25/26"))
        rows.append({
            "club": club,
            "country": country_by_canonical.get(club, ""),
            "current_points": round(cur, 3),
            "five_yr_current": round(baseline_sum + cur, 3),
            "predicted_additional": round(pred_add, 3),
            "predicted_total": round(pred_total, 3),
            "five_yr_predicted": round(baseline_sum + pred_total, 3),
            # False once a club is eliminated in qualifying/play-offs
            # without ever reaching a League Phase -- since qualifying is
            # fully decided for the whole season up front (no club sits in
            # limbo mid-tie once the real draw/results are in), this is a
            # fact, not a simulation guess: that club's season in Europe is
            # over, so predicted_total/five_yr_predicted are already final
            # (equal to current_points/five_yr_current, not a projection)
            # and should display as "X" rather than a number.
            "reached_league_phase": club in league_phase_comp,
        })
    table = pd.DataFrame(rows).sort_values(
        ["five_yr_current", "club"], ascending=[False, True],
    ).reset_index(drop=True)
    table.insert(0, "five_yr_rank", table.index + 1)
    return table, warnings
