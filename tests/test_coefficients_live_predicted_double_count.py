"""
Two related, both real, bugs in how this site computes a CLUB's own UEFA
season coefficient points.

1. (2026-11-30) predicted_club_coefficients() used _compute_live_club_
   points() (every round, including League Phase, plus bonus) as the base
   for predicted_total, then added predicted_additional on top -- but
   predicted_additional comes from cached_league_phase_simulation, which
   replays EVERY League Phase match (real results injected for already-
   played ones) as a FULL SEASON total. Adding both double-counted every
   League Phase match already played, and any bonus already credited, a
   second time (Shakhtar Donetsk: 9.000 real points, bound for
   elimination, showing an inflated 20.287 predicted total).

2. (2026-12-01) The underlying D.4 match-points calculation itself was
   wrong for qualifying/play-off rounds -- it summed every individual
   leg's own win/draw/loss at the halved qualifying rate, when UEFA's
   real rule (confirmed against uefa.com/nationalassociations/
   uefarankings/club/about/, cross-checked against kassiesa.net's real
   published figures for 3 real clubs) is completely different:

   - A club that reaches a League Phase this season (its own competition
     or a lower one after cascading) has ALL its qualifying/play-off
     points discarded entirely (D.4.2c/D.4.3c) -- its match-point
     contribution is PURELY its real League Phase points, floored at
     that competition's guaranteed minimum (3.000 Europa League, 2.500
     Conference League, none for the Champions League).
   - A club eliminated in qualifying/play-offs WITHOUT ever reaching a
     League Phase gets a single FLAT award based on the deepest round it
     reached (1.000/1.500/2.000/2.500 for Q1/Q2/Q3/Play-offs), not a sum
     of its individual leg results -- regardless of which competition's
     bracket that round was nominally under, since a club cascading
     Champions League -> Europa League -> Conference League qualifying
     is still one continuous journey for this purpose.

   Verified against 3 real clubs this same day: Shamrock Rovers
   (eliminated in a play-off round after cascading through 2
   competitions -- 2.500), Ararat-Armenia and Levski Sofia (both reached
   a League Phase after cascading, both below the Europa League's 3.000
   guaranteed minimum at the time -- both floored to 3.000... Levski's
   real total was 5.000, above the floor, so unaffected by it).
"""

import numpy as np
import pandas as pd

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
        cl.predicted_club_coefficients,
    ):
        fn.clear()


def _patch_fixtures(monkeypatch, comp_fixtures: dict[str, list[dict]]):
    def fake_fetch(comp_name, key):
        return comp_fixtures.get(comp_name, []), []
    monkeypatch.setattr(cl, "_fetch_comp_fixtures", fake_fetch)


def test_eliminated_club_gets_flat_award_by_deepest_round_reached(monkeypatch):
    # Shamrock Rovers' real 2026/27 journey: won Champions League Q1,
    # lost CL Q2 (cascades to Europa League), won EL Q3 leg 1 but lost
    # the tie on aggregate (cascades to Conference League), drew then
    # lost the Conference League Play-off round -- eliminated there,
    # never reaching any League Phase. Real total per kassiesa.net:
    # 2.500 (the flat Play-off-round elimination award), NOT the 3.500
    # a per-leg sum across all 8 matches gives.
    _clear_caches()
    _patch_fixtures(monkeypatch, {
        "Champions League": [
            _fixture("1st Qualifying Round", "Floriana", "Shamrock Rovers", 2, 0, "ev1"),
            _fixture("1st Qualifying Round", "Shamrock Rovers", "Floriana", 5, 1, "ev2"),
            _fixture("2nd Qualifying Round", "Ararat-Armenia", "Shamrock Rovers", 2, 0, "ev3"),
            _fixture("2nd Qualifying Round", "Shamrock Rovers", "Ararat-Armenia", 2, 1, "ev4"),
        ],
        "Europa League": [
            _fixture("3rd Qualifying Round", "Shamrock Rovers", "Egnatia", 3, 1, "ev5"),
            _fixture("3rd Qualifying Round", "Egnatia", "Shamrock Rovers", 5, 1, "ev6"),
        ],
        "Conference League": [
            _fixture("Playoff round", "Shamrock Rovers", "KuPS", 1, 1, "ev7"),
            _fixture("Playoff round", "KuPS", "Shamrock Rovers", 1, 0, "ev8"),
        ],
    })

    points = cl._compute_live_club_points("fake-key")
    assert points.get("Shamrock Rovers") == 2.5


def test_club_reaching_league_phase_discards_qualifying_entirely(monkeypatch):
    # A club wins its only qualifying tie (worth 1.0 if summed per-leg,
    # which is exactly the bug) then reaches the League Phase, picking
    # up only 1 point there (1 draw) -- below the Europa League's 3.000
    # guaranteed minimum. Real total must be the floor (3.000), NOT
    # qualifying-plus-league-phase (1.0 + 1.0 = 2.0) and NOT the
    # unfloored league-phase points alone (1.0).
    _clear_caches()
    _patch_fixtures(monkeypatch, {
        "Europa League": [
            _fixture("1st Qualifying Round", "Test FC", "Filler A", 2, 0, "ev1"),
            _fixture("League Stage", "Test FC", "Filler B", 1, 1, "ev2"),
        ],
    })

    points = cl._compute_live_club_points("fake-key")
    assert points.get("Test FC") == 3.0


