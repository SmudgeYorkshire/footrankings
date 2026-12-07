"""
Tests for _split_season.py's tiebreak engine (rank_tied_group/build_h2h)
and the standings-building functions that use it. This logic underpins
every "live" table on the site — a regression here silently misranks
tied teams, which is hard to notice by eye.
"""

from _split_season import (
    build_h2h,
    rank_tied_group,
    compute_full_standings,
    ensure_full_roster,
    top_up_remaining_fixtures,
    split_group_remaining_fixtures,
)


def test_rank_tied_group_untouched_when_only_one_team():
    group = [{"strTeam": "A"}]
    assert rank_tied_group(group, ["gd", "gf"], {}) == group


def test_rank_tied_group_resolves_on_head_to_head():
    group = [
        {"strTeam": "A", "intGoalDifference": 5, "intGoalsFor": 10},
        {"strTeam": "B", "intGoalDifference": 5, "intGoalsFor": 10},
    ]
    h2h = {
        ("A", "B"): {"pts": 3, "gd": 1, "gf": 1, "away_gf": 0, "wins": 1},
        ("B", "A"): {"pts": 0, "gd": -1, "gf": 0, "away_gf": 0, "wins": 0},
    }
    result = rank_tied_group(group, ["h2h_pts", "h2h_gd", "gd", "gf"], h2h)
    assert [r["strTeam"] for r in result] == ["A", "B"]


def test_rank_tied_group_falls_through_unresolvable_rules():
    """Rules this site can't compute (no card data, literal playoff/coin
    toss) must be skipped, not crash or fabricate an answer."""
    group = [
        {"strTeam": "A", "intGoalDifference": 0, "intGoalsFor": 0},
        {"strTeam": "B", "intGoalDifference": 0, "intGoalsFor": 0},
    ]
    result = rank_tied_group(group, ["fair_play", "playoffs", "draw", "gd", "gf"], {})
    # still tied on every resolvable rule -> original order preserved
    assert [r["strTeam"] for r in result] == ["A", "B"]


def test_rank_tied_group_recurses_into_subgroups():
    """3 teams: A/B tied and ahead of C on GD; A/B further split by GF."""
    group = [
        {"strTeam": "A", "intGoalDifference": 5, "intGoalsFor": 10},
        {"strTeam": "B", "intGoalDifference": 5, "intGoalsFor": 8},
        {"strTeam": "C", "intGoalDifference": 1, "intGoalsFor": 20},
    ]
    result = rank_tied_group(group, ["gd", "gf"], {})
    assert [r["strTeam"] for r in result] == ["A", "B", "C"]


def test_build_h2h_basic():
    h2h = build_h2h([
        {"strHomeTeam": "A", "strAwayTeam": "B", "intHomeScore": 2, "intAwayScore": 1},
    ])
    assert h2h[("A", "B")] == {"pts": 3, "gd": 1, "gf": 2, "away_gf": 0, "wins": 1}
    assert h2h[("B", "A")] == {"pts": 0, "gd": -1, "gf": 1, "away_gf": 1, "wins": 0}


def test_build_h2h_draw_gives_both_sides_a_point():
    h2h = build_h2h([
        {"strHomeTeam": "A", "strAwayTeam": "B", "intHomeScore": 1, "intAwayScore": 1},
    ])
    assert h2h[("A", "B")]["pts"] == 1
    assert h2h[("B", "A")]["pts"] == 1
    assert h2h[("A", "B")]["wins"] == 0


def test_build_h2h_ignores_unscored_fixtures():
    h2h = build_h2h([
        {"strHomeTeam": "A", "strAwayTeam": "B", "intHomeScore": None, "intAwayScore": None},
    ])
    assert h2h == {}


def test_compute_full_standings_default_tiebreak_is_gd_then_gf():
    roster = [{"strTeam": t} for t in ("A", "B")]
    fixtures = [
        {"strHomeTeam": "A", "strAwayTeam": "B", "intHomeScore": 2, "intAwayScore": 0},
    ]
    table = compute_full_standings(roster, fixtures)
    assert [r["strTeam"] for r in table] == ["A", "B"]
    assert table[0]["intPoints"] == 3
    assert table[0]["intGoalDifference"] == 2


