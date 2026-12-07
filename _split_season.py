"""
Helpers for leagues with split seasons (regular season + conference rounds).

Providers cannot reliably keep split-league standings tables up to
date.  The table endpoint is therefore used only to identify which conference
each team belongs to; actual post-split standings are always recomputed in
football_rankings.py from the presplit snapshot + played fixture results.

pts_factor values:
  1.0 – points carried over fully (most leagues)
  0.5 – points halved going into split phase (Belgium, Austria, Romania, Serbia)
  0.0 – points reset to zero (Malta Apertura/Clausura)
"""


def get_split_info(standings: list[dict], split_round: int,
                   n_champ: int = None, n_mid: int = 0,
                   pts_factor: float = 1.0,
                   presplit: list[dict] = None) -> dict | None:
    """
    Returns None if still in regular season (no conference data yet).

    Returns a dict with:
        champ_teams   – set of team names in the Championship conference
        mid_teams     – set of team names in the Middle conference (may be empty)
        relg_teams    – set of team names in the Relegation conference
        pre_split     – list of end-of-regular-season rows (sorted by rank)
        champ_current – current Championship conference rows (sorted by rank)
        mid_current   – current Middle conference rows (may be empty)
        relg_current  – current Relegation conference rows (sorted by rank)
        pts_factor    – float: 1.0 full / 0.5 halved / 0.0 reset

    presplit: optional saved snapshot of standings at exactly split_round; used
    as split_rows when the provider stops returning the pre-split rows after the
    split has started.
    """
    split_rows   = [r for r in standings if int(r.get("intPlayed") or 0) == split_round]
    current_rows = [r for r in standings if int(r.get("intPlayed") or 0) >  split_round]

    # Fallback A: provider dropped the pre-split rows — use the saved snapshot
    if not split_rows and presplit:
        split_rows = list(presplit)

    # Fallback B: no snapshot either, but we know n_champ and have current rows
    # Derive group membership purely from current league rankings
    if not split_rows and current_rows and n_champ:
        split_rows = sorted(current_rows, key=lambda r: int(r.get("intRank") or 99))

    # Fallback C: regular season finished, split rounds not yet started
    # All teams sit at exactly split_round; use split_rows as a proxy for current_rows
    # so the split groups are shown (with 0 games played in split phase)
    if split_rows and not current_rows:
        current_rows = list(split_rows)

    # NOTE 2026-10-19: a "Fallback D" briefly lived here (2026-10-13 to
    # 2026-10-19) that trusted strDescription group labels alone as proof
    # the split had already happened, on the theory that some providers
    # reset intPlayed after a real split. That theory was wrong: for every
    # league it was confirmed against (Czech First League, Cypriot First
    # Division, Danish Superliga, Greek Super League 1, Austrian
    # Bundesliga, Swiss Super League), intPlayed was simply reporting a
    # genuinely early-season regular round-robin accurately -- the
    # strDescription groups were a provider-side PREVIEW of projected
    # group destinations based on current standing, shown well before the
    # real split_round, while plenty of remaining fixtures still actually
    # crossed group lines (confirmed live: Bohemians 1905 "Relegation
    # Play-offs" still scheduled to play Mlada Boleslav "Play-offs" for
    # Czech First League, among many other cross-group examples). Treating
    # that preview as a real split skipped the correct "regular season
    # still running" code path entirely -- including the whole-table
    # Predictions tab and its own "Projected Play-offs / Play-outs"
    # sub-simulation (entrants = predicted finishers, not real ones),
    # which is the actual intended behaviour before a split genuinely
    # happens. Removed rather than fixed in place, since the premise
    # (identify a real split without real fixtures to confirm it) doesn't
    # hold -- intPlayed vs split_round (Fallbacks A-C above) remains the
    # only signal actually tied to the real calendar.

    if not split_rows or not current_rows:
        return None  # Regular season still running

    # Try to identify conferences from strDescription
    champ_teams = {
        r["strTeam"] for r in split_rows
        if "championship" in (r.get("strDescription") or "").lower()
    }
    relg_teams = {
        r["strTeam"] for r in split_rows
        if "relegation" in (r.get("strDescription") or "").lower()
    }
    # Middle group: anything described as europa/play-off/conference/middle
    # that isn't championship or relegation
    _mid_keywords = ("europa", "play-off", "playoff", "conference", "middle")
    mid_teams = {
        r["strTeam"] for r in split_rows
        if any(kw in (r.get("strDescription") or "").lower() for kw in _mid_keywords)
        and r["strTeam"] not in champ_teams
        and r["strTeam"] not in relg_teams
    }

    # Fallback 1: use n_champ (+ n_mid) rank split when strDescription not available
    # Only reliable when split_rows contains ALL teams (no team has advanced yet)
    _split_team_set   = {r["strTeam"] for r in split_rows}
    _current_team_set = {r["strTeam"] for r in current_rows}
    _all_teams_in_split = not (_current_team_set - _split_team_set)
    if (not champ_teams or not relg_teams) and n_champ and _all_teams_in_split:
        sorted_split = sorted(split_rows, key=lambda r: int(r.get("intRank") or 99))
        champ_teams = {r["strTeam"] for r in sorted_split[:n_champ]}
        if n_mid:
            mid_teams  = {r["strTeam"] for r in sorted_split[n_champ:n_champ + n_mid]}
            relg_teams = {r["strTeam"] for r in sorted_split[n_champ + n_mid:]}
        else:
            relg_teams = {r["strTeam"] for r in sorted_split[n_champ:]}

    # Fallback 2: champ teams have already advanced past split_round;
    # split_rows contains only the relg/mid teams, current_rows only the champ teams
    if (not champ_teams or not relg_teams) and _current_team_set and _split_team_set:
        if not (_current_team_set & _split_team_set):   # disjoint → safe to assign
            champ_teams = _current_team_set
            relg_teams  = _split_team_set - mid_teams

    # Allow empty relg_teams when all remaining teams are in champ
    # (e.g. Moldova: 2 relg-playoff teams leave the main standings entirely)
    _only_champ_remaining = bool(
        champ_teams and not relg_teams
        and _current_team_set and _current_team_set <= champ_teams
    )
    if not champ_teams or (not relg_teams and not _only_champ_remaining):
        return None  # Cannot identify conferences

    def _sort(rows):
        return sorted(rows, key=lambda r: int(r.get("intRank") or 99))

    champ_current = _sort([r for r in current_rows if r["strTeam"] in champ_teams])
    mid_current   = _sort([r for r in current_rows if r["strTeam"] in mid_teams])
    relg_current  = _sort([r for r in current_rows if r["strTeam"] in relg_teams])
    # If relegation conference hasn't started yet, fall back to their split-round rows
    if not relg_current:
        relg_current = _sort([r for r in split_rows if r["strTeam"] in relg_teams])
    if not mid_current and mid_teams:
        mid_current = _sort([r for r in split_rows if r["strTeam"] in mid_teams])

    # pre_split: all teams at the split round; if champ teams have already advanced
    # (their split-round rows are gone), use their current rows as a proxy
    pre_split_rows = _sort(split_rows)
    if not any(r["strTeam"] in champ_teams for r in pre_split_rows):
        # Supplement with champ current rows so the table shows all teams
        pre_split_rows = _sort(split_rows + [r for r in current_rows if r["strTeam"] in champ_teams])

    return {
        "champ_teams":   champ_teams,
        "mid_teams":     mid_teams,
        "relg_teams":    relg_teams,
        "pre_split":     pre_split_rows,
        "champ_current": champ_current,
        "mid_current":   mid_current,
        "relg_current":  relg_current,
        "pts_factor":    pts_factor,
    }