def test_pre_league_phase_club_points_is_zero_once_league_phase_reached(monkeypatch):
    # The per-club base predicted_total starts from -- must be absent/
    # zero once a club reaches a League Phase (all qualifying discarded),
    # so predicted_additional's own full-season League Phase simulation
    # isn't double-counted on top of it.
    _clear_caches()
    _patch_fixtures(monkeypatch, {
        "Champions League": [
            _fixture("3rd Qualifying Round", "Shakhtar Donetsk", "Filler A", 2, 0, "ev1"),
            _fixture("League Stage", "Shakhtar Donetsk", "Filler C", 3, 0, "ev3"),
        ],
    })
    monkeypatch.setattr(cl, "_final_league_phase_standings", lambda comp, key: None)
    monkeypatch.setattr(cl, "_live_league_phase_bounds", lambda comp, key: None)

    qualifying_only = cl._compute_pre_league_phase_club_points("fake-key")
    assert qualifying_only.get("Shakhtar Donetsk", 0.0) == 0.0


def test_pre_league_phase_club_points_matches_elimination_award_when_out(monkeypatch):
    # For a club that's eliminated (never reaches a League Phase), the
    # qualifying-only base IS the club's entire real total -- it should
    # equal what _compute_live_club_points gives them too (no bonus
    # applies to a club no longer in Europe).
    _clear_caches()
    _patch_fixtures(monkeypatch, {
        "Conference League": [
            _fixture("2nd Qualifying Round", "Test FC", "Filler A", 0, 1, "ev1"),
            _fixture("2nd Qualifying Round", "Filler A", "Test FC", 2, 0, "ev2"),
        ],
    })
    monkeypatch.setattr(cl, "_final_league_phase_standings", lambda comp, key: None)
    monkeypatch.setattr(cl, "_live_league_phase_bounds", lambda comp, key: None)

    qualifying_only = cl._compute_pre_league_phase_club_points("fake-key")
    full_live = cl._compute_live_club_points("fake-key")
    assert qualifying_only.get("Test FC") == full_live.get("Test FC") == 1.5


def test_predicted_total_gets_league_phase_floor_not_addition(monkeypatch):
    # End-to-end through predicted_club_coefficients() itself (not just
    # its sub-components): a club already confirmed into the Europa
    # League's League Phase, whose simulated rest-of-season average is
    # 1.000 -- well below the 3.000 guaranteed minimum. The regulation
    # text (D.4.2c, quoted by the user verbatim from documents.uefa.com)
    # is explicit that this minimum REPLACES the shortfall (max), it is
    # NOT added on top of the actual total, and it only applies once the
    # club has actually reached the League Phase.
    _clear_caches()
    cl.predicted_country_ranking.clear()
    monkeypatch.setattr(
        cl, "predicted_country_ranking",
        lambda: (pd.DataFrame(), [], [{"Test FC": np.array([1.0] * 100)}], {"Test FC": "Testland"}),
    )
    monkeypatch.setattr(cl, "_compute_live_club_points", lambda key: {"Test FC": 1.0})
    monkeypatch.setattr(cl, "_compute_pre_league_phase_club_points", lambda key: {})
    monkeypatch.setattr(cl, "_club_league_phase_comp", lambda key: {"Test FC": "Europa League"})

    table, _warnings = cl.predicted_club_coefficients()
    row = table[table["club"] == "Test FC"].iloc[0]
    # qualifying (0.0, discarded) + predicted_additional (1.000) = 1.000,
    # which is BELOW the 3.000 floor -- must be floored to exactly
    # 3.000, not 1.000 (unfloored) and not 4.000 (floor wrongly added).
    assert row["predicted_total"] == 3.0
    assert row["reached_league_phase"]


def test_predicted_total_for_club_eliminated_in_qualifying_is_not_floored(monkeypatch):
    # A club eliminated in qualifying/play-offs without ever reaching a
    # League Phase -- since qualifying is fully decided for the whole
    # season up front, this is already a FINAL state, not a pending one.
    # The guaranteed minimum is a League-Phase-only rule (D.4.2c/D.4.3c) and
    # must NOT apply here even though the raw number (1.000) is itself
    # below the Europa League floor -- and reached_league_phase must be
    # False, the signal callers use to show "X" instead of a number.
    _clear_caches()
    cl.predicted_country_ranking.clear()
    # Mirrors the real shape for an eliminated club -- it never appears in
    # any simulated_club_points array at all (predicted_country_ranking's
    # own docstring: no further fixtures means no simulated outcome),
    # not merely a low one.
    monkeypatch.setattr(
        cl, "predicted_country_ranking",
        lambda: (pd.DataFrame(), [], [{}], {"Test FC": "Testland"}),
    )
    monkeypatch.setattr(cl, "_compute_live_club_points", lambda key: {"Test FC": 1.5})
    monkeypatch.setattr(cl, "_compute_pre_league_phase_club_points", lambda key: {"Test FC": 1.5})
    monkeypatch.setattr(cl, "_club_league_phase_comp", lambda key: {})

    table, _warnings = cl.predicted_club_coefficients()
    row = table[table["club"] == "Test FC"].iloc[0]
    assert row["predicted_additional"] == 0.0
    assert row["predicted_total"] == 1.5 == row["current_points"]
    assert not row["reached_league_phase"]
