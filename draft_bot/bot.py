"""Bot Discord qui gère le draft d'une ligue de hockey simulée."""

import asyncio
import csv
import io
import logging
import os
import re
import time
from collections import defaultdict
from collections.abc import Awaitable, Callable
from dataclasses import asdict, replace
from pathlib import Path

import discord
from discord import app_commands
from discord.ext import tasks
from discord.utils import escape_markdown
from dotenv import load_dotenv

from . import transactions
from . import formatting as fmt
from . import moves
from . import shm
from . import contract_card
from . import player_card
from . import players as player_directory
from . import trade_card
from . import wheel
from .storage import DRAFT_CHANNELS, AlreadyRunning, Pick, PickError, Player, Store, normalize, team_display

log = logging.getLogger("draft_bot")

PINGS = discord.AllowedMentions(users=True, roles=True, everyone=False)
NO_PINGS = discord.AllowedMentions.none()

# Secondes de suspense avant d'afficher le résultat de la roue.
WHEEL_SUSPENSE = 3
# Avec la roue animée : le gagnant est écrit un peu après l'arrêt de la roue (le temps que l'image arrive).
WHEEL_SUSPENSE_AFTER_GIF = 1.5
# Temps d'affichage du « ✅ repêché » avant qu'il s'efface.
PICK_REPLY_SECONDS = 8

# Nombre de sauvegardes horaires gardées (deux jours).
BACKUPS_KEPT = 48

# Un menu Discord montre au plus 25 choix. Au-delà, le membre cherche par nom.
MENU_LIMIT = 25
# Le panneau admin reste utilisable 14 minutes (Discord coupe la réponse à 15).
PANEL_SECONDS = 14 * 60
# Une liste de joueurs fait quelques kilo-octets : un fichier plus gros n'en est pas une.
MAX_FILE_BYTES = 2_000_000
# Identifiant fixe du bouton « Faire mon choix » : il marche encore après un redémarrage.
PICK_BUTTON_ID = "draft:faire-mon-choix"
# Le bot regarde l'historique des transactions SHM de chaque ligue suivie toutes les 5 minutes.
SHM_CHECK_MINUTES = 5
# Quand le bot n'est pas sûr de ce qui est nouveau sur l'accueil, il ne répète pas un mouvement
# déjà annoncé depuis moins de 24 heures.
MOVES_REPEAT_SECONDS = 24 * 3600
# Après une longue panne, le bot lit au plus 3 pages SHM (45 transactions) pour rattraper son retard.
SHM_MAX_PAGES = 3
# Pour la ligne des joueurs échangés, le bot lit au plus 6 pages « Effectifs » par lecture.
SHM_MAX_ROSTERS = 6
# Les admins sont prévenus dans le salon quand SHM ne répond plus depuis une heure.
SHM_WARN_SECONDS = 3600
# Le lien d'invitation créé pour le propriétaire du bot dure 7 jours.
OWNER_INVITE_SECONDS = 7 * 24 * 3600
# Réglage : les serveurs où le bot était déjà avant l'activation par le propriétaire ont été activés.
APPROVALS_READY = "serveurs_existants_actives"
# Quand le bot a une erreur, il écrit en privé à son propriétaire : la même erreur au plus
# une fois par heure, et au plus 5 messages par heure en tout (pas d'avalanche).
BUG_DM_SAME_SECONDS = 3600
BUG_DM_PER_HOUR = 5


class OwnerAlerts(logging.Handler):
    """Prévient le propriétaire du bot en message privé quand une erreur est écrite au journal.

    Le message dit seulement ce qui a raté et le type d'erreur : jamais le détail technique,
    qui pourrait contenir une adresse ou un mot de passe. Le détail reste dans « bot journal »."""

    def __init__(self, bot: "DraftBot") -> None:
        super().__init__(level=logging.ERROR)
        self.bot = bot
        self.last_sent: dict[str, float] = {}
        self.recent: list[float] = []
        self.tasks: set[asyncio.Task] = set()

    def should_send(self, key: str, now: float) -> bool:
        if now - self.last_sent.get(key, -BUG_DM_SAME_SECONDS) < BUG_DM_SAME_SECONDS:
            return False
        self.recent = [t for t in self.recent if now - t < 3600]
        if len(self.recent) >= BUG_DM_PER_HOUR:
            return False
        self.last_sent[key] = now
        self.recent.append(now)
        return True

    @staticmethod
    def text(record: logging.LogRecord) -> str:
        what = record.getMessage().strip().splitlines()[0][:300] if record.getMessage().strip() else "?"
        lines = ["🐞 **Le bot a eu un problème**", f"Ce qui a raté : {escape_markdown(what)}"]
        if record.exc_info and record.exc_info[0] is not None:
            lines.append(f"Type d'erreur : `{record.exc_info[0].__name__}`")
        lines.append("-# Le détail est dans le journal du serveur (commande `bot journal`). "
                     "Ce message ne revient pas avant une heure pour la même erreur.")
        return "\n".join(lines)

    def emit(self, record: logging.LogRecord) -> None:
        try:
            loop = asyncio.get_running_loop()
        except RuntimeError:
            return  # Pas encore connecté à Discord (ou déjà arrêté) : le journal suffit.
        try:
            if not self.bot.owner_ids or self.bot.is_closed():
                return
            if not self.should_send(f"{record.name}:{record.msg}", time.monotonic()):
                return
            task = loop.create_task(self.bot.dm_owner(self.text(record)))
            self.tasks.add(task)
            task.add_done_callback(self.tasks.discard)
        except Exception:
            self.handleError(record)


class ShmStatus:
    """La dernière lecture SHM d'un serveur, pour le panneau et les avertissements."""

    def __init__(self) -> None:
        self.ok_at: float | None = None
        self.error: str | None = None
        self.failing_since: float | None = None
        self.warned = False


