"""Les transactions et le ballottage lus directement sur le site SHM, avec le compte SHM du bot.

Le bot se connecte à SHM avec son propre compte (SHM_USERNAME et SHM_PASSWORD dans .env).
Le commissaire d'une ligue ajoute ce compte comme membre de sa ligue, sans équipe. Le bot lit
alors toutes les quelques minutes la page « Historique des transactions », la page
« Ballottage » et les « Changements par équipe » de l'accueil (rachats et signatures), et annonce
ce qui est nouveau.

Ce module lit la page et parle à SHM. Il ne connaît rien de Discord : les transactions qu'il
rend sont celles du module `transactions`, qui trouve les rôles et écrit les annonces.
"""

import asyncio
import hashlib
import logging
import re
import time
from dataclasses import dataclass, field
from urllib.parse import urlparse

import aiohttp
from bs4 import BeautifulSoup

from . import transactions
from .storage import normalize

log = logging.getLogger("draft_bot.shm")

BASE_URL = "https://simulatedhockeymanager.ca"
# Le bot se présente honnêtement : les admins de SHM savent qui visite leurs pages. Chaque requête
# dit le nom du bot, sa version et le compte SHM qu'il utilise, dans User-Agent et dans X-Bot.
BOT_NAME = "HockeySimsTools"
BOT_VERSION = "1.1"


def bot_headers(username: str, key: str = "") -> dict[str, str]:
    """Les en-têtes qui identifient le bot auprès de SHM (en ASCII seulement, comme l'exige HTTP).

    `key` : une clé secrète convenue avec les admins de SHM (SHM_BOT_KEY). Envoyée dans X-Bot-Key,
    elle leur permet de laisser passer le bot dans Cloudflare : contrairement au User-Agent,
    personne d'autre ne la connaît."""
    username = "".join(c if 32 <= ord(c) < 127 else "?" for c in username)
    headers = {"User-Agent": f"{BOT_NAME}/{BOT_VERSION} (bot Discord des ligues SHM; compte SHM : {username})",
               "X-Bot": f"{BOT_NAME}; compte={username}"}
    if key:
        headers["X-Bot-Key"] = key
    return headers
# Au plus une page SHM toutes les 2 secondes, toutes ligues confondues : très peu de trafic.
SECONDS_BETWEEN_REQUESTS = 2.0
REQUEST_SECONDS = 30
# Après un mot de passe refusé, le bot attend avant de réessayer : SHM bloque les essais répétés.
LOGIN_RETRY_SECONDS = 30 * 60
# Quand Cloudflare bloque le bot, il ne redemande rien à SHM pendant un moment (10 min, puis 20,
# puis 30 au plus) : insister pendant un blocage peut le faire durer plus longtemps.
BLOCKED_PAUSES = (10 * 60, 20 * 60, 30 * 60)
BLOCKED_MESSAGE = "SHM bloque le bot pour l'instant (protection anti-robots). Je réessaie tout seul plus tard."

# Les adresses de SHM qui ne sont pas des ligues.
NOT_LEAGUES = {"home", "login", "logout", "register", "profile", "inbox", "language", "password",
               "privacy-policies", "terms-and-conditions", "cookie-policies", "about-us", "livewire"}
SLUG = re.compile(r"^[A-Za-z0-9_-]{1,60}$")
PICK = re.compile(r"choix\s*de\s*(\d{1,2})\s*(?:re|er|e|eme)?\s*ronde|(\d{1,2})\s*(?:st|nd|rd|th)\s*round",
                  re.IGNORECASE)


class ShmError(Exception):
    """SHM ne donne pas les transactions. Le message s'affiche tel quel aux admins."""


class ShmBlocked(ShmError):
    """Cloudflare (la protection de SHM) refuse le bot ou lui demande de ralentir."""


class LoginNeeded(ShmError):
    """SHM montre la page de connexion : la session du bot a expiré."""


def league_slug(text: str) -> str:
    """Le nom court de la ligue dans l'adresse SHM.

    « lnhs_2 », « simulatedhockeymanager.ca/lnhs_2 » et
    « https://simulatedhockeymanager.ca/lnhs_2/trades/history » donnent tous « lnhs_2 ».
    """
    text = text.strip().strip("<>")
    if "/" in text or "." in text:
        url = urlparse(text if "://" in text else "https://" + text)
        host = (url.hostname or "").lower()
        if host not in ("simulatedhockeymanager.ca", "www.simulatedhockeymanager.ca"):
            raise ShmError("Cette adresse n'est pas sur simulatedhockeymanager.ca. Colle l'adresse de la page "
                           "d'accueil de ta ligue sur SHM.")
        parts = [p for p in url.path.split("/") if p]
        text = parts[0] if parts else ""
    if not SLUG.match(text) or text.lower() in NOT_LEAGUES:
        raise ShmError("Je ne trouve pas le nom de la ligue dans cette adresse. Ouvre ta ligue sur SHM et copie "
                       "l'adresse, par exemple https://simulatedhockeymanager.ca/lnhs_2")
    return text


