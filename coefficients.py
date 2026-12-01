"""
Coefficients — UEFA Country Ranking, computed by this site from live results.

22/23 through 25/26 are a frozen one-time snapshot from kassiesa.net (see
coefficients_baseline.py) — those seasons are closed and UEFA's methodology
has changed over the years, so they can't be cleanly reconstructed. The
current season (26/27) is computed live from every Champions League, Europa
League and Conference League match played so far, following UEFA's official
rules (Annex D of the Champions League regulations):

  D.3 — a country's season coefficient is the SUM of all points earned by
        all its clubs, DIVIDED BY the number of clubs it entered. Points:
        2 for a win / 1 for a draw (1 / 0.5 in qualifying and the play-off
        round). Coefficients are truncated (not rounded) to 3 decimals.
  D.5 — bonus points, also divided into the coefficient the same way:
        (a) reaching the Round of 16 / QF / SF / Final: 1.5 / 1.0 / 0.5
            points per stage in the CL / EL / ECL respectively;
        (b) final League Phase ranking: a sliding scale from 12.000 (CL) /
            6.000 (EL) / 4.000 (ECL) at rank 1 down to 6.000 / 0.000 / 0.000
            by rank 25, flat after that (exact formula in _league_phase_bonus).
  D.7 — penalty shootouts don't count for points (a shootout-decided tie
        scores as a draw).

Cross-checked directly against UEFA's own published rules pages
(uefa.com/nationalassociations/uefarankings/club/about/ and .../country/about/,
2026-10-13) — the engine above already matches: same match-point rates, same
1.5/1.0/0.5 knockout-stage bonus per competition, same qualifying-rate halving.
No rule changes needed; "Predicted Club Coefficients" below reuses this exact
engine rather than re-deriving anything from those pages.
"""

import os
from datetime import datetime, timedelta, timezone
from zoneinfo import ZoneInfo

import streamlit as st
import pandas as pd

from config import EUROPEAN_COMPETITIONS
from coefficients_baseline import COUNTRY_BASELINE
from club_coefficients_baseline import CLUB_BASELINE
from flags import flag_url as _flag_url
from prob_table import render_prob_table
from coefficients_live import (
    _load_club_country_map, _fetch_comp_fixtures, _round_points,
    _group_ties, _tie_result,
    _compute_live_raw_points, _coefficients_from_raw,
    _compute_todays_raw_points, _compute_ecl_eliminations, _build_ranking_df,
    _SECURED_LP_FLOOR, _BONUS_PER_STAGE, _PLAYOFF_ROUND_NAMES, _classify_knockout_round,
    _bonus_added_this_week,
    predicted_country_ranking, predicted_club_coefficients,
)

_API_KEY = os.getenv("API_FOOTBALL_KEY", "")
_CET = ZoneInfo("Europe/Berlin")

# Short display labels for qualifying-round strRound text, so tables don't
# have to spend width on e.g. "3rd Qualifying Round".
_SHORT_ROUND: dict[str, str] = {
    "1st Qualifying Round": "QR1",
    "2nd Qualifying Round": "QR2",
    "3rd Qualifying Round": "QR3",
    "Play-offs": "PO",
    "Playoff round": "PO",  # Conference League's own spelling for the same round
}

# Colour-coded dot per competition, used instead of the trophy/medal icons
# so the "This Week's Matches" table stays compact.
_COMP_DOT: dict[str, str] = {
    "Champions League": "🔵",
    "Europa League": "🟠",
    "Conference League": "🟢",
}


def _utc_to_cet(date_str: str, time_str: str) -> str:
    if not date_str or not time_str or time_str.startswith("00:00"):
        return date_str
    try:
        dt = datetime.strptime(f"{date_str} {time_str[:8]}", "%Y-%m-%d %H:%M:%S")
        dt = dt.replace(tzinfo=timezone.utc).astimezone(_CET)
        return f"{dt.strftime('%H:%M')} CET"
    except ValueError:
        return time_str[:5]


def _week_range(today: datetime) -> tuple[str, str]:
    monday = today - timedelta(days=today.weekday())
    sunday = monday + timedelta(days=6)
    return monday.strftime("%Y-%m-%d"), sunday.strftime("%Y-%m-%d")


def _tie_bonus_this_week(comp_name: str, key: str, week_start: str, week_end: str) -> dict[str, tuple[str, float]]:
    """{deciding_leg_event_id: (winning_club, bonus_raw_points)} for every
    two-legged tie that gets DECIDED by a leg played within week_start..
    week_end and whose winner earns a D.5 bonus for it: winning a Play-off
    round tie secures a League Phase spot (D.5's floor -- only nonzero for
    the Champions League, since the Europa/Conference League floor is
    0.000), and winning a Knockout Play-off/R16/QF/SF tie earns that
    round's "reached" bonus (D.5a). Keyed by the deciding fixture's id so
    "This Week's Matches" can show the bonus against the right row.

    Doesn't cover the two bonus types tied to the League Phase's single
    concluding date rather than an individual tie (the top-8-to-R16
    "reached" bonus, and D.5b's final-ranking bonus) -- irrelevant until
    the League Phase actually finishes, and not worth the extra plumbing
    until then."""
    result: dict[str, tuple[str, float]] = {}
    played, remaining = _fetch_comp_fixtures(comp_name, key)
    played_ids = {f.get("idEvent") for f in played}
    all_fixtures = played + remaining

    def _credit_deciding_leg(legs: list[dict], bonus: float) -> None:
        winner, _loser = _tie_result(legs, played_ids)
        if not winner:
            return
        played_legs = [l for l in legs if l.get("idEvent") in played_ids]
        if not played_legs:
            return
        deciding = max(played_legs, key=lambda l: l.get("dateEvent", ""))
        if week_start <= deciding.get("dateEvent", "") <= week_end:
            result[deciding.get("idEvent")] = (winner, bonus)

    floor = _SECURED_LP_FLOOR.get(comp_name, 0.0)
    if floor > 0.0:
        po_fixtures = [f for f in all_fixtures if f.get("strRound") in _PLAYOFF_ROUND_NAMES]
        for legs in _group_ties(po_fixtures):
            _credit_deciding_leg(legs, floor)

    per_stage = _BONUS_PER_STAGE[comp_name]
    rounds_map: dict[str, list] = {}
    for f in all_fixtures:
        cls = _classify_knockout_round(f.get("strRound", ""))
        if cls:
            rounds_map.setdefault(cls, []).append(f)
    for stage in ("KPO", "R16", "QF", "SF"):
        for legs in _group_ties(rounds_map.get(stage, [])):
            _credit_deciding_leg(legs, per_stage)

    return result