class DraftBot(discord.Client):
    def __init__(self, store: Store, backup_dir: Path, shm_client: shm.ShmClient | None = None,
                 support_url: str = ""):
        super().__init__(intents=discord.Intents.default())
        self.store = store
        # Le propriétaire du bot (lu chez Discord au démarrage) : lui seul active un serveur et branche SHM.
        self.owner_ids: set[int] = set()
        self.owner_name = ""
        # Lien vers le serveur de support (variable SUPPORT_URL), montré aux nouveaux serveurs.
        self.support_url = support_url.strip()
        self.backup_dir = backup_dir
        # Le compte SHM du bot, ou None s'il n'est pas configuré (SHM_USERNAME et SHM_PASSWORD).
        self.shm = shm_client
        # La liste des joueurs de chaque ligue SHM, pour la fiche de joueur (/joueur).
        self.players = player_directory.PlayerDirectory(shm_client) if shm_client is not None else None
        self.shm_status: defaultdict[int, ShmStatus] = defaultdict(ShmStatus)
        # Club-école -> équipe LNH, appris sur l'accueil ou les pages « Effectifs » de chaque ligue.
        self.shm_farms: defaultdict[str, dict[str, str]] = defaultdict(dict)
        # Les nouvelles lignes de l'accueil de chaque ligue à la dernière lecture, et si c'est sûr.
        self.shm_fresh: dict[str, tuple[list[shm.FeedRow], bool]] = {}
        # Les pages « Effectifs » déjà lues pour trouver un club-école, par ligue.
        self.shm_rosters_read: defaultdict[str, set[str]] = defaultdict(set)
        self.tree = app_commands.CommandTree(self)
        # Un verrou par serveur : deux commandes ne modifient jamais le même draft en même temps.
        self.locks: defaultdict[int, asyncio.Lock] = defaultdict(asyncio.Lock)
        # Les serveurs où les commandes sont déjà publiées depuis le démarrage.
        self.synced_guilds: set[int] = set()
        # Une publication à la fois : un serveur qui arrive pendant le démarrage attend son tour.
        self.sync_lock = asyncio.Lock()
        # Les panneaux /admin ouverts, par serveur, pour les mettre à jour après chaque changement.
        self.panels: defaultdict[int, set[AdminPanel]] = defaultdict(set)
        register_commands(self)

    async def setup_hook(self) -> None:
        # Les boutons « Faire mon choix » déjà publiés répondent dès le démarrage.
        self.add_view(PickButtonView(self))
        # Le bouton « Activer ce serveur » du message privé marche encore après un redémarrage.
        self.add_dynamic_items(ApproveServerButton)
        await self.load_owner()
        self.install_owner_alerts()
        await self.clear_global_commands()
        self.backup("demarrage")
        self.check_timers.start()
        self.hourly_backup.start()
        if self.shm is not None:
            self.check_shm.start()

    def install_owner_alerts(self) -> None:
        """Les erreurs du bot et de la bibliothèque Discord arrivent en privé au propriétaire."""
        self.owner_alerts = OwnerAlerts(self)
        for name in ("draft_bot", "discord"):
            logging.getLogger(name).addHandler(self.owner_alerts)

    async def close(self) -> None:
        alerts = getattr(self, "owner_alerts", None)
        if alerts is not None:
            for name in ("draft_bot", "discord"):
                logging.getLogger(name).removeHandler(alerts)
        if self.shm is not None:
            await self.shm.close()
        await super().close()

    async def clear_global_commands(self) -> None:
        """Vide la liste globale chez Discord, pour éviter les doublons.

        Les commandes sont publiées serveur par serveur (visibles tout de suite). Une ancienne
        version les publiait aussi en global : elles s'afficheraient en double. Le bot garde
        quand même ses commandes en mémoire, pour répondre partout.
        """
        commands = self.tree.get_commands()
        self.tree.clear_commands(guild=None)
        try:
            await self.tree.sync()
        except discord.HTTPException:
            log.warning("Impossible de vider les anciennes commandes globales : des doublons peuvent apparaître.")
        finally:
            for command in commands:
                self.tree.add_command(command)

    async def sync_guild(self, guild: discord.abc.Snowflake) -> bool:
        """Publie les commandes sur un serveur. Rend False si Discord refuse."""
        async with self.sync_lock:
            self.tree.clear_commands(guild=guild)
            self.tree.copy_global_to(guild=guild)
            try:
                await self.tree.sync(guild=guild)
            except discord.Forbidden:
                log.warning("Commandes refusées sur le serveur %s : réinvite le bot avec la portée "
                            "« applications.commands ».", guild.id)
                return False
            except discord.HTTPException:
                log.warning("Impossible de publier les commandes sur le serveur %s : nouvel essai au "
                            "prochain démarrage.", guild.id)
                return False
            self.synced_guilds.add(guild.id)
            return True

    async def sync_all_guilds(self) -> None:
        for guild in list(self.guilds):
            if guild.id not in self.synced_guilds:
                await self.sync_guild(guild)

    async def on_ready(self) -> None:
        log.info("Connecté en tant que %s sur %d serveur(s)", self.user, len(self.guilds))
        self.approve_existing_guilds()
        await self.sync_all_guilds()
        log.info("Commandes publiées sur %d serveur(s).", len(self.synced_guilds))
        # Un serveur qui a invité le bot pendant qu'il était éteint est accueilli maintenant.
        for guild in list(self.guilds):
            if not self.store.is_approved(guild.id) and not self.store.was_notified(guild.id):
                await self.welcome_guild(guild)

    async def on_guild_join(self, guild: discord.Guild) -> None:
        log.info("Nouveau serveur : %s (%s)", guild.name, guild.id)
        await self.sync_guild(guild)
        if self.store.is_approved(guild.id):
            await self.dm_owner(f"🔁 **{escape_markdown(guild.name)}** a réinvité le bot. Ce serveur était déjà "
                                "activé : son draft et ses réglages sont encore là.")
        else:
            await self.welcome_guild(guild)

    async def on_guild_remove(self, guild: discord.Guild) -> None:
        # Le draft du serveur reste dans la base : s'il réinvite le bot, tout est encore là.
        log.info("Le bot a été retiré du serveur %s (%s)", guild.name, guild.id)
        self.synced_guilds.discard(guild.id)
        self.tree.clear_commands(guild=guild)
        await self.dm_owner(f"👋 Le bot a été retiré du serveur **{escape_markdown(guild.name)}**.")

    # Le propriétaire du bot et les nouveaux serveurs

    async def load_owner(self) -> None:
        """Lit chez Discord à qui appartient le bot (le compte qui l'a créé, ou le chef de son équipe)."""
        try:
            info = await self.application_info()
        except discord.HTTPException:
            log.warning("Impossible de savoir à qui appartient le bot : les nouveaux serveurs ne pourront "
                        "pas être activés avant le prochain démarrage.")
            return
        owner = info.team.owner if info.team and info.team.owner else info.owner
        if info.team and info.team.owner_id:
            self.owner_ids = {info.team.owner_id}
        elif owner:
            self.owner_ids = {owner.id}
        self.owner_name = owner.name if owner else ""
        log.info("Propriétaire du bot : %s", self.owner_name or "inconnu")

    def is_owner_id(self, user_id: int) -> bool:
        return user_id in self.owner_ids

    def approve_existing_guilds(self) -> None:
        """Une seule fois, au premier démarrage avec l'activation : les serveurs où le bot est déjà
        (les ligues qui l'utilisent aujourd'hui) restent utilisables sans rien faire."""
        if self.store.setting(APPROVALS_READY):
            return
        for guild in self.guilds:
            self.store.approve_guild(guild.id, None)
        self.store.set_setting(APPROVALS_READY, "1")
        log.info("Serveurs déjà présents activés : %d", len(self.guilds))

    def contact_text(self) -> str:
        """Comment joindre le propriétaire du bot, pour les membres d'un serveur."""
        who = f"**{escape_markdown(self.owner_name)}**" if self.owner_name else "le créateur du bot"
        if self.support_url:
            return f"Pour joindre {who} : {self.support_url} (ou en message privé sur Discord)."
        return f"Pour joindre {who} : écrivez-lui en message privé sur Discord."

    def welcome_text(self) -> str:
        who = f"**{escape_markdown(self.owner_name)}**" if self.owner_name else "le créateur du bot"
        return (f"👋 **Merci d'avoir ajouté {self.user.name if self.user else 'le bot'}!**\n"
                f"La configuration (draft, annonces SHM, classement) se fait directement avec {who}, "
                "le créateur du bot. Il a été prévenu et va vous contacter.\n"
                f"{self.contact_text()}")

    async def welcome_guild(self, guild: discord.Guild) -> None:
        """Un nouveau serveur : un mot de bienvenue chez eux, et « Nouveau client » au propriétaire."""
        self.store.mark_notified(guild.id)
        channel = welcome_channel(guild)
        if channel is not None:
            try:
                await channel.send(self.welcome_text(), allowed_mentions=NO_PINGS)
            except discord.HTTPException:
                log.warning("Message de bienvenue refusé sur le serveur %s", guild.id)
        await self.dm_owner(await self.new_client_text(guild, channel is not None),
                            view=approve_view(guild.id))

    async def new_client_text(self, guild: discord.Guild, welcomed: bool) -> str:
        lines = [f"🔔 **Nouveau client !** Le bot vient d'être ajouté au serveur **{escape_markdown(guild.name)}**."]
        if guild.member_count:
            lines.append(f"👥 Membres : {guild.member_count}")
        owner = await self.find_user(guild.owner_id)
        if owner:
            lines.append(f"👑 Propriétaire du serveur : **{escape_markdown(owner.name)}**")
        adder = await find_inviter(guild, self.user)
        lines.append(f"🙋 Ajouté par : **{escape_markdown(adder.name)}**" if adder else
                     "🙋 Ajouté par : inconnu (le bot n'a pas la permission de voir le journal du serveur)")
        invite = await create_invite(guild)
        lines.append(f"🔗 Pour rejoindre leur serveur : {invite}" if invite else
                     "🔗 Pas de lien pour rejoindre leur serveur (le bot n'a pas la permission de créer "
                     "une invitation) : demande-leur un lien.")
        if not welcomed:
            lines.append("⚠️ Le bot n'a pu écrire dans aucun salon de leur serveur : ils n'ont pas reçu "
                         "le message de bienvenue.")
        lines.append("\nVa les voir pour configurer leur ligue. Le panneau `/admin` reste bloqué chez eux "
                     "tant que tu n'as pas cliqué sur **Activer ce serveur** (ici, ou dans `/admin` chez eux).")
        return "\n".join(lines)

    async def find_user(self, user_id: int | None) -> discord.abc.User | None:
        if not user_id:
            return None
        user = self.get_user(user_id)
        if user is not None:
            return user
        try:
            return await self.fetch_user(user_id)
        except discord.HTTPException:
            return None

    async def dm_owner(self, text: str, view: discord.ui.View | None = None) -> bool:
        """Envoie un message privé au propriétaire du bot. Rend False si c'est impossible."""
        for owner_id in self.owner_ids:
            owner = await self.find_user(owner_id)
            if owner is None:
                continue
            try:
                kwargs = {"view": view} if view is not None else {}
                await owner.send(text, allowed_mentions=NO_PINGS, **kwargs)
                return True
            except discord.HTTPException:
                log.warning("Message privé au propriétaire du bot refusé (messages privés fermés ?)")
        log.info("Pas de message privé envoyé au propriétaire du bot : %s", text.splitlines()[0])
        return False

    def channels(self, guild: discord.Guild) -> tuple[discord.TextChannel, discord.TextChannel] | None:
        ids = self.store.get_channels(guild.id)
        if not ids:
            return None
        list_channel, picks_channel = guild.get_channel(ids[0]), guild.get_channel(ids[1])
        if not list_channel or not picks_channel:
            return None
        return list_channel, picks_channel

    def team_role(self, guild: discord.Guild, team: str) -> discord.Role | None:
        """Le rôle Discord qui porte le nom de l'équipe (sans tenir compte des majuscules ni des accents)."""
        key = normalize(team)
        return discord.utils.find(lambda role: normalize(role.name) == key, guild.roles)

    def is_on_the_clock(self, member: discord.Member, team: str) -> bool:
        role = self.team_role(member.guild, team)
        return role is not None and role in member.roles

    def on_the_clock(self, guild: discord.Guild) -> str:
        pick = self.store.current_pick(guild.id)
        if pick is None:
            return fmt.on_the_clock(None, "")
        role = self.team_role(guild, pick.team)
        ping = role.mention if role else "(aucun rôle à ce nom)"
        return fmt.on_the_clock(pick, ping, self.store.deadline(guild.id))

    def draft_channel(self, guild: discord.Guild, key: str) -> discord.TextChannel | None:
        """Un salon facultatif du repêchage (voir DRAFT_CHANNELS), ou None s'il n'est pas choisi ou introuvable."""
        channel_id = self.store.draft_channels(guild.id).get(key)
        return guild.get_channel(channel_id) if channel_id else None

    def announce_channel(self, guild: discord.Guild, round_number: int) -> discord.TextChannel | None:
        """Le salon où annoncer un choix de cette ronde : celui de la ronde s'il y en a un, sinon les annonces."""
        own = self.draft_channel(guild, "round1" if round_number <= 1 else "round2")
        if own is not None:
            return own
        channels = self.channels(guild)
        return channels[1] if channels else None

    def notice_channel(self, guild: discord.Guild) -> discord.TextChannel | None:
        """Le salon des avis du draft (début, délai) : la sélection des joueurs s'il y en a une, sinon les annonces."""
        board = self.draft_channel(guild, "board")
        if board is not None:
            return board
        channels = self.channels(guild)
        return channels[1] if channels else None

    async def take_button(self, guild: discord.Guild, message_id: int | None, channel_id: int | None = None) -> None:
        """Le bouton « Faire mon choix » est maintenant sur ce message (ou nulle part) : on le retire
        de l'ancien message. Un seul bouton reste en vue, celui du choix en cours."""
        old, old_channel = self.store.button_message(guild.id), self.store.button_channel(guild.id)
        self.store.set_button_message(guild.id, message_id, channel_id)
        if not old or old == message_id:
            return
        channel = guild.get_channel(old_channel) if old_channel else None
        if channel is None:
            channels = self.channels(guild)
            channel = channels[1] if channels else None
        if channel is None:
            return
        try:
            await channel.get_partial_message(old).edit(view=None)
        except discord.HTTPException:
            # Message effacé ou dans un ancien salon : un clic sur un vieux bouton est de toute façon refusé.
            pass

    async def post_with_clock(self, guild: discord.Guild, channel: discord.TextChannel, text: str) -> discord.Message:
        """Publie un message suivi de « Au tour de … ».

        Pendant le draft, ce message porte le bouton « Faire mon choix ». Le bouton est retiré
        du message précédent : un seul bouton reste en vue, celui du choix en cours.
        """
        text = (text + "\n" if text else "") + self.on_the_clock(guild)
        has_button = self.store.current_pick(guild.id) is not None
        if has_button:
            message = await channel.send(text, allowed_mentions=PINGS, view=PickButtonView(self))
        else:
            message = await channel.send(text, allowed_mentions=PINGS)
        await self.take_button(guild, message.id if has_button else None, channel.id)
        return message

    async def remove_pick_button(self, guild: discord.Guild) -> None:
        await self.take_button(guild, None)

    async def publish(self, guild: discord.Guild, channel: discord.TextChannel, text: str, clock: bool,
                      problems: list[str] | None = None) -> discord.Message:
        """Publie un message du draft. Avec clock, l'équipe au tour est avertie :
        - avec un salon de sélection des joueurs, le tableau y est republié (mention et bouton) ;
        - sinon, « Au tour de … » et le bouton suivent le message, comme avant.
        Une erreur du tableau est ajoutée à « problems » au lieu de faire échouer l'annonce."""
        board = self.draft_channel(guild, "board")
        if board is None:
            if clock:
                return await self.post_with_clock(guild, channel, text)
            return await channel.send(text, allowed_mentions=PINGS)
        message = await channel.send(text, allowed_mentions=PINGS)
        try:
            await self.refresh_board(guild, ping=clock)
        except discord.HTTPException:
            log.exception("Tableau du draft impossible à mettre à jour sur le serveur %s", guild.id)
            if problems is not None:
                problems.append(f"le tableau dans {board.mention} n'a pas pu être mis à jour")
        return message

    def players_by_id(self, guild_id: int) -> dict[int, Player]:
        picks = self.store.all_picks(guild_id)
        found = {}
        for pick in picks:
            if pick.player_id is not None and pick.player_id not in found:
                player = self.store.get_player(guild_id, pick.player_id)
                if player is not None:
                    found[pick.player_id] = player
        return found

    async def refresh_board(self, guild: discord.Guild, ping: bool = False) -> None:
        """Le tableau du draft, dans le salon de la sélection des joueurs.

        Avec ping (le tour a changé), l'ancien tableau est effacé et un nouveau est publié en bas du salon :
        l'équipe au tour est mentionnée et le bouton « Faire mon choix » est toujours le dernier message.
        Sans ping, le tableau est seulement modifié, sans mentionner personne.
        Sans salon de sélection, l'ancien tableau est effacé : tout revient dans le salon des annonces.
        """
        store = self.store
        board = self.draft_channel(guild, "board")
        old_channel_id, old = store.managed_messages(guild.id, "board")
        old_channel = guild.get_channel(old_channel_id) if old_channel_id else None
        if board is None or store.pick_count(guild.id) == 0:
            for message_id, _ in old:
                if old_channel is not None:
                    await delete_message(old_channel, message_id)
            store.set_managed_messages(guild.id, "board", None, [])
            if board is not None or old:
                await self.take_button_back(guild, old)
            return
        current = store.current_pick(guild.id)
        text = fmt.board(store.all_picks(guild.id), self.players_by_id(guild.id), store.is_started(guild.id),
                         self.on_the_clock(guild))
        view = PickButtonView(self) if current is not None else None
        same_place = old and old_channel is not None and old_channel.id == board.id
        if same_place and not ping:
            message_id = old[0][0]
            try:
                await board.get_partial_message(message_id).edit(content=text, view=view)
                store.set_managed_messages(guild.id, "board", board.id, [(message_id, text)])
                await self.take_button(guild, message_id if view is not None else None, board.id)
                return
            except discord.NotFound:
                pass
        message = await board.send(text, allowed_mentions=PINGS if ping else NO_PINGS,
                                   **({"view": view} if view is not None else {}))
        store.set_managed_messages(guild.id, "board", board.id, [(message.id, text)])
        # L'ancien tableau va être effacé : inutile d'en retirer le bouton avant.
        if store.button_message(guild.id) in {message_id for message_id, _ in old}:
            store.set_button_message(guild.id, None)
        await self.take_button(guild, message.id if view is not None else None, board.id)
        for message_id, _ in old:
            if old_channel is not None and message_id != message.id:
                await delete_message(old_channel, message_id)

    async def take_button_back(self, guild: discord.Guild, old_board: list) -> None:
        """Le tableau vient d'être retiré : si le draft est en cours, le bouton revient dans le salon des annonces."""
        board_ids = {message_id for message_id, _ in old_board}
        if self.store.button_message(guild.id) in board_ids:
            self.store.set_button_message(guild.id, None)
        channels = self.channels(guild)
        if channels and self.store.current_pick(guild.id) is not None and not self.store.button_message(guild.id):
            await self.post_with_clock(guild, channels[1], "")

    async def refresh_managed(self, guild: discord.Guild, kind: str, channel: discord.TextChannel | None,
                              chunks: list[str], pin: bool = False) -> None:
        """Garde à jour des messages du bot (guide, centrale, attributions) en ne modifiant que ceux qui ont changé.

        Sans salon (fonction pas utilisée), les anciens messages sont effacés. Si le salon a changé,
        les messages sont effacés de l'ancien salon et publiés dans le nouveau."""
        store = self.store
        old_channel_id, old = store.managed_messages(guild.id, kind)
        if channel is None or (old_channel_id is not None and old_channel_id != channel.id):
            old_channel = guild.get_channel(old_channel_id) if old_channel_id else None
            for message_id, _ in old:
                if old_channel is not None:
                    await delete_message(old_channel, message_id)
            store.set_managed_messages(guild.id, kind, None, [])
            old = []
            if channel is None:
                return
        new = []
        done = False
        try:
            for i, chunk in enumerate(chunks):
                if i < len(old):
                    message_id, content = old[i]
                    if content != chunk:
                        try:
                            await channel.get_partial_message(message_id).edit(content=chunk)
                        except discord.NotFound:
                            message_id = (await channel.send(chunk, allowed_mentions=NO_PINGS)).id
                    new.append((message_id, chunk))
                else:
                    message = await channel.send(chunk, allowed_mentions=NO_PINGS)
                    new.append((message.id, chunk))
                    if pin and i == 0:
                        try:
                            await message.pin()
                        except (discord.HTTPException, AttributeError):
                            log.warning("Impossible d'épingler le guide sur le serveur %s", guild.id)
            for message_id, _ in old[len(chunks):]:
                await delete_message(channel, message_id)
            done = True
        finally:
            store.set_managed_messages(guild.id, kind, channel.id, new if done else new + old[len(new):])

    def guide_text(self, guild: discord.Guild) -> str:
        channels = self.channels(guild)
        board = self.draft_channel(guild, "board")
        rounds = [c for c in (self.draft_channel(guild, "round1"), self.draft_channel(guild, "round2")) if c]
        picks_mention = channels[1].mention if channels else "le salon des annonces"
        announces = " et ".join(c.mention for c in rounds) if rounds else picks_mention
        trades = self.draft_channel(guild, "trades")
        return fmt.guide(board.mention if board else picks_mention,
                         channels[0].mention if channels else "le salon de la liste",
                         announces, trades.mention if trades else None, self.store.timer(guild.id)[0])

    async def refresh_extras(self, guild: discord.Guild, guide: bool = False) -> list[str]:
        """Met à jour la centrale et les attributions (et le guide, si demandé). Rend les problèmes à signaler :
        une erreur ici ne doit jamais empêcher un choix d'être enregistré et annoncé."""
        problems = []
        picks = self.store.all_picks(guild.id)
        players = self.players_by_id(guild.id)
        parts = [("recap", "la centrale", lambda: fmt.recap(picks, players), False),
                 ("owners", "les attributions des choix", lambda: fmt.owners(picks, players), False)]
        if guide:
            parts.append(("guide", "le guide", lambda: [self.guide_text(guild)], True))
        for kind, name, render, pin in parts:
            channel = self.draft_channel(guild, kind)
            try:
                await self.refresh_managed(guild, kind, channel, render() if channel else [], pin=pin)
            except discord.HTTPException:
                log.exception("Impossible de mettre à jour %s sur le serveur %s", kind, guild.id)
                if channel is not None:
                    problems.append(f"{name} dans {channel.mention} n'a pas pu être mis à jour")
        return problems

    async def announce(self, guild: discord.Guild, text: str, with_clock: bool = True,
                       channel: discord.TextChannel | None = None) -> str:
        """Publie un message dans le salon des avis du draft (ou « channel »), en avertissant l'équipe au tour.

        Retourne une phrase à ajouter à la réponse privée de l'admin.
        """
        target = channel or self.notice_channel(guild)
        if self.channels(guild) is None or target is None:
            return "\n⚠️ Rien n'a été annoncé : les salons du draft sont introuvables (`/admin`, puis **Draft**, **Plus d'options**, **Changer les salons**)."
        problems: list[str] = []
        try:
            await self.publish(guild, target, text, with_clock, problems)
        except discord.HTTPException:
            log.exception("Annonce impossible sur le serveur %s", guild.id)
            return f"\n⚠️ L'annonce dans {target.mention} a échoué. Vérifie les permissions du bot."
        warning = "".join(f"\n⚠️ {p[0].upper() + p[1:]}." for p in problems)
        return f"\n📣 Annoncé dans {target.mention}." + warning

    def register_panel(self, guild_id: int, panel: "AdminPanel") -> None:
        self.panels[guild_id].add(panel)

    def forget_panel(self, guild_id: int, panel: "AdminPanel") -> None:
        self.panels[guild_id].discard(panel)

    async def refresh_panels(self, guild: discord.Guild, actor_id: int | None = None) -> None:
        """Après un changement, les panneaux admin ouverts montrent tout de suite le nouvel état.

        Le panneau de l'admin qui vient d'agir quitte les options du draft pour revenir à l'écran
        du draft, qui montre la prochaine étape. Celui d'un autre admin reste où il est.
        """
        for panel in list(self.panels[guild.id]):
            if actor_id is not None and panel.user_id == actor_id and panel.screen == OPTIONS_SCREEN:
                panel.screen = DRAFT_SCREEN
            await panel.refresh(guild)

    def backup(self, reason: str) -> None:
        """Copie la base dans le dossier des sauvegardes et garde les plus récentes."""
        try:
            self.backup_dir.mkdir(parents=True, exist_ok=True)
            stamp = time.strftime("%Y-%m-%d_%H-%M-%S")
            self.store.backup(str(self.backup_dir / f"draft_{stamp}_{reason}.db"))
            backups = sorted(self.backup_dir.glob("draft_*.db"), key=lambda p: p.stat().st_mtime)
            for old in backups[:-BACKUPS_KEPT]:
                old.unlink()
        except OSError:
            log.exception("Sauvegarde impossible dans %s", self.backup_dir)

    @tasks.loop(hours=1)
    async def hourly_backup(self) -> None:
        self.backup("horaire")

    @hourly_backup.before_loop
    async def before_hourly_backup(self) -> None:
        await self.wait_until_ready()
        # La sauvegarde de démarrage vient d'être faite.
        await asyncio.sleep(3600)

    @tasks.loop(minutes=1)
    async def check_timers(self) -> None:
        """Avertit les admins quand le délai du choix en cours est écoulé.

        Le chrono est gardé dans la base : après un redémarrage, une alerte
        manquée pendant que le bot était éteint part au premier passage.
        """
        for guild_id in self.store.timed_guilds():
            guild = self.get_guild(guild_id)
            channels = self.channels(guild) if guild else None
            if channels is None:
                continue
            try:
                async with self.locks[guild_id]:
                    pick = self.store.expired_pick(guild_id)
                    if pick is None:
                        continue
                    _, admin_role_id = self.store.timer(guild_id)
                    admin_role = guild.get_role(admin_role_id) if admin_role_id else None
                    await (self.notice_channel(guild) or channels[1]).send(
                        fmt.time_up(pick, admin_role.mention if admin_role else ""), allowed_mentions=PINGS
                    )
                    self.store.mark_alerted(guild_id)
                    self.store.add_log(guild_id, None, "temps écoulé", f"#{pick.number} {pick.team}")
            except Exception:
                # Une erreur sur un serveur ne doit jamais arrêter la minuterie des autres.
                log.exception("Impossible d'annoncer la fin du délai sur le serveur %s", guild_id)

    @check_timers.before_loop
    async def before_check_timers(self) -> None:
        await self.wait_until_ready()

    @tasks.loop(minutes=SHM_CHECK_MINUTES)
    async def check_shm(self) -> None:
        """Annonce les nouvelles transactions et le ballottage SHM de chaque ligue suivie.

        Une ligue suivie par plusieurs serveurs n'est lue qu'une fois. Une erreur sur une ligue
        ou un serveur n'arrête jamais les autres, et une page illisible n'empêche pas d'annoncer
        ce qui vient des autres pages.
        """
        leagues: defaultdict[str, list[tuple[int, int | None]]] = defaultdict(list)
        for guild_id, slug, channel_id in self.store.shm_guilds():
            if self.get_guild(guild_id) is not None:
                leagues[slug].append((guild_id, channel_id))
        for slug, followers in leagues.items():
            try:
                await self.follow_league(slug, followers)
            except Exception:
                log.exception("Erreur imprévue en suivant la ligue SHM %s", slug)

    async def follow_league(self, slug: str, followers: list[tuple[int, int | None]]) -> None:
        errors: list[str] = []
        trades = waivers = standings = None
        try:
            trades, teams = await self.read_shm(slug, [guild_id for guild_id, _ in followers])
        except shm.ShmError as error:
            log.warning("Transactions SHM illisibles pour la ligue %s : %s", slug, error)
            errors.append(str(error))
        try:
            waivers = await self.shm.waivers(slug)
        except shm.ShmError as error:
            log.warning("Ballottage SHM illisible pour la ligue %s : %s", slug, error)
            errors.append(str(error))
        feed, complete = await self.read_feed(slug)
        claims = shm.feed_claims(feed) if feed is not None else {}
        buyouts = shm.feed_buyouts(feed, self.shm_farms[slug]) if feed is not None else None
        signings = shm.feed_signings(feed, self.shm_farms[slug]) if feed is not None else None
        fresh, certain = self.shm_fresh.pop(slug, ([], True)) if feed is not None else ([], True)
        player_moves = shm.feed_moves(fresh, feed, self.shm_farms[slug]) if feed is not None else []
        teams_known = (waivers.teams if waivers is not None else {}) | (teams if trades is not None else {})
        guild_ids = [g for g, _ in followers]
        if buyouts:
            buyouts = await self.find_farms(slug, buyouts, teams_known, guild_ids, self.buyout_to_announce)
        if signings:
            signings = await self.find_farms(slug, signings, teams_known, guild_ids, self.signing_to_announce)
        if player_moves and any(self.store.shm_channels(g)["moves"] for g in guild_ids):
            player_moves = await self.find_farms(slug, player_moves, teams_known, guild_ids, lambda m, g: True)
        # Le classement n'est lu que si un serveur veut le publier.
        if any(self.store.shm_channels(guild_id)["standings"] for guild_id, _ in followers):
            try:
                standings = await self.shm.standings(slug)
            except shm.ShmError as error:
                log.warning("Classement SHM illisible pour la ligue %s : %s", slug, error)
                errors.append(str(error))
        players = await self.trade_players(slug, trades, followers) if trades is not None else {}
        signers = await self.signing_players(slug, signings, teams_known, guild_ids) if signings else {}
        for guild_id, channel_id in followers:
            try:
                channels, locked = self.shm_channels(guild_id)
                # Une sorte d'annonce arrêtée est quand même retenue, sans rien publier : la rallumer
                # plus tard n'annonce que la suite.
                if trades is not None:
                    await self.publish_shm(guild_id, channels["trades"], trades, teams, players)
                if waivers is not None:
                    await self.publish_waivers(guild_id, channels["waivers"], waivers, claims, complete)
                if buyouts is not None:
                    await self.publish_buyouts(guild_id, channels["buyouts"], buyouts, teams_known)
                if signings is not None:
                    await self.publish_signings(guild_id, channels["signings"], signings, teams_known, signers)
                if player_moves and channels["moves"] is not None:
                    await self.publish_moves(guild_id, channels["moves"], player_moves, teams_known, certain)
                if standings is not None and channels["standings"] is not None:
                    await self.publish_standings(guild_id, channels["standings"], standings)
                problems = errors + ([f"Le bot ne peut pas écrire dans {', '.join(locked)}."] if locked else [])
                if problems:
                    await self.shm_failed(guild_id, channel_id, problems[0])
                else:
                    await self.shm_ok(guild_id, channels["trades"])
            except Exception:
                log.exception("Annonces SHM impossibles sur le serveur %s", guild_id)

    def shm_channels(self, guild_id: int) -> tuple[dict[str, discord.TextChannel | None], list[str]]:
        """Le salon de chaque sorte d'annonce SHM (None : arrêtée ou inutilisable), et les salons
        choisis où le bot ne peut pas écrire."""
        guild = self.get_guild(guild_id)
        found, locked = {}, []
        for kind, channel_id in self.store.shm_channels(guild_id).items():
            channel = guild.get_channel(channel_id) if guild and channel_id else None
            if channel_id and (channel is None or not bot_can_post(channel, guild)):
                name = f"#{channel.name}" if channel is not None else "un salon effacé"
                if name not in locked:
                    locked.append(name)
                channel = None
            found[kind] = channel
        return found, locked

    async def trade_players(self, slug: str, trades: list, followers: list[tuple[int, int | None]]
                            ) -> dict[str, transactions.PlayerLine]:
        """La ligne SHM (contrat et cotes) des joueurs des transactions qui vont être annoncées.

        Le bot lit la page « Effectifs » des équipes de ces transactions seulement. Si SHM ne répond
        pas, les transactions sont annoncées quand même, sans les lignes : rien n'est jamais bloqué.
        """
        def to_announce(sides) -> bool:
            key = shm.shm_key(sides)
            return any(self.store.shm_primed(g) and self.store.shm_channels(g)["trades"]
                       and not self.store.is_announced(g, key) for g, _ in followers)

        codes: list[str] = []
        for sides in trades:
            if not to_announce(sides):
                continue
            for side in sides:
                if side.code and side.code not in codes and any(item.round is None for item in side.items):
                    codes.append(side.code)
        players: dict[str, transactions.PlayerLine] = {}
        for code in codes[:SHM_MAX_ROSTERS]:
            try:
                found = await self.shm.roster(slug, code)
            except shm.ShmError as error:
                log.warning("Page « Effectifs » %s illisible dans la ligue %s : %s", code, slug, error)
                break
            except Exception:
                # Les lignes sont un plus : une erreur imprévue n'empêche jamais l'annonce.
                log.exception("Lignes des joueurs impossibles à lire (équipe %s, ligue %s)", code, slug)
                break
            for name, line in found.items():
                players.setdefault(name, line)
        return players

    def buyout_to_announce(self, buyout: shm.Buyout, guild_ids: list[int]) -> bool:
        key = shm.buyout_key(buyout)
        return any(self.store.shm_buyouts_primed(g) and not self.store.is_announced(g, key) for g in guild_ids)

    def signing_to_announce(self, signing: shm.Signing, guild_ids: list[int]) -> bool:
        key = shm.signing_key(signing)
        return any(self.store.shm_signings_primed(g) and self.store.shm_channels(g)["signings"]
                   and not self.store.is_announced(g, key) for g in guild_ids)

    async def find_farms(self, slug: str, buyouts: list, teams: dict[str, str], guild_ids: list[int],
                         to_announce: Callable[[object, list[int]], bool]) -> list:
        """Remplace le club-école d'un rachat ou d'une signature à annoncer par son équipe LNH.

        Si l'accueil ne l'a pas dit, le bot lit les pages « Effectifs » des équipes jusqu'à trouver
        à qui appartient ce club-école (une seule fois par équipe tant que le bot tourne)."""
        farms = self.shm_farms[slug]
        missing = {b.team for b in buyouts if shm.known_team(b.team, None) is None and b.team not in farms
                   and to_announce(b, guild_ids)}
        for farm in sorted(missing):
            for code in teams:
                if farm in farms:
                    break
                if code in self.shm_rosters_read[slug] or shm.known_team(code, teams.get(code)) is None:
                    continue
                try:
                    found = await self.shm.farm(slug, code)
                except shm.ShmError as error:
                    log.warning("Page « Effectifs » %s illisible dans la ligue %s : %s", code, slug, error)
                    break
                self.shm_rosters_read[slug].add(code)
                if found:
                    farms[found[0]] = code
        return [replace(b, team=farms[b.team]) if b.team in farms else b for b in buyouts]

    async def signing_players(self, slug: str, signings: list[shm.Signing], teams: dict[str, str],
                              guild_ids: list[int]) -> dict[tuple[str, str], transactions.PlayerLine]:
        """La ligne SHM (position, âge, cotes) des joueurs qui viennent de signer, par (équipe, nom).

        Le bot lit la page « Effectifs » de leurs équipes seulement. Si SHM ne répond pas, les
        signatures sont annoncées quand même, sans les cotes : rien n'est jamais bloqué."""
        codes: list[str] = []
        for signing in signings:
            if (self.signing_to_announce(signing, guild_ids) and signing.team not in codes
                    and shm.known_team(signing.team, teams.get(signing.team)) is not None):
                codes.append(signing.team)
        found: dict[tuple[str, str], transactions.PlayerLine] = {}
        for code in codes[:SHM_MAX_ROSTERS]:
            try:
                roster = await self.shm.roster(slug, code)
            except shm.ShmError as error:
                log.warning("Page « Effectifs » %s illisible dans la ligue %s : %s", code, slug, error)
                break
            except Exception:
                log.exception("Lignes des joueurs impossibles à lire (équipe %s, ligue %s)", code, slug)
                break
            for name, line in roster.items():
                found[(code, name)] = line
        return found

    async def publish_signings(self, guild_id: int, channel: discord.TextChannel | None,
                               signings: list[shm.Signing], teams: dict[str, str],
                               players: dict[tuple[str, str], transactions.PlayerLine] | None = None) -> int:
        """Annonce les signatures de l'accueil pas encore annoncées, de la plus ancienne à la plus récente.

        La première lecture retient les signatures déjà sur l'accueil sans les annoncer. Elles vont
        dans leur propre salon (menu « Salon des signatures » des annonces SHM) ; sans salon, elles sont retenues
        sans être annoncées."""
        guild = self.get_guild(guild_id)
        posted = 0
        async with self.locks[guild_id]:
            primed = self.store.shm_signings_primed(guild_id)
            roles, emojis = team_roles(guild), guild_emojis(guild)
            for signing in reversed(signings):
                key = shm.signing_key(signing)
                if self.store.is_announced(guild_id, key):
                    continue
                if primed and channel is not None:
                    line = (players or {}).get((signing.team, normalize(signing.player)))
                    try:
                        await self.send_signing(channel, guild, signing, teams, roles, emojis, line)
                    except discord.HTTPException:
                        log.exception("Annonce d'une signature impossible sur le serveur %s", guild_id)
                        continue
                    posted += 1
                    self.store.add_log(guild_id, None, "signature SHM",
                                       f"{signing.player} ({signing.team}, {signing.years} ans, {signing.salary} $)")
                self.store.mark_announced(guild_id, key)
            if not primed:
                self.store.set_shm_signings_primed(guild_id)
        return posted

    async def send_signing(self, channel: discord.TextChannel, guild: discord.Guild, signing: shm.Signing,
                           teams: dict[str, str], roles: list, emojis: dict[str, str],
                           line: transactions.PlayerLine | None) -> None:
        """Envoie l'annonce d'une signature : la phrase courte avec l'image du contrat. Si l'image ne
        peut pas être faite ou envoyée, l'annonce part en texte seulement."""
        text = moves.signed(signing, teams, roles, emojis)
        card = None
        if bot_can_attach(channel, guild):
            team = shm.known_team(signing.team, teams.get(signing.team))
            try:
                card = await asyncio.to_thread(contract_card.render_png, "signature", team, teams.get(signing.team),
                                               signing.player, signing.salary, signing.years, line)
            except Exception:
                # L'image est un plus : une erreur imprévue n'empêche jamais l'annonce.
                log.exception("Image de la signature impossible à faire (serveur %s)", guild.id)
        if card is not None:
            try:
                # Pas de notification : plusieurs joueurs signent souvent en même temps.
                await channel.send(text, file=discord.File(io.BytesIO(card), filename="signature.png"),
                                   allowed_mentions=NO_PINGS)
                return
            except discord.HTTPException as error:
                log.warning("Image de la signature refusée par Discord (serveur %s) : %s", guild.id, error)
        await channel.send(text, allowed_mentions=NO_PINGS)

    async def read_feed(self, slug: str, remember: bool = True) -> tuple[list[shm.FeedRow] | None, bool]:
        """Les « Changements par équipe » de l'accueil (ou None), et s'ils couvrent tout depuis la
        lecture d'avant. Illisible, l'accueil ne bloque ni les transactions ni le ballottage."""
        try:
            feed = await self.shm.feed(slug)
        except shm.ShmError as error:
            log.warning("Accueil SHM illisible pour la ligue %s : %s", slug, error)
            self.store.set_shm_feed(slug, None)
            self.shm_fresh.pop(slug, None)
            return None, False
        # Gardé dans la base : après un redémarrage du bot, on sait encore si rien n'a été manqué.
        before = [shm.FeedRow(*row) for row in self.store.shm_feed(slug)]
        complete = shm.feed_follows(before, feed)
        self.shm_fresh[slug] = shm.feed_new_rows(before, feed)
        # Au branchement d'un serveur, une ligue déjà suivie garde sa lecture d'avant : les autres
        # serveurs n'y perdent aucun mouvement.
        if remember or not before:
            self.store.set_shm_feed(slug, [[row.team, row.action, row.text] for row in feed])
        return feed, complete

    @check_shm.before_loop
    async def before_check_shm(self) -> None:
        await self.wait_until_ready()

    def all_new(self, guild_id: int, trades: list) -> bool:
        return bool(trades) and not any(self.store.is_announced(guild_id, shm.shm_key(t)) for t in trades)

    async def read_shm(self, slug: str, guild_ids: list[int]) -> tuple[list, dict[str, str]]:
        """Les transactions d'une ligue, la plus récente en premier.

        Si toute une page est nouvelle pour un serveur, la page suivante en contient peut-être
        d'autres (le bot était éteint) : on la lit aussi, jusqu'à SHM_MAX_PAGES.
        """
        page = await self.shm.history(slug)
        trades, teams = list(page.trades), dict(page.teams)
        number = 1
        primed = [g for g in guild_ids if self.store.shm_primed(g)]
        while (page.has_next and number < SHM_MAX_PAGES
               and any(self.all_new(g, page.trades) for g in primed)):
            number += 1
            page = await self.shm.history(slug, number)
            trades += page.trades
            teams.update(page.teams)
        return trades, teams

    async def publish_shm(self, guild_id: int, channel: discord.TextChannel | None, trades: list,
                          teams: dict[str, str], players: dict[str, transactions.PlayerLine] | None = None) -> int:
        """Annonce les transactions pas encore annoncées sur ce serveur. Rend le nombre annoncé.

        La première lecture d'une ligue retient les transactions déjà sur SHM sans les annoncer :
        seules les suivantes sont annoncées. Sans salon, elles sont retenues sans être annoncées.
        """
        guild = self.get_guild(guild_id)
        posted = 0
        async with self.locks[guild_id]:
            roles = team_roles(guild)
            fresh = []
            for sides in trades:
                key = shm.shm_key(sides)
                if self.store.is_announced(guild_id, key):
                    continue
                trade = shm.to_trade(sides, teams)
                transactions.resolve(trade, roles)
                # Déjà annoncée avant (autrefois à partir d'une capture d'écran) : on ne la répète pas.
                if self.store.is_announced(guild_id, transactions.fingerprint(trade)):
                    self.store.mark_announced(guild_id, key)
                    continue
                fresh.append((key, trade))
            primed = self.store.shm_primed(guild_id)
            roles_by_id = {role.id: role for role in roles}
            # SHM met la plus récente en haut : on annonce de la plus ancienne à la plus récente.
            for key, trade in reversed(fresh):
                if primed and channel is not None:
                    await self.send_trade(channel, guild, trade, roles_by_id, players)
                    posted += 1
                    self.store.add_log(guild_id, None, "transaction SHM",
                                       transactions.summary(trade, roles_by_id, 500).replace("**", ""))
                self.store.mark_announced(guild_id, key)
                self.store.mark_announced(guild_id, transactions.fingerprint(trade))
            if not primed:
                self.store.set_shm_primed(guild_id)
        return posted

    async def send_trade(self, channel: discord.TextChannel, guild: discord.Guild, trade: transactions.Trade,
                         roles_by_id: dict, players: dict[str, transactions.PlayerLine] | None) -> None:
        """Envoie l'annonce d'une transaction : le texte court (qui mentionne les équipes) avec l'image
        de la transaction. Si l'image ne peut pas être faite ou envoyée (le bot n'a pas le droit de
        joindre des fichiers, par exemple), l'annonce part en texte, en deux blocs avec les cotes."""
        emojis = guild_emojis(guild)
        card = None
        if bot_can_attach(channel, guild):
            try:
                card = await asyncio.to_thread(trade_card.render_png, trade, players or {})
            except Exception:
                # L'image est un plus : une erreur imprévue n'empêche jamais l'annonce.
                log.exception("Image de la transaction impossible à faire (serveur %s)", guild.id)
        if card is not None:
            try:
                await channel.send(transactions.announcement(trade, roles_by_id, emojis),
                                   file=discord.File(io.BytesIO(card), filename="transaction.png"),
                                   allowed_mentions=PINGS)
                return
            except discord.HTTPException as error:
                log.warning("Image de la transaction refusée par Discord (serveur %s) : %s", guild.id, error)
        await channel.send(transactions.announcement(trade, roles_by_id, emojis, players), allowed_mentions=PINGS)

    async def publish_waivers(self, guild_id: int, channel: discord.TextChannel | None, page: shm.WaiversPage,
                              claims: dict[str, str], complete: bool) -> int:
        """Annonce les joueurs soumis au ballottage depuis la dernière lecture, puis ceux qui en sont
        sortis : réclamés (par qui) ou pas. Rend le nombre de messages envoyés.

        La première lecture retient le ballottage déjà sur SHM sans l'annoncer. « Pas réclamé »
        n'est annoncé que si l'accueil confirme qu'aucune réclamation n'a pu passer inaperçue.
        """
        guild = self.get_guild(guild_id)
        posted = 0
        async with self.locks[guild_id]:
            before = self.store.shm_waivers(guild_id)
            if before is not None and channel is not None:
                old = {d["key"]: shm.ShmWaiver(**d) for d in before}
                current = {waiver.key for waiver in page.waivers}
                roles, emojis = team_roles(guild), guild_emojis(guild)
                messages = []
                for key, waiver in old.items():
                    if key in current:
                        continue
                    claimer = claims.get(normalize(waiver.name)) or waiver.claimer
                    if claimer:
                        messages.append((moves.claimed(waiver, claimer, page.teams, roles, emojis), PINGS,
                                         f"{waiver.name} réclamé par {claimer} ({waiver.team})"))
                    elif complete:
                        messages.append((moves.unclaimed(waiver, page.teams, roles, emojis), NO_PINGS,
                                         f"{waiver.name} pas réclamé ({waiver.team})"))
                    else:
                        log.info("Fin du ballottage de %s non annoncée : l'accueil SHM ne permet pas de savoir "
                                 "s'il a été réclamé.", waiver.name)
                for waiver in page.waivers:
                    if waiver.key not in old:
                        # Pas de notification : plusieurs joueurs sont souvent soumis en même temps.
                        messages.append((moves.placed(waiver, page.teams, roles, emojis), NO_PINGS,
                                         f"{waiver.name} soumis par {waiver.team}"))
                for text, mentions, summary in messages:
                    try:
                        await channel.send(text, allowed_mentions=mentions)
                    except discord.HTTPException:
                        log.exception("Annonce du ballottage impossible sur le serveur %s", guild_id)
                        continue
                    posted += 1
                    self.store.add_log(guild_id, None, "ballottage SHM", summary)
            self.store.set_shm_waivers(guild_id, [asdict(waiver) for waiver in page.waivers])
        return posted

    async def publish_buyouts(self, guild_id: int, channel: discord.TextChannel | None, buyouts: list[shm.Buyout],
                              teams: dict[str, str]) -> int:
        """Annonce les rachats de l'accueil pas encore annoncés, du plus ancien au plus récent.

        La première lecture retient les rachats déjà sur l'accueil sans les annoncer."""
        guild = self.get_guild(guild_id)
        posted = 0
        async with self.locks[guild_id]:
            primed = self.store.shm_buyouts_primed(guild_id)
            roles, emojis = team_roles(guild), guild_emojis(guild)
            for buyout in reversed(buyouts):
                key = shm.buyout_key(buyout)
                if self.store.is_announced(guild_id, key):
                    continue
                if primed and channel is not None:
                    try:
                        await channel.send(moves.bought_out(buyout, teams, roles, emojis), allowed_mentions=NO_PINGS)
                    except discord.HTTPException:
                        log.exception("Annonce d'un rachat impossible sur le serveur %s", guild_id)
                        continue
                    posted += 1
                    self.store.add_log(guild_id, None, "rachat SHM",
                                       f"{buyout.player} ({buyout.team}, {buyout.salary} $)")
                self.store.mark_announced(guild_id, key)
            if not primed:
                self.store.set_shm_buyouts_primed(guild_id)
        return posted

    async def publish_moves(self, guild_id: int, channel: discord.TextChannel, player_moves: list[shm.Move],
                            teams: dict[str, str], certain: bool = True) -> int:
        """Annonce les joueurs montés dans la LNH ou descendus dans la LAH depuis la lecture d'avant :
        un message par équipe, du plus ancien au plus récent. Rend le nombre de messages envoyés.

        Les mouvements viennent des nouvelles lignes de l'accueil seulement : un joueur qui monte et
        descend plusieurs fois est annoncé chaque fois. Si le bot n'est pas sûr de ce qui est nouveau
        (`certain` faux), un mouvement déjà annoncé dans les dernières 24 heures n'est pas répété."""
        guild = self.get_guild(guild_id)
        posted = 0
        async with self.locks[guild_id]:
            roles, emojis = team_roles(guild), guild_emojis(guild)
            by_team: dict[str, list[shm.Move]] = {}
            for move in reversed(player_moves):
                if not certain:
                    at = self.store.announced_at(guild_id, shm.move_key(move))
                    if at is not None and time.time() - at < MOVES_REPEAT_SECONDS:
                        continue
                by_team.setdefault(move.team, []).append(move)
            for team, team_moves in by_team.items():
                try:
                    # Pas de notification : les équipes font souvent plusieurs mouvements d'un coup.
                    await channel.send(moves.moved(team, team_moves, teams, roles, emojis), allowed_mentions=NO_PINGS)
                except discord.HTTPException:
                    log.exception("Annonce de mouvements impossible sur le serveur %s", guild_id)
                    continue
                posted += 1
                for move in team_moves:
                    self.store.mark_announced(guild_id, shm.move_key(move))
                    self.store.add_log(guild_id, None, "mouvement SHM",
                                       f"{move.player} ({move.team}, {'LNH' if move.direction == 'up' else 'LAH'})")
        return posted

    async def publish_standings(self, guild_id: int, channel: discord.TextChannel, page: shm.StandingsPage) -> None:
        """Publie le classement, puis modifie les mêmes messages quand il change (après une simulation)."""
        guild = self.get_guild(guild_id)
        async with self.locks[guild_id]:
            # Les flèches ne changent qu'après une vraie simulation (des parties jouées en plus). SHM peut
            # montrer des équipes à égalité dans un autre ordre d'une fois à l'autre : ce n'est pas un mouvement.
            games = moves.games_played(page)
            state = self.store.standings_state(guild_id)
            ranks = moves.standing_ranks(page)
            if state is None or "games" not in state:
                state = {"games": games, "ranks": ranks, "moves": {}}
            elif games != state["games"]:
                state = {"games": games, "ranks": ranks, "moves": moves.standing_moves(state["ranks"], ranks)}
            self.store.set_standings_state(guild_id, state)
            chunks = moves.standings(page, guild_emojis(guild), state["moves"])
            old_channel_id, old = self.store.standings_messages(guild_id)
            if old_channel_id != channel.id:
                # Nouveau salon : l'ancien classement est effacé, un nouveau est publié.
                previous = guild.get_channel(old_channel_id) if old_channel_id else None
                for message_id, _ in old if previous is not None else []:
                    try:
                        await delete_message(previous, message_id)
                    except discord.HTTPException:
                        pass
                old = []
            new = []
            try:
                for i, chunk in enumerate(chunks):
                    if i < len(old):
                        message_id, content = old[i]
                        if content != chunk:
                            try:
                                await channel.get_partial_message(message_id).edit(content=chunk)
                            except discord.NotFound:
                                # Effacé à la main : tout est republié dans l'ordre à la prochaine lecture.
                                for later_id, _ in old[i + 1:]:
                                    await delete_message(channel, later_id)
                                old = old[:i]
                                message_id = (await channel.send(chunk, allowed_mentions=NO_PINGS)).id
                        new.append((message_id, chunk))
                    else:
                        new.append(((await channel.send(chunk, allowed_mentions=NO_PINGS)).id, chunk))
                for message_id, _ in old[len(chunks):]:
                    await delete_message(channel, message_id)
                old = []
            finally:
                # Même après une erreur, on garde la trace des messages publiés pour les modifier ensuite.
                self.store.set_standings_messages(guild_id, channel.id, new + old[len(new):])

    async def shm_ok(self, guild_id: int, channel: discord.TextChannel | None) -> None:
        status = self.shm_status[guild_id]
        if status.warned and channel is not None:
            try:
                await channel.send("✅ Je lis de nouveau SHM : les annonces reprennent.", allowed_mentions=NO_PINGS)
            except discord.HTTPException:
                pass
        status.ok_at, status.error, status.failing_since, status.warned = time.time(), None, None, False

    async def shm_failed(self, guild_id: int, channel_id: int | None, error: str) -> None:
        """Retient l'erreur pour le panneau. Après une heure de panne, prévient une seule fois dans le salon."""
        status = self.shm_status[guild_id]
        status.error = error
        now = time.time()
        if status.failing_since is None:
            status.failing_since = now
        if status.warned or now - status.failing_since < SHM_WARN_SECONDS:
            return
        status.warned = True
        guild = self.get_guild(guild_id)
        channel = guild.get_channel(channel_id) if guild and channel_id else None
        if channel is None or not bot_can_post(channel, guild):
            return
        try:
            await channel.send(f"⚠️ Je n'arrive plus à lire SHM depuis une heure : {error}\n"
                               "Elles seront annoncées dès que ça remarche.", allowed_mentions=NO_PINGS)
        except discord.HTTPException:
            pass

    async def refresh_list(self, guild_id: int, channel: discord.TextChannel, repost: bool = False) -> None:
        """Met à jour les messages de la liste en ne modifiant que ceux qui ont changé."""
        old = self.store.list_messages(guild_id)
        if repost:
            for message_id, _ in old:
                await delete_message(channel, message_id)
            old = []
        chunks = fmt.render_list(self.store.available_players(guild_id))
        new = []
        done = False
        try:
            for i, chunk in enumerate(chunks):
                if i < len(old):
                    message_id, content = old[i]
                    if content != chunk:
                        try:
                            await channel.get_partial_message(message_id).edit(content=chunk)
                        except discord.NotFound:
                            message_id = (await channel.send(chunk, allowed_mentions=NO_PINGS)).id
                    new.append((message_id, chunk))
                else:
                    message = await channel.send(chunk, allowed_mentions=NO_PINGS)
                    new.append((message.id, chunk))
            for message_id, _ in old[len(chunks):]:
                await delete_message(channel, message_id)
            done = True
        finally:
            # Même après une erreur, on garde la trace de tous les messages publiés
            # pour que la prochaine mise à jour les modifie au lieu d'en créer d'autres.
            self.store.set_list_messages(guild_id, new if done else new + old[len(new):])