def history_url(slug: str, page: int = 1) -> str:
    return f"{BASE_URL}/{slug}/trades/history" + (f"?page={page}" if page > 1 else "")


def waivers_url(slug: str) -> str:
    return f"{BASE_URL}/{slug}/waivers"


def home_url(slug: str) -> str:
    return f"{BASE_URL}/{slug}"


def standings_url(slug: str) -> str:
    return f"{BASE_URL}/{slug}/standings"


def roster_url(slug: str, code: str) -> str:
    return f"{BASE_URL}/{slug}/rosters/{code}"


@dataclass
class ShmSide:
    code: str
    items: list[transactions.Item] = field(default_factory=list)


@dataclass
class ShmPage:
    trades: list[list[ShmSide]]
    # Code SHM de l'équipe -> son nom sur SHM (ex. « CBS » -> « Columbus Blue Jackets »).
    teams: dict[str, str]
    has_next: bool


def is_login_page(soup: BeautifulSoup) -> bool:
    return soup.find("input", attrs={"name": "password"}) is not None


def page_teams(soup: BeautifulSoup) -> tuple[dict[str, str], dict[str, str]]:
    """Les équipes de la ligue, d'après le menu « Effectifs » : nom par code, et code par fichier de logo.

    Le logo d'un choix de repêchage n'a pas de nom : son fichier dit à quelle équipe il appartient.
    """
    names, by_logo = {}, {}
    for link in soup.select('a[href*="/rosters/"]'):
        code = link["href"].rstrip("/").rsplit("/", 1)[-1]
        name = " ".join(link.get_text(" ").split())
        # « Mon équipe » : le lien vers l'équipe de la personne connectée, pas un nom d'équipe.
        if not code or not name or normalize(name) in ("mon equipe", "my team"):
            continue
        names.setdefault(code, name)
        image = link.find("img")
        if image and image.get("src"):
            by_logo.setdefault(logo_file(image["src"]), code)
    return names, by_logo


def logo_file(src: str) -> str:
    return src.replace("\\", "/").rsplit("/", 1)[-1].split("?")[0]


def parse_item(li, by_logo: dict[str, str]) -> transactions.Item:
    text = " ".join(li.get_text(" ").split())
    match = PICK.search(text)
    if not match:
        return transactions.Item(text)
    round_number = int(match.group(1) or match.group(2))
    year = transactions.YEAR.search(text[match.end():]) or transactions.YEAR.search(text)
    image = li.find("img")
    origin = by_logo.get(logo_file(image["src"])) if image and image.get("src") else None
    return transactions.Item(f"Choix de {transactions.ordinal(round_number)} ronde", round_number,
                        year.group(1) if year else None,
                        transactions.Logo(origin) if origin else None)


def parse_history(html: str) -> ShmPage:
    """Les transactions de la page « Historique des transactions », la plus récente en premier."""
    soup = BeautifulSoup(html, "html.parser")
    if is_login_page(soup):
        raise LoginNeeded("SHM demande de se connecter.")
    table = soup.select_one("table.tradeConfirmedTable")
    if table is None:
        raise ShmError("Je ne trouve pas le tableau des transactions sur SHM. Le compte SHM du bot est-il bien "
                       "membre de cette ligue ?")
    teams, by_logo = page_teams(soup)
    trades = []
    for row in table.select("tbody > tr"):
        cells = row.find_all("td", recursive=False)
        if len(cells) < 4:
            continue
        sides = []
        for team_cell, items_cell in ((cells[0], cells[1]), (cells[2], cells[3])):
            image = team_cell.find("img")
            code = (image.get("alt") or "").strip() if image else ""
            if not code and image and image.get("src"):
                code = by_logo.get(logo_file(image["src"]), "")
            sides.append(ShmSide(code, [parse_item(li, by_logo) for li in items_cell.find_all("li")]))
        if any(side.items for side in sides):
            trades.append(sides)
    has_next = soup.select_one('a[rel="next"]') is not None
    return ShmPage(trades, teams, has_next)


def known_team(code: str, name: str | None) -> str | None:
    """L'équipe LNH connue (code du module transactions) qui correspond au code et au nom SHM.

    SHM n'écrit pas toujours les codes comme la LNH (« CBS », « NAS », « TB »). Le nom complet
    du menu tranche : « Columbus Blue Jackets » est CBJ.
    """
    best, found = 0, []
    for team in transactions.TEAM_NAMES:
        score = max(transactions.team_score(code, team), transactions.team_score(name, team) if name else 0)
        if score > best:
            best, found = score, [team]
        elif score and score == best:
            found.append(team)
    return found[0] if len(found) == 1 else None


