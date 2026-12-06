"""La liste des joueurs d'une ligue SHM, pour /joueur : faite une fois, gardée quelques heures."""

import asyncio
from pathlib import Path

import pytest

from draft_bot import players, shm
from draft_bot.transactions import PlayerLine

ROSTER = shm.parse_roster((Path(__file__).parent / "fixtures" / "shm_effectifs_stats.html").read_text(encoding="utf-8"))


def line(name, position="C", age="25", level="NHL"):
    return PlayerLine(name, position, age, "1 000 000", "2", (("OA", "70"),), level=level)


class Clock:
    def __init__(self):
        self.now = 1000.0

    def __call__(self):
        return self.now


class FakeSite:
    """SHM vu par la liste : les équipes du menu et la page « Effectifs » de chacune."""

    def __init__(self, rosters, names=None):
        self.rosters = rosters
        self.names = names or {code: f"Équipe {code}" for code in rosters}
        self.requests = []
        self.errors = {}
        self.standings_teams = True
        self.delay = 0

    async def standings(self, slug):
        self.requests.append("classement")
        return shm.StandingsPage([], dict(self.names) if self.standings_teams else {})

    async def history(self, slug, page=1):
        self.requests.append("historique")
        return shm.ShmPage([], dict(self.names), False)

    async def roster(self, slug, code):
        self.requests.append(code)
        if self.delay:
            await asyncio.sleep(self.delay)
        if code in self.errors:
            raise self.errors[code]
        return dict(self.rosters.get(code, {}))


def directory(site):
    clock = Clock()
    return players.PlayerDirectory(site, clock=clock), clock


def league(count):
    """Une ligue de `count` équipes : le nombre d'équipes vient toujours de SHM."""
    return {f"T{i:02d}": {f"joueur {i}": line(f"Joueur {i}")} for i in range(count)}


@pytest.mark.parametrize("count", [1, 6, 31, 40])
def test_every_team_of_the_menu_is_read_once_whatever_their_number(count):
    site = FakeSite(league(count))
    found, _ = directory(site)
    index = asyncio.run(found.load("ligue"))
    assert len(index.entries) == count and index.complete
    assert site.requests == ["classement"] + [f"T{i:02d}" for i in range(count)]


def test_list_is_kept_for_hours_then_made_again():
    site = FakeSite(league(3))
    found, clock = directory(site)

    async def scenario():
        await found.load("ligue")
        clock.now += players.INDEX_SECONDS - 1
        await found.load("ligue")
        first = len(site.requests)
        clock.now += 2
        await found.load("ligue")
        return first, len(site.requests)
    first, second = asyncio.run(scenario())
    assert first == 4 and second == 8


def test_history_page_gives_the_teams_when_the_standings_have_none():
    site = FakeSite(league(2))
    site.standings_teams = False
    found, _ = directory(site)
    assert len(asyncio.run(found.load("ligue")).entries) == 2
    assert site.requests[:2] == ["classement", "historique"]


def test_each_league_has_its_own_list():
    site = FakeSite({"MTL": {"a": line("A")}})
    found, _ = directory(site)

    async def scenario():
        await found.load("ligue_1")
        await found.load("ligue_2")
    asyncio.run(scenario())
    assert site.requests.count("MTL") == 2


def test_search_puts_the_exact_name_first_then_the_start_of_names():
    entries = [players.Entry(n, n.lower(), "MTL", "Montréal", "C", "NHL")
               for n in ("Aho Smith", "Sebastian Aho", "Ahonen Bob", "Bob Tahoe")]
    assert [e.name for e in players.match(entries, "aho")] == ["Aho Smith", "Ahonen Bob", "Sebastian Aho",
                                                               "Bob Tahoe"]
    ranked = [e.name for e in players.match(entries, "sebastian aho")]
    assert ranked == ["Sebastian Aho"]
    assert players.match(entries, "ÀHÓ")[0].name == "Aho Smith"
    assert players.match(entries, "bob tah")[0].name == "Bob Tahoe"
    assert players.match(entries, "zzz") == []