async def delete_message(channel: discord.TextChannel, message_id: int) -> None:
    try:
        await channel.get_partial_message(message_id).delete()
    except discord.NotFound:
        pass


async def reply(interaction: discord.Interaction, text: str, **kwargs) -> None:
    if interaction.response.is_done():
        await interaction.followup.send(text, ephemeral=True, allowed_mentions=NO_PINGS, **kwargs)
    else:
        await interaction.response.send_message(text, ephemeral=True, allowed_mentions=NO_PINGS, **kwargs)


def is_admin(member: discord.Member) -> bool:
    """Admin du draft = permission « Gérer le serveur »."""
    permissions = getattr(member, "guild_permissions", None)
    return bool(permissions and permissions.manage_guild)


def explain_error(error: Exception) -> str:
    """Un message clair pour le membre, selon le type d'erreur."""
    if isinstance(error, app_commands.CommandInvokeError):
        error = error.original
    if isinstance(error, app_commands.MissingPermissions):
        return "🔒 Cette commande est réservée aux admins (permission « Gérer le serveur »)."
    if isinstance(error, app_commands.NoPrivateMessage):
        return "Cette commande fonctionne seulement sur un serveur."
    if isinstance(error, discord.Forbidden):
        return ("🔒 Le bot n'a pas les permissions nécessaires. Vérifie qu'il peut voir les salons du draft, "
                "y envoyer des messages, lire l'historique et mentionner les rôles.")
    if isinstance(error, discord.HTTPException):
        return "❌ Discord a refusé l'action. Réessaie dans un instant. Si ça se répète, préviens un admin."
    return "❌ Erreur inattendue. Réessaie, et préviens un admin si ça se répète."