# ---------------------------------------------------------------------------
# Page
# ---------------------------------------------------------------------------
_today = datetime.now(_CET)
_today_str = _today.strftime("%Y-%m-%d")

st.markdown("<h3 style='margin:0'>📈 Coefficients</h3>", unsafe_allow_html=True)
st.caption(
    "UEFA Country Ranking — the sum of each association's national coefficient over the "
    "last 5 seasons. This determines how many clubs a country sends into UEFA club "
    "competitions next season, and at which round they enter."
)

with st.expander("ℹ️ How coefficient points are calculated"):
    st.markdown(
        """
Sourced from **Annex D of the official UEFA Champions League regulations**.

**D.3 — Association (country) coefficient:** add up every point earned by all of a
country's clubs in a season, across the Champions League, Europa League and Conference
League, then **divide by the number of clubs that country entered**. So a country with 4
clubs earns 0.25 of a coefficient point per qualifying-round win by any one of them, not
1.0 — the win is shared across the whole entry, not credited in full. Coefficients are
**truncated** (not rounded) to 3 decimal places. The country ranking is the sum of 5
seasons of these coefficients.

**Match points:**
- 2 points for a win, 1 for a draw — from the League Stage onward, including the
  Round-of-16 knockout play-off round.
- 1 point for a win, 0.5 for a draw — in the qualifying rounds and the pre-season
  Play-off round (halved).
- Penalty shootouts don't count — a shootout-decided tie scores as a draw for points,
  even though it still decides who advances.

**D.5 — Bonus points** (also divided by clubs entered, same as match points):
- **Reaching a knockout stage:** 1.5 points in the Champions League, 1.0 in the Europa
  League, 0.5 in the Conference League — for each of the Round of 16, Quarter-finals,
  Semi-finals and Final a club reaches (awarded to whoever wins the tie that gets them
  there, or to the top 8 in the League Phase who go straight to the Round of 16).
- **Final League Phase position:** a sliding scale — 12.000 / 6.000 / 4.000 (CL / EL /
  ECL) for finishing 1st, decreasing by 0.25 per rank (0.125 per rank from 9th–25th in
  the Conference League) down to 6.000 / 0.000 / 0.000 by 25th, then flat for 26th–36th.
- **Secured-spot floor:** the worst possible League Phase ranking bonus (6.000 for the
  Champions League; 0.000 for the Europa League/Conference League, i.e. no different
  from crediting nothing) is guaranteed the moment a club secures its League Phase
  place — this site credits it immediately rather than waiting for the whole phase to
  finish, and updates the list of secured clubs live as more win their Play-off round
  tie. Once a League Phase actually concludes, the real per-rank value (always ≥ the
  floor) takes over.

**Predicted Club Coefficients** (the tab of that name) projects each club's points the
rest of the way via the same Monte Carlo model used across this site, using this exact
scoring engine — not a separate or simplified approximation.

**Known gap:** ties decided by a penalty shootout don't register a winner/loser in this
site's tracking, since the score fields used don't carry shootout results — a rare edge
case in qualifying rounds, but worth revisiting.

Sources: [UEFA — Club coefficient rules](https://www.uefa.com/nationalassociations/uefarankings/club/about/),
[UEFA — Country coefficient rules](https://www.uefa.com/nationalassociations/uefarankings/country/about/)
(both cross-checked directly against the engine above, 2026-10-13)
        """
    )

st.divider()

tab_country, tab_country_pred, tab_eps, tab_eps_pred, tab_club, tab_club_pred, tab_week = st.tabs([
    "🌍 Country Ranking",
    "🔮 Country Ranking Predictions",
    "🏆 Race for an extra Champions League spot",
    "🔮 Race for an extra Champions League spot Predictions",
    "⚽ Club Ranking",
    "🔮 Predicted Club Coefficients",
    "📅 Coefficients Changes This Week",
])

# ---------------------------------------------------------------------------
# Shared data -- computed once, used across more than one tab
# ---------------------------------------------------------------------------
_df = _build_ranking_df()

# Rank movement vs. yesterday: back today's match points out of the live
# total to reconstruct where the table stood before today's results.
_todays_raw = _compute_todays_raw_points(_API_KEY, _today_str)
_all_raw = _compute_live_raw_points(_API_KEY)
_yesterday_raw = {
    c: _all_raw.get(c, 0.0) - _todays_raw.get(c, 0.0)
    for c in set(_all_raw) | set(_todays_raw)
}
_df_yesterday = _build_ranking_df(live_override=_coefficients_from_raw(_yesterday_raw))
_curr_rank = dict(zip(_df["Country"], _df["Rank"]))
_prev_rank = dict(zip(_df_yesterday["Country"], _df_yesterday["Rank"]))


def _delta_symbol(country: str) -> str:
    pr, cr = _prev_rank.get(country), _curr_rank.get(country)
    if pr is None or cr is None or pr == cr:
        return "—"
    diff = pr - cr
    return f"▲{diff}" if diff > 0 else f"▼{abs(diff)}"


_df.insert(1, "Δ", _df["Country"].map(_delta_symbol))

# This season's already-earned coefficient points alone (the "26/27" column
# above -- real, live, truncated to 3 decimals, same division-by-clubs-
# entered rule as everything else on this page) -- shared by both
# prediction tabs below so each can show "Current points" ahead of its own
# projected/predicted total, the real baseline the projection builds on.
_current_pts_by_country = dict(zip(_df["Country"], _df["26/27"]))