def to_trade(sides: list[ShmSide], teams: dict[str, str]) -> transactions.Trade:
    """La transaction dans le format du module transactions : il trouve les rôles et écrit l'annonce."""
    result = []
    for side in sides:
        name = teams.get(side.code) or side.code or None
        team = known_team(side.code, name) if side.code else None
        items = []
        for item in side.items:
            if item.origin is not None:
                origin_code = item.origin.team
                origin = known_team(origin_code, teams.get(origin_code))
                item = transactions.Item(item.text, item.round, item.year, transactions.Logo(origin))
            items.append(item)
        result.append(transactions.Side(transactions.Logo(team), items, name=name))
    return transactions.Trade(result)


def shm_key(sides: list[ShmSide]) -> str:
    """L'empreinte d'une transaction d'après SHM seulement (pas les rôles Discord) : renommer
    un rôle ne fait jamais réannoncer d'anciennes transactions."""
    parts = []
    for side in sides:
        items = []
        for item in side.items:
            origin = item.origin.team if item.origin else ""
            items.append(f"{normalize(item.text)}/{item.year or ''}/{origin or ''}")
        parts.append(f"{side.code}:" + "|".join(sorted(items)))
    return "shm:" + hashlib.sha256("#".join(sorted(parts)).encode()).hexdigest()[:32]


# La page « Ballottage » : les joueurs soumis au ballottage en ce moment.

@dataclass
class ShmWaiver:
    # Le numéro du joueur sur SHM et l'équipe qui le soumet : ne change pas tant qu'il est au ballottage.
    key: str
    name: str
    team: str
    # L'équipe qui le réclame pour l'instant, ou None (« Aucune »).
    claimer: str | None = None
    position: str = ""
    age: str = ""
    salary: str = ""
    years: str = ""
    # Où il va s'il n'est pas réclamé : « UFA » (joueur autonome) ou « AHL ».
    dest: str = ""
    ends: str = ""


@dataclass
class WaiversPage:
    waivers: list[ShmWaiver]
    teams: dict[str, str]


def title(cell) -> str:
    """Le titre d'une colonne, simplifié : « Pos. / Alt. » donne « pos alt », « Réclamé » donne « reclame »."""
    return " ".join(re.sub(r"[^a-z0-9]+", " ", normalize(cell_text(cell))).split())


def cell_text(cell) -> str:
    return " ".join(cell.get_text(" ").split())


def cell_team(cell) -> str | None:
    """Le code de l'équipe d'une case : le texte de remplacement de son logo, ou None (« Aucune »)."""
    image = cell.find("img")
    if image is not None:
        code = (image.get("alt") or "").strip() or logo_file(image.get("src", "")).rsplit(".", 1)[0]
        return code or None
    return None


def parse_waivers(html: str) -> WaiversPage:
    """Les joueurs de la page « Ballottage ». Les colonnes sont trouvées par leur titre."""
    soup = BeautifulSoup(html, "html.parser")
    if is_login_page(soup):
        raise LoginNeeded("SHM demande de se connecter.")
    teams, _ = page_teams(soup)
    table = None
    for candidate in soup.find_all("table"):
        titles = [title(th) for th in candidate.select("thead th")]
        if "soumis" in titles and "nom" in titles:
            table, columns = candidate, {title: i for i, title in reversed(list(enumerate(titles))) if title}
            break
    if table is None:
        if teams:
            # Aucun joueur au ballottage : SHM n'affiche peut-être pas de tableau du tout.
            return WaiversPage([], teams)
        raise ShmError("Je ne trouve pas la page du ballottage sur SHM. Le compte SHM du bot est-il bien "
                       "membre de cette ligue ?")

    def column(cells, title):
        i = columns.get(title)
        return cells[i] if i is not None and i < len(cells) else None

    waivers = []
    for row in table.select("tbody > tr"):
        cells = row.find_all("td", recursive=False)
        name_cell, team_cell = column(cells, "nom"), column(cells, "soumis")
        if name_cell is None or team_cell is None:
            continue
        name, team = cell_text(name_cell), cell_team(team_cell)
        if not name or not team:
            continue
        badge = row.find(attrs={"data-player-id": True})
        player = badge["data-player-id"] if badge else normalize(name)
        claimer_cell = column(cells, "reclame")
        position = cell_text(column(cells, "pos alt")) if column(cells, "pos alt") else ""
        waivers.append(ShmWaiver(
            key=f"{player}:{team}", name=name, team=team,
            claimer=cell_team(claimer_cell) if claimer_cell is not None else None,
            position=position.split("/")[0].strip(),
            age=cell_text(column(cells, "age")) if column(cells, "age") else "",
            salary=cell_text(column(cells, "salaire")) if column(cells, "salaire") else "",
            years=cell_text(column(cells, "ans")) if column(cells, "ans") else "",
            dest=cell_text(column(cells, "dest")) if column(cells, "dest") else "",
            ends=cell_text(column(cells, "termine")) if column(cells, "termine") else ""))
    return WaiversPage(waivers, teams)