async def report_error(interaction: discord.Interaction, error: Exception) -> None:
    log.exception("Erreur sur un bouton ou une fenêtre", exc_info=error)
    try:
        await reply(interaction, explain_error(error))
    except discord.HTTPException:
        pass


class Confirm(discord.ui.View):
    """Boutons « Confirmer » et « Annuler », réservés au membre qui a lancé la commande."""

    def __init__(self, user_id: int, on_confirm: Callable[[discord.Interaction], Awaitable[None]]):
        super().__init__(timeout=120)
        self.user_id = user_id
        self.on_confirm = on_confirm
        self.origin: discord.Interaction | None = None

    async def interaction_check(self, interaction: discord.Interaction) -> bool:
        return interaction.user.id == self.user_id

    @discord.ui.button(label="Confirmer", style=discord.ButtonStyle.success)
    async def confirm(self, interaction: discord.Interaction, button: discord.ui.Button) -> None:
        self.stop()
        await interaction.response.edit_message(content="⏳ En cours…", view=None)
        await self.on_confirm(interaction)

    @discord.ui.button(label="Annuler", style=discord.ButtonStyle.secondary)
    async def cancel(self, interaction: discord.Interaction, button: discord.ui.Button) -> None:
        self.stop()
        await interaction.response.edit_message(content="Annulé. Rien n'a été changé.", view=None)

    async def on_timeout(self) -> None:
        if self.origin:
            try:
                await self.origin.edit_original_response(
                    content="⌛ Pas de confirmation après 2 minutes. Rien n'a été changé.", view=None)
            except discord.HTTPException:
                pass

    async def on_error(self, interaction: discord.Interaction, error: Exception, item: discord.ui.Item) -> None:
        await report_error(interaction, error)


async def ask_confirmation(interaction: discord.Interaction, question: str,
                           on_confirm: Callable[[discord.Interaction], Awaitable[None]], edit: bool = False) -> None:
    """Pose la question avec Confirmer / Annuler. Avec edit, remplace le message d'où vient le clic."""
    view = Confirm(interaction.user.id, on_confirm)
    view.origin = interaction
    if edit:
        await interaction.response.edit_message(content=question, view=view)
    else:
        await reply(interaction, question, view=view)


async def read_attachment(attachment: discord.Attachment) -> str:
    return fmt.decode(await attachment.read())


def welcome_channel(guild: discord.Guild) -> discord.TextChannel | None:
    """Le salon pour le mot de bienvenue : celui des messages système, sinon le premier où le bot peut écrire."""
    candidates = [guild.system_channel] if guild.system_channel else []
    candidates += sorted(getattr(guild, "text_channels", []), key=lambda c: c.position)
    for channel in candidates:
        if bot_can_post(channel, guild):
            return channel
    return None


async def find_inviter(guild: discord.Guild, bot_user) -> discord.abc.User | None:
    """Qui a ajouté le bot, d'après le journal du serveur (si le bot a le droit de le lire)."""
    if bot_user is None or not guild.me.guild_permissions.view_audit_log:
        return None
    try:
        async for entry in guild.audit_logs(limit=10, action=discord.AuditLogAction.bot_add):
            if entry.target is not None and entry.target.id == bot_user.id:
                return entry.user
    except discord.HTTPException:
        pass
    return None


async def create_invite(guild: discord.Guild) -> str | None:
    """Un lien de 7 jours pour que le propriétaire du bot rejoigne le serveur, si le bot en a le droit."""
    candidates = [guild.system_channel] if guild.system_channel else []
    candidates += sorted(getattr(guild, "text_channels", []), key=lambda c: c.position)
    for channel in candidates:
        if not channel.permissions_for(guild.me).create_instant_invite:
            continue
        try:
            invite = await channel.create_invite(max_age=OWNER_INVITE_SECONDS, unique=False,
                                                 reason="Pour que le créateur du bot vienne configurer la ligue")
            return invite.url
        except discord.HTTPException:
            continue
    return None


class ApproveServerButton(discord.ui.DynamicItem[discord.ui.Button], template=r"serveur:activer:(?P<guild_id>\d+)"):
    """« Activer ce serveur » : seul le propriétaire du bot peut cliquer. Marche après un redémarrage."""

    def __init__(self, guild_id: int):
        super().__init__(discord.ui.Button(label="Activer ce serveur", style=discord.ButtonStyle.success,
                                           emoji="✅", custom_id=f"serveur:activer:{guild_id}"))
        self.guild_id = guild_id

    @classmethod
    async def from_custom_id(cls, interaction: discord.Interaction, item: discord.ui.Button, match):
        return cls(int(match["guild_id"]))

    async def interaction_check(self, interaction: discord.Interaction) -> bool:
        if interaction.client.is_owner_id(interaction.user.id):
            return True
        await reply(interaction, "🔒 Seul le créateur du bot peut activer un serveur.")
        return False

    async def callback(self, interaction: discord.Interaction) -> None:
        bot: DraftBot = interaction.client
        guild = bot.get_guild(self.guild_id)
        name = f"**{escape_markdown(guild.name)}**" if guild else "Le serveur"
        newly = bot.store.approve_guild(self.guild_id, interaction.user.id)
        done = f"✅ {name} est activé : ses admins peuvent maintenant utiliser `/admin`." if newly else \
            f"✅ {name} était déjà activé."
        if interaction.guild_id == self.guild_id and interaction.guild is not None:
            # Cliqué dans /admin chez le client : le panneau s'ouvre tout de suite à la place.
            panel = AdminPanel(bot, interaction.user.id, self.guild_id)
            await interaction.response.edit_message(content=f"{done}\n\n{panel.build(interaction.guild)}", view=panel)
            panel.origin = interaction
            bot.register_panel(self.guild_id, panel)
            return
        original = interaction.message.content if interaction.message else ""
        await interaction.response.edit_message(content=f"{original}\n\n{done}".strip(), view=None)


def approve_view(guild_id: int) -> discord.ui.View:
    view = discord.ui.View(timeout=None)
    view.add_item(ApproveServerButton(guild_id))
    return view


def not_approved_text(bot: "DraftBot", owner: bool) -> str:
    if owner:
        return ("🔒 Ce serveur n'est pas encore activé. Tu es le créateur du bot : clique sur "
                "**Activer ce serveur** pour ouvrir le panneau ici (aussi pour les admins du serveur).")
    who = f"**{escape_markdown(bot.owner_name)}**" if bot.owner_name else "le créateur du bot"
    return (f"🔒 Le bot n'est pas encore activé sur ce serveur. La configuration se fait directement avec {who}, "
            f"le créateur du bot : il a été prévenu de votre arrivée.\n{bot.contact_text()}")


def admin_only(func):
    # default_permissions cache la commande aux non-admins, mais un serveur peut changer
    # ce réglage : has_permissions revérifie la permission à chaque utilisation.
    func = app_commands.checks.has_permissions(manage_guild=True)(func)
    return app_commands.default_permissions(manage_guild=True)(func)


def reset_warning(store: Store, guild_id: int) -> str:
    made = store.made_picks_count(guild_id)
    if not made:
        return ""
    return f"\n⚠️ **{made} choix déjà faits seront effacés.** Une sauvegarde sera faite avant."


# Faire un choix : le bouton « Faire mon choix », /draft et le choix d'un admin passent tous par ici.

async def check_turn(bot: DraftBot, interaction: discord.Interaction, forced: bool) -> Pick | None:
    """Le choix en cours, si ce membre peut le faire maintenant. Sinon, explique pourquoi."""
    if not bot.channels(interaction.guild):
        await reply(interaction, "Le draft n'est pas encore prêt. Un admin doit le préparer avec `/admin`.")
        return None
    if not bot.store.is_started(interaction.guild_id):
        text = "Le draft n'a pas encore commencé. Attends l'annonce du début du draft."
        if is_admin(interaction.user):
            text += f"\n*Admin : le panneau `/admin` (bouton **{DRAFT_BUTTON}**) montre la prochaine étape, jusqu'à **▶ {LAUNCH_STEP}**.*"
        await reply(interaction, text)
        return None
    pick = bot.store.current_pick(interaction.guild_id)
    if pick is None:
        await reply(interaction, "Aucun choix en attente : le draft est terminé.")
        return None
    if not forced and not bot.is_on_the_clock(interaction.user, pick.team):
        text = "Ce n'est pas ton tour.\n" + bot.on_the_clock(interaction.guild)
        if is_admin(interaction.user):
            text += "\n*Admin : pour choisir à la place d'une équipe, fais `/admin` puis **Choisir pour l'équipe au tour**.*"
        await reply(interaction, text)
        return None
    return pick


def pick_heading(pick: Pick, forced: bool) -> str:
    who = f"pour **{escape_markdown(pick.team)}**" if forced else f"**{escape_markdown(pick.team)}**, c'est ton tour"
    return f"🏒 {fmt.pick_label(pick)} : {who}."


async def open_pick(bot: DraftBot, interaction: discord.Interaction, forced: bool) -> None:
    """Montre le menu des joueurs, ou une fenêtre de recherche s'il y en a trop pour un menu."""
    pick = await check_turn(bot, interaction, forced)
    if pick is None:
        return
    players = bot.store.available_players(interaction.guild_id)
    if not players:
        await reply(interaction, "Il ne reste aucun joueur dans la liste. Préviens un admin.")
        return
    if len(players) > MENU_LIMIT:
        await interaction.response.send_modal(SearchModal(bot, forced))
        return
    await reply(interaction, pick_heading(pick, forced) + "\nChoisis le joueur dans le menu :",
                view=PlayerMenu(bot, interaction.user.id, players, forced))


async def search_players(bot: DraftBot, interaction: discord.Interaction, query: str, forced: bool) -> None:
    """Après la recherche par nom : un seul joueur trouvé passe directement à la confirmation."""
    pick = await check_turn(bot, interaction, forced)
    if pick is None:
        return
    query = " ".join(query.split())
    matches = bot.store.search_available(interaction.guild_id, query, MENU_LIMIT + 1)
    if not matches:
        await reply(interaction, f"Aucun joueur disponible ne correspond à « {escape_markdown(query)} ».\n"
                    "Clique de nouveau sur **Faire mon choix** et essaie avec moins de lettres.")
        return
    if len(matches) == 1:
        await confirm_player(bot, interaction, pick, matches[0], forced)
        return
    if len(matches) > MENU_LIMIT:
        text = (f"Plus de {MENU_LIMIT} joueurs correspondent, voici les {MENU_LIMIT} premiers. "
                "Si le bon n'y est pas, recommence en tapant plus de lettres.")
        matches = matches[:MENU_LIMIT]
    else:
        text = f"{len(matches)} joueurs correspondent. Choisis le bon dans le menu :"
    await reply(interaction, pick_heading(pick, forced) + "\n" + text,
                view=PlayerMenu(bot, interaction.user.id, matches, forced))


async def confirm_player(bot: DraftBot, interaction: discord.Interaction, pick: Pick, player: Player,
                         forced: bool, edit: bool = False) -> None:
    async def confirmed(button_interaction: discord.Interaction) -> None:
        await finish_pick(bot, button_interaction, pick.number, player.id, forced)

    await ask_confirmation(
        interaction,
        f"**{escape_markdown(pick.team)}** repêche {fmt.player_line(player)} ({fmt.pick_label(pick)}) ?",
        confirmed,
        edit=edit,
    )


async def finish_pick(bot: DraftBot, interaction: discord.Interaction, number: int, player_id: int,
                      forced: bool) -> None:
    guild_id = interaction.guild_id
    store = bot.store
    problems = []
    async with bot.locks[guild_id]:
        current = store.current_pick(guild_id)
        # Revérifié au moment du clic : le rôle a pu être retiré entre-temps.
        if not forced and current and not bot.is_on_the_clock(interaction.user, current.team):
            await reply(interaction, "Ce n'est plus ton tour. Rien n'a été enregistré.")
            return
        try:
            pick, player = store.make_pick(guild_id, number, player_id, interaction.user.id, forced)
        except PickError as error:
            await reply(interaction, f"❌ {error}")
            return
        channels = bot.channels(interaction.guild)
        if channels is None:
            problems.append("les salons du draft sont introuvables (`/admin`, puis **Draft**, **Plus d'options**, **Changer les salons**)")
        else:
            role = bot.team_role(interaction.guild, pick.team)
            name = role.name if role else None
            team = transactions.team_for_name(name or pick.team)
            text = fmt.announcement(pick, player, forced, name,
                                    transactions.emoji_prefix(team, guild_emojis(interaction.guild)))
            # Chaque ronde peut avoir son salon (Ronde 1, Ronde 2…), sinon le salon des annonces.
            target = bot.announce_channel(interaction.guild, pick.round) or channels[1]
            try:
                message = await bot.publish(interaction.guild, target, text, clock=True, problems=problems)
                store.set_pick_message(guild_id, pick.number, message.id, target.id)
            except discord.HTTPException as error:
                log.exception("Annonce impossible", exc_info=error)
                problems.append(f"l'annonce dans {target.mention} a échoué")
            try:
                await bot.refresh_list(guild_id, channels[0])
            except discord.HTTPException as error:
                log.exception("Liste impossible à mettre à jour", exc_info=error)
                problems.append(f"la liste dans {channels[0].mention} n'a pas pu être mise à jour")
            problems += await bot.refresh_extras(interaction.guild)
    await bot.refresh_panels(interaction.guild, interaction.user.id)
    text = f"✅ **{escape_markdown(player.name)}** repêché par **{escape_markdown(pick.team)}**."
    if problems:
        text += ("\n⚠️ Le choix est bien enregistré, mais " + " et ".join(problems)
                 + ". Vérifie les permissions du bot.")
        await reply(interaction, text)
        return
    # Tout s'est bien passé : la réponse privée s'efface d'elle-même, pour qu'il ne reste rien à fermer.
    await interaction.edit_original_response(content=text + f" Annoncé dans {target.mention}.", view=None)
    await asyncio.sleep(PICK_REPLY_SECONDS)
    try:
        await interaction.delete_original_response()
    except discord.HTTPException:
        pass


class PickButtonView(discord.ui.View):
    """Le bouton « Faire mon choix » sous l'annonce « Au tour de … ».

    Il est permanent : il marche encore après un redémarrage du bot, et agit
    toujours sur le choix en cours au moment du clic.
    """

    def __init__(self, bot: DraftBot):
        super().__init__(timeout=None)
        self.bot = bot

    @discord.ui.button(label="Faire mon choix", emoji="🏒", style=discord.ButtonStyle.success,
                       custom_id=PICK_BUTTON_ID)
    async def pick(self, interaction: discord.Interaction, button: discord.ui.Button) -> None:
        await open_pick(self.bot, interaction, forced=False)

    async def on_error(self, interaction: discord.Interaction, error: Exception, item: discord.ui.Item) -> None:
        await report_error(interaction, error)