# ---------------------------------------------------------------------------
# Tab: Country Ranking
# ---------------------------------------------------------------------------
with tab_country:
    _col_cfg = {
        "Rank":  st.column_config.NumberColumn("Rank", width="small"),
        "Δ":     st.column_config.TextColumn("Δ", width="small", help="Rank change vs. yesterday"),
        "Flag":  st.column_config.ImageColumn("", width="small"),
        "Country": st.column_config.TextColumn("Country", width="medium"),
        "22/23": st.column_config.NumberColumn("22/23", format="%.3f", width="small"),
        "23/24": st.column_config.NumberColumn("23/24", format="%.3f", width="small"),
        "24/25": st.column_config.NumberColumn("24/25", format="%.3f", width="small"),
        "25/26": st.column_config.NumberColumn("25/26", format="%.3f", width="small"),
        "26/27": st.column_config.NumberColumn("26/27", format="%.3f", width="small"),
        "5-Year Total": st.column_config.NumberColumn("5-Year Total", format="%.3f", width="small"),
        "Clubs": st.column_config.TextColumn(
            "Clubs", width="small",
            help="Clubs still active in UEFA competition this season / clubs entered. "
                 "Only decrements on a Conference League elimination — Champions League "
                 "and Europa League losers drop into the next competition down instead "
                 "of being fully out.",
        ),
    }
    st.dataframe(_df, column_config=_col_cfg, width="content",
                 hide_index=True, height=len(_df) * 35 + 38)
    st.caption(
        "22/23–25/26: frozen snapshot from kassiesa.net (2026-08-11). "
        "26/27 onward: computed live by this site from every played match, per UEFA's "
        "official rules (Annex D of the Champions League regulations). "
        "Δ = rank change vs. yesterday. Click any column header to sort."
    )

    _movers = []
    for _country in _curr_rank:
        _pr, _cr = _prev_rank.get(_country), _curr_rank.get(_country)
        if _pr is not None and _cr is not None and _cr < _pr:
            _passed = sorted(
                (b for b in _curr_rank
                 if b != _country and _prev_rank.get(b, 10**9) < _pr and _curr_rank.get(b, 10**9) > _cr),
                key=lambda b: _curr_rank[b],
            )
            if _passed:
                _movers.append((_country, _pr, _cr, _passed))

    if _movers:
        st.markdown("**Overtakes today:**")
        for _country, _pr, _cr, _passed in sorted(_movers, key=lambda m: m[2]):
            _who = ", ".join(_passed)
            st.markdown(f"🔼 **{_country}** moved from #{_pr} to #{_cr}, overtaking {_who}.")
    else:
        st.caption("No rank changes yet today.")

# ---------------------------------------------------------------------------
# Tab: Race for an extra Champions League spot
# ---------------------------------------------------------------------------
with tab_eps:
    st.caption(
        "Since 2024/25, the two national associations with the best coefficient "
        "for that season ALONE (not the 5-year total) are each awarded one extra "
        "Champions League place the following season. Ranked here purely by "
        "2026/27 points earned so far."
    )
    _race_df = _df[_df["Country"].map(
        lambda c: COUNTRY_BASELINE.get(c, {}).get("clubs_entered", 0) > 0
    )].sort_values(
        ["26/27", "5-Year Total"], ascending=[False, False]
    )[["Flag", "Country", "26/27", "Clubs"]].reset_index(drop=True)
    _race_df.insert(0, "Rank", _race_df.index + 1)
    st.dataframe(
        _race_df,
        column_config={
            "Rank": st.column_config.NumberColumn("Rank", width="small"),
            "Flag": st.column_config.ImageColumn("", width="small"),
            "Country": st.column_config.TextColumn("Country", width="medium"),
            "26/27": st.column_config.NumberColumn("2026/27 points", format="%.3f", width="small"),
            "Clubs": st.column_config.TextColumn("Clubs", width="small"),
        },
        width="content", hide_index=True, height=len(_race_df) * 35 + 38,
    )
    if len(_race_df) >= 2:
        _gold, _silver = _race_df.iloc[0], _race_df.iloc[1]
        st.caption(
            f"If the season ended today: 🥇 **{_gold['Country']}** ({_gold['26/27']:.3f}) and "
            f"🥈 **{_silver['Country']}** ({_silver['26/27']:.3f}) would each gain an extra "
            f"Champions League place."
        )

# ---------------------------------------------------------------------------
# Shared data -- the predicted simulation, needed by both prediction tabs
# ---------------------------------------------------------------------------
with st.spinner("Simulating the rest of the season for every association…"):
    # Sources from coefficients_live.predicted_country_ranking's own shared
    # 1h cache rather than running its own copy of the simulation --
    # confirmed as a real cause of slow page loads 2026-10-13: this used to
    # call project_country_predicted_ranking directly with NO caching at
    # all, re-running the full (every remaining fixture, every
    # association, n_sim=2_000) simulation on every single page view, as
    # a SEPARATE computation from european_2027_28.py's and
    # coefficients_live.eps_bonus_recipients's own copies of the same
    # thing. The spinner above still shows on a genuine cache miss (first
    # view after the hour rolls over); a reload within the hour returns
    # instantly.
    _pred_table, _pred_warnings, _sim_club_points, _club_country_map = predicted_country_ranking()