# Les « Changements par équipe » de l'accueil de la ligue : les 30 dernières actions des équipes.

@dataclass(frozen=True)
class FeedRow:
    # Le code du logo (une équipe LNH, ou parfois son club-école de la LAH).
    team: str
    # L'icône de l'action : « gavel » (rachat), « exclamation-triangle » (soumis au ballottage),
    # « check » (réclamé au ballottage), etc.
    action: str
    text: str


def parse_feed(html: str) -> list[FeedRow]:
    """Les lignes des « Changements par équipe », la plus récente en premier."""
    soup = BeautifulSoup(html, "html.parser")
    if is_login_page(soup):
        raise LoginNeeded("SHM demande de se connecter.")
    box = soup.select_one("div.teamLogsDiv")
    if box is None:
        raise ShmError("Je ne trouve pas les « Changements par équipe » sur l'accueil de la ligue SHM. "
                       "Le compte SHM du bot est-il bien membre de cette ligue ?")
    rows = []
    for row in box.select("tbody > tr"):
        cells = row.find_all("td", recursive=False)
        if len(cells) < 3:
            continue
        image, icon = cells[0].find("img"), cells[1].find("i")
        code = logo_file(image.get("src", "")).rsplit(".", 1)[0] if image else ""
        action = next((c[3:] for c in (icon.get("class") or []) if c.startswith("fa-")), "") if icon else ""
        rows.append(FeedRow(code, action, cell_text(cells[2])))
    return rows


CLAIMED = re.compile(r"^(.+?) a été réclamé au ballott?age", re.IGNORECASE)


def feed_claims(rows: list[FeedRow]) -> dict[str, str]:
    """Joueur (nom simplifié) -> équipe qui l'a réclamé au ballottage, d'après l'accueil."""
    found = {}
    for row in rows:
        match = CLAIMED.match(row.text)
        if match and row.team:
            found.setdefault(normalize(match.group(1)), row.team)
    return found


BOUGHT_OUT = re.compile(r"^(.+?) a été racheté au salaire de ([\d\s\u00a0\u202f.,]+?)\s*\$", re.IGNORECASE)


@dataclass(frozen=True)
class Buyout:
    player: str
    salary: str
    # Le code de l'équipe LNH, ou celui de son club-école si l'accueil ne dit pas à qui il appartient.
    team: str
    text: str


def player_of(text: str) -> str:
    """Le joueur d'une ligne de l'accueil : « David Rittich a été descendu en AHL » donne « david rittich »."""
    match = re.match(r"^(.+?) (?:a été|est) ", text)
    return normalize(match.group(1)) if match else ""


def feed_buyouts(rows: list[FeedRow], farms: dict[str, str]) -> list[Buyout]:
    """Les rachats de l'accueil, le plus récent en premier.

    SHM montre parfois le logo du club-école (« BRG ») au lieu de l'équipe LNH. Une autre ligne
    sur le même joueur avec un logo LNH (« David Rittich a été descendu en AHL », NYI) donne
    l'équipe, et ce club-école est retenu dans `farms` pour la suite.
    """
    found = []
    for row in rows:
        match = BOUGHT_OUT.match(row.text)
        if not match:
            continue
        player = match.group(1).strip()
        found.append(Buyout(player, clean_amount(match.group(2)), parent_team(rows, player, row.team, farms), row.text))
    return found


def buyout_key(buyout: Buyout) -> str:
    """L'empreinte d'un rachat : le même joueur racheté au même salaire n'est annoncé qu'une fois."""
    return "rachat:" + hashlib.sha256(normalize(buyout.text).encode()).hexdigest()[:32]


SIGNED = re.compile(r"^(.+?)(?:\s*\((NHL|AHL|LNH|LAH)\))?\s+a signé un (?:nouveau )?contrat de "
                    r"([\d\s\u00a0\u202f.,]+?)\s*\$\s*d.une durée de (\d{1,2}) ans?\b", re.IGNORECASE)


@dataclass(frozen=True)
class Signing:
    player: str
    # « NHL » ou « AHL » : où joue le joueur dans l'organisation, si SHM le dit.
    level: str
    salary: str
    years: str
    # Le code de l'équipe LNH, ou celui de son club-école si l'accueil ne dit pas à qui il appartient.
    team: str
    text: str