class PlayerMenu(discord.ui.View):
    """Menu des joueurs : un clic sur un nom mène à Confirmer / Annuler."""

    def __init__(self, bot: DraftBot, user_id: int, players: list[Player], forced: bool):
        super().__init__(timeout=300)
        self.bot, self.user_id, self.forced = bot, user_id, forced
        self.menu = discord.ui.Select(
            placeholder="Clique ici pour voir les joueurs",
            options=[
                discord.SelectOption(label=p.name[:100], value=str(p.id),
                                     description=" · ".join(x for x in (p.team, p.position) if x)[:100] or None)
                for p in players[:MENU_LIMIT]
            ],
        )
        self.menu.callback = self.chosen
        self.add_item(self.menu)

    async def interaction_check(self, interaction: discord.Interaction) -> bool:
        return interaction.user.id == self.user_id

    async def chosen(self, interaction: discord.Interaction) -> None:
        self.stop()
        store = self.bot.store
        player = store.get_player(interaction.guild_id, int(self.menu.values[0]))
        pick = store.current_pick(interaction.guild_id)
        if (player is None or pick is None
                or (not self.forced and not self.bot.is_on_the_clock(interaction.user, pick.team))):
            await interaction.response.edit_message(
                content="Le draft a changé entre-temps (ce n'est plus ton tour). Rien n'a été enregistré.", view=None)
            return
        await confirm_player(self.bot, interaction, pick, player, self.forced, edit=True)

    async def on_error(self, interaction: discord.Interaction, error: Exception, item: discord.ui.Item) -> None:
        await report_error(interaction, error)


# Les fenêtres (modals) : quelques cases à remplir, puis « Envoyer ».

def text_value(item: discord.ui.TextInput) -> str:
    return (item.value or "").strip()


class BotModal(discord.ui.Modal):
    def __init__(self, bot: DraftBot, title: str):
        super().__init__(title=title, timeout=600)
        self.bot = bot

    def ask(self, text: str, component: discord.ui.Item, description: str | None = None) -> discord.ui.Item:
        self.add_item(discord.ui.Label(text=text, description=description, component=component))
        return component

    async def on_error(self, interaction: discord.Interaction, error: Exception) -> None:
        await report_error(interaction, error)


class SearchModal(BotModal):
    def __init__(self, bot: DraftBot, forced: bool):
        super().__init__(bot, "Choisir pour l'équipe au tour" if forced else "Faire mon choix")
        self.forced = forced
        self.query = self.ask("Nom du joueur", discord.ui.TextInput(placeholder="Quelques lettres suffisent, ex. : lemi",
                                                                    max_length=100),
                              "Tape une partie du nom. Le bot te montre ensuite les joueurs trouvés.")

    async def on_submit(self, interaction: discord.Interaction) -> None:
        await search_players(self.bot, interaction, text_value(self.query), self.forced)


# Les salons du repêchage : deux obligatoires (la liste et les annonces), les autres facultatifs.
CHANNEL_NAMES = {
    "list": "Liste des joueurs",
    "picks": "Annonces des choix",
    "board": "Sélection des joueurs (tableau + bouton)",
    "round1": "Annonces de la ronde 1",
    "round2": "Annonces de la ronde 2 et plus",
    "guide": "Fonctionnement (guide épinglé)",
    "recap": "Centrale (choix de chaque équipe)",
    "owners": "Attributions des choix",
    "trades": "Échanges de choix",
}
MAIN_CHANNELS = ("list", "picks", "board", "round1", "round2")
EXTRA_CHANNELS = ("guide", "recap", "owners", "trades")
CHANNEL_HELP = {
    "list": "Le bot y affiche les joueurs disponibles.",
    "picks": "Les choix y sont annoncés (sauf si une ronde a son propre salon).",
    "board": "Facultatif. Qui est au tour + le bouton « Faire mon choix ».",
    "round1": "Facultatif. Les choix de la 1re ronde y sont annoncés.",
    "round2": "Facultatif. Les choix des rondes 2 et plus y sont annoncés.",
    "guide": "Facultatif. Un guide court, épinglé, pour les DG.",
    "recap": "Facultatif. Les choix de chaque équipe, mis à jour tout seuls.",
    "owners": "Facultatif. Qui possède quel choix, ronde par ronde.",
    "trades": "Facultatif. Les échanges de choix y sont annoncés.",
}


def current_channel_ids(store: Store, guild_id: int) -> dict[str, int | None]:
    main = store.get_channels(guild_id) or (None, None)
    return {"list": main[0], "picks": main[1], **store.draft_channels(guild_id)}


def channel_select(current: int | None, required: bool) -> discord.ui.ChannelSelect:
    defaults = [discord.Object(id=current, type=discord.TextChannel)] if current else []
    if required:
        return discord.ui.ChannelSelect(channel_types=[discord.ChannelType.text], default_values=defaults)
    return discord.ui.ChannelSelect(channel_types=[discord.ChannelType.text], required=False, min_values=0,
                                    max_values=1, default_values=defaults)


class ChannelsModal(BotModal):
    """Les salons principaux : la liste, les annonces, la sélection des joueurs et les rondes."""

    def __init__(self, bot: DraftBot, current: tuple[int, int] | None, extra: dict[str, int | None] | None = None):
        super().__init__(bot, "Salons du draft")
        values = {"list": current[0] if current else None, "picks": current[1] if current else None, **(extra or {})}
        self.selects = {key: self.ask(CHANNEL_NAMES[key], channel_select(values.get(key), key in ("list", "picks")),
                                      CHANNEL_HELP[key])
                        for key in MAIN_CHANNELS}
        # Les noms utilisés avant : la liste et les annonces.
        self.list_channel, self.picks_channel = self.selects["list"], self.selects["picks"]

    async def on_submit(self, interaction: discord.Interaction) -> None:
        await apply_channels(self.bot, interaction, chosen_channels(interaction.guild, self.selects))


class ExtraChannelsModal(BotModal):
    """Les salons en plus : le guide, la centrale, les attributions et les échanges. Tous facultatifs."""

    def __init__(self, bot: DraftBot, current: dict[str, int | None]):
        super().__init__(bot, "Salons en plus (facultatifs)")
        self.selects = {key: self.ask(CHANNEL_NAMES[key], channel_select(current.get(key), False), CHANNEL_HELP[key])
                        for key in EXTRA_CHANNELS}

    async def on_submit(self, interaction: discord.Interaction) -> None:
        await apply_channels(self.bot, interaction, chosen_channels(interaction.guild, self.selects))


def chosen_channels(guild: discord.Guild, selects: dict[str, discord.ui.ChannelSelect]) -> dict:
    """Le salon choisi dans chaque menu ; None : aucun (la fonction n'est pas utilisée).
    MISSING : le salon choisi est introuvable (le bot ne le voit pas)."""
    chosen = {}
    for key, select in selects.items():
        if not select.values:
            chosen[key] = None
        else:
            chosen[key] = guild.get_channel(select.values[0].id) or MISSING_CHANNEL
    return chosen


MISSING_CHANNEL = object()


class PlayersModal(BotModal):
    def __init__(self, bot: DraftBot):
        super().__init__(bot, "Joueurs repêchables")
        self.file = self.ask("Fichier des joueurs", discord.ui.FileUpload(max_values=1),
                             "Une ligne par joueur : Nom;Équipe actuelle;Position (CSV ou texte).")

    async def on_submit(self, interaction: discord.Interaction) -> None:
        await import_players(self.bot, interaction, self.file.values[0])


class OrderModal(BotModal):
    def __init__(self, bot: DraftBot):
        super().__init__(bot, "Ordre du draft")
        self.teams = self.ask(
            "Équipes, dans l'ordre de la 1re ronde",
            discord.ui.TextInput(style=discord.TextStyle.paragraph, max_length=4000,
                                 placeholder="Laval\nGranby\nMontréal"),
            "Une équipe par ligne (ou séparées par des virgules), au nom exact de son rôle.")
        self.rounds = self.ask(
            "Nombre de rondes", discord.ui.TextInput(default="1", max_length=2),
            "Choix échangés ? Écris tous les choix dans l'ordre, puis mets 1 ronde.")
        self.snake = self.ask(
            "Serpentin ?",
            discord.ui.Select(options=[
                discord.SelectOption(label="Non : même ordre à chaque ronde", value="non", default=True),
                discord.SelectOption(label="Oui : l'ordre s'inverse à chaque ronde", value="oui"),
            ]))

    async def on_submit(self, interaction: discord.Interaction) -> None:
        snake = bool(self.snake.values) and self.snake.values[0] == "oui"
        await define_order(self.bot, interaction, text_value(self.teams), text_value(self.rounds), snake)


class DelayModal(BotModal):
    def __init__(self, bot: DraftBot, seconds: int, admin_role_id: int | None):
        super().__init__(bot, "Délai par choix")
        self.delay = self.ask(
            "Temps pour chaque choix",
            discord.ui.TextInput(default=fmt.duration_text(seconds).replace(" ", "") if seconds else None,
                                 placeholder="ex. : 8h, 90m ou 1h30", max_length=10),
            "Écris 0 pour enlever le délai.")
        self.admin_role = self.ask(
            "Rôle à avertir quand le temps est écoulé",
            discord.ui.RoleSelect(required=False, min_values=0, max_values=1,
                                  default_values=[discord.Object(id=admin_role_id, type=discord.Role)]
                                  if admin_role_id else []),
            "Facultatif. Souvent le rôle des admins de la ligue.")

    async def on_submit(self, interaction: discord.Interaction) -> None:
        role = self.admin_role.values[0] if self.admin_role.values else None
        await set_delay(self.bot, interaction, text_value(self.delay), role)


class TradeModal(BotModal):
    def __init__(self, bot: DraftBot):
        super().__init__(bot, "Échanger un choix")
        self.number = self.ask("Numéro du choix", discord.ui.TextInput(placeholder="ex. : 12", max_length=5),
                               "Le numéro # affiché dans /statut et dans les annonces.")
        self.team = self.ask("Nouvelle équipe propriétaire", discord.ui.RoleSelect(),
                             "Choisis le rôle de l'équipe qui reçoit le choix.")

    async def on_submit(self, interaction: discord.Interaction) -> None:
        await trade_pick(self.bot, interaction, text_value(self.number), self.team.values[0])


# Les actions des admins. Chaque changement est confirmé, noté au journal et suivi d'un panneau à jour.

async def save_channels(bot: DraftBot, interaction: discord.Interaction, liste, selections) -> None:
    """La liste et les annonces seulement (les autres salons ne bougent pas)."""
    await apply_channels(bot, interaction, {"list": liste or MISSING_CHANNEL, "picks": selections or MISSING_CHANNEL})


def channels_problems(bot: DraftBot, guild: discord.Guild, final: dict[str, int | None],
                      chosen: dict) -> str | None:
    """Ce qui empêche d'enregistrer ces salons, ou None si tout est bon."""
    if any(channel is MISSING_CHANNEL for channel in chosen.values()):
        return "Salon introuvable. Le bot voit-il ce salon ? Réessaie dans `/admin`."
    if not final["list"] or not final["picks"]:
        return (f"Choisis d'abord le salon de la **{CHANNEL_NAMES['list']}** et celui des "
                f"**{CHANNEL_NAMES['picks']}** (bouton **Salons principaux**).")
    if final["list"] == final["picks"]:
        return "Choisis deux salons différents : un pour la liste, un pour les annonces."
    used_elsewhere = [CHANNEL_NAMES[k] for k, v in final.items() if k != "list" and v == final["list"]]
    if used_elsewhere:
        return ("Le salon de la liste des joueurs doit servir seulement à la liste. Il est aussi choisi pour : "
                + ", ".join(used_elsewhere) + ".")
    missing = []
    for channel in chosen.values():
        if channel is None:
            continue
        perms = channel.permissions_for(guild.me)
        if not (perms.view_channel and perms.send_messages and perms.read_message_history):
            missing.append(channel.mention)
    if missing:
        return ("🔒 Le bot ne peut pas voir, écrire ou lire l'historique dans : "
                + ", ".join(dict.fromkeys(missing)) + ". Corrige ses permissions puis recommence.")
    return None


def channels_summary(guild: discord.Guild, ids: dict[str, int | None], keys=None) -> list[str]:
    lines = []
    for key in keys or CHANNEL_NAMES:
        channel = guild.get_channel(ids[key]) if ids.get(key) else None
        lines.append(f"• {CHANNEL_NAMES[key]} : " + (channel.mention if channel else "—"))
    return lines


async def apply_channels(bot: DraftBot, interaction: discord.Interaction, chosen: dict) -> None:
    """Enregistre les salons choisis (les autres ne bougent pas), puis met tout de suite à jour le tableau,
    le guide, la centrale et les attributions : un salon retiré est vidé de ses messages du bot."""
    store, guild = bot.store, interaction.guild
    final = current_channel_ids(store, guild.id)
    final.update({k: (v.id if v is not None and v is not MISSING_CHANNEL else None) for k, v in chosen.items()})
    problem = channels_problems(bot, guild, final, chosen)
    if problem:
        await reply(interaction, problem)
        return
    # Publier le tableau, le guide ou les attributions peut prendre quelques secondes.
    await interaction.response.defer(ephemeral=True, thinking=True)
    async with bot.locks[guild.id]:
        store.set_channels(guild.id, final["list"], final["picks"])
        store.set_draft_channels(guild.id, {k: final[k] for k in DRAFT_CHANNELS if k in chosen})
        store.add_log(guild.id, interaction.user.id, "salons", ", ".join(
            f"{CHANNEL_NAMES[k]} = {v.name if v is not None else 'aucun'}" for k, v in chosen.items()))
        problems = await refresh_after_reset(bot, guild, guide=True)
    text = "✅ Salons enregistrés :\n" + "\n".join(channels_summary(guild, final, list(chosen)))
    guide = bot.draft_channel(guild, "guide")
    if guide is not None and not getattr(guide.permissions_for(guild.me), "manage_messages", True):
        text += f"\nℹ️ Le guide est publié dans {guide.mention}, mais le bot n'a pas la permission de l'épingler."
    text += "".join(f"\n⚠️ {p[0].upper() + p[1:]}." for p in problems)
    await reply(interaction, text + next_step_hint(bot, guild))
    await bot.refresh_panels(guild, interaction.user.id)


# « Remplir automatiquement » : le bot devine chaque salon d'après son nom.

def channel_words(name: str) -> str:
    return " " + re.sub(r"[^a-z0-9]+", " ", normalize(name)) + " "


GUESS_RULES = [
    ("round1", lambda w: re.search(r" (ronde 1|1re ronde|1ere ronde|premiere ronde|round 1|1st round|first round) ", w)),
    ("round2", lambda w: re.search(r" (ronde 2|2e ronde|2eme ronde|deuxieme ronde|round 2|2nd round|second round) ", w)),
    ("list", lambda w: re.search(r" (listes?|list|disponibles?) ", w)),
    ("board", lambda w: re.search(r" (selections?|au tour|on the clock) ", w)),
    ("recap", lambda w: re.search(r" (centrale|recap|resume|bilan) ", w)),
    ("owners", lambda w: re.search(r" (attributions?|proprietaires?) ", w)),
    ("trades", lambda w: re.search(r" (trades?|echanges?) ", w)),
    ("guide", lambda w: re.search(r" (fonctionnement|regles?|reglements?|guide|comment) ", w)),
    ("picks", lambda w: re.search(r" (annonces?|choix|picks) ", w)),
]


def guess_channels(guild: discord.Guild) -> dict[str, discord.TextChannel]:
    """Le salon qui correspond à chaque rôle d'après son nom (« ronde-1 », « fonctionnement »…).

    Si le serveur a une catégorie « Repêchage » ou « Draft », seuls ses salons sont regardés.
    Un salon ne sert qu'à un seul rôle."""
    channels = sorted(getattr(guild, "text_channels", []) or [], key=lambda c: getattr(c, "position", 0))
    in_draft = [c for c in channels if getattr(c, "category", None) is not None
                and re.search(r"repech|draft", normalize(c.category.name))]
    candidates = in_draft or channels
    found: dict[str, discord.TextChannel] = {}
    used: set[int] = set()
    for key, rule in GUESS_RULES:
        for channel in candidates:
            if channel.id not in used and rule(channel_words(channel.name)):
                found[key] = channel
                used.add(channel.id)
                break
    # Sans salon d'annonces à part, les choix sont annoncés dans le salon de la 1re ronde.
    if "picks" not in found and "round1" in found:
        found["picks"] = found["round1"]
    return found


async def autofill_channels(bot: DraftBot, interaction: discord.Interaction) -> None:
    guild = interaction.guild
    found = guess_channels(guild)
    if not found:
        await reply(interaction, "Je n'ai trouvé aucun salon au nom reconnaissable (ex. : « liste-des-joueurs », "
                    "« ronde-1 »). Choisis-les avec **Salons principaux** et **Salons en plus**.")
        return
    final = current_channel_ids(bot.store, guild.id)
    final.update({k: c.id for k, c in found.items()})
    problem = channels_problems(bot, guild, final, dict(found))
    if problem:
        await reply(interaction, "J'ai trouvé ces salons :\n" + "\n".join(
            channels_summary(guild, final, [k for k in CHANNEL_NAMES if k in found])) + "\n\n❌ " + problem)
        return
    lines = channels_summary(guild, final, [k for k in CHANNEL_NAMES if k in found])
    not_found = [CHANNEL_NAMES[k] for k in CHANNEL_NAMES if k not in found]

    async def confirmed(button_interaction: discord.Interaction) -> None:
        await apply_channels(bot, button_interaction, dict(found))

    text = "✨ **Voici les salons que j'ai trouvés d'après leur nom :**\n" + "\n".join(lines)
    if not_found:
        text += "\n\nPas trouvés (ils ne changent pas) : " + ", ".join(not_found) + "."
    await ask_confirmation(interaction, text + "\n\nC'est bon ?", confirmed)


async def import_players(bot: DraftBot, interaction: discord.Interaction, fichier: discord.Attachment) -> None:
    store = bot.store
    guild_id = interaction.guild_id
    if not bot.channels(interaction.guild):
        await reply(interaction, "Choisis d'abord les salons du draft dans `/admin`.")
        return
    if fichier.size > MAX_FILE_BYTES:
        await reply(interaction, "Ce fichier est trop gros pour une liste de joueurs. Envoie un fichier CSV ou texte.")
        return
    rows = fmt.parse_players(await read_attachment(fichier))
    if not rows:
        await reply(interaction, "Aucun joueur trouvé dans le fichier. Une ligne par joueur : "
                    "`Nom;Équipe actuelle;Position`.")
        return
    duplicates = fmt.duplicate_names(rows)
    preview = "\n".join(f"• {name} · {team} · {pos}" for name, team, pos in rows[:3])

    async def confirmed(button_interaction: discord.Interaction) -> None:
        channels = bot.channels(interaction.guild)
        if not channels:
            await reply(button_interaction, "Les salons du draft ne sont plus accessibles. Choisis-les de nouveau dans `/admin`.")
            return
        async with bot.locks[guild_id]:
            bot.backup("avant-liste")
            store.replace_players(guild_id, rows)
            store.add_log(guild_id, interaction.user.id, "liste", f"{len(rows)} joueurs importés")
            await bot.refresh_list(guild_id, channels[0], repost=True)
            # Les choix déjà faits sont effacés : le tableau et les autres salons repartent de zéro.
            problems = await refresh_after_reset(bot, interaction.guild)
        await reply(button_interaction, f"✅ {len(rows)} joueurs publiés dans {channels[0].mention}."
                    + "".join(f"\n⚠️ {p[0].upper() + p[1:]}." for p in problems)
                    + next_step_hint(bot, interaction.guild))
        await bot.refresh_panels(interaction.guild, interaction.user.id)

    text = f"Importer **{len(rows)} joueurs** ? Les premiers :\n{preview}"
    if duplicates:
        text += "\n⚠️ Noms en double : " + ", ".join(duplicates)
    await ask_confirmation(interaction, text + reset_warning(store, guild_id), confirmed)