def conference_fixtures(fixtures: list[dict], teams: set[str]) -> list[dict]:
    """Return only fixtures where BOTH teams are in the given set."""
    return [
        f for f in fixtures
        if f.get("strHomeTeam") in teams and f.get("strAwayTeam") in teams
    ]


def top_up_remaining_fixtures(roster: list[dict], played: list[dict], remaining: list[dict],
                               meetings_per_pair: int) -> list[dict]:
    """Synthesize any fixtures the given roster's `meetings_per_pair` says
    should exist but aren't in `played`/`remaining` yet, and append them to
    `remaining`.

    Moved here (2026-12-07) from football_rankings.py/football_rankings_tier2.py's
    identical private copies so split_group_remaining_fixtures below can
    reuse it -- originally added for a flat (non-split) league's whole
    season (a provider publishing only a single leg of a quadruple
    round-robin, confirmed live for the Kosovan Superleague 2026-10-12 and
    Montenegrin First League); the mechanism itself is generic over any
    roster/played/remaining, which is what makes it reusable for a split
    league's post-split group too.

    Only the SET of future matches matters for simulate_season (it has no
    use for real fixture dates), so the synthesized fixtures don't try to
    guess real dates or an exact round number -- just who plays whom, and
    which side is "home", alternated per missing meeting and starting with
    whichever side has hosted the other less often so far, to keep a
    team's home/away balance reasonable without pretending to know the
    real future schedule."""
    teams = sorted({r["strTeam"] for r in roster if r.get("strTeam")})
    if len(teams) < 2:
        return remaining

    meetings: dict[frozenset, int] = {}
    home_counts: dict[tuple, int] = {}
    for f in played + remaining:
        h, a = f.get("strHomeTeam"), f.get("strAwayTeam")
        if h not in teams or a not in teams:
            continue
        pair = frozenset((h, a))
        meetings[pair] = meetings.get(pair, 0) + 1
        home_counts[(h, a)] = home_counts.get((h, a), 0) + 1

    synthetic = []
    for i, t1 in enumerate(teams):
        for t2 in teams[i + 1:]:
            missing = meetings_per_pair - meetings.get(frozenset((t1, t2)), 0)
            if missing <= 0:
                continue
            home, away = t1, t2
            if home_counts.get((t1, t2), 0) > home_counts.get((t2, t1), 0):
                home, away = t2, t1
            for _ in range(missing):
                synthetic.append({"strHomeTeam": home, "strAwayTeam": away})
                home, away = away, home

    return remaining + synthetic