def test_compute_full_standings_head_to_head_beats_gd_gf_tie():
    """Regression test for the core bug fixed in this pass: two teams
    exactly level on points/GD/GF must be split by head-to-head when the
    league's tiebreaker order asks for it, not left in arbitrary order."""
    roster = [{"strTeam": t} for t in ("A", "B", "C", "D", "E")]
    fixtures = [
        {"strHomeTeam": "A", "strAwayTeam": "B", "intHomeScore": 1, "intAwayScore": 0},  # h2h: A > B
        {"strHomeTeam": "A", "strAwayTeam": "C", "intHomeScore": 1, "intAwayScore": 1},
        {"strHomeTeam": "B", "strAwayTeam": "D", "intHomeScore": 2, "intAwayScore": 0},
        {"strHomeTeam": "B", "strAwayTeam": "E", "intHomeScore": 0, "intAwayScore": 0},
    ]
    a = next(r for r in compute_full_standings(roster, fixtures) if r["strTeam"] == "A")
    b = next(r for r in compute_full_standings(roster, fixtures) if r["strTeam"] == "B")
    assert (a["intPoints"], a["intGoalDifference"], a["intGoalsFor"]) == \
           (b["intPoints"], b["intGoalDifference"], b["intGoalsFor"]), "test setup must be a genuine tie"

    default_order = [r["strTeam"] for r in compute_full_standings(roster, fixtures, tiebreakers=["gd", "gf"])
                      if r["strTeam"] in ("A", "B")]
    h2h_order = [r["strTeam"] for r in compute_full_standings(roster, fixtures, tiebreakers=["h2h_pts", "gd", "gf"])
                 if r["strTeam"] in ("A", "B")]
    assert h2h_order == ["A", "B"]
    # sanity: without any h2h rule, this specific engineered tie is left
    # in whatever order the teams were built in (not asserted which way,
    # just that the h2h-aware result is deterministic and correct)
    assert default_order[0] in ("A", "B")


def test_compute_full_standings_ranks_are_contiguous():
    roster = [{"strTeam": t} for t in ("A", "B", "C")]
    fixtures = [{"strHomeTeam": "A", "strAwayTeam": "B", "intHomeScore": 1, "intAwayScore": 0}]
    table = compute_full_standings(roster, fixtures)
    assert sorted(r["intRank"] for r in table) == [1, 2, 3]
    assert {r["strTeam"] for r in table} == {"A", "B", "C"}


def test_ensure_full_roster_pads_missing_teams_from_fixtures():
    roster = [{"strTeam": "A", "strBadge": "a.png"}]
    fixtures = [
        {"strHomeTeam": "A", "strAwayTeam": "B", "strAwayTeamBadge": "b.png"},
        {"strHomeTeam": "C", "strAwayTeam": "A", "strHomeTeamBadge": "c.png"},
    ]
    padded = ensure_full_roster(roster, fixtures)
    names = {r["strTeam"] for r in padded}
    assert names == {"A", "B", "C"}
    assert next(r for r in padded if r["strTeam"] == "B")["strBadge"] == "b.png"


def test_ensure_full_roster_does_not_duplicate_known_teams():
    roster = [{"strTeam": "A", "strBadge": "a.png"}]
    fixtures = [{"strHomeTeam": "A", "strAwayTeam": "B"}]
    padded = ensure_full_roster(roster, fixtures)
    assert sum(1 for r in padded if r["strTeam"] == "A") == 1


def test_ensure_full_roster_excludes_cross_tier_playoff_opponent():
    # A full top-tier roster (A-L) plus a single two-legged relegation
    # play-off tie between the 12th-placed team (L) and an outside 2nd-tier
    # club (PK-35) -- PK-35 must not be padded in as a fake 13th roster row
    # (the Finland Veikkausliiga/Ykkönen case).
    roster = [{"strTeam": t} for t in "ABCDEFGHIJKL"]
    fixtures = [
        {"strHomeTeam": "L", "strAwayTeam": "PK-35", "strAwayTeamBadge": "pk35.png"},
        {"strHomeTeam": "PK-35", "strAwayTeam": "L", "strAwayTeamBadge": "l.png"},
    ]
    padded = ensure_full_roster(roster, fixtures)
    names = {r["strTeam"] for r in padded}
    assert "PK-35" not in names
    assert names == set("ABCDEFGHIJKL")


def _meeting_counts(fixtures):
    counts = {}
    for f in fixtures:
        pair = frozenset((f["strHomeTeam"], f["strAwayTeam"]))
        counts[pair] = counts.get(pair, 0) + 1
    return counts