def test_suggestions_wait_for_the_list_then_show_the_players():
    site = FakeSite({"COL": ROSTER})
    found, _ = directory(site)

    async def scenario():
        before = found.suggestions("ligue", "fia")
        await found.load("ligue")
        return before, found.suggestions("ligue", "fia"), found.suggestions("ligue", "griesser")
    before, after, junior = asyncio.run(scenario())
    assert before is None
    assert site.requests.count("COL") == 1  # la liste lancée par la proposition sert à tout le monde
    assert [e.label() for e in after] == ["Kevin Fiala · COL · AG/AD"]
    assert after[0].value() == "COL|kevin fiala"
    assert junior[0].label() == "Daniel Griesser · COL · AG/C · Junior"


def test_at_most_25_suggestions():
    site = FakeSite({"MTL": {f"joueur {i}": line(f"Joueur {i}") for i in range(60)}})
    found, _ = directory(site)

    async def scenario():
        await found.load("ligue")
        return found.suggestions("ligue", "joueur")
    assert len(asyncio.run(scenario())) == 25


def test_a_chosen_player_reads_only_his_team_page_and_is_fresh():
    site = FakeSite({"COL": ROSTER, "MTL": {"a": line("A")}})
    found, clock = directory(site)

    async def scenario():
        await found.load("ligue")
        site.requests.clear()
        clock.now += players.ROSTER_SECONDS
        return await found.lookup("ligue", "COL|kevin fiala")
    card, matches = asyncio.run(scenario())
    assert card.line.name == "Kevin Fiala" and card.code == "COL" and card.team == "COL" and matches == []
    assert card.team_name == "Équipe COL"
    assert site.requests == ["COL"]


def test_page_read_a_moment_ago_is_not_asked_again():
    site = FakeSite({"COL": ROSTER})
    found, _ = directory(site)

    async def scenario():
        await found.load("ligue")
        await found.lookup("ligue", "COL|kevin fiala")
        await found.lookup("ligue", "COL|ilya samsonov")
    asyncio.run(scenario())
    assert site.requests == ["classement", "COL"]


def test_typed_name_finds_the_player_without_accents_or_capitals():
    site = FakeSite({"COL": ROSTER})
    found, _ = directory(site)
    card, _ = asyncio.run(found.lookup("ligue", "  KÉVIN fiala "))
    assert card.line.name == "Kevin Fiala"
    card, _ = asyncio.run(found.lookup("ligue", "mangiap"))
    assert card.line.name == "Andrew Mangiapane"


def test_two_players_with_the_same_name_are_both_offered():
    site = FakeSite({"CAR": {"sebastian aho": line("Sebastian Aho", "C")},
                     "NYI": {"sebastian aho": line("Sebastian Aho", "D", "26")}})
    found, _ = directory(site)
    card, matches = asyncio.run(found.lookup("ligue", "Sebastian Aho"))
    assert card is None and [m.code for m in matches] == ["CAR", "NYI"]
    card, _ = asyncio.run(found.lookup("ligue", "NYI|sebastian aho"))
    assert card.line.position == "D"


def test_unknown_player_gives_nothing():
    site = FakeSite({"COL": ROSTER})
    found, _ = directory(site)
    assert asyncio.run(found.lookup("ligue", "Wayne Gretzky")) == (None, [])


def test_traded_player_is_found_in_his_new_team():
    site = FakeSite({"MTL": {"kevin fiala": line("Kevin Fiala")}, "TOR": {}})
    found, clock = directory(site)

    async def scenario():
        await found.load("ligue")
        # Échange : Fiala passe de Montréal à Toronto après la liste.
        site.rosters = {"MTL": {}, "TOR": {"kevin fiala": line("Kevin Fiala")}}
        clock.now += players.REBUILD_SECONDS
        return await found.lookup("ligue", "MTL|kevin fiala")
    card, _ = asyncio.run(scenario())
    assert card is not None and card.code == "TOR"


def test_a_brand_new_list_is_not_made_again_for_a_missing_player():
    site = FakeSite({"MTL": {"a": line("A")}})
    found, _ = directory(site)

    async def scenario():
        await found.load("ligue")
        before = len(site.requests)
        result = await found.lookup("ligue", "Inconnu")
        return before, len(site.requests), result
    before, after, result = asyncio.run(scenario())
    assert before == after and result == (None, [])