def split_group_remaining_fixtures(
    group_teams: set[str], played_fixtures: list[dict], remaining_fixtures: list[dict],
    split_round: int, meetings_per_pair: int = 2,
) -> list[dict]:
    """The real remaining fixtures for ONE post-split group (Championship/
    Middle/Relegation Round), topped up to a full `meetings_per_pair`-way
    round-robin (double, by default -- every split league in this site's
    config plays a standard double round-robin post-split) when the
    provider hasn't published that group's own fixtures yet.

    Confirmed as a real bug 2026-12-07 (Moldovan National Division
    entering its Championship Round: 8 teams' Faza I -- 21 rounds, triple
    round-robin -- fully played, but the API had zero Faza II fixtures for
    the 6 qualifying teams at all). The two previous fallbacks both missed
    this: the naive "just use conference_fixtures" approach treats "the
    provider hasn't published this group's fixtures yet" as "this group
    has nothing left to play"; the roundrobin_fixtures(sorted(teams))
    fallback that replaced it only fired when remaining_fixtures (the
    WHOLE league's) was non-empty -- a guard added specifically to avoid
    fabricating a fake round-robin for an already-finished split group
    (Finnish Veikkausliiga, 2026-11-10), but one that backfires for any
    "champ_only"-style league where NOTHING else is left in the league
    once the regular season's last round completes, even though the
    Championship Round genuinely hasn't been played (or published) at all.

    This version sidesteps both failure modes by reusing the already-
    proven top_up_remaining_fixtures mechanism, scoped to this group's OWN
    post-split meetings only (excluding the regular-season meetings these
    same teams already played against each other before the split, via
    the same `intRound > split_round` filter recompute_conference_
    standings' own caller already uses for "post-split played fixtures" --
    see football_rankings.py's `_post_split_played`): since it counts real
    meetings instead of an all-or-nothing round-robin guess, it naturally
    tops up a PARTIALLY-published post-split schedule too, and naturally
    returns `remaining` unchanged (no fabrication at all) once the group's
    real meetings already satisfy meetings_per_pair -- including the
    Finnish case this is meant to keep handling correctly, without relying
    on a global, easily-defeated "whole league's remaining_fixtures" guard
    to tell the two situations apart."""
    post_split_played = [
        f for f in played_fixtures if int(f.get("intRound") or 0) > split_round
    ]
    group_played = conference_fixtures(post_split_played, group_teams)
    group_remaining = conference_fixtures(remaining_fixtures, group_teams)
    roster = [{"strTeam": t} for t in group_teams]
    return top_up_remaining_fixtures(roster, group_played, group_remaining, meetings_per_pair)


