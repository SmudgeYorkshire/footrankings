"""
Real regression caught live 2026-12-08: the "Country Ranking" tab's real
this-season points (coefficients_live._compute_live_raw_points, feeding
coefficients.py's main ranking table) used to be a thin aggregation over
_compute_live_club_points() -- fine before the 2026-12-01 D.4 methodology
rewrite (both levels used plain per-leg summing back then), but once
club-level correctly started DISCARDING a club's real qualifying-round
points entirely once it reaches a League Phase (and flooring its League
Phase total at a per-competition guaranteed minimum -- both genuine
CLUB-only D.4 rules, see test_coefficients_live_predicted_double_count.py),
the country aggregation silently inherited both club-only rules too.

Confirmed live: Portugal's real total undercounted by exactly the
qualifying-phase points Benfica and Sporting Braga had already earned
before reaching their League Phases (correctly discarded club-side, but
wrongly carried through to the country total too, which should never
discard them -- confirmed on the official UEFA country page,
uefa.com/nationalassociations/uefarankings/country/about/: plain
accumulated per-match points throughout, no exceptions, no guaranteed
minimum). A full before/after sweep across all 54 tracked countries
confirmed every single one was affected to some degree -- some
undercounted (the common case, a club's real qualifying points dropped),
some OVERcounted (a club's flat elimination award or League Phase floor
exceeding what its own real match points would have been).

Fixed by introducing _compute_country_match_points() -- an independent,
country-level-correct per-match sum (no discard, no floor) -- and
rewriting _compute_live_raw_points() to combine that with the same three
D.5 bonus functions _compute_live_club_points() itself also uses (D.5
bonus genuinely applies identically at both club and country level; it's
only D.4's qualifying-discard/floor that's club-specific).
"""

import coefficients_live as cl


def _fixture(round_name, home, away, home_score, away_score, event_id, date="2026-08-01"):
    return {
        "idEvent": event_id, "strRound": round_name, "dateEvent": date,
        "strHomeTeam": home, "strAwayTeam": away,
        "intHomeScore": home_score, "intAwayScore": away_score,
    }


def _clear_caches():
    for fn in (
        cl._fetch_comp_fixtures, cl._compute_pre_league_phase_club_points,
        cl._compute_live_club_points, cl._compute_round_reached_bonus,
        cl._compute_league_phase_bonus_points, cl._compute_secured_league_phase_bonus,
        cl._compute_country_match_points, cl._compute_live_raw_points,
        cl._compute_live_coefficients,
    ):
        fn.clear()


def _patch_fixtures(monkeypatch, comp_fixtures: dict[str, list[dict]]):
    def fake_fetch(comp_name, key):
        return comp_fixtures.get(comp_name, []), []
    monkeypatch.setattr(cl, "_fetch_comp_fixtures", fake_fetch)


def test_country_match_points_does_not_discard_qualifying_once_club_reaches_league_phase(monkeypatch):
    # Test FC wins a qualifying tie (2 legs, 1.0 qualifying-rate win point
    # each -- full win credit since each leg has a separate winner/loser,
    # matching real API data: this is the SAME shape
    # test_eliminated_club_gets_flat_award_by_deepest_round_reached uses)
    # then reaches the League Phase but LOSES its one real match there (0
    # points). Club-level correctly DISCARDS the qualifying win entirely
    # (D.4.2c) and floors the (zero) League Phase total at the Europa
    # League's 3.000 guaranteed minimum; country-level must do neither --
    # it should see the full real 2.0 qualifying points (League Phase
    # contributes 0, no floor at country level), not the club's 3.0.
    _clear_caches()
    _patch_fixtures(monkeypatch, {
        "Europa League": [
            _fixture("1st Qualifying Round", "Test FC", "Filler A", 2, 0, "ev1"),
            _fixture("1st Qualifying Round", "Filler A", "Test FC", 0, 1, "ev2"),
            _fixture("League Stage", "Filler B", "Test FC", 2, 0, "ev3"),
        ],
    })
    monkeypatch.setattr(cl, "_load_club_country_map", lambda: {"Test FC": "Testland"})
    monkeypatch.setattr(cl, "_final_league_phase_standings", lambda comp, key: None)
    monkeypatch.setattr(cl, "_live_league_phase_bounds", lambda comp, key: None)

    club_points = cl._compute_live_club_points("fake-key")
    assert club_points.get("Test FC") == 3.0  # qualifying discarded, LP's real 0 floored to the EL minimum

    country_match = cl._compute_country_match_points("fake-key")
    assert country_match.get("Test FC") == 2.0  # the 2 real qualifying wins, undiscarded; LP adds 0, no floor

    raw = cl._compute_live_raw_points("fake-key")
    assert raw.get("Testland") == 2.0  # the country total must reflect the undiscarded sum, not the club's 3.0


def test_country_match_points_unaffected_by_flat_elimination_award(monkeypatch):
    # A club eliminated in qualifying (never reaches a League Phase) gets
    # a flat CLUB-level award (2.5 for a Play-off-round elimination,
    # unrelated to its real per-leg points, which sum to only 0.5 here --
    # one qualifying-rate draw (0.5) and one qualifying-rate loss (0)).
    # Country-level must use the real per-leg sum (0.5), not the flat award.
    _clear_caches()
    _patch_fixtures(monkeypatch, {
        "Conference League": [
            _fixture("Playoff round", "Test FC", "Filler A", 1, 1, "ev1"),
            _fixture("Playoff round", "Filler A", "Test FC", 1, 0, "ev2"),
        ],
    })
    monkeypatch.setattr(cl, "_load_club_country_map", lambda: {"Test FC": "Testland"})

    club_points = cl._compute_live_club_points("fake-key")
    assert club_points.get("Test FC") == 2.5  # flat Play-off-round elimination award, club-side

    country_match = cl._compute_country_match_points("fake-key")
    assert country_match.get("Test FC") == 0.5  # the real draw's qualifying-rate point (0.5), nothing more

    raw = cl._compute_live_raw_points("fake-key")
    assert raw.get("Testland") == 0.5
