"""Les joueurs d'une ligue SHM, pour la fiche de joueur (/joueur).

Pour proposer les noms pendant que le DG écrit, le bot garde la liste des joueurs de chaque
ligue : il lit une fois la page « Effectifs » de chaque équipe (le nombre d'équipes vient du menu
de SHM, jamais d'un nombre écrit d'avance), puis la garde quelques heures. La liste est faite à la
première utilisation, jamais en continu : SHM n'est pas sollicité pour rien.

Quand un DG demande une fiche, la page « Effectifs » de l'équipe du joueur est relue (une seule
page) pour montrer son contrat et ses cotes à jour.
"""

import asyncio
import logging
import time
from dataclasses import dataclass, field

from . import shm, transactions
from .storage import normalize

log = logging.getLogger(__name__)

# La liste des joueurs d'une ligue est refaite après ce délai (les cotes, elles, sont toujours relues).
INDEX_SECONDS = 6 * 3600
# Après une liste incomplète (SHM a refusé des pages), nouvel essai plus tôt.
RETRY_SECONDS = 10 * 60
# Un joueur introuvable (échange récent) : la liste peut être refaite, mais pas plus d'une fois par ce délai.
REBUILD_SECONDS = 10 * 60
# Une page « Effectifs » lue il y a moins de 5 minutes n'est pas redemandée à SHM.
ROSTER_SECONDS = 5 * 60
# Au-delà de ces pages refusées d'affilée, la liste s'arrête là (SHM a un problème).
MAX_FAILURES = 3
# Discord montre au plus 25 propositions.
MAX_CHOICES = 25
# Le séparateur entre le code d'équipe et le nom dans la valeur d'une proposition.
SEPARATOR = "|"


@dataclass(frozen=True)
class Entry:
    name: str
    key: str
    code: str
    team_name: str
    position: str
    level: str

    def label(self) -> str:
        """« Kevin Fiala · COL · AG/AD », avec AHL ou Junior quand le joueur n'est pas dans la LNH."""
        parts = [self.name, self.code, self.position]
        if self.level and self.level != "NHL":
            parts.append(self.level)
        return " · ".join(p for p in parts if p)[:100]

    def value(self) -> str:
        return f"{self.code}{SEPARATOR}{self.key}"[:100]


@dataclass
class LeagueIndex:
    built_at: float
    entries: list[Entry]
    teams: dict[str, str]
    complete: bool


@dataclass(frozen=True)
class Found:
    line: transactions.PlayerLine
    code: str
    team_name: str

    @property
    def team(self) -> str | None:
        """Le code LNH connu de l'équipe (pour ses couleurs), ou None."""
        return shm.known_team(self.code, self.team_name)


@dataclass
class _League:
    index: LeagueIndex | None = None
    task: asyncio.Task | None = None
    # La dernière liste ratée (SHM ne répondait pas) : pas de nouvel essai avant RETRY_SECONDS.
    failed_at: float | None = None
    error: str = ""
    rosters: dict[str, tuple[float, dict[str, transactions.PlayerLine]]] = field(default_factory=dict)


def parse_choice(text: str) -> tuple[str | None, str]:
    """(code d'équipe, nom normalisé) pour une proposition choisie, ou (None, texte) pour un nom tapé."""
    if SEPARATOR in text:
        code, key = text.split(SEPARATOR, 1)
        code = code.strip()
        if code and len(code) <= 10 and " " not in code:
            return code, normalize(key)
    return None, text


def match(entries: list[Entry], text: str) -> list[Entry]:
    """Les joueurs dont le nom contient chaque mot tapé, le nom exact d'abord, puis le début du nom."""
    wanted = normalize(text)
    if not wanted:
        return sorted(entries, key=lambda e: e.key)
    words = wanted.split()
    found = [e for e in entries if all(word in e.key for word in words)]

    def rank(entry: Entry) -> tuple:
        last = entry.key.split()[-1] if entry.key else ""
        return (entry.key != wanted, not entry.key.startswith(wanted) and not last.startswith(wanted), entry.key)
    return sorted(found, key=rank)