# ---------------------------------------------------------------------------
# Tab: Country Ranking Predictions
# ---------------------------------------------------------------------------
with tab_country_pred:
    st.caption(
        "Projects each association's 2026-27 season coefficient the rest of the way — the "
        "remaining Play-off round (not yet started), then League Phase and Knockout stage for "
        "whichever clubs reach it — via the same Monte Carlo model used across this site, then "
        "adds it to the real 22/23-25/26 baseline above to rank every association. Each of the "
        "simulation runs plays out a full season, so the percentages below are a genuine "
        "probability of finishing at each rank band, not just a single point estimate."
    )
    for _w in _pred_warnings:
        st.caption(f"⚠️ {_w}")

    _pred_rows = []
    for _country, _r in _pred_table.iterrows():
        _pred_rows.append({
            "Flag": _flag_url(_country),
            "Country": _country,
            "Clubs": _r["clubs"],
            "Predicted rank": _r["mean_rank"],
            "Current points": _current_pts_by_country.get(_country, 0.0),
            "Projected total": _r["mean_total"],
            "Top 4": _r["pct_top4"] * 100,
            "Top 6": _r["pct_top6"] * 100,
            "Top 10": _r["pct_top10"] * 100,
            "Top 15": _r["pct_top15"] * 100,
            "Top 20": _r["pct_top20"] * 100,
        })
    _pred_df = pd.DataFrame(_pred_rows)
    st.dataframe(
        _pred_df,
        column_config={
            "Flag": st.column_config.ImageColumn("", width="small"),
            "Country": st.column_config.TextColumn("Country", width="medium"),
            "Clubs": st.column_config.NumberColumn("Clubs", width="small"),
            "Predicted rank": st.column_config.NumberColumn("Predicted rank", format="%.2f", width="small"),
            "Current points": st.column_config.NumberColumn("Current points", format="%.3f", width="small"),
            "Projected total": st.column_config.NumberColumn("Projected total", format="%.3f", width="small"),
            "Top 4": st.column_config.NumberColumn("Top 4", format="%.1f%%", width="small"),
            "Top 6": st.column_config.NumberColumn("Top 6", format="%.1f%%", width="small"),
            "Top 10": st.column_config.NumberColumn("Top 10", format="%.1f%%", width="small"),
            "Top 15": st.column_config.NumberColumn("Top 15", format="%.1f%%", width="small"),
            "Top 20": st.column_config.NumberColumn("Top 20", format="%.1f%%", width="small"),
        },
        width="content", hide_index=True, height=len(_pred_df) * 35 + 38,
    )
    st.caption(
        "\"Predicted rank\" is the average finishing position (in the *5-season* ranking, not "
        "this season alone) across every simulation run — \"Top N\" columns are the probability "
        "of finishing at or above that rank there. Not the same thing as the European Performance "
        "Spot race, which looks at this season's coefficient alone rather than the 5-season total."
    )

    # ── Full position-by-position table (same wide format as a league's own
    # season finish probabilities) -- every exact rank 1..N in the 5-season
    # ranking, not just the cumulative Top N bands above. bounds (best/
    # worst mathematically-reachable rank, from project_country_predicted_
    # ranking's own best_rank/worst_rank columns) marks a position "X" once
    # it's genuinely impossible and "✓" once it's already secured, same
    # convention position_bounds gives league standings elsewhere on the
    # site -- not a simulation-sampled proxy, a real floor (points already
    # banked) vs ceiling (max_remaining_points' own sound upper bound).
    _country_pos_cols = sorted((c for c in _pred_table.columns if c.isdigit()), key=int)
    _country_badge_lookup = {c: _flag_url(c) for c in _pred_table.index}
    _country_bounds = {
        c: (int(_pred_table.loc[c, "best_rank"]), int(_pred_table.loc[c, "worst_rank"]))
        for c in _pred_table.index
    }
    render_prob_table(
        _pred_table[_country_pos_cols], badge_lookup=_country_badge_lookup,
        title="Full position probabilities — 5-season ranking",
        bounds=_country_bounds,
    )

# ---------------------------------------------------------------------------
# Tab: Race for an extra Champions League spot Predictions
# ---------------------------------------------------------------------------
with tab_eps_pred:
    st.caption(
        "The same simulation as the Country Ranking Predictions tab, but ranked purely by this "
        "SEASON's coefficient alone (not the 5-season total) — the actual metric the European "
        "Performance Spot race uses. \"1st\" and \"2nd\" are each association's exact probability "
        "of finishing in that one specific spot; \"Top 2\" is the combined chance of either, since "
        "both spots win an extra Champions League place. Suspended associations with no clubs "
        "entered (e.g. Russia) can't earn anything new this season, so aren't part of the race. "
        "✓ marks a spot already mathematically secured, X one already mathematically unreachable — "
        "a real guaranteed-points-so-far vs. maximum-still-reachable comparison, not a simulation "
        "estimate (see the Country Ranking Predictions tab's own position table for the same thing "
        "applied to the 5-season ranking). \"Maximum points\" is that same real ceiling, accounting "
        "for potential clashes between an association's own clubs — e.g. a single-elimination "
        "Quarter-final only has 4 matches, so if an association still has 5 clubs alive, at most 4 "
        "can ever reach the Semi-finals no matter how the real draw falls, and only one club can "
        "hold any individual League Phase rank — rather than naively crediting every one of its "
        "clubs the same best-case total as if they could all win the whole thing independently."
    )

    def _fmt_eps_cell(pct: float, best_rank: int, worst_rank: int, threshold: int) -> str:
        if worst_rank <= threshold:
            return "✓"
        if best_rank > threshold:
            return "X"
        return f"{pct:.1f}%"

    _eps_pred_rows = []
    for _country, _r in _pred_table.iterrows():
        if _r["clubs"] <= 0 or _r["season_mean_rank"] is None:
            continue
        _top1, _top2 = _r["season_pct_top1"], _r["season_pct_top2"]
        _best_sr, _worst_sr = int(_r["best_season_rank"]), int(_r["worst_season_rank"])
        _eps_pred_rows.append({
            "Flag": _flag_url(_country),
            "Country": _country,
            "Clubs": _r["clubs"],
            "Current points": _current_pts_by_country.get(_country, 0.0),
            "Maximum points": _r["max_season_coeff"],
            "Projected 2026/27 points": _r["mean_season_coeff"],
            "1st": _fmt_eps_cell(_top1 * 100, _best_sr, _worst_sr, 1),
            "2nd": _fmt_eps_cell((_top2 - _top1) * 100, _best_sr, _worst_sr, 2),
            "Top 2": _fmt_eps_cell(_top2 * 100, _best_sr, _worst_sr, 2),
            "_1st_raw": _top1 * 100,
        })
    _eps_pred_df = pd.DataFrame(_eps_pred_rows).sort_values(
        "Projected 2026/27 points", ascending=False
    ).reset_index(drop=True)
    _eps_pred_df.insert(0, "Rank", _eps_pred_df.index + 1)
    st.dataframe(
        _eps_pred_df.drop(columns=["_1st_raw"]),
        column_config={
            "Rank": st.column_config.NumberColumn("Rank", width="small"),
            "Flag": st.column_config.ImageColumn("", width="small"),
            "Country": st.column_config.TextColumn("Country", width="medium"),
            "Clubs": st.column_config.NumberColumn("Clubs", width="small"),
            "Current points": st.column_config.NumberColumn("Current points", format="%.3f", width="small"),
            "Maximum points": st.column_config.NumberColumn("Maximum points", format="%.3f", width="small"),
            "Projected 2026/27 points": st.column_config.NumberColumn(
                "Projected 2026/27 points", format="%.3f", width="small"),
            "1st": st.column_config.TextColumn("1st", width="small"),
            "2nd": st.column_config.TextColumn("2nd", width="small"),
            "Top 2": st.column_config.TextColumn("Top 2", width="small"),
        },
        width="content", hide_index=True, height=len(_eps_pred_df) * 35 + 38,
    )
    if len(_eps_pred_df) >= 2:
        _pred_gold, _pred_silver = _eps_pred_df.iloc[0], _eps_pred_df.iloc[1]
        st.caption(
            f"Most likely outcome: 🥇 **{_pred_gold['Country']}** ({_pred_gold['_1st_raw']:.1f}% to finish 1st) "
            f"and 🥈 **{_pred_silver['Country']}** would gain the two extra Champions League places — "
            f"but check the Top 2 column for how contested it actually is further down the table."
        )