async def refresh_after_reset(bot: DraftBot, guild: discord.Guild, guide: bool = False) -> list[str]:
    """Après un nouvel ordre, une nouvelle liste ou d'autres salons : le tableau, la centrale et les
    attributions sont refaits. Sans salon de sélection, un ancien tableau est effacé et le bouton
    revient dans le salon des annonces."""
    problems = []
    try:
        await bot.refresh_board(guild, ping=False)
    except discord.HTTPException:
        log.exception("Tableau du draft impossible à mettre à jour sur le serveur %s", guild.id)
        problems.append("le tableau du draft n'a pas pu être mis à jour")
    return problems + await bot.refresh_extras(guild, guide=guide)


async def define_order(bot: DraftBot, interaction: discord.Interaction, teams_text: str, rounds_text: str,
                       snake: bool) -> None:
    store = bot.store
    guild_id = interaction.guild_id
    rounds_text = rounds_text or "1"
    if not rounds_text.isdigit() or not 1 <= int(rounds_text) <= 50:
        await reply(interaction, "Le nombre de rondes doit être un nombre entre 1 et 50. Réessaie dans `/admin`.")
        return
    first_round = fmt.parse_order(teams_text)
    if not first_round:
        await reply(interaction, "Aucune équipe trouvée. Écris une équipe par ligne. Réessaie dans `/admin`.")
        return
    order = fmt.build_order(first_round, int(rounds_text), snake)
    teams = sorted({team_display(t) for t in order})
    missing = [t for t in teams if bot.team_role(interaction.guild, t) is None]

    async def confirmed(button_interaction: discord.Interaction) -> None:
        async with bot.locks[guild_id]:
            bot.backup("avant-ordre")
            per_round = store.set_order(guild_id, order)
            store.add_log(guild_id, interaction.user.id, "ordre",
                          f"{len(order)} choix : " + ", ".join(team_display(t) for t in order))
            channels = bot.channels(interaction.guild)
            if channels and store.list_messages(guild_id):
                await bot.refresh_list(guild_id, channels[0])
            # Le bouton « Faire mon choix » de l'ancien ordre ne doit plus rester en vue.
            await bot.remove_pick_button(interaction.guild)
            problems = await refresh_after_reset(bot, interaction.guild)
        await reply(button_interaction, f"✅ {len(order)} choix, {per_round} équipes par ronde."
                    + "".join(f"\n⚠️ {p[0].upper() + p[1:]}." for p in problems)
                    + next_step_hint(bot, interaction.guild))
        await bot.refresh_panels(interaction.guild, interaction.user.id)

    text = f"Définir un ordre de **{len(order)} choix** pour {len(teams)} équipes : {', '.join(teams)} ?"
    if missing:
        text += ("\n⚠️ Aucun rôle Discord ne porte le nom de : " + ", ".join(missing)
                 + ". Ces équipes ne pourront pas faire leur choix elles-mêmes. "
                 "Vérifie l'orthographe ou crée le rôle.")
    await ask_confirmation(interaction, text + reset_warning(store, guild_id), confirmed)


async def launch_draft(bot: DraftBot, interaction: discord.Interaction) -> None:
    store = bot.store
    guild_id = interaction.guild_id
    if store.is_started(guild_id):
        await reply(interaction, "Le draft est déjà lancé.")
        return
    channels = bot.channels(interaction.guild)
    first = store.upcoming_picks(guild_id, 1)
    if channels is None or not first or store.player_count(guild_id) == 0:
        await reply(interaction, "Le draft n'est pas encore prêt." + next_step_hint(bot, interaction.guild))
        return

    async def confirmed(button_interaction: discord.Interaction) -> None:
        async with bot.locks[guild_id]:
            if not store.start_draft(guild_id):
                await reply(button_interaction, "Le draft est déjà lancé, ou l'ordre a été effacé. Rien n'a changé.")
                return
            store.add_log(guild_id, interaction.user.id, "lancement", f"{store.pick_count(guild_id)} choix")
            announced = await bot.announce(interaction.guild, "🏒 **Le draft commence !**")
        await reply(button_interaction, "✅ Le draft est lancé !" + announced)
        await bot.refresh_panels(interaction.guild, interaction.user.id)

    await ask_confirmation(
        interaction,
        f"Lancer le draft maintenant ? **{escape_markdown(first[0].team)}** sera averti que c'est son tour "
        f"dans {(bot.notice_channel(interaction.guild) or channels[1]).mention}.",
        confirmed,
    )


async def set_delay(bot: DraftBot, interaction: discord.Interaction, delay_text: str,
                    admin: discord.Role | None) -> None:
    store = bot.store
    seconds = fmt.parse_duration(delay_text)
    if seconds is None:
        await reply(interaction, "Délai non reconnu. Écris par exemple `8h`, `90m` ou `1h30`, ou `0` pour aucun délai.")
        return
    await interaction.response.defer(ephemeral=True)
    announced = ""
    async with bot.locks[interaction.guild_id]:
        store.set_timer(interaction.guild_id, seconds, admin.id if admin else None)
        store.add_log(interaction.guild_id, interaction.user.id, "délai",
                      fmt.duration_text(seconds) if seconds else "aucun")
        # Pendant un draft, l'équipe au tour voit tout de suite son nouveau temps limite.
        if store.current_pick(interaction.guild_id) is not None:
            notice = (f"⌛ Nouveau délai : **{fmt.duration_text(seconds)}** par choix." if seconds
                      else "⌛ Il n'y a plus de délai par choix.")
            announced = await bot.announce(interaction.guild, notice)
        # Le guide dit combien de temps chaque équipe a pour choisir.
        if bot.draft_channel(interaction.guild, "guide") is not None:
            for problem in await bot.refresh_extras(interaction.guild, guide=True):
                announced += f"\n⚠️ {problem[0].upper() + problem[1:]}."
    if seconds == 0:
        text = "✅ Aucun délai par choix." + announced
    else:
        text = f"✅ Délai de **{fmt.duration_text(seconds)}** par choix. Le chrono du choix en cours repart à zéro."
        text += f"\n{admin.mention} sera mentionné quand le temps est écoulé." if admin else (
            "\n⚠️ Aucun rôle choisi : l'alerte ne mentionnera personne.")
        text += announced
    await reply(interaction, text)
    await bot.refresh_panels(interaction.guild, interaction.user.id)


async def trade_pick(bot: DraftBot, interaction: discord.Interaction, number_text: str, team: discord.Role) -> None:
    store = bot.store
    guild_id = interaction.guild_id
    number_text = number_text.lstrip("#").strip()
    if not number_text.isdigit():
        await reply(interaction, "Écris le numéro du choix, par exemple `12`. Il est affiché dans `/statut`.")
        return
    numero = int(number_text)
    pick = store.get_pick(guild_id, numero)
    if pick is None or pick.player_id is not None:
        await reply(interaction, f"Le choix #{numero} n'existe pas ou a déjà été fait. Vérifie avec `/statut`.")
        return
    equipe = team.name
    if normalize(equipe) == normalize(pick.team):
        await reply(interaction, f"Le choix #{numero} appartient déjà à **{escape_markdown(pick.team)}**.")
        return

    async def confirmed(button_interaction: discord.Interaction) -> None:
        async with bot.locks[guild_id]:
            if not store.transfer_pick(guild_id, numero, equipe):
                await reply(button_interaction, f"Le choix #{numero} a été fait entre-temps. Rien n'a changé.")
                return
            store.add_log(guild_id, interaction.user.id, "échange",
                          f"#{numero} : {pick.team} → {team_display(equipe)}")
            current = store.current_pick(guild_id)
            is_current = current is not None and current.number == numero
            trades_channel = bot.draft_channel(interaction.guild, "trades")
            text = (f"🔁 **Échange** : le {fmt.pick_label(pick)} de **{escape_markdown(pick.team)}** "
                    f"appartient maintenant à **{escape_markdown(team_display(equipe))}**.")
            # Si c'est le choix en cours, la nouvelle équipe est mentionnée tout de suite.
            # Avec un tableau, il est corrigé (les prochains choix changent) ; il n'est republié, avec la
            # mention de l'équipe, que si c'est le choix en cours qui change de main.
            announced = await bot.announce(interaction.guild, text, with_clock=is_current, channel=trades_channel)
            for problem in await bot.refresh_extras(interaction.guild):
                announced += f"\n⚠️ {problem[0].upper() + problem[1:]}."
        await reply(button_interaction,
                    f"✅ Le choix #{numero} appartient maintenant à **{team_display(equipe)}**." + announced)
        await bot.refresh_panels(interaction.guild, interaction.user.id)

    await ask_confirmation(
        interaction,
        f"Donner le **{fmt.pick_label(pick)}** de **{escape_markdown(pick.team)}** "
        f"à **{escape_markdown(team_display(equipe))}** ?",
        confirmed,
    )


async def undo_last_pick(bot: DraftBot, interaction: discord.Interaction) -> None:
    store = bot.store
    guild_id = interaction.guild_id
    last = store.last_made_pick(guild_id)
    if last is None:
        await reply(interaction, "Aucun choix à annuler.")
        return
    player = store.get_player(guild_id, last.player_id)

    async def confirmed(button_interaction: discord.Interaction) -> None:
        async with bot.locks[guild_id]:
            latest = store.last_made_pick(guild_id)
            if latest is None or (latest.number, latest.player_id) != (last.number, last.player_id):
                await reply(button_interaction, "Un autre choix a été fait entre-temps. Rien n'a été annulé.")
                return
            store.undo_pick(guild_id, last.number)
            store.add_log(guild_id, interaction.user.id, "annulation",
                          f"#{last.number} {last.team} : {player.name}")
            channels = bot.channels(interaction.guild)
            problems = []
            if channels:
                if last.message_id:
                    old_channel = (interaction.guild.get_channel(last.message_channel_id)
                                   if last.message_channel_id else None) or channels[1]
                    await delete_message(old_channel, last.message_id)
                await bot.refresh_list(guild_id, channels[0])
                target = bot.announce_channel(interaction.guild, last.round) or channels[1]
                await bot.publish(
                    interaction.guild, target,
                    f"↩️ {fmt.pick_label(last)} annulé : **{escape_markdown(player.name)}** retourne dans la liste.",
                    clock=True, problems=problems,
                )
                problems += await bot.refresh_extras(interaction.guild)
        await reply(button_interaction, f"✅ {fmt.pick_label(last)} annulé."
                    + "".join(f"\n⚠️ {p[0].upper() + p[1:]}." for p in problems))
        await bot.refresh_panels(interaction.guild, interaction.user.id)

    await ask_confirmation(
        interaction,
        f"Annuler le **{fmt.pick_label(last)}** : **{escape_markdown(last.team)}** avait pris {fmt.player_line(player)} ?",
        confirmed,
    )


async def send_journal(bot: DraftBot, interaction: discord.Interaction) -> None:
    entries = bot.store.log_entries(interaction.guild_id)
    if not entries:
        await reply(interaction, "Le journal est vide.")
        return
    buffer = io.StringIO()
    writer = csv.writer(buffer, delimiter=";")
    writer.writerow(["Date", "Membre", "Action", "Détails"])
    for at, user_id, action, details in entries:
        member = interaction.guild.get_member(user_id) if user_id else None
        name = member.display_name if member else (str(user_id) if user_id else "bot")
        writer.writerow([time.strftime("%Y-%m-%d %H:%M:%S", time.localtime(at)), name, action, details])
    # utf-8-sig : Excel affiche correctement les accents.
    data = io.BytesIO(buffer.getvalue().encode("utf-8-sig"))
    recent = "\n".join(f"• {action} : {details}" for _, _, action, details in entries[-5:])
    await reply(interaction, f"📒 {len(entries)} actions. Les dernières :\n{recent}",
                file=discord.File(data, filename="journal-draft.csv"))


# Les rôles, les emotes et les salons des annonces.

def guild_emojis(guild: discord.Guild) -> dict[str, str]:
    """Les emotes d'équipe du serveur (ex. :PIT:), ajoutées devant le nom des équipes dans les annonces."""
    return transactions.team_emojis(getattr(guild, "emojis", None) or [])


def team_roles(guild: discord.Guild) -> list[discord.Role]:
    return [role for role in guild.roles if role.name != "@everyone" and not getattr(role, "managed", False)]


def bot_can_post(channel: discord.TextChannel, guild: discord.Guild) -> bool:
    perms = channel.permissions_for(guild.me)
    return bool(perms.view_channel and perms.send_messages)


def bot_can_attach(channel: discord.TextChannel, guild: discord.Guild) -> bool:
    return bool(getattr(channel.permissions_for(guild.me), "attach_files", False))


# Transactions SHM automatiques : le bot lit lui-même l'historique des transactions de la ligue sur SHM.

def shm_owner_only(bot: "DraftBot") -> str:
    who = f"**{escape_markdown(bot.owner_name)}**" if bot.owner_name else "le créateur du bot"
    return (f"🔒 Les annonces SHM (transactions, ballottage, signatures, rachats, mouvements AHL/NHL, classement) sont branchées "
            f"seulement par {who}, "
            f"le créateur du bot : il doit relier le compte SHM du bot à votre ligue.\n{bot.contact_text()}")


SHM_NOT_CONFIGURED = (
    "⚠️ Le compte SHM du bot n'est pas encore configuré.\n"
    "La personne qui s'occupe du bot doit ajouter `SHM_USERNAME` et `SHM_PASSWORD` (le compte SHM du bot) "
    "dans le fichier `.env` ou dans les variables Railway, puis redémarrer le bot.")


class ShmModal(BotModal):
    def __init__(self, bot: DraftBot, guild_id: int):
        super().__init__(bot, "Annonces SHM automatiques")
        slug, channels = bot.store.shm_league(guild_id), bot.store.shm_channels(guild_id)
        self.address = self.ask(
            "Adresse de la ligue sur SHM",
            discord.ui.TextInput(default=f"{shm.BASE_URL}/{slug}" if slug else None, required=False,
                                 max_length=200, placeholder=f"{shm.BASE_URL}/ma_ligue"),
            "Copie l'adresse de ta ligue sur SHM. Laisse vide pour arrêter les annonces automatiques.")

        def select(kind: str, required: bool) -> discord.ui.ChannelSelect:
            channel_id = channels[kind]
            default = [discord.Object(id=channel_id, type=discord.TextChannel)] if channel_id else []
            return discord.ui.ChannelSelect(channel_types=[discord.ChannelType.text], default_values=default,
                                            min_values=1 if required else 0, required=required)
        self.channel = self.ask("Salon des transactions", select("trades", True),
                                "Chaque nouvelle transaction y sera annoncée.")
        self.waivers = self.ask("Salon du ballottage", select("waivers", False),
                                "Laisse vide pour ne pas annoncer le ballottage.")
        self.buyouts = self.ask("Salon des rachats", select("buyouts", False),
                                "Laisse vide pour ne pas annoncer les rachats. Signatures et mouvements AHL/NHL : après Envoyer.")
        self.standings = self.ask("Salon du classement", select("standings", False),
                                  "Le classement y est publié et mis à jour tout seul. Laisse vide si tu n'en veux pas.")

    async def on_submit(self, interaction: discord.Interaction) -> None:
        def chosen(select: discord.ui.ChannelSelect) -> discord.TextChannel | None | bool:
            if not select.values:
                return None
            # False : un salon choisi que le bot ne voit pas.
            return interaction.guild.get_channel(select.values[0].id) or False
        await setup_shm(self.bot, interaction, text_value(self.address), chosen(self.channel),
                        {"waivers": chosen(self.waivers), "buyouts": chosen(self.buyouts),
                         "standings": chosen(self.standings)})


class SigningsView(discord.ui.View):
    """Les menus du salon des signatures et du salon des mouvements AHL/NHL, sous le message
    « C'est branché » des annonces SHM.

    Ils font partie des annonces SHM automatiques, mais pas de leur fenêtre : Discord y permet au
    plus 5 champs, déjà tous pris. Choisir aucun salon arrête cette sorte d'annonce."""

    def __init__(self, bot: DraftBot, guild_id: int, user_id: int):
        super().__init__(timeout=PANEL_SECONDS)
        self.bot, self.user_id = bot, user_id
        channels = bot.store.shm_channels(guild_id)

        def menu(kind: str, placeholder: str) -> discord.ui.ChannelSelect:
            channel_id = channels[kind]
            default = [discord.Object(id=channel_id, type=discord.TextChannel)] if channel_id else []
            select = discord.ui.ChannelSelect(channel_types=[discord.ChannelType.text], default_values=default,
                                              min_values=0, max_values=1, placeholder=placeholder)
            self.add_item(select)
            return select
        self.menu = menu("signings", SIGNINGS_BUTTON)
        self.menu.callback = self.chosen
        self.moves_menu = menu("moves", MOVES_BUTTON)
        self.moves_menu.callback = self.moves_chosen

    async def interaction_check(self, interaction: discord.Interaction) -> bool:
        return interaction.user.id == self.user_id

    async def on_error(self, interaction: discord.Interaction, error: Exception, item: discord.ui.Item) -> None:
        await report_error(interaction, error)

    async def chosen(self, interaction: discord.Interaction) -> None:
        target = None
        if self.menu.values:
            target = interaction.guild.get_channel(self.menu.values[0].id) or False
        await set_signings_channel(self.bot, interaction, target)

    async def moves_chosen(self, interaction: discord.Interaction) -> None:
        target = None
        if self.moves_menu.values:
            target = interaction.guild.get_channel(self.moves_menu.values[0].id) or False
        await set_moves_channel(self.bot, interaction, target)


async def extra_channel_allowed(bot: DraftBot, interaction: discord.Interaction,
                                target: discord.TextChannel | None | bool, name: str) -> bool:
    """Vérifie un salon choisi sous « C'est branché ». False : un salon que le bot ne voit pas."""
    if not bot.is_owner_id(interaction.user.id):
        await reply(interaction, shm_owner_only(bot))
        return False
    if target is False:
        await reply(interaction, f"{name} introuvable. Le bot voit-il ce salon ? Choisis-en un autre.")
        return False
    if target is not None and not bot_can_post(target, interaction.guild):
        await reply(interaction, f"🔒 Le bot ne peut pas écrire dans {target.mention}. Corrige ses permissions ou "
                    "choisis un autre salon.")
        return False
    return True


async def set_moves_channel(bot: DraftBot, interaction: discord.Interaction,
                            target: discord.TextChannel | None | bool) -> None:
    """Choisit (ou arrête, avec None) le salon des mouvements AHL/NHL."""
    guild = interaction.guild
    if not await extra_channel_allowed(bot, interaction, target, "Salon des mouvements"):
        return
    bot.store.set_shm_moves_channel(guild.id, target.id if target else None)
    bot.store.add_log(guild.id, interaction.user.id, "mouvements SHM", f"#{target.name}" if target else "arrêtés")
    if target is None:
        await reply(interaction, "🔕 Les mouvements AHL/NHL ne seront plus annoncés.")
    else:
        await reply(interaction, f"✅ Les joueurs rappelés de la LAH ou renvoyés dans la LAH seront annoncés dans "
                    f"{target.mention}. Ceux déjà sur SHM ne sont pas réannoncés.")
    await bot.refresh_panels(guild)