class PlayerDirectory:
    """La liste des joueurs de chaque ligue SHM et la lecture de leur fiche."""

    def __init__(self, client: shm.ShmClient, clock=time.monotonic):
        self.client = client
        self.clock = clock
        self.leagues: dict[str, _League] = {}

    def _league(self, slug: str) -> _League:
        return self.leagues.setdefault(slug, _League())

    def _fresh(self, index: LeagueIndex | None) -> bool:
        if index is None:
            return False
        limit = INDEX_SECONDS if index.complete else RETRY_SECONDS
        return self.clock() - index.built_at < limit

    def current(self, slug: str) -> LeagueIndex | None:
        """La liste déjà connue (même un peu vieille), sans attendre SHM. Lance sa mise à jour au besoin."""
        league = self._league(slug)
        if not self._fresh(league.index) and not self._failed_recently(league):
            self._start(slug)
        return league.index

    def _failed_recently(self, league: _League) -> bool:
        return league.failed_at is not None and self.clock() - league.failed_at < RETRY_SECONDS

    def suggestions(self, slug: str, text: str) -> list[Entry] | None:
        """Les propositions pour ce qui est tapé, ou None si la liste n'est pas encore prête."""
        index = self.current(slug)
        if index is None:
            return None
        return match(index.entries, text)[:MAX_CHOICES]

    def _start(self, slug: str) -> asyncio.Task:
        league = self._league(slug)
        if league.task is None or league.task.done():
            league.task = asyncio.get_running_loop().create_task(self._build(slug))
            league.task.add_done_callback(_quiet)
        return league.task

    async def load(self, slug: str, force: bool = False) -> LeagueIndex:
        """La liste des joueurs de la ligue, faite au besoin. Lève shm.ShmError si SHM ne la donne pas."""
        league = self._league(slug)
        if force and league.index is not None and self.clock() - league.index.built_at >= REBUILD_SECONDS:
            league.index.built_at = self.clock() - INDEX_SECONDS
        if self._fresh(league.index):
            return league.index
        if self._failed_recently(league) and (league.task is None or league.task.done()):
            if league.index is not None:
                return league.index
            raise shm.ShmError(league.error or "SHM ne répond pas pour l'instant.")
        # Une seule lecture à la fois, partagée par tous les DG qui attendent.
        return await asyncio.shield(self._start(slug))

    async def _teams(self, slug: str) -> dict[str, str]:
        teams = (await self.client.standings(slug)).teams
        if not teams:
            teams = (await self.client.history(slug)).teams
        return dict(teams)

    async def _build(self, slug: str) -> LeagueIndex:
        league = self._league(slug)
        try:
            index = await self._read_league(slug, league)
        except Exception as error:
            league.failed_at = self.clock()
            league.error = str(error) if isinstance(error, shm.ShmError) else "Une erreur imprévue est arrivée."
            raise
        league.failed_at, league.error = None, ""
        return index

    async def _read_league(self, slug: str, league: _League) -> LeagueIndex:
        teams = await self._teams(slug)
        if not teams:
            raise shm.ShmError("Je ne trouve pas les équipes de cette ligue sur SHM.")
        entries: list[Entry] = []
        seen: set[tuple[str, str, str]] = set()
        failures, complete = 0, True
        last_error: shm.ShmError | None = None
        for code, team_name in teams.items():
            try:
                roster = await self._roster(slug, code)
            except shm.ShmBlocked as error:
                last_error, complete = error, False
                break
            except shm.ShmError as error:
                log.warning("Page « Effectifs » %s illisible dans la ligue %s : %s", code, slug, error)
                last_error, complete = error, False
                failures += 1
                if failures >= MAX_FAILURES:
                    break
                continue
            failures = 0
            for key, line in roster.items():
                # Le même joueur sur deux pages (un club-école listé à part) n'apparaît qu'une fois.
                same = (key, line.position, line.age)
                if same in seen:
                    continue
                seen.add(same)
                entries.append(Entry(line.name, key, code, team_name, line.position, line.level))
        if not entries:
            raise last_error or shm.ShmError("Je ne trouve aucun joueur dans cette ligue sur SHM.")
        if not complete and league.index is not None and len(league.index.entries) > len(entries):
            # Une liste partielle ne remplace pas une liste plus complète : on la garde et on réessaie plus tôt.
            league.index.built_at = self.clock() - INDEX_SECONDS + RETRY_SECONDS
            league.index.complete = False
            return league.index
        league.index = LeagueIndex(self.clock(), entries, teams, complete)
        log.info("Liste des joueurs de la ligue %s : %d joueurs, %d équipes%s.", slug, len(entries), len(teams),
                 "" if complete else " (incomplète, nouvel essai plus tard)")
        return league.index

    async def _roster(self, slug: str, code: str) -> dict[str, transactions.PlayerLine]:
        league = self._league(slug)
        cached = league.rosters.get(code)
        if cached is not None and self.clock() - cached[0] < ROSTER_SECONDS:
            return cached[1]
        roster = await self.client.roster(slug, code)
        league.rosters[code] = (self.clock(), roster)
        # Les vieilles pages ne restent pas en mémoire.
        for old in [c for c, (at, _) in league.rosters.items() if self.clock() - at >= ROSTER_SECONDS]:
            del league.rosters[old]
        return roster

    async def _read(self, slug: str, code: str, key: str, team_name: str) -> Found | None:
        line = (await self._roster(slug, code)).get(key)
        return Found(line, code, team_name) if line is not None else None

    def _team_name(self, slug: str, code: str) -> str:
        index = self._league(slug).index
        return index.teams.get(code, code) if index is not None else code

    async def lookup(self, slug: str, text: str) -> tuple[Found | None, list[Entry]]:
        """Le joueur demandé : (fiche, []) s'il est trouvé, sinon (None, les joueurs qui correspondent).

        `text` est soit une proposition choisie (« COL|kevin fiala »), soit un nom tapé.
        Lève shm.ShmError si SHM ne répond pas.
        """
        code, wanted = parse_choice(text)
        if code is not None:
            found = await self._read(slug, code, wanted, self._team_name(slug, code))
            if found is not None:
                return found, []
            # Le joueur a changé d'équipe depuis : on le cherche par son nom.
        for attempt in range(2):
            index = await self.load(slug, force=attempt > 0)
            matches = match(index.entries, wanted)
            exact = [e for e in matches if e.key == normalize(wanted)]
            if exact:
                matches = exact
            if len(matches) == 1:
                entry = matches[0]
                found = await self._read(slug, entry.code, entry.key, entry.team_name)
                if found is not None:
                    return found, []
            elif matches:
                return None, matches
            if attempt == 0 and self.clock() - index.built_at < REBUILD_SECONDS:
                # La liste est toute récente : la refaire ne changerait rien.
                break
        return None, []


def _quiet(task: asyncio.Task) -> None:
    """Une liste lancée en arrière-plan qui échoue : noté dans le journal, sans bruit."""
    if task.cancelled():
        return
    error = task.exception()
    if isinstance(error, shm.ShmError):
        log.warning("Liste des joueurs SHM impossible : %s", error)
    elif error is not None:
        log.error("Liste des joueurs SHM impossible", exc_info=error)
