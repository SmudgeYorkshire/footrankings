"""
Regression test for the real bug caught live 2026-11-30: predicted_club_
coefficients() used _compute_live_club_points() (every round, including
League Phase, plus bonus) as the base for predicted_total, then added
predicted_additional on top -- but predicted_additional comes from
cached_league_phase_simulation, which replays EVERY League Phase match
(real results injected for already-played ones) as a FULL SEASON total.
Adding both double-counted every League Phase match already played, and
any bonus already credited, a second time (Shakhtar Donetsk: 9.000 real
points, bound for elimination, showing an inflated 20.287 predicted
total). The exact same bug country_ranking_simulator.real_points_from_
played's own docstring documents fixing at the country level back on
2026-10-13 -- just never applied at the per-club level until now.

_compute_pre_league_phase_club_points is the per-club analogue of that
already-fixed country-level function: qualifying rounds only, no League
Phase, no bonus -- additive with predicted_additional rather than
overlapping it.
"""

import coefficients_live as cl


def _fixture(round_name, home, away, home_score, away_score, event_id):
    return {
        "idEvent": event_id, "strRound": round_name, "dateEvent": "2026-11-30",
        "strHomeTeam": home, "strAwayTeam": away,
        "intHomeScore": home_score, "intAwayScore": away_score,
    }


def _patch_single_comp(monkeypatch, played, comp_name="Champions League"):
    # EUROPEAN_COMPETITIONS has 3 entries -- a mock that ignores `comp`
    # and always returns the same fixtures would get them summed 3x over.
    def fake_fetch(comp, key):
        return (played, []) if comp == comp_name else ([], [])
    monkeypatch.setattr(cl, "_fetch_comp_fixtures", fake_fetch)


def test_pre_league_phase_points_exclude_league_stage_matches(monkeypatch):
    # Club played 2 qualifying-round games (1 win, 1 draw -- halved rate:
    # 1.0 + 0.5 = 1.5) and 3 League Stage games (2 wins, 1 draw at full
    # rate -- would be 2.0 + 2.0 + 1.0 = 5.0 if counted). Only the
    # qualifying portion should show up here.
    played = [
        _fixture("3rd Qualifying Round", "Shakhtar Donetsk", "Filler A", 2, 0, "ev1"),
        _fixture("Play-offs", "Filler B", "Shakhtar Donetsk", 1, 1, "ev2"),
        _fixture("League Stage", "Shakhtar Donetsk", "Filler C", 3, 0, "ev3"),
        _fixture("League Stage", "Filler D", "Shakhtar Donetsk", 0, 2, "ev4"),
        _fixture("League Stage", "Shakhtar Donetsk", "Filler E", 1, 1, "ev5"),
    ]
    cl._fetch_comp_fixtures.clear()
    cl._compute_pre_league_phase_club_points.clear()
    cl._compute_live_club_points.clear()
    cl._compute_round_reached_bonus.clear()
    cl._compute_league_phase_bonus_points.clear()
    cl._compute_secured_league_phase_bonus.clear()
    _patch_single_comp(monkeypatch, played)

    qualifying_only = cl._compute_pre_league_phase_club_points("fake-key")
    assert qualifying_only.get("Shakhtar Donetsk") == 1.5


def test_pre_league_phase_points_never_exceed_full_live_points(monkeypatch):
    # Sanity invariant: for any club with League Phase matches already
    # played, the qualifying-only total must be strictly less than the
    # all-rounds-plus-bonus total -- if they were ever equal (or the
    # qualifying-only figure somehow exceeded it), something upstream
    # would be double-counting in the other direction.
    played = [
        _fixture("3rd Qualifying Round", "Shakhtar Donetsk", "Filler A", 2, 0, "ev1"),
        _fixture("League Stage", "Shakhtar Donetsk", "Filler C", 3, 0, "ev3"),
        _fixture("League Stage", "Filler D", "Shakhtar Donetsk", 0, 2, "ev4"),
    ]
    cl._fetch_comp_fixtures.clear()
    cl._compute_pre_league_phase_club_points.clear()
    cl._compute_live_club_points.clear()
    cl._compute_round_reached_bonus.clear()
    cl._compute_league_phase_bonus_points.clear()
    cl._compute_secured_league_phase_bonus.clear()
    _patch_single_comp(monkeypatch, played)
    monkeypatch.setattr(cl, "_final_league_phase_standings", lambda comp, key: None)
    monkeypatch.setattr(cl, "_live_league_phase_bounds", lambda comp, key: None)

    qualifying_only = cl._compute_pre_league_phase_club_points("fake-key")
    full_live = cl._compute_live_club_points("fake-key")
    assert qualifying_only["Shakhtar Donetsk"] < full_live["Shakhtar Donetsk"]