def clean_amount(text: str) -> str:
    """« 1\u00a0000\u00a0000 » donne « 1 000 000 »."""
    return " ".join(text.replace("\u00a0", " ").replace("\u202f", " ").split())


def parent_team(rows: list[FeedRow], player: str, team: str, farms: dict[str, str]) -> str:
    """L'équipe LNH d'un logo de l'accueil. SHM montre parfois le logo du club-école (« BRG ») :
    une autre ligne sur le même joueur avec un logo LNH (« David Rittich a été descendu en AHL »,
    NYI) donne l'équipe, et ce club-école est retenu dans `farms` pour la suite."""
    if known_team(team, None) is not None:
        return team
    name = normalize(player)
    parent = next((other.team for other in rows if other.team != team and player_of(other.text) == name
                   and known_team(other.team, None)), None)
    if parent:
        farms[team] = parent
    return farms.get(team, team)


def feed_signings(rows: list[FeedRow], farms: dict[str, str]) -> list[Signing]:
    """Les contrats signés de l'accueil (« X (NHL) a signé un nouveau contrat de 1 000 000$ d'une
    durée de 2 ans. »), le plus récent en premier."""
    found = []
    for row in rows:
        match = SIGNED.match(row.text)
        if not match or not row.team:
            continue
        player = match.group(1).strip()
        level = (match.group(2) or "").upper().replace("LNH", "NHL").replace("LAH", "AHL")
        found.append(Signing(player, level, clean_amount(match.group(3)), match.group(4),
                             parent_team(rows, player, row.team, farms), row.text))
    return found


def signing_key(signing: Signing) -> str:
    """L'empreinte d'une signature : la même ligne de l'accueil n'est annoncée qu'une fois."""
    return "contrat:" + hashlib.sha256(normalize(signing.text).encode()).hexdigest()[:32]


# Les mouvements de personnel : les joueurs montés dans la LNH ou descendus dans la LAH.

MOVED = re.compile(r"^(.+?) a été (monté|descendu) en (NHL|LNH|AHL|LAH)\s*\.?$", re.IGNORECASE)


@dataclass(frozen=True)
class Move:
    player: str
    # « up » : monté dans la LNH ; « down » : descendu dans la LAH.
    direction: str
    # Le code de l'équipe LNH, ou celui de son club-école si l'accueil ne dit pas à qui il appartient.
    team: str
    text: str


def feed_moves(new_rows: list[FeedRow], all_rows: list[FeedRow], farms: dict[str, str]) -> list[Move]:
    """Les montées dans la LNH et descentes dans la LAH parmi les nouvelles lignes de l'accueil,
    la plus récente en premier. « Gabriel Eliasson (JNR) a été monté en AHL » (un junior) n'en est pas un."""
    found = []
    for row in new_rows:
        match = MOVED.match(row.text.strip())
        if not match or not row.team:
            continue
        player, verb, league = match.group(1).strip(), match.group(2).lower(), match.group(3).upper()
        if verb == "monté" and league in ("NHL", "LNH"):
            direction = "up"
        elif verb == "descendu" and league in ("AHL", "LAH"):
            direction = "down"
        else:
            continue
        found.append(Move(player, direction, parent_team(all_rows, player, row.team, farms), row.text))
    return found


def move_key(move: Move) -> str:
    """L'empreinte d'un mouvement : sert seulement quand le bot n'est pas sûr de ce qui est nouveau."""
    return "mouvement:" + hashlib.sha256(f"{move.team}|{normalize(move.text)}".encode()).hexdigest()[:32]


def feed_new_rows(previous: list[FeedRow], current: list[FeedRow]) -> tuple[list[FeedRow], bool]:
    """Les lignes de l'accueil apparues depuis la lecture d'avant, la plus récente en premier, et si
    c'est sûr.

    Sûr : le bas de l'accueil actuel est exactement le haut de l'accueil d'avant (les nouvelles
    lignes arrivent en haut et poussent les vieilles). Sinon (plus de 30 actions entre deux
    lectures, ou SHM a changé une ligne) toutes les lignes sont rendues, pas sûres. Sans lecture
    d'avant, aucune ligne n'est nouvelle."""
    if not previous:
        return [], True
    for start in range(len(current) + 1):
        rest = current[start:]
        if rest and rest == previous[:len(rest)]:
            return current[:start], True
    return list(current), False