async def set_signings_channel(bot: DraftBot, interaction: discord.Interaction,
                               target: discord.TextChannel | None | bool) -> None:
    """Choisit (ou arrête, avec None) le salon des signatures. False : un salon que le bot ne voit pas."""
    guild = interaction.guild
    if not await extra_channel_allowed(bot, interaction, target, "Salon des signatures"):
        return
    bot.store.set_shm_signings_channel(guild.id, target.id if target else None)
    bot.store.add_log(guild.id, interaction.user.id, "signatures SHM", f"#{target.name}" if target else "arrêtées")
    if target is None:
        await reply(interaction, "🔕 Les signatures ne seront plus annoncées.")
    else:
        await reply(interaction, f"✅ Les nouvelles signatures de contrat seront annoncées dans {target.mention}. "
                    "Celles déjà sur SHM ne sont pas réannoncées.")
    await bot.refresh_panels(guild)


SHM_KIND_NAMES = {"trades": "transactions", "waivers": "ballottage", "buyouts": "rachats",
                  "signings": "signatures", "moves": "mouvements AHL/NHL", "standings": "classement"}
SIGNINGS_BUTTON = "Salon des signatures"
MOVES_BUTTON = "Salon des mouvements AHL/NHL"


def kind_title(kind: str) -> str:
    """« Mouvements AHL/NHL » : la majuscule au début seulement (capitalize() écrirait « ahl/nhl »)."""
    name = SHM_KIND_NAMES[kind]
    return name[:1].upper() + name[1:]


async def setup_shm(bot: DraftBot, interaction: discord.Interaction, address: str,
                    channel: discord.TextChannel | None, others: dict | None = None) -> None:
    guild = interaction.guild
    # Revérifié à l'envoi de la fenêtre : seul le créateur du bot branche ou arrête SHM.
    if not bot.is_owner_id(interaction.user.id):
        await reply(interaction, shm_owner_only(bot))
        return
    if not address.strip():
        bot.store.set_shm_league(guild.id, None)
        bot.shm_status.pop(guild.id, None)
        bot.store.add_log(guild.id, interaction.user.id, "transactions SHM", "arrêtées")
        await reply(interaction, "🔕 Les annonces SHM automatiques sont arrêtées.")
        await bot.refresh_panels(guild)
        return
    if bot.shm is None:
        await reply(interaction, SHM_NOT_CONFIGURED)
        return
    try:
        slug = shm.league_slug(address)
    except shm.ShmError as error:
        await reply(interaction, f"❌ {error}")
        return
    others = others if others is not None else {"waivers": channel, "buyouts": channel, "standings": None}
    chosen = {"trades": channel, **others}
    for kind, target in chosen.items():
        if target is False or (kind == "trades" and target is None):
            await reply(interaction, f"Salon des {SHM_KIND_NAMES[kind]} introuvable. Le bot voit-il ce salon ? "
                        "Réessaie dans `/admin`.")
            return
        if target is not None and not bot_can_post(target, guild):
            await reply(interaction, f"🔒 Le bot ne peut pas écrire dans {target.mention} "
                        f"({SHM_KIND_NAMES[kind]}). Corrige ses permissions ou choisis un autre salon.")
            return
    await interaction.response.defer(ephemeral=True, thinking=True)
    # Un essai tout de suite : l'admin sait aussitôt si le compte du bot voit bien la ligue.
    try:
        page = await bot.shm.history(slug)
    except shm.ShmError as error:
        await reply(interaction, f"❌ {error}\nRien n'a été changé.")
        return
    # Le ballottage et les rachats sont retenus tout de suite aussi : seuls les nouveaux seront annoncés.
    try:
        waivers = await bot.shm.waivers(slug)
    except shm.ShmError as error:
        log.warning("Ballottage SHM illisible pour la ligue %s : %s", slug, error)
        waivers = None
    feed, _ = await bot.read_feed(slug, remember=False)
    standings, standings_error = None, None
    if chosen["standings"] is not None:
        try:
            standings = await bot.shm.standings(slug)
        except shm.ShmError as error:
            standings_error = str(error)
    bot.store.set_shm_channels(guild.id, channel.id, *(chosen[k].id if chosen[k] else None
                                                       for k in ("waivers", "buyouts", "standings")))
    bot.store.set_shm_league(guild.id, slug)
    bot.store.add_log(guild.id, interaction.user.id, "transactions SHM", f"ligue {slug} → #{channel.name}")
    posted = await bot.publish_shm(guild.id, channel, page.trades, page.teams)
    if waivers is not None:
        await bot.publish_waivers(guild.id, chosen["waivers"], waivers, {}, False)
    if feed is not None:
        await bot.publish_buyouts(guild.id, chosen["buyouts"], shm.feed_buyouts(feed, bot.shm_farms[slug]),
                                  page.teams)
        await bot.publish_signings(guild.id, bot.shm_channels(guild.id)[0]["signings"],
                                   shm.feed_signings(feed, bot.shm_farms[slug]), page.teams)
    if standings is not None:
        await bot.publish_standings(guild.id, chosen["standings"], standings)
    await bot.shm_ok(guild.id, channel)
    count = len(page.trades)
    lines = [f"✅ **C'est branché !** Le bot suit la ligue `{slug}` sur SHM."]
    if posted:
        lines.append(f"{posted} nouvelle{'s' if posted > 1 else ''} transaction{'s' if posted > 1 else ''} "
                     f"annoncée{'s' if posted > 1 else ''} dans {channel.mention}.")
    elif count:
        lines.append("La transaction déjà sur SHM n'est pas réannoncée." if count == 1 else
                     f"Les {count} transactions déjà sur SHM ne sont pas réannoncées.")
    for kind in ("trades", "waivers", "buyouts", "standings"):
        target = chosen[kind]
        lines.append(f"• {kind_title(kind)} : " + (target.mention if target else "pas annoncé"))
    extra = bot.shm_channels(guild.id)[0]
    for kind in ("signings", "moves"):
        lines.append(f"• {kind_title(kind)} : " + (extra[kind].mention if extra[kind] else "pas annoncé"))
    if standings_error:
        lines.append(f"⚠️ Classement pas encore publié : {standings_error} Je réessaie tout seul.")
    lines.append(f"Ce qui arrive sur SHM est annoncé moins de {SHM_CHECK_MINUTES} minutes plus tard. "
                 "Ce qui y était déjà n'est pas réannoncé.")
    lines.append(f"👇 Il reste 2 choix : ✍️ **{SIGNINGS_BUTTON}** et 🔄 **{MOVES_BUTTON}**, dans les menus juste "
                 "en dessous (vide : pas annoncé).")
    await reply(interaction, "\n".join(lines), view=SigningsView(bot, guild.id, interaction.user.id))
    await bot.refresh_panels(guild)