_DEFAULT_TIEBREAKERS = ["gd", "gf"]

# Tokens this function knows how to resolve purely from tracked match data.
# Anything else a league's config lists (fair_play, disciplinary,
# less_red_cards, less_yellow_cards, draw, playoffs, playoffs_champion,
# pts_no_round, regular_pts, ...) needs data this site doesn't fetch (card
# counts) or is a literal one-off outcome no formula can resolve (a coin
# toss, an actual playoff match) — those are treated as still-tied and
# skipped, same as if they weren't listed, rather than guessed at.
_KNOWN_TIEBREAK_RULES = {
    "gd", "gf", "away_gf", "wins", "away_wins", "less_losses",
    "h2h_pts", "h2h_gd", "h2h_gf", "h2h_away_gf", "h2h_wins",
}


def build_h2h(played_fixtures: list[dict]) -> dict[tuple[str, str], dict]:
    """h2h[(team, opponent)] = accumulated points/GD/GF/away-GF/wins from
    every meeting between exactly that pair, for head-to-head tiebreakers."""
    h2h: dict[tuple[str, str], dict] = {}

    def bump(team, opp, **kw):
        d = h2h.setdefault((team, opp), {"pts": 0, "gd": 0, "gf": 0, "away_gf": 0, "wins": 0})
        for k, v in kw.items():
            d[k] += v

    for f in played_fixtures:
        home, away = f.get("strHomeTeam"), f.get("strAwayTeam")
        if not home or not away:
            continue
        try:
            hg, ag = int(f.get("intHomeScore")), int(f.get("intAwayScore"))
        except (TypeError, ValueError):
            continue
        if hg > ag:
            bump(home, away, pts=3, wins=1)
        elif hg < ag:
            bump(away, home, pts=3, wins=1)
        else:
            bump(home, away, pts=1)
            bump(away, home, pts=1)
        bump(home, away, gd=hg - ag, gf=hg)
        bump(away, home, gd=ag - hg, gf=ag, away_gf=ag)
    return h2h


def rank_tied_group(group: list[dict], rules: list[str], h2h: dict[tuple[str, str], dict]) -> list[dict]:
    """Rank standings rows tied on points using the given tiebreaker rules,
    recursively re-applying the next rule to any still-tied subgroup — same
    recursive-split approach as simulator.py's Monte Carlo `_rank_group`,
    but reading each team's already-known season totals + head-to-head
    instead of a simulated one."""
    if len(group) <= 1:
        return list(group)

    for idx, rule in enumerate(rules):
        if rule not in _KNOWN_TIEBREAK_RULES:
            continue

        def score(row, rule=rule):
            team = row["strTeam"]
            if rule.startswith("h2h_"):
                field = rule[len("h2h_"):]
                if field == "away_gf":
                    field = "away_gf"
                return sum(
                    h2h.get((team, o["strTeam"]), {}).get(field, 0)
                    for o in group if o is not row
                )
            if rule == "gd":
                return row.get("intGoalDifference", 0)
            if rule == "gf":
                return row.get("intGoalsFor", 0)
            if rule == "away_gf":
                return row.get("intAwayGoalsFor", 0)
            if rule == "wins":
                return row.get("intWin", 0)
            if rule == "away_wins":
                return row.get("intAwayWin", 0)
            if rule == "less_losses":
                return -row.get("intLoss", 0)
            return 0

        scores = {id(row): score(row) for row in group}
        if len(set(scores.values())) == 1:
            continue  # still all tied on this rule, try the next one

        remaining_rules = rules[idx + 1:]
        sorted_group = sorted(group, key=lambda r: scores[id(r)], reverse=True)

        result = []
        i = 0
        while i < len(sorted_group):
            j = i + 1
            while j < len(sorted_group) and scores[id(sorted_group[j])] == scores[id(sorted_group[i])]:
                j += 1
            subgroup = sorted_group[i:j]
            result.extend(rank_tied_group(subgroup, remaining_rules, h2h) if len(subgroup) > 1 else subgroup)
            i = j
        return result

    return list(group)  # every known rule exhausted, still tied — keep as-is