def test_top_up_remaining_fixtures_synthesizes_missing_meetings():
    # Kosovan Superleague/Montenegrin First League case: a quadruple
    # round-robin where the provider only published a single leg.
    roster = [{"strTeam": t} for t in ("A", "B", "C")]
    played = [{"strHomeTeam": "A", "strAwayTeam": "B", "intHomeScore": 1, "intAwayScore": 0}]
    remaining = [{"strHomeTeam": "B", "strAwayTeam": "C"}]
    topped_up = top_up_remaining_fixtures(roster, played, remaining, meetings_per_pair=4)
    counts = _meeting_counts(played + topped_up)
    assert counts[frozenset({"A", "B"})] == 4
    assert counts[frozenset({"B", "C"})] == 4
    assert counts[frozenset({"A", "C"})] == 4


def test_top_up_remaining_fixtures_noop_when_already_satisfied():
    roster = [{"strTeam": t} for t in ("A", "B")]
    played = [
        {"strHomeTeam": "A", "strAwayTeam": "B", "intHomeScore": 1, "intAwayScore": 0},
        {"strHomeTeam": "B", "strAwayTeam": "A", "intHomeScore": 2, "intAwayScore": 1},
    ]
    remaining = []
    topped_up = top_up_remaining_fixtures(roster, played, remaining, meetings_per_pair=2)
    assert topped_up == []


def test_split_group_remaining_fixtures_ignores_pre_split_meetings():
    # Moldovan National Division case, confirmed live 2026-12-07: 6 teams
    # already met 3 times each in Faza I (a triple round-robin, rounds
    # 1-21) before qualifying for Faza II's own, separate double
    # round-robin (10 more rounds) -- the provider has zero Faza II
    # fixtures published yet. Faza I's own meetings must NOT count toward
    # Faza II's quota, or nothing would get synthesized at all.
    group_teams = {"A", "B", "C"}
    split_round = 21
    played_fixtures = []
    for rnd in (1, 8, 15):  # 3 meetings per pair, all pre-split (<= 21)
        for h, a in (("A", "B"), ("B", "C"), ("C", "A")):
            played_fixtures.append({
                "strHomeTeam": h, "strAwayTeam": a,
                "intHomeScore": 1, "intAwayScore": 0, "intRound": rnd,
            })
    remaining_fixtures = []  # provider has nothing beyond Faza I yet

    result = split_group_remaining_fixtures(
        group_teams, played_fixtures, remaining_fixtures, split_round, meetings_per_pair=2,
    )
    counts = _meeting_counts(result)
    assert counts[frozenset({"A", "B"})] == 2
    assert counts[frozenset({"B", "C"})] == 2
    assert counts[frozenset({"A", "C"})] == 2


def test_split_group_remaining_fixtures_noop_once_post_split_phase_is_complete():
    # Finnish Veikkausliiga case, confirmed live 2026-11-10: a split group
    # that has ALREADY played its full post-split double round-robin must
    # not get a fake extra round-robin fabricated on top.
    group_teams = {"A", "B"}
    split_round = 10
    played_fixtures = [
        {"strHomeTeam": "A", "strAwayTeam": "B", "intHomeScore": 1, "intAwayScore": 0, "intRound": 5},
        {"strHomeTeam": "A", "strAwayTeam": "B", "intHomeScore": 2, "intAwayScore": 2, "intRound": 11},
        {"strHomeTeam": "B", "strAwayTeam": "A", "intHomeScore": 1, "intAwayScore": 1, "intRound": 12},
    ]
    remaining_fixtures = []

    result = split_group_remaining_fixtures(
        group_teams, played_fixtures, remaining_fixtures, split_round, meetings_per_pair=2,
    )
    assert result == []


def test_split_group_remaining_fixtures_tops_up_a_partially_published_phase():
    # The provider has published ONE of the post-split group's two
    # meetings so far (and it's still scheduled, not played) -- only the
    # missing second meeting should be synthesized, not a fresh pair.
    group_teams = {"A", "B"}
    split_round = 10
    played_fixtures = [
        {"strHomeTeam": "A", "strAwayTeam": "B", "intHomeScore": 2, "intAwayScore": 0, "intRound": 3},
    ]
    remaining_fixtures = [
        {"strHomeTeam": "A", "strAwayTeam": "B", "intRound": 12},
    ]

    result = split_group_remaining_fixtures(
        group_teams, played_fixtures, remaining_fixtures, split_round, meetings_per_pair=2,
    )
    # The real published fixture stays untouched, plus exactly one
    # synthesized fixture to reach the quota of 2.
    assert len(result) == 2
    assert result[0] == {"strHomeTeam": "A", "strAwayTeam": "B", "intRound": 12}