# ---------------------------------------------------------------------------
# Shared data -- the real current standing per club, needed by both Club
# Ranking and Predicted Club Coefficients below (one call, not two).
# ---------------------------------------------------------------------------
with st.spinner("Building per-club projections…"):
    _club_pred_df, _club_pred_warnings = predicted_club_coefficients()

# ---------------------------------------------------------------------------
# Tab: Club Ranking
# ---------------------------------------------------------------------------
with tab_club:
    st.caption(
        "Every club's real UEFA 5-year standing right now, matching kassiesa.net's own 5-Year "
        "Club Ranking layout -- 22/23-25/26 (frozen snapshot) plus 26/27, this season's own "
        "points already earned (computed live by this site from every played match, per UEFA's "
        "official rules, same engine as the Country Ranking tab above). No projection here -- "
        "see Predicted Club Coefficients for the rest-of-season Monte Carlo view."
    )
    for _w in _club_pred_warnings:
        st.caption(f"⚠️ {_w}")

    _club_ranking_rows = []
    for _, _r in _club_pred_df.iterrows():
        _season_pts = CLUB_BASELINE.get(_r["club"], {})
        _club_ranking_rows.append({
            "Rank": _r["five_yr_rank"],
            "Flag": _flag_url(_r["country"]) if _r["country"] else "",
            "Club": _r["club"],
            "Country": _r["country"],
            "22/23": _season_pts.get("22/23", 0.0),
            "23/24": _season_pts.get("23/24", 0.0),
            "24/25": _season_pts.get("24/25", 0.0),
            "25/26": _season_pts.get("25/26", 0.0),
            "26/27": _r["current_points"],
            "5-Year Total": _r["five_yr_current"],
        })
    _club_ranking_df = pd.DataFrame(_club_ranking_rows)
    st.dataframe(
        _club_ranking_df,
        column_config={
            "Rank": st.column_config.NumberColumn("Rank", width="small"),
            "Flag": st.column_config.ImageColumn("", width="small"),
            "Club": st.column_config.TextColumn("Club", width="medium"),
            "Country": st.column_config.TextColumn("Country", width="medium"),
            "22/23": st.column_config.NumberColumn("22/23", format="%.3f", width="small"),
            "23/24": st.column_config.NumberColumn("23/24", format="%.3f", width="small"),
            "24/25": st.column_config.NumberColumn("24/25", format="%.3f", width="small"),
            "25/26": st.column_config.NumberColumn("25/26", format="%.3f", width="small"),
            "26/27": st.column_config.NumberColumn(
                "26/27", format="%.3f", width="small", help="This season, real points already earned.",
            ),
            "5-Year Total": st.column_config.NumberColumn(
                "5-Year Total", format="%.3f", width="small",
                help="22/23-25/26 (frozen) + 26/27 -- the club's real 5-year standing right now.",
            ),
        },
        width="content", hide_index=True, height=min(len(_club_ranking_df), 20) * 35 + 38,
    )
    st.caption(
        "Raw club points, not yet divided by a country's clubs entered -- not directly "
        "comparable to the country-level figures above. Sorted by 5-Year Total by default, "
        "matching kassiesa.net's own ordering; click any column header to reorder."
    )