def recompute_conference_standings(
    base_rows: list[dict],
    played_fixtures: list[dict],
    pts_factor: float = 1.0,
    pts_round: str = "down",
    tiebreakers: list[str] | None = None,
    points_adjustments: dict[str, int] | None = None,
) -> list[dict]:
    """
    Build conference standings from scratch using the presplit snapshot as
    the base and applying played post-split fixtures on top.

    Applies pts_factor to starting points, then adds W/D/L/GF/GA from each
    played fixture, then re-ranks by points → tiebreakers (the league's own
    configured rule order — see rank_tied_group — defaulting to GD → GF
    when not supplied, matching simulator.py's own default).
    Called for every conference (champ / mid / relg) because the provider
    does not update split-league tables post-split.

    points_adjustments: {team: delta} applied once, after real results are
    tallied but before ranking -- for disciplinary/admin point deductions
    (match-fixing, insolvency, etc.) the live-data provider's own fixture
    results never reflect, since no actual match produced them. Sourced
    from a league's own config.py "points_deductions" field.
    """
    import copy
    import math

    rows: dict[str, dict] = {}
    for r in base_rows:
        row = copy.deepcopy(r)
        raw_pts = int(r.get("intPoints") or 0)
        if pts_factor == 1.0:
            adj_pts = raw_pts
        elif pts_round == "up":
            adj_pts = math.ceil(raw_pts * pts_factor)
        else:
            adj_pts = math.floor(raw_pts * pts_factor)
        row["intPoints"]         = adj_pts
        row["intWin"]            = int(r.get("intWin")            or 0)
        row["intDraw"]           = int(r.get("intDraw")           or 0)
        row["intLoss"]           = int(r.get("intLoss")           or 0)
        row["intGoalsFor"]       = int(r.get("intGoalsFor")       or 0)
        row["intGoalsAgainst"]   = int(r.get("intGoalsAgainst")   or 0)
        row["intPlayed"]         = int(r.get("intPlayed")         or 0)
        row["intAwayGoalsFor"]   = int(r.get("intAwayGoalsFor")   or 0)
        row["intAwayWin"]        = int(r.get("intAwayWin")        or 0)
        # Store rounding bonus: when pts_factor=0.5 and pre-split pts were odd,
        # the team lost 0.5 pts to flooring — credited back as tiebreaker
        row["_half_pts_bonus"] = (
            0.5 if (pts_factor == 0.5 and pts_round == "down" and raw_pts % 2 == 1) else 0.0
        )
        rows[r["strTeam"]] = row

    for fix in played_fixtures:
        home = fix.get("strHomeTeam")
        away = fix.get("strAwayTeam")
        try:
            hg = int(fix.get("intHomeScore"))
            ag = int(fix.get("intAwayScore"))
        except (TypeError, ValueError):
            continue
        if home not in rows or away not in rows:
            continue
        rows[home]["intPlayed"] += 1
        rows[away]["intPlayed"] += 1
        rows[home]["intGoalsFor"]     += hg
        rows[home]["intGoalsAgainst"] += ag
        rows[away]["intGoalsFor"]     += ag
        rows[away]["intGoalsAgainst"] += hg
        rows[away]["intAwayGoalsFor"] += ag
        if hg > ag:
            rows[home]["intWin"]    += 1
            rows[home]["intPoints"] += 3
            rows[away]["intLoss"]   += 1
        elif hg < ag:
            rows[away]["intWin"]     += 1
            rows[away]["intAwayWin"] += 1
            rows[away]["intPoints"]  += 3
            rows[home]["intLoss"]    += 1
        else:
            rows[home]["intDraw"]   += 1
            rows[home]["intPoints"] += 1
            rows[away]["intDraw"]   += 1
            rows[away]["intPoints"] += 1

    if points_adjustments:
        for team, delta in points_adjustments.items():
            if team in rows:
                rows[team]["intPoints"] += delta

    row_list = list(rows.values())
    for row in row_list:
        row["intGoalDifference"] = row["intGoalsFor"] - row["intGoalsAgainst"]

    rules = tiebreakers if tiebreakers else _DEFAULT_TIEBREAKERS
    h2h = build_h2h(played_fixtures) if any(r.startswith("h2h") for r in rules) else {}

    row_list.sort(key=lambda r: -(int(r["intPoints"]) + r.get("_half_pts_bonus", 0.0)))
    ranked: list[dict] = []
    i = 0
    while i < len(row_list):
        j = i + 1
        while j < len(row_list) and (
            int(row_list[j]["intPoints"]) + row_list[j].get("_half_pts_bonus", 0.0)
        ) == (
            int(row_list[i]["intPoints"]) + row_list[i].get("_half_pts_bonus", 0.0)
        ):
            j += 1
        group = row_list[i:j]
        ranked.extend(rank_tied_group(group, rules, h2h) if len(group) > 1 else group)
        i = j

    for i, row in enumerate(ranked, start=1):
        row["intRank"] = i
    return ranked