def parse_farm(html: str, code: str) -> tuple[str, str] | None:
    """Le club-école d'une équipe d'après sa page « Effectifs » : (code, nom), ou None.

    La page a un titre et un tableau par groupe : l'équipe LNH, son club-école de la LAH,
    puis les juniors. Le code du club-école est sur le logo de ses joueurs.
    """
    soup = BeautifulSoup(html, "html.parser")
    if is_login_page(soup):
        raise LoginNeeded("SHM demande de se connecter.")
    for heading in soup.find_all("h1"):
        table = heading.find_next("table")
        if table is None:
            continue
        codes = [(image.get("alt") or "").strip() for image in table.select("tbody img")]
        codes = [c for c in codes if c]
        if not codes:
            continue
        farm = max(set(codes), key=codes.count)
        if farm not in (code, "JNR") and known_team(farm, None) is None:
            return farm, " ".join(heading.get_text(" ").split())
    return None


# La page « Effectifs » : la ligne de chaque joueur (contrat et cotes), pour les annonces de transactions.

# Les colonnes d'information ; toutes les autres colonnes nommées sont des cotes (POT, FI, … OA).
ROSTER_INFO = {"name", "main_pos", "alt_pos", "catch", "age", "salary", "contract_length"}


def roster_level(row, group: str, first_group: str | None) -> str:
    """« NHL » pour le premier groupe de la page (l'équipe), « Junior » pour les juniors, sinon « AHL »."""
    image = row.find("img")
    if (image is not None and (image.get("alt") or "").strip().upper() == "JNR") or normalize(group) == "junior":
        return "Junior"
    return "NHL" if group == first_group else "AHL"


def parse_roster(html: str) -> dict[str, transactions.PlayerLine]:
    """Les joueurs de la page « Effectifs » d'une équipe (LNH, club-école et juniors), par nom normalisé.

    Les colonnes sont trouvées par leur attribut `data-column`, et le titre affiché de chaque cote
    est gardé tel quel (un gardien a GL, BL, PA… au lieu de SH, PL, CH…). Une page sans ces colonnes
    ne donne aucun joueur : l'annonce part alors sans les lignes.
    """
    soup = BeautifulSoup(html, "html.parser")
    if is_login_page(soup):
        raise LoginNeeded("SHM demande de se connecter.")
    found: dict[str, transactions.PlayerLine] = {}
    first_group = None
    for table in soup.find_all("table"):
        head = table.find("thead")
        if head is None:
            continue
        columns = [(th.get("data-column"), " ".join(th.get_text(" ").split()), (th.get("data-original-title")
                    or th.get("title") or "").strip()) for th in head.find_all("th")]
        if not any(column == "name" for column, _, _ in columns):
            continue
        heading = table.find_previous("h1")
        group = " ".join(heading.get_text(" ").split()) if heading is not None else ""
        if first_group is None:
            first_group = group
        body = table.find("tbody") or table
        for row in body.find_all("tr", recursive=False):
            info: dict[str, str] = {}
            ratings, titles = [], []
            for (column, label, full), cell in zip(columns, row.find_all("td", recursive=False)):
                if not column:
                    continue
                value = " ".join(cell.get_text(" ").split())
                if column == "name":
                    # « Connor McMicheal * » : l'étoile n'est pas dans le nom.
                    value = value.rstrip("* ").strip()
                if column in ROSTER_INFO:
                    info[column] = value
                elif value:
                    ratings.append((label or column, value))
                    titles.append(full or label or column)
            name = info.get("name")
            if not name:
                continue
            position = info.get("main_pos", "")
            alt = info.get("alt_pos", "")
            if alt and alt != "-":
                position = f"{position}/{alt}" if position else alt
            found.setdefault(normalize(name), transactions.PlayerLine(
                name, position, info.get("age", ""), info.get("salary", ""), info.get("contract_length", ""),
                tuple(ratings), catch=info.get("catch", ""), level=roster_level(row, group, first_group),
                group=group, titles=tuple(titles)))
    return found


# La page « Classements »

@dataclass(frozen=True)
class Standing:
    position: str
    team: str
    games: str
    wins: str
    losses: str
    otl: str
    points: str


@dataclass
class StandingsPage:
    # (titre, équipes dans l'ordre) : une division, une association ou toute la ligue.
    groups: list[tuple[str, list[Standing]]]
    teams: dict[str, str]


def standing_rows(table) -> list[Standing]:
    rows = []
    for row in table.select("tbody > tr"):
        link = row.select_one('a[href*="/rosters/"]')
        if link is None:
            continue

        def value(column):
            cell = row.find("td", attrs={"data-column": column})
            return cell_text(cell) if cell is not None else ""
        rows.append(Standing(value("position"), link["href"].rstrip("/").rsplit("/", 1)[-1], value("games_played"),
                             value("wins"), value("losses"), value("otl"), value("pts")))
    return rows