# ---------------------------------------------------------------------------
# Tab: Predicted Club Coefficients
# ---------------------------------------------------------------------------
with tab_club_pred:
    st.caption(
        "Each club's real UEFA 5-year standing right now (22/23-25/26, frozen from kassiesa.net, "
        "plus this season's own points already earned), alongside a Monte Carlo projection of the "
        "rest of 2026/27 (remaining Play-off legs, then League Phase and Knockout stage for "
        "whichever clubs reach it) — the same shared simulation as the two prediction tabs above, "
        "broken down per club instead of aggregated by country. A club with no fixtures left "
        "(e.g. already eliminated) simply shows no predicted addition, not a guess."
    )
    for _w in _club_pred_warnings:
        st.caption(f"⚠️ {_w}")

    _club_rows = []
    for _, _r in _club_pred_df.iterrows():
        # A club already eliminated in qualifying/play-offs without ever
        # reaching a League Phase has a settled, final season -- qualifying
        # is fully decided for everyone up front, so there's no "still to
        # be confirmed" state left. predicted_total/five_yr_predicted are
        # already equal to current_points/five_yr_current for these rows
        # (see predicted_club_coefficients' own docstring). Flagged via a
        # separate "Final" column rather than replacing the number with
        # "X" -- doing that in-column made the whole column sort as text
        # (e.g. "9..." beating "151..." alphabetically), reported live
        # 2026-12-01. The numbers stay real floats, always sortable.
        _club_rows.append({
            "5-Year Ranking": _r["five_yr_rank"],
            "Flag": _flag_url(_r["country"]) if _r["country"] else "",
            "Club": _r["club"],
            "Country": _r["country"],
            "Current Points (5-year)": _r["five_yr_current"],
            "Current Points 26/27": _r["current_points"],
            "Predicted Points 26/27": _r["predicted_total"],
            "Predicted Total Points (5-year)": _r["five_yr_predicted"],
            "Final": "✓" if not _r["reached_league_phase"] else "",
        })
    _club_pred_display = pd.DataFrame(_club_rows)
    st.dataframe(
        _club_pred_display,
        column_config={
            "5-Year Ranking": st.column_config.NumberColumn(
                "5-Year Ranking", width="small",
                help="Rank by Current Points (5-year) -- matches kassiesa.net's own 5-Year Club Ranking ordering.",
            ),
            "Flag": st.column_config.ImageColumn("", width="small"),
            "Club": st.column_config.TextColumn("Club", width="medium"),
            "Country": st.column_config.TextColumn("Country", width="medium"),
            "Current Points (5-year)": st.column_config.NumberColumn(
                "Current Points (5-year)", format="%.3f", width="small",
                help="22/23-25/26 (frozen, kassiesa.net) + this season's points already earned.",
            ),
            "Current Points 26/27": st.column_config.NumberColumn(
                "Current Points 26/27", format="%.3f", width="small",
                help="This season (2026/27) alone, real points already earned.",
            ),
            "Predicted Points 26/27": st.column_config.NumberColumn(
                "Predicted Points 26/27", format="%.3f", width="small",
                help="This season (2026/27) alone, projected to the end of the season. "
                     "See the \"Final\" column for clubs where this is already a settled "
                     "number, not a projection.",
            ),
            "Predicted Total Points (5-year)": st.column_config.NumberColumn(
                "Predicted Total Points (5-year)", format="%.3f", width="small",
                help="22/23-25/26 (frozen) + Predicted Points 26/27 -- the projected 5-year standing "
                     "once this season finishes.",
            ),
            "Final": st.column_config.TextColumn(
                "Final", width="small",
                help="✓ means this club is already eliminated without reaching a League Phase -- "
                     "qualifying is fully decided for the whole season up front, so Predicted Points "
                     "26/27 and Predicted Total Points (5-year) are already final, equal to Current "
                     "Points 26/27 and Current Points (5-year) respectively, not a projection.",
            ),
        },
        width="content", hide_index=True, height=min(len(_club_pred_display), 20) * 35 + 38,
    )
    st.caption(
        "These are raw club points, not yet divided by a country's clubs entered — not "
        "directly comparable to the country-level coefficient figures above. Sort by any "
        "column header to reorder; sorted by \"Current Points (5-year)\" by default, matching "
        "kassiesa.net's own 5-Year Club Ranking."
    )