def test_one_list_at_a_time_even_with_many_gms_waiting():
    site = FakeSite(league(4))
    site.delay = 0.01
    found, _ = directory(site)

    async def scenario():
        found.suggestions("ligue", "")
        return await asyncio.gather(*(found.load("ligue") for _ in range(5)))
    results = asyncio.run(scenario())
    assert all(r is results[0] for r in results)
    assert site.requests.count("T00") == 1


def test_shm_down_is_a_clear_error_and_is_not_retried_at_every_letter():
    site = FakeSite(league(3))
    for code in site.rosters:
        site.errors[code] = shm.ShmError("SHM ne répond pas bien en ce moment (erreur 500).")
    found, clock = directory(site)

    async def scenario():
        with pytest.raises(shm.ShmError, match="erreur 500"):
            await found.load("ligue")
        asked = len(site.requests)
        for _ in range(10):
            assert found.suggestions("ligue", "a") is None
            await asyncio.sleep(0)
        with pytest.raises(shm.ShmError, match="erreur 500"):
            await found.load("ligue")
        still = len(site.requests)
        clock.now += players.RETRY_SECONDS
        site.errors.clear()
        index = await found.load("ligue")
        return asked, still, index
    asked, still, index = asyncio.run(scenario())
    assert asked == still and len(index.entries) == 3


def test_blocked_bot_stops_reading_and_keeps_the_players_already_found():
    site = FakeSite(league(5))
    site.errors["T02"] = shm.ShmBlocked(shm.BLOCKED_MESSAGE)
    found, clock = directory(site)
    index = asyncio.run(found.load("ligue"))
    assert len(index.entries) == 2 and not index.complete
    assert "T03" not in site.requests
    # Une liste incomplète est refaite plus tôt.
    clock.now += players.RETRY_SECONDS
    site.errors.clear()
    assert len(asyncio.run(found.load("ligue")).entries) == 5


def test_a_partial_list_never_replaces_a_fuller_one():
    site = FakeSite(league(5))
    found, clock = directory(site)

    async def scenario():
        await found.load("ligue")
        clock.now += players.INDEX_SECONDS
        site.errors["T01"] = shm.ShmBlocked(shm.BLOCKED_MESSAGE)
        return await found.load("ligue")
    index = asyncio.run(scenario())
    assert len(index.entries) == 5 and not index.complete


def test_a_few_bad_pages_are_skipped_but_many_stop_the_list():
    site = FakeSite(league(10))
    site.errors["T03"] = shm.ShmError("page bizarre")
    found, _ = directory(site)
    assert len(asyncio.run(found.load("ligue")).entries) == 9
    site = FakeSite(league(10))
    for code in ("T01", "T02", "T03"):
        site.errors[code] = shm.ShmError("page bizarre")
    found, _ = directory(site)
    index = asyncio.run(found.load("ligue"))
    assert len(index.entries) == 1 and "T04" not in site.requests


def test_same_player_on_two_pages_appears_once():
    site = FakeSite({"MTL": {"a": line("A", age="22", level="NHL")}, "LAV": {"a": line("A", age="22", level="AHL")}})
    found, _ = directory(site)
    assert [e.code for e in asyncio.run(found.load("ligue")).entries] == ["MTL"]


def test_league_without_teams_or_players_is_explained():
    found, _ = directory(FakeSite({}, names={}))
    with pytest.raises(shm.ShmError, match="équipes"):
        asyncio.run(found.load("ligue"))
    found, _ = directory(FakeSite({"MTL": {}}))
    with pytest.raises(shm.ShmError, match="aucun joueur"):
        asyncio.run(found.load("ligue"))


def test_choice_value_is_recognized():
    assert players.parse_choice("COL|kevin fiala") == ("COL", "kevin fiala")
    assert players.parse_choice("Kevin Fiala") == (None, "Kevin Fiala")
    assert players.parse_choice("un nom | bizarre")[0] is None