def ensure_full_roster(roster_rows: list[dict], fixtures: list[dict]) -> list[dict]:
    """Fill in any team missing from roster_rows using the fixture list.

    API-Football's /standings endpoint has been observed to return only the
    teams that have already played a match early in a season (e.g. day 1 of
    18, with just one match kicked off) — a whole table would otherwise be
    silently truncated to whichever handful of teams happened to have played
    first. fixtures should be played + remaining so every scheduled team is
    covered regardless of provider quirks.

    A team is only padded in if the number of distinct opponents it faces in
    the fixture list is at least the size of the already-known roster. A
    genuinely-missing roster member of this same competition has a full
    season's schedule against most/all of the other teams, so it clears this
    easily (even a 1-team-known roster only needs 1 opponent to match, which
    is exactly the early-season case this function exists for). An external
    cross-tier play-off opponent (e.g. a 2nd tier team meeting this league's
    relegation side in a two-legged promotion/relegation tie — confirmed for
    Finland's Veikkausliiga/Ykkönen play-off) only ever appears against that
    one rival, so once the roster is mostly known it falls well short of this
    bar and is correctly left out rather than added as a fake zero-stat row.
    """
    known = {r["strTeam"] for r in roster_rows if r.get("strTeam")}
    min_opponents = max(1, len(known))
    opponents: dict[str, set] = {}
    badges: dict[str, str] = {}
    for f in fixtures:
        home, away = f.get("strHomeTeam"), f.get("strAwayTeam")
        if home and home not in known:
            opponents.setdefault(home, set())
            badges.setdefault(home, f.get("strHomeTeamBadge", ""))
            if away:
                opponents[home].add(away)
        if away and away not in known:
            opponents.setdefault(away, set())
            badges.setdefault(away, f.get("strAwayTeamBadge", ""))
            if home:
                opponents[away].add(home)

    extra = [
        {"strTeam": name, "strBadge": badges.get(name, "")}
        for name, opps in opponents.items()
        if len(opps) >= min_opponents
    ]
    return roster_rows + extra