# ---------------------------------------------------------------------------
# Tab: Coefficients Changes This Week
# ---------------------------------------------------------------------------
with tab_week:
    _week_start, _week_end = _week_range(_today)
    st.markdown(f"#### 📅 This Week's Matches ({_week_start} to {_week_end})")

    club_country = _load_club_country_map()
    _week_rows = []
    for comp_name in EUROPEAN_COMPETITIONS:
        played, remaining = _fetch_comp_fixtures(comp_name, _API_KEY)
        played_ids = {f.get("idEvent") for f in played}
        bonus_this_week = _tie_bonus_this_week(comp_name, _API_KEY, _week_start, _week_end)
        for f in played + remaining:
            d = f.get("dateEvent", "")
            if not (_week_start <= d <= _week_end):
                continue
            home, away = f.get("strHomeTeam", ""), f.get("strAwayTeam", "")
            is_played = f.get("idEvent") in played_ids
            pts_str = ""
            if is_played:
                hs, aws = int(f.get("intHomeScore") or 0), int(f.get("intAwayScore") or 0)
                win_pts, draw_pts = _round_points(f.get("strRound", ""))
                h_entered = COUNTRY_BASELINE.get(club_country.get(home, ""), {}).get("clubs_entered", 0)
                a_entered = COUNTRY_BASELINE.get(club_country.get(away, ""), {}).get("clubs_entered", 0)
                if hs > aws:
                    contrib = win_pts / h_entered if h_entered else 0.0
                    pts_str = f"{home} +{contrib:.3f}"
                elif aws > hs:
                    contrib = win_pts / a_entered if a_entered else 0.0
                    pts_str = f"{away} +{contrib:.3f}"
                else:
                    h_contrib = draw_pts / h_entered if h_entered else 0.0
                    a_contrib = draw_pts / a_entered if a_entered else 0.0
                    pts_str = f"{home} +{h_contrib:.3f}, {away} +{a_contrib:.3f}"
            bonus_str = ""
            bonus_hit = bonus_this_week.get(f.get("idEvent"))
            if bonus_hit:
                bonus_club, bonus_raw = bonus_hit
                bonus_entered = COUNTRY_BASELINE.get(club_country.get(bonus_club, ""), {}).get("clubs_entered", 0)
                if bonus_entered:
                    bonus_str = f"{bonus_club} +{bonus_raw / bonus_entered:.3f}"
            _week_rows.append({
                "_date": d, "_time": f.get("strTime", ""),
                "Comp": _COMP_DOT.get(comp_name, "⚪"),
                "Date": d[5:],
                "Time": _utc_to_cet(d, f.get("strTime", "")),
                "Round": _SHORT_ROUND.get(f.get("strRound", ""), f.get("strRound", "")),
                "Home": home,
                "Score": f"{f.get('intHomeScore','')}–{f.get('intAwayScore','')}" if is_played else "vs",
                "Away": away,
                "Points": pts_str,
                "Bonus": bonus_str,
            })

    if not _week_rows:
        st.info("No Champions League, Europa League, or Conference League matches this week.")
    else:
        _week_rows.sort(key=lambda r: (r["_date"], r["_time"]))
        _week_df = pd.DataFrame(_week_rows).drop(columns=["_date", "_time"])
        st.caption("🔵 Champions League · 🟠 Europa League · 🟢 Conference League")
        st.dataframe(
            _week_df,
            column_config={
                "Comp":   st.column_config.TextColumn("", width=32),
                "Date":   st.column_config.TextColumn("Date", width=48),
                "Time":   st.column_config.TextColumn("Time", width=70),
                "Round":  st.column_config.TextColumn("Round", width=48),
                "Home":   st.column_config.TextColumn("Home", width=140),
                "Score":  st.column_config.TextColumn("Score", width=56),
                "Away":   st.column_config.TextColumn("Away", width=140),
                "Points": st.column_config.TextColumn("Coefficient points added", width=220),
                "Bonus":  st.column_config.TextColumn(
                    "Bonus points added", width=200,
                    help="D.5 bonus points earned by winning a tie decided this week -- "
                         "securing a League Phase spot (Champions League Play-off winners "
                         "only -- the Europa/Conference League floor is 0), or reaching a "
                         "knockout-stage round.",
                ),
            },
            use_container_width=False, hide_index=True, height=len(_week_df) * 35 + 38,
        )

        # ── Points won this week by nation ──────────────────────────────────────
        st.markdown("##### Points won this week, by nation")
        weekly_totals: dict[str, float] = {}
        wdl: dict[str, list[int]] = {}  # country -> [wins, draws, losses], club-level results
        for comp_name in EUROPEAN_COMPETITIONS:
            played, _ = _fetch_comp_fixtures(comp_name, _API_KEY)
            for f in played:
                d = f.get("dateEvent", "")
                if not (_week_start <= d <= _week_end):
                    continue
                hs, aws = f.get("intHomeScore"), f.get("intAwayScore")
                if hs in (None, "") or aws in (None, ""):
                    continue
                hs, aws = int(hs), int(aws)
                win_pts, draw_pts = _round_points(f.get("strRound", ""))
                h_country = club_country.get(f.get("strHomeTeam", ""))
                a_country = club_country.get(f.get("strAwayTeam", ""))
                if hs > aws:
                    h_add, a_add = win_pts, 0.0
                    h_result, a_result = "W", "L"
                elif aws > hs:
                    h_add, a_add = 0.0, win_pts
                    h_result, a_result = "L", "W"
                else:
                    h_add, a_add = draw_pts, draw_pts
                    h_result, a_result = "D", "D"
                if h_country:
                    weekly_totals[h_country] = weekly_totals.get(h_country, 0.0) + h_add
                    wdl.setdefault(h_country, [0, 0, 0])["WDL".index(h_result)] += 1
                if a_country:
                    weekly_totals[a_country] = weekly_totals.get(a_country, 0.0) + a_add
                    wdl.setdefault(a_country, [0, 0, 0])["WDL".index(a_result)] += 1
            for bonus_club, bonus_raw in _tie_bonus_this_week(comp_name, _API_KEY, _week_start, _week_end).values():
                bonus_country = club_country.get(bonus_club)
                if bonus_country:
                    weekly_totals[bonus_country] = weekly_totals.get(bonus_country, 0.0) + bonus_raw

        # D.5(a)/D.5(b) bonus points a club's live Worst rank LOCKED IN this
        # week (e.g. clinching a tighter League Phase bracket, or a direct
        # Round-of-16 spot) -- doesn't attach to one single fixture the way
        # the tie-decided bonus above does, since it's the combined effect
        # of the whole week's League Stage results, so it's folded in here
        # as one lump per nation rather than shown per match above.
        _week_live_bonus = _bonus_added_this_week(_API_KEY, _week_start)
        for bonus_club, bonus_raw in _week_live_bonus.items():
            bonus_country = club_country.get(bonus_club)
            if bonus_country:
                weekly_totals[bonus_country] = weekly_totals.get(bonus_country, 0.0) + bonus_raw
        # Include every nation with a club playing this week, even at 0.0 so far,
        # and list that nation's own still-to-play fixtures (both clubs' nations
        # get the same fixture listed once each, not just the home side's).
        countries_this_week = set()
        remaining_by_country: dict[str, list[str]] = {}
        for comp_name in EUROPEAN_COMPETITIONS:
            played, remaining = _fetch_comp_fixtures(comp_name, _API_KEY)
            for f in played + remaining:
                d = f.get("dateEvent", "")
                if not (_week_start <= d <= _week_end):
                    continue
                for t in (f.get("strHomeTeam", ""), f.get("strAwayTeam", "")):
                    c = club_country.get(t)
                    if c:
                        countries_this_week.add(c)
            for f in remaining:
                d = f.get("dateEvent", "")
                if not (_week_start <= d <= _week_end):
                    continue
                home, away = f.get("strHomeTeam", ""), f.get("strAwayTeam", "")
                label = f"{home} vs {away}"
                h_country = club_country.get(home)
                a_country = club_country.get(away)
                if h_country:
                    remaining_by_country.setdefault(h_country, []).append(label)
                if a_country and a_country != h_country:
                    remaining_by_country.setdefault(a_country, []).append(label)

        _five_yr_total = dict(zip(_df["Country"], _df["5-Year Total"]))
        _weekly_rows = []
        for c in countries_this_week:
            raw_pts = weekly_totals.get(c, 0.0)
            clubs_entered = COUNTRY_BASELINE.get(c, {}).get("clubs_entered", 0)
            contribution = round(raw_pts / clubs_entered, 3) if clubs_entered else 0.0
            w, d_, l = wdl.get(c, [0, 0, 0])
            remaining_list = remaining_by_country.get(c, [])
            remaining_str = ", ".join(f"{i}: {m}" for i, m in enumerate(remaining_list, start=1))
            _weekly_rows.append({
                "Flag": _flag_url(c), "Country": c,
                "Coefficient points this week": contribution,
                "W-D-L": f"{w}-{d_}-{l}",
                "Remaining": remaining_str,
                "_5yr": _five_yr_total.get(c, 0.0),
            })
        _weekly_df = pd.DataFrame(_weekly_rows).sort_values(
            ["Coefficient points this week", "_5yr"], ascending=[False, False]
        ).drop(columns=["_5yr"]).reset_index(drop=True)
        st.caption(
            "Points ÷ that country's total clubs entered this season (UEFA Annex D.3) — "
            "the same division the season-long coefficient uses. W-D-L is the nation's "
            "clubs' actual match results this week, not a points tally."
        )
        st.dataframe(
            _weekly_df,
            column_config={
                "Flag": st.column_config.ImageColumn("", width=32),
                "Country": st.column_config.TextColumn("Country", width=120),
                "Coefficient points this week": st.column_config.NumberColumn(
                    "Coefficient points", format="%.3f", width=120),
                "W-D-L": st.column_config.TextColumn("W-D-L", width=70),
                "Remaining": st.column_config.TextColumn(
                    "Remaining fixtures this week", width=280,
                    help="This nation's clubs' matches this week that haven't been played yet.",
                ),
            },
            use_container_width=False, hide_index=True, height=len(_weekly_df) * 35 + 38,
        )

        # ── D.5 bonus points locked in this week, by club ───────────────────
        if _week_live_bonus:
            st.markdown("##### 🏅 D.5 Bonus Points Secured This Week")
            st.caption(
                "League Phase ranking (D.5b) and Round-of-16 (D.5a) bonus points a club's "
                "mathematically-guaranteed Worst position locked in from this week's League "
                "Stage results, combined -- not tied to any single match above, since it's "
                "the whole week's results together that narrow a club's range."
            )
            _bonus_rows = [
                {
                    "Flag": _flag_url(club_country.get(club, "")),
                    "Club": club,
                    "Country": club_country.get(club, ""),
                    "Bonus points this week": round(amount, 3),
                }
                for club, amount in _week_live_bonus.items()
            ]
            _bonus_df = pd.DataFrame(_bonus_rows).sort_values(
                "Bonus points this week", ascending=False
            ).reset_index(drop=True)
            st.dataframe(
                _bonus_df,
                column_config={
                    "Flag": st.column_config.ImageColumn("", width=32),
                    "Club": st.column_config.TextColumn("Club", width=180),
                    "Country": st.column_config.TextColumn("Country", width=120),
                    "Bonus points this week": st.column_config.NumberColumn(
                        "Bonus points", format="%.3f", width=120),
                },
                use_container_width=False, hide_index=True, height=len(_bonus_df) * 35 + 38,
            )

    st.divider()

    # ── Nations that lost a club this week (Conference League eliminations
    # only -- Champions League / Europa League losers drop into the next
    # competition down, so they're not a final exit) ────────────────────────
    st.markdown("##### ⬇️ Clubs Eliminated This Week")
    _week_eliminations = [
        e for e in _compute_ecl_eliminations(_API_KEY)
        if _week_start <= (e["date"] or "") <= _week_end
    ]
    if not _week_eliminations:
        st.info("No Conference League clubs were eliminated this week.")
    else:
        _by_country: dict[str, list[str]] = {}
        for e in _week_eliminations:
            _by_country.setdefault(e["country"], []).append(e["club"])
        _elim_rows = [
            {
                "Flag": _flag_url(country),
                "Country": country,
                "Clubs lost": len(clubs),
                "Eliminated": ", ".join(sorted(clubs)),
            }
            for country, clubs in _by_country.items()
        ]
        _elim_df = pd.DataFrame(_elim_rows).sort_values(
            "Clubs lost", ascending=False).reset_index(drop=True)
        st.dataframe(
            _elim_df,
            column_config={
                "Flag": st.column_config.ImageColumn("", width="small"),
                "Country": st.column_config.TextColumn("Country", width="medium"),
                "Clubs lost": st.column_config.NumberColumn("Clubs lost", width="small"),
                "Eliminated": st.column_config.TextColumn("Eliminated", width="large"),
            },
            width="content", hide_index=True, height=len(_elim_df) * 35 + 38,
        )
        st.caption("Conference League eliminations only — see the note above on why.")

    st.divider()

    # ── Nations left with 0 clubs this week — i.e. their last remaining club
    # was eliminated from the Conference League this week (had at least 1
    # club still active going into the week, none left as of now) ──────────
    st.markdown("##### 🚫 Nations Eliminated This Week")
    _all_ecl_eliminations = _compute_ecl_eliminations(_API_KEY)
    _elims_before_week: dict[str, int] = {}
    _elims_total: dict[str, int] = {}
    _week_clubs_by_country: dict[str, list[str]] = {}
    for e in _all_ecl_eliminations:
        _elims_total[e["country"]] = _elims_total.get(e["country"], 0) + 1
        if (e["date"] or "") < _week_start:
            _elims_before_week[e["country"]] = _elims_before_week.get(e["country"], 0) + 1
        elif (e["date"] or "") <= _week_end:
            _week_clubs_by_country.setdefault(e["country"], []).append(e["club"])

    _nations_out_rows = []
    for _country, _base in COUNTRY_BASELINE.items():
        _entered = _base.get("clubs_entered", 0)
        if _entered <= 0:
            continue
        _active_before = max(0, _entered - _elims_before_week.get(_country, 0))
        _active_now = max(0, _entered - _elims_total.get(_country, 0))
        if _active_before > 0 and _active_now == 0:
            _nations_out_rows.append({
                "Flag": _flag_url(_country),
                "Country": _country,
                "Clubs entered": _entered,
                "Eliminated this week": ", ".join(sorted(_week_clubs_by_country.get(_country, []))),
            })

    if not _nations_out_rows:
        st.info("No nation has been eliminated entirely this week.")
    else:
        _nations_out_df = pd.DataFrame(_nations_out_rows).sort_values("Country").reset_index(drop=True)
        st.dataframe(
            _nations_out_df,
            column_config={
                "Flag": st.column_config.ImageColumn("", width="small"),
                "Country": st.column_config.TextColumn("Country", width="medium"),
                "Clubs entered": st.column_config.NumberColumn("Clubs entered", width="small"),
                "Eliminated this week": st.column_config.TextColumn("Eliminated this week", width="large"),
            },
            width="content", hide_index=True, height=len(_nations_out_df) * 35 + 38,
        )
        st.caption(
            "Nations that had at least one club still active going into this week, and now "
            "have none left in any UEFA competition — same Conference-League-only elimination "
            "logic as above (Champions League/Europa League losers parachute down instead of "
            "being fully out)."
        )