def shm_text(bot: DraftBot, guild: discord.Guild) -> str:
    slug = bot.store.shm_league(guild.id)
    if not slug:
        return "pas activées"
    text = f"ligue `{slug}`"
    status = bot.shm_status.get(guild.id)
    if status and status.error:
        text += f"\n　⚠️ {status.error}"
    elif status and status.ok_at:
        minutes = int((time.time() - status.ok_at) // 60)
        text += " (✅ lu " + ("à l'instant" if minutes < 1 else f"il y a {minutes} min") + ")"
    parts = []
    for kind, channel_id in bot.store.shm_channels(guild.id).items():
        channel = guild.get_channel(channel_id) if channel_id else None
        parts.append(f"{kind_title(kind)} → " + (channel.mention if channel else "non"))
    return text + "\n　" + " · ".join(parts)


# Le panneau de la ligue (/admin) : un menu de départ (Draft, Transactions, Annonces SHM).
# Dans « Draft » : un seul bouton pour la prochaine étape, le reste rangé dans « Plus d'options ».

# Les étapes de préparation, dans l'ordre : (clé, nom du bouton, explication).
SETUP_STEPS = [
    ("salons", "Choisir les salons",
     "Choisis le salon de la liste des joueurs et celui des annonces de choix."),
    ("joueurs", "Importer les joueurs",
     "Envoie le fichier des joueurs repêchables : une ligne par joueur, `Nom;Équipe actuelle;Position`."),
    ("ordre", "Définir l'ordre du draft",
     "Écris les équipes dans l'ordre de la 1re ronde et le nombre de rondes."),
]
LAUNCH_STEP = "Lancer le draft"
MORE_OPTIONS = "Plus d'options"
DRAFT_BUTTON = "Draft"
MENU_BUTTON = "Menu"
# Les trois écrans du panneau.
MENU_SCREEN, DRAFT_SCREEN, OPTIONS_SCREEN, SALONS_SCREEN = "menu", "draft", "options", "salons"
CHANGE_CHANNELS = "Changer les salons"
SHM_BUTTON = "Annonces SHM auto"


def missing_setup_step(bot: DraftBot, guild: discord.Guild) -> int | None:
    """L'index de la première étape de préparation pas encore faite, ou None."""
    store = bot.store
    done = [bot.channels(guild) is not None, store.player_count(guild.id) > 0, store.pick_count(guild.id) > 0]
    return next((i for i, ok in enumerate(done) if not ok), None)


def panel_phase(bot: DraftBot, guild: discord.Guild) -> str:
    """Où en est le draft : « préparation », « prêt », « en cours » ou « terminé »."""
    if missing_setup_step(bot, guild) is not None:
        return "préparation"
    if not bot.store.is_started(guild.id):
        return "prêt"
    return "en cours" if bot.store.current_pick(guild.id) is not None else "terminé"


def next_step_hint(bot: DraftBot, guild: discord.Guild) -> str:
    step = missing_setup_step(bot, guild)
    if step is not None:
        return f"\n👉 Prochaine étape : **{SETUP_STEPS[step][1]}** (dans `/admin`, bouton **{DRAFT_BUTTON}**)."
    if not bot.store.is_started(guild.id):
        return f"\n👉 Dernière étape : **▶ {LAUNCH_STEP}** (dans `/admin`, bouton **{DRAFT_BUTTON}**)."
    return ""


def delay_text(bot: DraftBot, guild: discord.Guild) -> str:
    seconds, admin_role_id = bot.store.timer(guild.id)
    if not seconds:
        return "aucun"
    role = guild.get_role(admin_role_id) if admin_role_id else None
    return f"{fmt.duration_text(seconds)} par choix" + (f", alerte à {role.mention}" if role else "")


def missing_roles_warning(bot: DraftBot, guild: discord.Guild) -> list[str]:
    missing = [t for t in bot.store.order_teams(guild.id) if bot.team_role(guild, t) is None]
    if not missing:
        return []
    return ["⚠️ Aucun rôle Discord pour : " + ", ".join(escape_markdown(t) for t in missing)
            + ". Ces équipes ne pourront pas choisir elles-mêmes."]


def draft_summary(bot: DraftBot, guild: discord.Guild) -> str:
    """L'état du draft en quelques mots, pour le menu de la ligue."""
    store = bot.store
    phase = panel_phase(bot, guild)
    if phase == "préparation":
        return f"à préparer (étape {missing_setup_step(bot, guild) + 1} sur {len(SETUP_STEPS) + 1})"
    if phase == "prêt":
        return "prêt à lancer"
    if phase == "en cours":
        return f"en cours ({store.made_picks_count(guild.id)} choix faits sur {store.pick_count(guild.id)})"
    return "terminé"


def menu_text(bot: DraftBot, guild: discord.Guild) -> str:
    return "\n".join([
        "🏒 **Panneau de la ligue**",
        "Que veux-tu faire ?",
        "",
        f"🏒 **{DRAFT_BUTTON}** : {draft_summary(bot, guild)}",
        "🔄 **Annonces SHM** : transactions, signatures, rachats, ballottages et classement publiés tout seuls",
        f"　État : {shm_text(bot, guild)}",
        "",
        "Clique sur un bouton ci-dessous.",
    ])


def panel_text(bot: DraftBot, guild: discord.Guild, screen: str = DRAFT_SCREEN) -> str:
    store = bot.store
    if screen == MENU_SCREEN:
        return menu_text(bot, guild)
    if screen == SALONS_SCREEN:
        return "\n".join([
            "📺 **Salons du repêchage**",
            "Chaque salon a son rôle. Seuls les deux premiers sont obligatoires : sans salon, "
            "la fonction n'est pas utilisée et tout va dans le salon des annonces.",
            "",
            *channels_summary(guild, current_channel_ids(store, guild.id)),
            "",
            "✨ **Remplir automatiquement** : le bot devine chaque salon d'après son nom, puis te demande de confirmer.",
        ])
    if screen == OPTIONS_SCREEN:
        channels = bot.channels(guild)
        players = store.player_count(guild.id)
        picks = store.pick_count(guild.id)
        extra = sum(1 for v in store.draft_channels(guild.id).values() if v)
        return "\n".join([
            f"⚙️ **Draft : {MORE_OPTIONS}**",
            "• Salons : " + (f"liste dans {channels[0].mention}, annonces dans {channels[1].mention}"
                             + (f", et {extra} salon{'s' if extra > 1 else ''} en plus" if extra else "")
                             if channels else "pas encore choisis"),
            "• Joueurs : " + (f"{players}, dont {len(store.available_players(guild.id))} encore disponibles"
                              if players else "aucun"),
            "• Ordre : " + (f"{picks} choix, {store.made_picks_count(guild.id)} déjà faits"
                            if picks else "pas encore défini"),
            f"• Délai : {delay_text(bot, guild)}",
            "",
            "Clique sur ce que tu veux faire, ou sur **Retour**.",
        ])
    phase = panel_phase(bot, guild)
    if phase == "préparation":
        step = missing_setup_step(bot, guild)
        _, name, explanation = SETUP_STEPS[step]
        return "\n".join([
            f"🛠️ **Préparer le draft : étape {step + 1} sur {len(SETUP_STEPS) + 1}**",
            "",
            f"👉 **{name}**",
            explanation,
            "",
            "Clique sur le bouton bleu ci-dessous.",
        ])
    picks = store.pick_count(guild.id)
    if phase == "prêt":
        channels = bot.channels(guild)
        return "\n".join([
            f"✅ **Tout est prêt !** Dernière étape : {len(SETUP_STEPS) + 1} sur {len(SETUP_STEPS) + 1}.",
            "",
            f"• {picks} choix, {len(store.order_teams(guild.id))} équipes, "
            f"{len(store.available_players(guild.id))} joueurs",
            f"• Délai : {delay_text(bot, guild)}",
            *missing_roles_warning(bot, guild),
            "",
            f"Clique sur **▶ {LAUNCH_STEP}** quand tu veux commencer. "
            f"La première équipe sera avertie dans {(bot.notice_channel(guild) or channels[1]).mention}.",
        ])
    if phase == "en cours":
        return "\n".join([
            f"🏒 **Le draft est en cours** ({store.made_picks_count(guild.id)} choix faits sur {picks})",
            bot.on_the_clock(guild),
            *missing_roles_warning(bot, guild),
        ])
    return "\n".join([
        f"🏁 **Le draft est terminé** ({picks} choix).",
        f"Le journal de toutes les actions est dans **{MORE_OPTIONS}**.",
    ])


class PanelButton(discord.ui.Button):
    def __init__(self, key: str, label: str, action: Callable[[discord.Interaction], Awaitable[None]],
                 style: discord.ButtonStyle, emoji: str | None = None, row: int | None = None):
        super().__init__(label=label, emoji=emoji, style=style, row=row, custom_id=f"admin:{key}")
        self.key, self.action = key, action

    async def callback(self, interaction: discord.Interaction) -> None:
        await self.action(interaction)


class AdminPanel(discord.ui.View):
    """Le panneau de la ligue. Il s'ouvre sur un menu : Draft, Annonces SHM auto.

    L'écran « Draft » ne montre que ce qui sert maintenant :
    - préparation : un seul bouton, celui de la prochaine étape ;
    - prêt : « Lancer le draft » ;
    - en cours : choisir pour l'équipe au tour, annuler le dernier choix ;
    - toujours : « Plus d'options », qui range tout le reste (rien n'est perdu), et « Menu ».
    """

    def __init__(self, bot: DraftBot, user_id: int, guild_id: int):
        super().__init__(timeout=PANEL_SECONDS)
        self.bot, self.user_id, self.guild_id = bot, user_id, guild_id
        self.origin: discord.Interaction | None = None
        self.screen = MENU_SCREEN

    def button(self, key: str) -> PanelButton | None:
        """Le bouton affiché avec cette clé, ou None s'il n'est pas affiché maintenant."""
        return next((item for item in self.children if isinstance(item, PanelButton) and item.key == key), None)

    def add(self, key: str, label: str, action, style=discord.ButtonStyle.secondary,
            emoji: str | None = None, row: int | None = None) -> None:
        self.add_item(PanelButton(key, label, action, style, emoji, row))

    def build(self, guild: discord.Guild) -> str:
        """Remet les bons boutons pour l'état du draft et retourne le texte du panneau."""
        self.clear_items()
        primary, success, danger = discord.ButtonStyle.primary, discord.ButtonStyle.success, discord.ButtonStyle.danger
        if self.screen == MENU_SCREEN:
            self.add("draft", DRAFT_BUTTON, self.show_draft, style=primary, emoji="🏒", row=0)
            self.add("shm", SHM_BUTTON, self.open_shm, emoji="🔄", row=0)
            return panel_text(self.bot, guild, MENU_SCREEN)
        if self.screen == OPTIONS_SCREEN:
            self.add("salons", CHANGE_CHANNELS, self.show_salons, emoji="📺", row=0)
            self.add("joueurs", "Changer les joueurs", self.open_players, emoji="📋", row=0)
            self.add("ordre", "Changer l'ordre", self.open_order, emoji="🔢", row=0)
            self.add("delai", "Délai par choix", self.open_delay, emoji="⌛", row=1)
            self.add("echange", "Échanger un choix", self.open_trade, emoji="🔁", row=1)
            self.add("journal", "Journal", self.journal, emoji="📒", row=1)
            self.add("retour", "Retour", self.show_draft, style=primary, emoji="⬅️", row=2)
            return panel_text(self.bot, guild, OPTIONS_SCREEN)
        if self.screen == SALONS_SCREEN:
            self.add("principaux", "Salons principaux", self.open_channels, style=primary, emoji="📺", row=0)
            self.add("plus", "Salons en plus", self.open_extra_channels, emoji="➕", row=0)
            self.add("auto", "Remplir automatiquement", self.autofill, emoji="✨", row=1)
            self.add("retour", "Retour", self.show_more, emoji="⬅️", row=1)
            return panel_text(self.bot, guild, SALONS_SCREEN)
        phase = panel_phase(self.bot, guild)
        if phase == "préparation":
            key, name, _ = SETUP_STEPS[missing_setup_step(self.bot, guild)]
            action = {"salons": self.open_channels, "joueurs": self.open_players, "ordre": self.open_order}[key]
            self.add(key, name, action, style=primary, emoji="➡️", row=0)
        elif phase == "prêt":
            self.add("lancer", LAUNCH_STEP, self.launch, style=success, emoji="▶️", row=0)
        elif phase == "en cours":
            self.add("choisir", "Choisir pour l'équipe au tour", self.force_pick, style=success, emoji="🏒", row=0)
            self.add("annuler", "Annuler le dernier choix", self.undo, style=danger, emoji="↩️", row=0)
        else:
            # Une erreur au dernier choix doit pouvoir être corrigée, même après la fin.
            self.add("annuler", "Annuler le dernier choix", self.undo, style=danger, emoji="↩️", row=0)
        self.add("options", MORE_OPTIONS, self.show_more, emoji="⚙️", row=1)
        self.add("menu", MENU_BUTTON, self.show_menu, emoji="⬅️", row=1)
        return panel_text(self.bot, guild, DRAFT_SCREEN)

    async def interaction_check(self, interaction: discord.Interaction) -> bool:
        if interaction.user.id != self.user_id:
            return False
        # La permission est revérifiée à chaque clic : elle a pu être retirée depuis l'ouverture.
        if not is_admin(interaction.user):
            await reply(interaction, "🔒 Ce panneau est réservé aux admins (permission « Gérer le serveur »).")
            return False
        return True

    async def refresh(self, guild: discord.Guild) -> None:
        if self.origin is None:
            return
        try:
            await self.origin.edit_original_response(content=self.build(guild), view=self)
        except discord.HTTPException:
            self.bot.forget_panel(self.guild_id, self)

    async def on_timeout(self) -> None:
        self.bot.forget_panel(self.guild_id, self)
        if self.origin:
            try:
                await self.origin.edit_original_response(
                    content="⌛ Panneau fermé après 14 minutes. Refais `/admin` pour le rouvrir.", view=None)
            except discord.HTTPException:
                pass

    async def on_error(self, interaction: discord.Interaction, error: Exception, item: discord.ui.Item) -> None:
        await report_error(interaction, error)

    async def show(self, interaction: discord.Interaction, screen: str) -> None:
        self.screen = screen
        await interaction.response.edit_message(content=self.build(interaction.guild), view=self)

    async def show_menu(self, interaction: discord.Interaction) -> None:
        await self.show(interaction, MENU_SCREEN)

    async def show_draft(self, interaction: discord.Interaction) -> None:
        await self.show(interaction, DRAFT_SCREEN)

    async def show_more(self, interaction: discord.Interaction) -> None:
        await self.show(interaction, OPTIONS_SCREEN)

    async def show_salons(self, interaction: discord.Interaction) -> None:
        await self.show(interaction, SALONS_SCREEN)

    async def open_channels(self, interaction: discord.Interaction) -> None:
        store = self.bot.store
        await interaction.response.send_modal(ChannelsModal(self.bot, store.get_channels(interaction.guild_id),
                                                            store.draft_channels(interaction.guild_id)))

    async def open_extra_channels(self, interaction: discord.Interaction) -> None:
        await interaction.response.send_modal(ExtraChannelsModal(self.bot, self.bot.store.draft_channels(interaction.guild_id)))

    async def autofill(self, interaction: discord.Interaction) -> None:
        await autofill_channels(self.bot, interaction)

    async def open_players(self, interaction: discord.Interaction) -> None:
        if not self.bot.channels(interaction.guild):
            await reply(interaction, f"Choisis d'abord les salons du draft : **{MORE_OPTIONS}**, puis **{CHANGE_CHANNELS}**.")
            return
        await interaction.response.send_modal(PlayersModal(self.bot))

    async def open_order(self, interaction: discord.Interaction) -> None:
        await interaction.response.send_modal(OrderModal(self.bot))

    async def open_delay(self, interaction: discord.Interaction) -> None:
        await interaction.response.send_modal(DelayModal(self.bot, *self.bot.store.timer(interaction.guild_id)))

    async def open_trade(self, interaction: discord.Interaction) -> None:
        await interaction.response.send_modal(TradeModal(self.bot))

    async def journal(self, interaction: discord.Interaction) -> None:
        await send_journal(self.bot, interaction)

    async def launch(self, interaction: discord.Interaction) -> None:
        await launch_draft(self.bot, interaction)

    async def force_pick(self, interaction: discord.Interaction) -> None:
        await open_pick(self.bot, interaction, forced=True)

    async def undo(self, interaction: discord.Interaction) -> None:
        await undo_last_pick(self.bot, interaction)

    async def open_shm(self, interaction: discord.Interaction) -> None:
        if not self.bot.is_owner_id(interaction.user.id):
            await reply(interaction, shm_owner_only(self.bot))
            return
        if self.bot.shm is None:
            await reply(interaction, SHM_NOT_CONFIGURED)
            return
        await interaction.response.send_modal(ShmModal(self.bot, interaction.guild_id))


HELP_TEXT = """\
🏒 **Le draft : comment faire ton choix**
1. Quand c'est ton tour, le bot mentionne ton équipe (dans le salon de la sélection des joueurs, ou des annonces).
2. Clique sur le bouton vert **Faire mon choix** sous ce message.
3. Choisis ton joueur (ou tape quelques lettres de son nom), puis clique sur **Confirmer**.

Autres commandes : `/statut` montre qui est au tour, `/roue` fait un tirage au sort, \
`/joueur` montre la fiche d'un joueur de la ligue (contrat et cotes SHM).
Tu préfères taper ? `/draft` suivi du nom du joueur fonctionne aussi."""

ADMIN_HELP = """

🛠️ **Admins** : `/admin` ouvre le panneau de la ligue, avec deux boutons :
• **Draft** : un seul bouton à la fois, clique dessus pour passer à l'étape suivante, jusqu'à \
**▶ Lancer le draft**. Pendant le draft : **Choisir pour l'équipe au tour** et **Annuler le dernier choix**. \
Tout le reste (échanger un choix, délai, journal, changer les salons, les joueurs ou l'ordre) est \
dans **Plus d'options**. Dans **Changer les salons**, chaque salon du repêchage a son rôle (sélection des \
joueurs, ronde 1, ronde 2, guide, centrale, attributions, échanges) ; **Remplir automatiquement** les trouve \
d'après leur nom.
• **Annonces SHM auto** : transactions, signatures, rachats, ballottages et classement publiés tout seuls."""


def register_commands(bot: DraftBot) -> None:
    tree = bot.tree
    store = bot.store

    @tree.error
    async def on_error(interaction: discord.Interaction, error: app_commands.AppCommandError) -> None:
        if not isinstance(error, app_commands.MissingPermissions):
            log.exception("Erreur dans /%s", interaction.command.name if interaction.command else "?",
                          exc_info=error)
        await reply(interaction, explain_error(error))

    @tree.command(name="admin", description="Ouvrir le panneau de la ligue : draft et annonces SHM automatiques")
    @app_commands.guild_only()
    @admin_only
    async def admin(interaction: discord.Interaction) -> None:
        if not store.is_approved(interaction.guild_id):
            owner = bot.is_owner_id(interaction.user.id)
            kwargs = {"view": approve_view(interaction.guild_id)} if owner else {}
            await reply(interaction, not_approved_text(bot, owner), **kwargs)
            return
        panel = AdminPanel(bot, interaction.user.id, interaction.guild_id)
        await reply(interaction, panel.build(interaction.guild), view=panel)
        panel.origin = interaction
        bot.register_panel(interaction.guild_id, panel)

    @tree.command(name="aide", description="Comment utiliser le bot : draft, tirage au sort, panneau de la ligue")
    @app_commands.guild_only()
    async def aide(interaction: discord.Interaction) -> None:
        await reply(interaction, HELP_TEXT + (ADMIN_HELP if is_admin(interaction.user) else ""))

    async def player_autocomplete(interaction: discord.Interaction, current: str) -> list[app_commands.Choice[str]]:
        players = store.search_available(interaction.guild_id, current)
        return [
            app_commands.Choice(name=" · ".join(x for x in (p.name, p.team, p.position) if x)[:100],
                                value=str(p.id))
            for p in players
        ]

    @tree.command(name="draft", description="Repêcher un joueur (seulement l'équipe dont c'est le tour)")
    @app_commands.describe(joueur="Commence à taper le nom du joueur")
    @app_commands.autocomplete(joueur=player_autocomplete)
    @app_commands.guild_only()
    async def draft(interaction: discord.Interaction, joueur: str) -> None:
        pick = await check_turn(bot, interaction, forced=False)
        if pick is None:
            return
        matches = store.resolve_available(interaction.guild_id, joueur)
        if not matches:
            await reply(interaction, f"Aucun joueur disponible ne correspond à « {escape_markdown(joueur)} ».")
            return
        if len(matches) > 1:
            names = ", ".join(escape_markdown(p.name) for p in matches[:10])
            await reply(interaction, f"Plusieurs joueurs correspondent : {names}. Choisis dans la liste proposée.")
            return
        await confirm_player(bot, interaction, pick, matches[0], forced=False)

    @tree.command(name="statut", description="Voir qui est au tour et les prochains choix")
    @app_commands.guild_only()
    async def statut(interaction: discord.Interaction) -> None:
        guild_id = interaction.guild_id
        if store.pick_count(guild_id) and not store.is_started(guild_id):
            await reply(interaction, "Le draft n'a pas encore commencé. Les équipes seront averties au début.")
            return
        upcoming = store.upcoming_picks(guild_id, 6)
        if not upcoming:
            await reply(interaction, "Aucun choix en attente.")
            return
        lines = [bot.on_the_clock(interaction.guild), "", "**Ensuite :**"]
        lines += [f"{fmt.pick_label(p)} : {escape_markdown(p.team)}" for p in upcoming[1:]]
        lines.append(f"\n{len(store.available_players(guild_id))} joueurs disponibles.")
        if bot.is_on_the_clock(interaction.user, upcoming[0].team):
            # C'est son tour : le bouton est là, pas besoin d'aller le chercher dans le salon.
            await reply(interaction, "\n".join(lines), view=PickButtonView(bot))
        else:
            await reply(interaction, "\n".join(lines))

    async def shm_player_autocomplete(interaction: discord.Interaction,
                                      current: str) -> list[app_commands.Choice[str]]:
        slug = store.shm_league(interaction.guild_id) if interaction.guild_id else None
        if bot.players is None or not slug:
            return []
        try:
            found = bot.players.suggestions(slug, current)
        except Exception:
            log.exception("Propositions de joueurs impossibles (ligue %s)", slug)
            return []
        if found is None:
            # La liste se prépare (une minute environ la première fois) : le DG peut quand même valider.
            return [app_commands.Choice(name="⏳ Je prépare la liste des joueurs… continue d'écrire le nom",
                                        value=(current.strip() or "?")[:100])]
        return [app_commands.Choice(name=entry.label(), value=entry.value()) for entry in found]

    @tree.command(name="joueur", description="Voir la fiche d'un joueur de la ligue : contrat et cotes SHM")
    @app_commands.describe(joueur="Commence à taper le nom du joueur")
    @app_commands.autocomplete(joueur=shm_player_autocomplete)
    @app_commands.guild_only()
    async def joueur(interaction: discord.Interaction, joueur: str) -> None:
        await show_player_card(bot, interaction, joueur)

    @tree.command(name="roue", description="Tirer au sort une option, chances égales (ex. : signature d'un joueur autonome)")
    @app_commands.describe(choix="Les options, séparées par des virgules (ex. : ott, stl)",
                           titre="Ce qu'on tire au sort (ex. : le nom du joueur)")
    @app_commands.guild_only()
    async def roue(interaction: discord.Interaction, choix: str, titre: str | None = None) -> None:
        try:
            options = wheel.parse_options(choix)
        except wheel.WheelError as error:
            await reply(interaction, f"❌ {error}")
            return
        title = " ".join(titre.split())[:100] if titre and titre.strip() else None
        # Le résultat est tiré et noté au journal avant le suspense : il ne peut plus changer.
        winner = wheel.spin(options)
        store.add_log(interaction.guild_id, interaction.user.id, "roue", wheel.log_details(title, options, winner))
        # Dessiner la roue prend 1 à 3 secondes : on répond tout de suite à Discord (« réfléchit… »),
        # en public, et le dessin se fait à côté pour ne pas bloquer le reste du bot.
        await interaction.response.defer(thinking=True)
        suspense = WHEEL_SUSPENSE
        try:
            gif = await asyncio.to_thread(wheel.render_gif, options, options.index(winner))
            files = [discord.File(io.BytesIO(gif), filename="roue.gif")]
            suspense = max(suspense, wheel.spin_seconds() + WHEEL_SUSPENSE_AFTER_GIF)
        except Exception:
            # Sans image, la roue marche quand même : le résultat en texte, comme avant.
            log.exception("Roue animée impossible, résultat en texte seulement")
            files = []
        await interaction.edit_original_response(content=wheel.spinning_message(title, options), attachments=files,
                                                 allowed_mentions=NO_PINGS)
        await asyncio.sleep(suspense)
        await interaction.edit_original_response(content=wheel.result_message(title, options, winner),
                                                 allowed_mentions=NO_PINGS)


NO_SHM_FOR_CARD = ("La fiche de joueur vient de SHM, et ce serveur n'est pas encore branché sur SHM. "
                   "Un admin peut le faire avec `/admin` puis **Annonces SHM auto**.")


async def show_player_card(bot: DraftBot, interaction: discord.Interaction, text: str) -> None:
    """Répond à /joueur : la fiche du joueur en image (en texte si l'image ne peut pas être faite)."""
    slug = bot.store.shm_league(interaction.guild_id)
    if bot.players is None or not slug:
        await reply(interaction, NO_SHM_FOR_CARD)
        return
    if not text.strip() or text.strip() == "?":
        await reply(interaction, "Tape le nom du joueur après `/joueur`, puis choisis-le dans la liste.")
        return
    # Lire SHM peut prendre un moment (une minute la toute première fois) : « réfléchit… » tout de suite.
    await interaction.response.defer(thinking=True)
    try:
        found, matches = await bot.players.lookup(slug, text)
    except shm.ShmError as error:
        await interaction.edit_original_response(
            content=f"❌ Je n'arrive pas à lire SHM pour l'instant. {error}", allowed_mentions=NO_PINGS)
        return
    if found is None:
        typed = escape_markdown(player_directory.parse_choice(text)[1])
        if matches:
            names = ", ".join(escape_markdown(e.label()) for e in matches[:10])
            more = f" (et {len(matches) - 10} autres)" if len(matches) > 10 else ""
            content = (f"Plusieurs joueurs correspondent à « {typed} » : {names}{more}. "
                       "Écris un peu plus du nom et choisis-le dans la liste proposée.")
        else:
            content = f"Aucun joueur de la ligue ne correspond à « {typed} ». Vérifie l'orthographe du nom."
        await interaction.edit_original_response(content=content, allowed_mentions=NO_PINGS)
        return
    team_name = trade_card.FRENCH_NAMES.get(found.team) or found.team_name
    try:
        png = await asyncio.to_thread(player_card.render_png, found.line, found.team, found.team_name, found.code)
    except Exception:
        # Sans image, la fiche part quand même, en texte.
        log.exception("Fiche de joueur en image impossible, réponse en texte")
        await interaction.edit_original_response(content=player_card.text_answer(found.line, team_name),
                                                 allowed_mentions=NO_PINGS)
        return
    name = re.sub(r"[^a-z0-9]+", "-", normalize(found.line.name)).strip("-") or "joueur"
    await interaction.edit_original_response(
        content=f"🏒 **{escape_markdown(found.line.name)}** · {escape_markdown(team_name)}",
        attachments=[discord.File(io.BytesIO(png), filename=f"fiche-{name}.png")], allowed_mentions=NO_PINGS)


class ConfigError(Exception):
    """Un réglage manquant ou invalide. Le message s'affiche tel quel au démarrage."""


def resolve_paths(env: dict) -> tuple[Path, Path]:
    """Où ranger la base du draft et ses sauvegardes.

    Sur un PC, tout reste à côté du bot. Sur Railway, tout va dans le volume
    (RAILWAY_VOLUME_MOUNT_PATH), le seul disque qui survit à un redéploiement.
    """
    on_railway = bool(env.get("RAILWAY_ENVIRONMENT") or env.get("RAILWAY_ENVIRONMENT_NAME"))
    data_dir = env.get("DATA_DIR") or env.get("RAILWAY_VOLUME_MOUNT_PATH")
    if on_railway and not env.get("RAILWAY_VOLUME_MOUNT_PATH") and not env.get("DB_PATH"):
        raise ConfigError("Aucun volume Railway n'est attaché : le draft serait effacé à chaque redéploiement. "
                          "Ajoute un volume monté sur /data au service, puis redéploie.")
    if env.get("DB_PATH"):
        db_path = Path(env["DB_PATH"])
    else:
        db_path = Path(data_dir) / "draft.db" if data_dir else Path("draft.db")
    backup_dir = Path(env.get("BACKUP_DIR") or db_path.resolve().parent / "sauvegardes")
    return db_path, backup_dir


def warn_old_guild_ids(env: dict) -> None:
    """GUILD_IDS ne sert plus : le bot marche sur tout serveur où il est invité."""
    if (env.get("GUILD_IDS") or env.get("GUILD_ID") or "").strip():
        log.info("GUILD_IDS n'est plus nécessaire : le bot marche sur tous les serveurs où il est invité.")


def open_store(db_path: Path, wait_seconds: int = 60) -> Store:
    """Ouvre la base. Pendant un redéploiement, attend que l'ancienne copie du bot s'arrête."""
    db_path.parent.mkdir(parents=True, exist_ok=True)
    deadline = time.monotonic() + wait_seconds
    while True:
        try:
            return Store(str(db_path), exclusive=True)
        except AlreadyRunning:
            if time.monotonic() >= deadline:
                raise ConfigError(f"Une autre copie du bot utilise déjà {db_path}. Arrête-la avant d'en lancer une autre.")
            log.warning("La base est utilisée par une autre copie du bot, nouvel essai dans 2 secondes.")
            time.sleep(2)


def check_library() -> None:
    """Le panneau admin a besoin des fenêtres avec menus et envoi de fichier (discord.py 2.7)."""
    if not all(hasattr(discord.ui, name) for name in ("Label", "FileUpload")):
        raise ConfigError(f"discord.py {discord.__version__} est trop vieux pour cette version du bot. "
                          "Lance : pip install -U -r requirements.txt")


def shm_client_from_env(env: dict) -> shm.ShmClient | None:
    """Le compte SHM du bot, pour annoncer les transactions automatiquement. Facultatif."""
    username = (env.get("SHM_USERNAME") or "").strip()
    password = env.get("SHM_PASSWORD") or ""
    if not username and not password:
        log.info("Pas de compte SHM (SHM_USERNAME, SHM_PASSWORD) : transactions SHM automatiques désactivées.")
        return None
    if not username or not password:
        raise ConfigError("Il faut SHM_USERNAME et SHM_PASSWORD ensemble dans .env (le compte SHM du bot), "
                          "ou aucun des deux.")
    key = (env.get("SHM_BOT_KEY") or "").strip()
    if key and not all(33 <= ord(c) < 127 for c in key):
        raise ConfigError("SHM_BOT_KEY ne doit contenir que des lettres, des chiffres et des signes simples, "
                          "sans espace ni accent.")
    return shm.ShmClient(username, password, key=key)


def main() -> None:
    load_dotenv()
    logging.basicConfig(level=logging.INFO)
    try:
        check_library()
        token = os.environ.get("DISCORD_TOKEN", "").strip()
        if not token:
            raise ConfigError("DISCORD_TOKEN est vide : colle le jeton du bot dans .env (ou dans les variables Railway).")
        warn_old_guild_ids(os.environ)
        db_path, backup_dir = resolve_paths(os.environ)
        log.info("Base du draft : %s · sauvegardes : %s", db_path.resolve(), backup_dir)
        shm_client = shm_client_from_env(os.environ)
        store = open_store(db_path)
    except ConfigError as error:
        log.error("%s", error)
        raise SystemExit(1)
    DraftBot(store, backup_dir, shm_client, support_url=os.environ.get("SUPPORT_URL", "")).run(token)


if __name__ == "__main__":
    main()