CONFERENCES = {"EST": "Association de l'Est", "OUEST": "Association de l'Ouest",
               "EAST": "Association de l'Est", "WEST": "Association de l'Ouest"}


def parse_standings(html: str) -> StandingsPage:
    """Le classement de la ligue : par association (Est, Ouest) si SHM en a, sinon par division, sinon la
    ligue entière.

    La page a un onglet par vue : NHL (toute la ligue), une par association (avec ses divisions
    sous un titre) et AHL. L'onglet AHL est ignoré.
    """
    soup = BeautifulSoup(html, "html.parser")
    if is_login_page(soup):
        raise LoginNeeded("SHM demande de se connecter.")
    teams, _ = page_teams(soup)
    divisions, conferences, league = [], [], []
    for table in soup.find_all("table"):
        pane = table.find_parent(class_="tab-pane")
        pane_id = (pane.get("id") or "") if pane is not None else ""
        if pane_id.upper() in ("AHL", "LAH"):
            continue
        rows = standing_rows(table)
        if not rows:
            continue
        heading = table.find_previous_sibling(["h1", "h2", "h3", "h4", "h5"])
        if heading is not None:
            divisions.append((" ".join(heading.get_text(" ").split()), rows))
        elif pane_id.upper() in ("NHL", "LNH", ""):
            league.append(("Classement de la ligue", rows))
        else:
            conferences.append((CONFERENCES.get(pane_id.upper(), f"Association {pane_id.capitalize()}"), rows))
    groups = conferences or divisions or league
    if not groups:
        raise ShmError("Je ne trouve pas le classement sur SHM. Le compte SHM du bot est-il bien membre de "
                       "cette ligue ?")
    return StandingsPage(groups, teams)


def feed_follows(previous: list[FeedRow], current: list[FeedRow]) -> bool:
    """Vrai si l'accueil actuel contient encore le haut de l'accueil lu la fois d'avant : aucune
    action n'a pu passer entre les deux lectures sans être vue."""
    if not previous:
        return False
    top = previous[:3]
    return any(current[i:i + len(top)] == top for i in range(len(current) - len(top) + 1))