def compute_full_standings(
    roster_rows: list[dict], played_fixtures: list[dict], tiebreakers: list[str] | None = None,
    points_adjustments: dict[str, int] | None = None,
) -> list[dict]:
    """
    Build a whole league's table from scratch: every team at 0 played, then
    every played fixture applied on top. Used as the site's primary standings
    source for every league (regardless of provider) instead of trusting the
    provider's own aggregated table endpoint, which live-data providers have
    been observed to lag behind actual match results by anywhere from
    minutes to hours.

    roster_rows only needs to supply the team list + badges (typically the
    provider's own get_standings() result) — its stats are zeroed and ignored.

    tiebreakers should be the league's own configured rule order (e.g.
    cfg["tiebreakers"]) so ties resolve the same way here as they do on the
    Predictions tab's simulation — defaults to GD → GF when not supplied.

    points_adjustments: see recompute_conference_standings' own docstring
    (e.g. cfg.get("points_deductions")).
    """
    zeroed = []
    for r in roster_rows:
        row = dict(r)
        row.update({
            "intPlayed": 0, "intWin": 0, "intDraw": 0, "intLoss": 0,
            "intGoalsFor": 0, "intGoalsAgainst": 0, "intGoalDifference": 0,
            "intPoints": 0,
        })
        zeroed.append(row)
    return recompute_conference_standings(
        zeroed, played_fixtures, pts_factor=1.0, pts_round="down", tiebreakers=tiebreakers,
        points_adjustments=points_adjustments,
    )


def compute_expected_pts(
    standings: list[dict], remaining_fixtures: list[dict], ratings_df, home_advantage: float,
) -> dict[str, float]:
    """{team: expected_final_points} from current points + Poisson fixture
    odds over `remaining_fixtures` -- moved here from football_rankings.py
    (still used there) so a BEFORE-the-real-split projection (e.g.
    european_2027_28.py's own predicted-final-table resolution) can reuse
    the exact same seeding logic without importing a Streamlit page
    module. Used by playoff_standings below to seed a projected play-off
    group from each team's PROJECTED points at the split, not today's raw
    current points (see that function's own docstring for why the
    difference matters -- a team with games in hand looks weaker than it
    really is if seeded from today's incomplete table)."""
    from simulator import fixture_odds  # local import -- simulator.py itself imports from this module

    current = {row["strTeam"]: int(row.get("intPoints", 0)) for row in standings}
    odds_list = fixture_odds(remaining_fixtures, ratings_df, home_advantage)
    exp = dict(current)
    for f, odds in zip(remaining_fixtures, odds_list):
        h, a = f.get("strHomeTeam", ""), f.get("strAwayTeam", "")
        if h in exp:
            exp[h] += 3 * odds["home_win"] + odds["draw"]
        if a in exp:
            exp[a] += 3 * odds["away_win"] + odds["draw"]
    return exp


def playoff_standings(
    teams: list, standings_lookup: dict, pts_factor: float,
    exp_pts: dict[str, float] | None = None,
) -> list:
    """Mock standings for a play-off group: points adjusted by pts_factor,
    goals zeroed. Moved here from football_rankings.py (still used there)
    for the same reason compute_expected_pts above was -- see that
    function's own docstring for why exp_pts (projected points at the
    split), not today's raw current points, is the right seed. Falls back
    to today's raw points if a team is missing from exp_pts (shouldn't
    happen in practice)."""
    rows = []
    for i, team in enumerate(teams, 1):
        orig = standings_lookup.get(team, {})
        pts = (exp_pts or {}).get(team, int(orig.get("intPoints", 0) or 0))
        rows.append({
            "strTeam": team,
            "intPoints": round(pts * pts_factor),
            "intPlayed": 0, "intWin": 0, "intDraw": 0, "intLoss": 0,
            "intGoalsFor": 0, "intGoalsAgainst": 0, "intGoalDifference": 0,
            "intRank": i,
            "strBadge": orig.get("strBadge", ""),
        })
    return rows


def roundrobin_fixtures(teams: list) -> list:
    """Generate home+away round-robin fixtures for a list of teams. Moved
    here from football_rankings.py (still used there), same reason as
    compute_expected_pts/playoff_standings above."""
    return [
        {"strHomeTeam": h, "strAwayTeam": a}
        for h in teams for a in teams if h != a
    ]