class ShmClient:
    """Une connexion à SHM avec le compte du bot. Une seule page demandée à la fois."""

    def __init__(self, username: str, password: str, base_url: str = BASE_URL, key: str = ""):
        self.username, self.password, self.base_url, self.key = username, password, base_url, key
        self.session: aiohttp.ClientSession | None = None
        self.lock = asyncio.Lock()
        self.last_request = 0.0
        self.logged_in = False
        self.login_blocked_until = 0.0
        self.login_error = ""
        self.blocked_until = 0.0
        self.blocks_in_a_row = 0

    async def close(self) -> None:
        if self.session is not None:
            await self.session.close()
            self.session = None

    def _session(self) -> aiohttp.ClientSession:
        if self.session is None or self.session.closed:
            self.session = aiohttp.ClientSession(
                headers={**bot_headers(self.username, self.key), "Accept-Language": "fr"},
                timeout=aiohttp.ClientTimeout(total=REQUEST_SECONDS),
                # unsafe : accepte aussi les témoins d'une adresse IP (le faux SHM des tests).
                cookie_jar=aiohttp.CookieJar(unsafe=True))
            self.logged_in = False
        return self.session

    async def _request(self, method: str, url: str, **kwargs) -> tuple[str, str]:
        """Rend (adresse finale après les redirections, texte de la page)."""
        if time.monotonic() < self.blocked_until:
            # Pendant une pause de blocage, rien n'est envoyé à SHM.
            raise ShmBlocked(BLOCKED_MESSAGE)
        wait = self.last_request + SECONDS_BETWEEN_REQUESTS - time.monotonic()
        if wait > 0:
            await asyncio.sleep(wait)
        try:
            async with self._session().request(method, url, **kwargs) as response:
                self.last_request = time.monotonic()
                text = await response.text(errors="replace")
                if response.status in (403, 429, 503) and ("cloudflare" in response.headers.get("Server", "").lower()
                                                            or "Just a moment" in text):
                    self._blocked(method, url, response, text)
                    raise ShmBlocked(BLOCKED_MESSAGE)
                if response.status == 429:
                    self._blocked(method, url, response, text)
                    raise ShmBlocked("SHM demande au bot de ralentir. Je réessaie tout seul plus tard.")
                if response.status >= 500:
                    raise ShmError(f"SHM ne répond pas bien en ce moment (erreur {response.status}). "
                                   "Je réessaie tout seul plus tard.")
                if response.status == 404:
                    raise ShmError("Cette ligue n'existe pas sur SHM. Vérifie l'adresse de la ligue.")
                if response.status >= 400:
                    raise ShmError(f"SHM refuse la page (erreur {response.status}). Le compte SHM du bot est-il "
                                   "bien membre de cette ligue ?")
                self.blocks_in_a_row = 0
                return str(response.url), text
        except (aiohttp.ClientError, asyncio.TimeoutError) as error:
            self.last_request = time.monotonic()
            raise ShmError("Je n'arrive pas à joindre SHM en ce moment. Je réessaie tout seul plus tard.") from error

    def _blocked(self, method: str, url: str, response: aiohttp.ClientResponse, text: str) -> None:
        """Note le blocage dans le journal, avec ce qu'il faut à un admin de SHM pour le retrouver
        dans Cloudflare (le code Ray), puis met le bot en pause."""
        pause = BLOCKED_PAUSES[min(self.blocks_in_a_row, len(BLOCKED_PAUSES) - 1)]
        self.blocks_in_a_row += 1
        self.blocked_until = time.monotonic() + pause
        title = re.search(r"<title>(.*?)</title>", text, re.IGNORECASE | re.DOTALL)
        log.warning("SHM bloque le bot : %s %s → erreur %s, Cloudflare Ray %s, cf-mitigated=%s, page « %s ». "
                    "Pause de %d min sans rien demander à SHM.",
                    method, urlparse(url).path or "/", response.status, response.headers.get("CF-Ray", "?"),
                    response.headers.get("cf-mitigated", "-"),
                    " ".join(title.group(1).split())[:80] if title else "?", pause // 60)

    async def login(self) -> None:
        if time.monotonic() < self.login_blocked_until:
            raise ShmError(self.login_error)
        _, html = await self._request("GET", f"{self.base_url}/login")
        token = BeautifulSoup(html, "html.parser").find("input", attrs={"name": "_token"})
        if token is None or not token.get("value"):
            raise ShmError("La page de connexion de SHM a changé : le bot ne sait plus se connecter. "
                           "Préviens la personne qui s'occupe du bot.")
        url, html = await self._request("POST", f"{self.base_url}/login", data={
            "_token": token["value"], "username": self.username, "password": self.password, "remember": "1"})
        if urlparse(url).path.rstrip("/").endswith("/login") or is_login_page(BeautifulSoup(html, "html.parser")):
            self.logged_in = False
            # Pas de nouvel essai avant un moment : SHM bloquerait le compte après plusieurs refus.
            self.login_blocked_until = time.monotonic() + LOGIN_RETRY_SECONDS
            self.login_error = ("SHM refuse le nom d'utilisateur ou le mot de passe du compte du bot "
                                "(SHM_USERNAME et SHM_PASSWORD). Corrige-les puis redémarre le bot.")
            raise ShmError(self.login_error)
        self.logged_in = True
        log.info("Connecté à SHM avec le compte %s.", self.username)

    async def history(self, slug: str, page: int = 1) -> ShmPage:
        """Une page de l'historique des transactions d'une ligue. Se connecte au besoin."""
        return await self.read(history_url(slug, page), parse_history)

    async def waivers(self, slug: str) -> WaiversPage:
        """Les joueurs au ballottage dans une ligue."""
        return await self.read(waivers_url(slug), parse_waivers)

    async def feed(self, slug: str) -> list[FeedRow]:
        """Les « Changements par équipe » de l'accueil d'une ligue."""
        return await self.read(home_url(slug), parse_feed)

    async def standings(self, slug: str) -> StandingsPage:
        """Le classement d'une ligue."""
        return await self.read(standings_url(slug), parse_standings)

    async def farm(self, slug: str, code: str) -> tuple[str, str] | None:
        """Le club-école (code, nom) d'une équipe de la ligue."""
        return await self.read(roster_url(slug, code), lambda html: parse_farm(html, code))

    async def roster(self, slug: str, code: str) -> dict[str, transactions.PlayerLine]:
        """La ligne de chaque joueur d'une équipe, d'après sa page « Effectifs »."""
        return await self.read(roster_url(slug, code), parse_roster)

    async def read(self, url: str, parse):
        """Une page de ligue lue avec `parse`. Se connecte au besoin."""
        async with self.lock:
            for attempt in range(2):
                if not self.logged_in:
                    await self.login()
                _, html = await self._request("GET", self.local(url))
                try:
                    return parse(html)
                except LoginNeeded:
                    # La session a expiré : une seule nouvelle connexion, pas de boucle.
                    self.logged_in = False
                    if attempt:
                        raise ShmError("SHM redemande la connexion à chaque page. Le compte du bot est-il bloqué ?")
            raise AssertionError("inaccessible")

    def local(self, url: str) -> str:
        """L'adresse sur le serveur de ce client (le vrai SHM, ou le faux SHM des tests)."""
        return self.base_url + url[len(BASE_URL):] if url.startswith(BASE_URL) else url
