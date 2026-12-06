"""Scénarios complets des commandes, boutons et fenêtres, avec de faux objets Discord."""

import asyncio
import logging
import itertools
from dataclasses import replace

import discord
import pytest

import draft_bot.bot as bot_module
from draft_bot import formatting as fmt
from draft_bot.bot import (AdminPanel, ChannelsModal, DelayModal, DraftBot, ExtraChannelsModal, OrderModal,
                           PickButtonView, PlayerMenu, PlayersModal, SearchModal, TradeModal)
from draft_bot.storage import Store

ids = itertools.count(1000)


class FakeMessage:
    def __init__(self, channel, content, view=None, file=None):
        self.id = next(ids)
        self.channel = channel
        self.content = content
        self.view = view
        self.file = file
        self.pinned = False

    async def pin(self):
        if not self.channel.can_pin:
            raise discord.Forbidden(FakeHTTPResponse(), "épingler refusé")
        self.pinned = True


class FakeHTTPResponse:
    status, reason = 404, "Not Found"


class FakePartial:
    def __init__(self, channel, message_id):
        self.channel, self.id = channel, message_id

    async def edit(self, **kwargs):
        if self.id not in self.channel.messages:
            raise discord.NotFound(FakeHTTPResponse(), "message effacé")
        message = self.channel.messages[self.id]
        if "content" in kwargs:
            message.content = kwargs["content"]
        if "view" in kwargs:
            message.view = kwargs["view"]

    async def delete(self):
        self.channel.messages.pop(self.id, None)


class FakePermissions:
    def __init__(self, allowed=True, manage_guild=False, attach_files=False):
        self.view_channel = self.send_messages = self.read_message_history = allowed
        self.manage_guild = manage_guild
        self.attach_files = attach_files


class FakeChannel:
    def __init__(self, name, bot_allowed=True):
        self.id = next(ids)
        self.name = name
        self.mention = f"#{name}"
        self.messages = {}
        self.bot_allowed = bot_allowed
        self.sent_mentions = []
        # Par défaut, le bot ne peut pas joindre de fichiers : les annonces partent en texte.
        self.attach_files = False
        self.refuse_files = False
        self.can_pin = True
        self.category = None
        self.position = self.id

    async def send(self, content, **kwargs):
        if kwargs.get("file") is not None and self.refuse_files:
            raise discord.HTTPException(FakeHTTPResponse(), "fichier refusé")
        self.sent_mentions.append(kwargs.get("allowed_mentions"))
        message = FakeMessage(self, content, kwargs.get("view"), kwargs.get("file"))
        self.messages[message.id] = message
        return message

    def get_partial_message(self, message_id):
        return FakePartial(self, message_id)

    def permissions_for(self, member):
        return FakePermissions(self.bot_allowed, attach_files=self.attach_files)

    def texts(self):
        return [m.content for m in self.messages.values()]

    def mentions(self):
        return list(self.sent_mentions)

    def with_button(self):
        return [m for m in self.messages.values() if isinstance(m.view, PickButtonView)]


class FakeRole:
    def __init__(self, name):
        self.id = next(ids)
        self.name = name
        self.mention = f"<@&{self.id}>"


class FakeGuild:
    def __init__(self, roles, channels):
        self.id = next(ids)
        self.roles = roles
        self.channels = {c.id: c for c in channels}
        self.me = object()

    def get_channel(self, channel_id):
        return self.channels.get(channel_id)

    @property
    def text_channels(self):
        return list(self.channels.values())

    def get_role(self, role_id):
        return next((r for r in self.roles if r.id == role_id), None)

    def get_member(self, user_id):
        return None


class FakeMember:
    def __init__(self, guild, roles, admin=False):
        self.id = next(ids)
        self.guild = guild
        self.roles = roles
        self.guild_permissions = FakePermissions(manage_guild=admin)


class FakeAttachment:
    def __init__(self, text, size=None):
        self.data = text.encode("utf-8")
        self.size = len(self.data) if size is None else size

    async def read(self):
        return self.data


class FakeResponse:
    def __init__(self, interaction):
        self.interaction = interaction
        self.done = False
        self.modal = None

    def is_done(self):
        return self.done

    async def send_message(self, content, **kwargs):
        self.done = True
        self.interaction.sent.append((content, kwargs.get("view")))

    async def edit_message(self, content, **kwargs):
        self.done = True
        self.interaction.sent.append((content, kwargs.get("view")))

    async def send_modal(self, modal):
        self.done = True
        self.modal = modal

    async def defer(self, **kwargs):
        self.done = True
        self.deferred = kwargs


class FakeFollowup:
    def __init__(self, interaction):
        self.interaction = interaction

    async def send(self, content, **kwargs):
        self.interaction.sent.append((content, kwargs.get("view")))


class FakeInteraction:
    def __init__(self, guild, user):
        self.guild = guild
        self.guild_id = guild.id
        self.user = user
        self.sent = []
        self.edits = []
        self.edit_kwargs = []
        self.response = FakeResponse(self)
        self.followup = FakeFollowup(self)
        self.deleted = False

    async def edit_original_response(self, **kwargs):
        self.edit_kwargs.append(kwargs)
        self.edits.append(kwargs.get("content"))
        self.sent.append((kwargs.get("content"), kwargs.get("view")))

    async def delete_original_response(self):
        self.deleted = True

    @property
    def last(self):
        return self.sent[-1][0]

    @property
    def view(self):
        return self.sent[-1][1]


@pytest.fixture(autouse=True)
def no_waiting(monkeypatch):
    monkeypatch.setattr(bot_module, "PICK_REPLY_SECONDS", 0)


@pytest.fixture
def league():
    store = Store(":memory:")
    bot = DraftBot(store, backup_dir=None)
    bot.backup = lambda reason: None
    laval, granby = FakeRole("Laval"), FakeRole("Granby")
    liste, selections = FakeChannel("draft-liste"), FakeChannel("draft-selections")
    guild = FakeGuild([laval, granby], [liste, selections])
    store.approve_guild(guild.id, None)
    store.set_channels(guild.id, liste.id, selections.id)
    store.replace_players(guild.id, [("Patrick Roy", "Granby", "G"), ("Mario Lemieux", "Laval", "C"),
                                     ("Ray Bourque", "Montréal", "D")])
    store.set_order(guild.id, ["laval", "granby", "granby", "laval"])
    store.start_draft(guild.id)
    gm_laval, gm_granby = FakeMember(guild, [laval]), FakeMember(guild, [granby])
    return bot, store, guild, gm_laval, gm_granby, selections


@pytest.fixture
def empty_league():
    """Un serveur où rien n'est encore préparé, avec un admin."""
    store = Store(":memory:")
    bot = DraftBot(store, backup_dir=None)
    bot.backup = lambda reason: None
    laval, granby, admins = FakeRole("Laval"), FakeRole("Granby"), FakeRole("Admins")
    liste, selections = FakeChannel("draft-liste"), FakeChannel("draft-selections")
    guild = FakeGuild([laval, granby, admins], [liste, selections])
    store.approve_guild(guild.id, None)
    admin = FakeMember(guild, [], admin=True)
    return bot, store, guild, admin, liste, selections


def admin_of(guild):
    return FakeMember(guild, [], admin=True)


async def command(bot, name, interaction, *args):
    await bot.tree.get_command(name).callback(interaction, *args)
    return interaction


async def confirm(interaction):
    view = interaction.view
    assert view is not None, interaction.last
    await view.confirm.callback(interaction)
    return interaction


async def click(view, button, interaction):
    """Un clic sur un bouton, en passant par la même vérification que Discord."""
    if await view.interaction_check(interaction):
        await button.callback(interaction)
    return interaction


async def choose(interaction, player_name):
    """Choisit un joueur dans le menu reçu par ce membre."""
    menu = interaction.view
    assert isinstance(menu, PlayerMenu), interaction.last
    option = next(o for o in menu.menu.options if o.label == player_name)
    menu.menu._values = [option.value]
    await menu.chosen(interaction)
    return interaction


def fill(modal, **values):
    """Remplit les cases d'une fenêtre comme le ferait le membre."""
    for name, value in values.items():
        item = getattr(modal, name)
        if isinstance(value, str):
            item._value = value
        else:
            item._values = value
    return modal


async def open_panel(bot, guild, admin, draft=True):
    """Tape /admin. Le panneau s'ouvre sur le menu de la ligue ; avec draft=True, clique aussi sur « Draft »."""
    i = await command(bot, "admin", FakeInteraction(guild, admin))
    assert isinstance(i.view, AdminPanel)
    assert keys(i.view) == ["draft", "shm"] and "Panneau de la ligue" in i.last
    if draft:
        await click(i.view, button(i.view, "draft"), i)
    return i


def keys(panel):
    """Les boutons affichés dans le panneau, dans l'ordre."""
    return [item.key for item in panel.children]


def button(panel, key):
    found = panel.button(key)
    assert found is not None, f"bouton {key} absent : {keys(panel)}"
    return found


def run(coro):
    return asyncio.run(coro)


# Le bouton « Faire mon choix »

def test_gm_picks_with_the_button_menu_and_confirm(league):
    bot, store, guild, gm_laval, _, selections = league

    async def scenario():
        i = await click(PickButtonView(bot), PickButtonView(bot).pick, FakeInteraction(guild, gm_laval))
        assert "c'est ton tour" in i.last and "menu" in i.last
        assert [o.label for o in i.view.menu.options] == ["Patrick Roy", "Mario Lemieux", "Ray Bourque"]
        await choose(i, "Mario Lemieux")
        assert "Laval** repêche **Mario Lemieux" in i.last
        assert store.made_picks_count(guild.id) == 0  # rien avant la confirmation
        await confirm(i)
        return i
    i = run(scenario())
    assert i.deleted
    assert store.current_pick(guild.id).team == "Granby"
    announce = selections.texts()[-1]
    assert "**Laval** est fier de sélectionner **Mario Lemieux**" in announce
    assert "Au tour de **Granby**" in announce


def test_announcement_carries_the_button_and_only_the_latest_keeps_it(league):
    bot, store, guild, gm_laval, gm_granby, selections = league

    async def scenario():
        await confirm(await command(bot, "draft", FakeInteraction(guild, gm_laval), "Roy"))
        first = selections.with_button()
        await confirm(await command(bot, "draft", FakeInteraction(guild, gm_granby), "Lemieux"))
        return first
    first = run(scenario())
    assert len(first) == 1
    buttons = selections.with_button()
    assert len(buttons) == 1 and buttons[0].id != first[0].id
    assert store.button_message(guild.id) == buttons[0].id


def test_last_pick_has_no_button(league):
    bot, store, guild, gm_laval, _, selections = league
    store.set_order(guild.id, ["laval"])
    store.start_draft(guild.id)

    async def scenario():
        await confirm(await command(bot, "draft", FakeInteraction(guild, gm_laval), "Roy"))
    run(scenario())
    assert "Le draft est terminé" in selections.texts()[-1]
    assert selections.with_button() == []
    assert store.button_message(guild.id) is None


def test_button_refuses_other_team_and_hints_admins(league):
    bot, store, guild, _, gm_granby, _ = league
    view = PickButtonView(bot)
    i = run(click(view, view.pick, FakeInteraction(guild, gm_granby)))
    assert "pas ton tour" in i.last and i.view is None
    assert "Admin" not in i.last
    i = run(click(view, view.pick, FakeInteraction(guild, admin_of(guild))))
    assert "Choisir pour l'équipe au tour" in i.last


def test_button_before_setup_explains(empty_league):
    bot, store, guild, admin, _, _ = empty_league
    gm = FakeMember(guild, [guild.roles[0]])
    view = PickButtonView(bot)
    i = run(click(view, view.pick, FakeInteraction(guild, gm)))
    assert "/admin" in i.last


def test_many_players_open_a_search_window(league):
    bot, store, guild, gm_laval, _, _ = league
    rows = [(f"Joueur {n}", "Club", "AD") for n in range(30)] + [("Mario Lemieux", "Laval", "C")]
    store.replace_players(guild.id, rows)

    async def scenario():
        view = PickButtonView(bot)
        i = await click(view, view.pick, FakeInteraction(guild, gm_laval))
        modal = i.response.modal
        assert isinstance(modal, SearchModal)
        # Un seul joueur trouvé : directement la confirmation.
        one = FakeInteraction(guild, gm_laval)
        await fill(modal, query="lemi").on_submit(one)
        assert "repêche **Mario Lemieux" in one.last
        # Plusieurs : un menu pour choisir.
        several = FakeInteraction(guild, gm_laval)
        await fill(SearchModal(bot, False), query="joueur 1").on_submit(several)
        assert "11 joueurs correspondent" in several.last
        # Trop : les 25 premiers et un conseil.
        many = FakeInteraction(guild, gm_laval)
        await fill(SearchModal(bot, False), query="joueur").on_submit(many)
        assert "Plus de 25" in many.last and len(many.view.menu.options) == 25
        # Aucun.
        none = FakeInteraction(guild, gm_laval)
        await fill(SearchModal(bot, False), query="gretzky").on_submit(none)
        assert "Aucun joueur disponible" in none.last and none.view is None
        await confirm(one)
    run(scenario())
    assert store.last_made_pick(guild.id).number == 1


def test_menu_choice_after_turn_changed_is_refused(league):
    bot, store, guild, gm_laval, _, _ = league

    async def scenario():
        view = PickButtonView(bot)
        i = await click(view, view.pick, FakeInteraction(guild, gm_laval))
        # Un admin choisit pour Laval pendant que le DG regarde le menu.
        await confirm(await command(bot, "draft", FakeInteraction(guild, gm_laval), "Bourque"))
        await choose(i, "Patrick Roy")
        return i
    i = run(scenario())
    assert "plus ton tour" in i.last and i.view is None
    assert store.made_picks_count(guild.id) == 1


def test_button_is_permanent():
    async def scenario():
        view = PickButtonView(DraftBot(Store(":memory:"), backup_dir=None))
        assert view.timeout is None and view.is_persistent()
        assert view.pick.custom_id == bot_module.PICK_BUTTON_ID
    run(scenario())


def test_statut_shows_the_button_to_the_team_on_the_clock(league):
    bot, store, guild, gm_laval, gm_granby, _ = league
    i = run(command(bot, "statut", FakeInteraction(guild, gm_laval)))
    assert isinstance(i.view, PickButtonView)
    i = run(command(bot, "statut", FakeInteraction(guild, gm_granby)))
    assert i.view is None and "Ensuite" in i.last


# /draft, toujours là pour ceux qui préfèrent taper

def test_gm_on_the_clock_picks_after_confirming(league):
    bot, store, guild, gm_laval, _, selections = league

    async def scenario():
        i = await command(bot, "draft", FakeInteraction(guild, gm_laval), "Roy")
        assert "Laval** repêche **Patrick Roy" in i.last
        assert store.made_picks_count(guild.id) == 0
        await confirm(i)
        assert "✅" in i.last
        return i
    i = run(scenario())
    assert i.deleted
    assert store.current_pick(guild.id).team == "Granby"
    announce = selections.texts()[-1]
    assert "**Laval** est fier de sélectionner **Patrick Roy** (Granby · G) au **1er rang**" in announce
    assert "<@&" in announce


def test_announcement_uses_role_name(league):
    bot, store, guild, gm_laval, _, selections = league
    guild.roles[0].name = "Les Bruins de Boston"
    store.set_order(guild.id, ["les bruins de boston", "granby"])
    store.start_draft(guild.id)

    async def scenario():
        await confirm(await command(bot, "draft", FakeInteraction(guild, gm_laval), "Lemieux"))
    run(scenario())
    assert "**Les Bruins de Boston** sont fiers de sélectionner **Mario Lemieux**" in selections.texts()[-1]


def test_other_team_cannot_pick(league):
    bot, store, guild, _, gm_granby, _ = league
    i = run(command(bot, "draft", FakeInteraction(guild, gm_granby), "Roy"))
    assert "pas ton tour" in i.last
    assert i.view is None


def test_cancel_button_changes_nothing(league):
    bot, store, guild, gm_laval, _, _ = league

    async def scenario():
        i = await command(bot, "draft", FakeInteraction(guild, gm_laval), "Roy")
        await i.view.cancel.callback(i)
        return i
    i = run(scenario())
    assert "Rien n'a été changé" in i.last
    assert store.made_picks_count(guild.id) == 0


def test_two_pending_confirmations_cannot_both_pick(league):
    bot, store, guild, gm_laval, _, _ = league

    async def scenario():
        first = await command(bot, "draft", FakeInteraction(guild, gm_laval), "Roy")
        view = PickButtonView(bot)
        second = await click(view, view.pick, FakeInteraction(guild, gm_laval))
        await choose(second, "Mario Lemieux")
        await asyncio.gather(confirm(first), confirm(second))
        return first, second
    first, second = run(scenario())
    assert store.made_picks_count(guild.id) == 1
    assert "Rien n'a été enregistré" in second.last


def test_same_player_cannot_be_drafted_twice(league):
    bot, store, guild, gm_laval, gm_granby, _ = league

    async def scenario():
        await confirm(await command(bot, "draft", FakeInteraction(guild, gm_laval), "Roy"))
        return await command(bot, "draft", FakeInteraction(guild, gm_granby), "Roy")
    i = run(scenario())
    assert "Aucun joueur disponible" in i.last


def test_role_removed_before_confirm_is_refused(league):
    bot, store, guild, gm_laval, _, _ = league

    async def scenario():
        i = await command(bot, "draft", FakeInteraction(guild, gm_laval), "Roy")
        gm_laval.roles = []
        await confirm(i)
        return i
    i = run(scenario())
    assert "plus ton tour" in i.last
    assert store.made_picks_count(guild.id) == 0


def test_list_shrinks_after_each_pick(league):
    bot, store, guild, gm_laval, _, _ = league
    liste = guild.get_channel(store.get_channels(guild.id)[0])

    async def scenario():
        await bot.refresh_list(guild.id, liste, repost=True)
        assert "Patrick Roy" in liste.texts()[0]
        await confirm(await command(bot, "draft", FakeInteraction(guild, gm_laval), "Roy"))
    run(scenario())
    assert len(liste.messages) == 1
    assert "Patrick Roy" not in liste.texts()[0]
    assert "Joueurs disponibles : 2" in liste.texts()[0]


def test_time_up_alert_pings_admin_role_once_and_points_to_the_panel(league):
    bot, store, guild, _, _, selections = league
    admins = FakeRole("Admins")
    guild.roles.append(admins)
    store.set_timer(guild.id, 60, admins.id)
    store.start_clock(guild.id, now=0)
    bot.get_guild = lambda guild_id: guild if guild_id == guild.id else None

    async def scenario():
        await bot.check_timers.coro(bot)
        await bot.check_timers.coro(bot)
    run(scenario())
    alerts = [t for t in selections.texts() if "Temps écoulé" in t]
    assert len(alerts) == 1 and admins.mention in alerts[0]
    assert "/admin" in alerts[0] and "forcedraft" not in alerts[0]


# Les commandes

def test_only_six_simple_commands():
    bot = DraftBot(Store(":memory:"), backup_dir=None)
    assert sorted(c.name for c in bot.tree.get_commands()) == ["admin", "aide", "draft", "joueur", "roue", "statut"]


def test_only_admin_command_is_restricted_and_rechecked():
    bot = DraftBot(Store(":memory:"), backup_dir=None)
    for command in bot.tree.get_commands():
        if command.name == "admin":
            assert command.default_permissions.manage_guild
            assert command.checks
        else:
            assert command.default_permissions is None, command.name


def test_help_is_short_and_admins_see_more(league):
    bot, store, guild, gm_laval, _, _ = league
    gm = run(command(bot, "aide", FakeInteraction(guild, gm_laval))).last
    admin = run(command(bot, "aide", FakeInteraction(guild, admin_of(guild)))).last
    assert "Faire mon choix" in gm and "/admin" not in gm
    assert "/admin" in admin


def no_wheel_wait(monkeypatch):
    monkeypatch.setattr(bot_module, "WHEEL_SUSPENSE", 0)
    monkeypatch.setattr(bot_module, "WHEEL_SUSPENSE_AFTER_GIF", 0)
    monkeypatch.setattr(bot_module.wheel, "spin_seconds", lambda: 0)


def test_wheel_is_public_and_logged(league, monkeypatch):
    bot, store, guild, gm_laval, _, _ = league
    no_wheel_wait(monkeypatch)
    i = run(command(bot, "roue", FakeInteraction(guild, gm_laval), "ott, stl", "gambrell"))
    assert i.response.deferred.get("ephemeral") is not True  # tout le monde voit la roue
    spinning, result = i.sent[-2][0], i.sent[-1][0]
    assert "La roue tourne" in spinning and "gambrell" in spinning
    winner = result.split("→ **")[1].split("**")[0]
    assert result.startswith("🎡 **gambrell** → ") and winner in ("ott", "stl")
    entry = store.log_entries(guild.id)[-1]
    assert entry[2] == "roue" and entry[3] == f"gambrell : ott, stl → {winner}"


def test_wheel_shows_the_animated_wheel_that_stops_on_the_winner(league, monkeypatch):
    from PIL import Image
    bot, store, guild, gm_laval, _, _ = league
    no_wheel_wait(monkeypatch)
    drawn = []
    real = bot_module.wheel.render_gif
    monkeypatch.setattr(bot_module.wheel, "render_gif", lambda options, index: drawn.append((options, index))
                        or real(options, index))
    i = run(command(bot, "roue", FakeInteraction(guild, gm_laval), "ott, stl, mtl", None))
    winner = i.last.split("→ **")[1].split("**")[0]
    options, index = drawn[0]
    assert options[index] == winner  # l'image montre le gagnant déjà tiré et noté au journal
    files = i.edit_kwargs[0]["attachments"]
    assert len(files) == 1 and files[0].filename == "roue.gif"
    gif = Image.open(files[0].fp)
    assert gif.format == "GIF" and gif.n_frames > 30 and "loop" not in gif.info  # tourne une seule fois
    assert "attachments" not in i.edit_kwargs[-1]  # le résultat garde l'image


def test_wheel_still_works_in_text_if_the_image_fails(league, monkeypatch):
    bot, store, guild, gm_laval, _, _ = league
    no_wheel_wait(monkeypatch)

    def broken(options, index):
        raise OSError("police introuvable")
    monkeypatch.setattr(bot_module.wheel, "render_gif", broken)
    i = run(command(bot, "roue", FakeInteraction(guild, gm_laval), "ott, stl", None))
    assert i.edit_kwargs[0]["attachments"] == [] and "→ **" in i.last


def test_wheel_rejects_bad_options(league):
    bot, store, guild, gm_laval, _, _ = league
    i = run(command(bot, "roue", FakeInteraction(guild, gm_laval), "ott", None))
    assert "au moins deux options" in i.last
    assert not [e for e in store.log_entries(guild.id) if e[2] == "roue"]


# Le panneau /admin

def test_admin_opens_on_the_league_menu_not_only_the_draft(league):
    bot, store, guild, _, _, _ = league
    admin = admin_of(guild)
    description = next(c for c in bot.tree.get_commands() if c.name == "admin").description
    assert "ligue" in description and "SHM" in description

    async def scenario():
        panel_i = await open_panel(bot, guild, admin, draft=False)
        panel = panel_i.view
        menu = panel_i.last
        draft = await click(panel, button(panel, "draft"), FakeInteraction(guild, admin))
        assert keys(panel) == ["choisir", "annuler", "options", "menu"]
        await click(panel, button(panel, "options"), FakeInteraction(guild, admin))
        await click(panel, button(panel, "retour"), FakeInteraction(guild, admin))
        assert keys(panel) == ["choisir", "annuler", "options", "menu"]  # « Retour » revient au draft
        back = await click(panel, button(panel, "menu"), FakeInteraction(guild, admin))
        return menu, draft.last, back.last, keys(panel)
    menu, draft, back, menu_keys = run(scenario())
    assert "Panneau de la ligue" in menu and "Draft** : en cours (0 choix faits sur 4)" in menu
    assert "rachats, ballottages" in menu and "État : pas activées" in menu
    assert "draft est en cours" in draft and back == menu
    # Plus de bouton « Annoncer une transaction » : les annonces SHM automatiques s'en occupent.
    assert menu_keys == ["draft", "shm"]
    assert "capture" not in menu and "Annoncer une transaction" not in menu


def test_menu_shows_where_the_draft_is_at(empty_league):
    bot, store, guild, admin, liste, selections = empty_league

    def menu():
        return run(open_panel(bot, guild, admin, draft=False)).last

    assert "Draft** : à préparer (étape 1 sur 4)" in menu()
    store.set_channels(guild.id, liste.id, selections.id)
    assert "Draft** : à préparer (étape 2 sur 4)" in menu()
    store.replace_players(guild.id, [("Patrick Roy", "Granby", "G")])
    store.set_order(guild.id, ["laval"])
    assert "Draft** : prêt à lancer" in menu()
    store.start_draft(guild.id)
    store.make_pick(guild.id, 1, store.available_players(guild.id)[0].id)
    assert "Draft** : terminé" in menu()


def test_admin_on_the_menu_stays_there_after_a_change(league):
    """Après une action, le panneau de l'admin quitte les options pour l'écran du draft,
    mais celui qui est sur le menu de la ligue y reste."""
    bot, store, guild, gm_laval, _, _ = league
    admin = admin_of(guild)

    async def scenario():
        on_menu_i = await open_panel(bot, guild, admin, draft=False)
        await confirm(await command(bot, "draft", FakeInteraction(guild, gm_laval), "Roy"))
        await bot.refresh_panels(guild, actor_id=admin.id)
        return on_menu_i
    on_menu_i = run(scenario())
    assert keys(on_menu_i.view) == ["draft", "shm"]
    assert "en cours (1 choix faits sur 4)" in on_menu_i.edits[-1]


def test_help_explains_the_league_panel_to_admins(league):
    bot, store, guild, _, _, _ = league
    admin = run(command(bot, "aide", FakeInteraction(guild, admin_of(guild)))).last
    assert "panneau de la ligue" in admin
    for name in ("**Draft**", "**Annonces SHM auto**"):
        assert name in admin
    assert "Annoncer une transaction" not in admin and "capture" not in admin


def test_full_setup_from_the_panel_one_button_at_a_time(empty_league):
    bot, store, guild, admin, liste, selections = empty_league
    laval, granby, admins = guild.roles
    gm_laval = FakeMember(guild, [laval])

    async def scenario():
        panel_i = await open_panel(bot, guild, admin)
        panel = panel_i.view
        assert "étape 1 sur 4" in panel_i.last and "Choisir les salons" in panel_i.last
        assert keys(panel) == ["salons", "options", "menu"]

        # Étape 1 : salons
        i = await click(panel, button(panel, "salons"), FakeInteraction(guild, admin))
        modal = i.response.modal
        assert isinstance(modal, ChannelsModal)
        done = FakeInteraction(guild, admin)
        await fill(modal, list_channel=[liste], picks_channel=[selections]).on_submit(done)
        assert "Liste des joueurs : #draft-liste" in done.last and "Importer les joueurs" in done.last
        # le panneau s'est mis à jour tout seul : un seul bouton, celui de l'étape suivante
        assert "étape 2 sur 4" in panel_i.edits[-1] and keys(panel) == ["joueurs", "options", "menu"]

        # Étape 2 : joueurs
        i = await click(panel, button(panel, "joueurs"), FakeInteraction(guild, admin))
        assert isinstance(i.response.modal, PlayersModal)
        done = FakeInteraction(guild, admin)
        await fill(i.response.modal, file=[FakeAttachment("Nom;Équipe;Position\nPatrick Roy;Granby;G\n"
                                                          "Mario Lemieux;Laval;C\n")]).on_submit(done)
        assert "Importer **2 joueurs**" in done.last
        await confirm(done)
        assert "✅ 2 joueurs publiés" in done.last and "Définir l'ordre du draft" in done.last
        assert "Patrick Roy" in liste.texts()[0]
        assert "étape 3 sur 4" in panel_i.edits[-1] and keys(panel) == ["ordre", "options", "menu"]

        # Étape 3 : ordre. Le draft ne commence pas encore.
        i = await click(panel, button(panel, "ordre"), FakeInteraction(guild, admin))
        done = FakeInteraction(guild, admin)
        await fill(i.response.modal, teams="Laval\nGranby", rounds="2", snake=["oui"]).on_submit(done)
        assert "**4 choix**" in done.last
        await confirm(done)
        assert "2 équipes par ronde" in done.last and "Lancer le draft" in done.last
        assert [p.team for p in store.upcoming_picks(guild.id, 10)] == ["Laval", "Granby", "Granby", "Laval"]
        assert not any("Le draft commence" in t for t in selections.texts())
        assert selections.with_button() == []
        assert "Tout est prêt" in panel_i.edits[-1] and keys(panel) == ["lancer", "options", "menu"]

        # Avant le lancement, personne ne peut choisir.
        early = await command(bot, "draft", FakeInteraction(guild, gm_laval), "Roy")
        assert "pas encore commencé" in early.last and early.view is None
        statut = await command(bot, "statut", FakeInteraction(guild, gm_laval))
        assert "pas encore commencé" in statut.last

        # Le délai, facultatif, se règle dans « Plus d'options » avant le lancement.
        await click(panel, button(panel, "options"), FakeInteraction(guild, admin))
        i = await click(panel, button(panel, "delai"), FakeInteraction(guild, admin))
        done = FakeInteraction(guild, admin)
        await fill(i.response.modal, delay="8h", admin_role=[admins]).on_submit(done)
        assert "Délai de **8 h**" in done.last and admins.mention in done.last
        assert store.timer(guild.id) == (8 * 3600, admins.id)
        assert selections.texts() == []  # rien d'annoncé avant le lancement
        assert keys(panel) == ["lancer", "options", "menu"]  # retour à l'écran principal
        assert "8 h par choix" in panel_i.edits[-1]

        # Étape 4 : lancer
        launch = await click(panel, button(panel, "lancer"), FakeInteraction(guild, admin))
        assert "Lancer le draft maintenant" in launch.last and "Laval" in launch.last
        await confirm(launch)
        assert "✅ Le draft est lancé" in launch.last
        assert "Le draft commence" in selections.texts()[-1] and laval.mention in selections.texts()[-1]
        assert len(selections.with_button()) == 1
        assert store.deadline(guild.id) is not None
        assert keys(panel) == ["choisir", "annuler", "options", "menu"]
        assert "Le draft est en cours" in panel_i.edits[-1]
        return panel_i
    run(scenario())
    assert [e[2] for e in store.log_entries(guild.id)] == ["salons", "liste", "ordre", "délai", "lancement"]


def test_launch_twice_announces_once(league):
    bot, store, guild, _, _, selections = league
    store.set_order(guild.id, ["laval", "granby"])
    admin = admin_of(guild)

    async def scenario():
        panel = (await open_panel(bot, guild, admin)).view
        first = await click(panel, button(panel, "lancer"), FakeInteraction(guild, admin))
        second = await click(panel, button(panel, "lancer"), FakeInteraction(guild, admin))
        await confirm(first)
        await confirm(second)
        late = FakeInteraction(guild, admin)
        await bot_module.launch_draft(bot, late)
        return second, late
    second, late = run(scenario())
    assert sum("Le draft commence" in t for t in selections.texts()) == 1
    assert "déjà lancé" in second.last and "déjà lancé" in late.last
    assert [e[2] for e in store.log_entries(guild.id)].count("lancement") == 1


def test_launch_needs_channels(league):
    bot, store, guild, _, _, selections = league
    store.set_order(guild.id, ["laval", "granby"])
    guild.channels.pop(selections.id)  # le salon des annonces a été effacé

    async def scenario():
        i = FakeInteraction(guild, admin_of(guild))
        await bot_module.launch_draft(bot, i)
        panel = (await open_panel(bot, guild, admin_of(guild))).view
        return i, panel
    i, panel = run(scenario())
    assert "pas encore prêt" in i.last and "Choisir les salons" in i.last and i.view is None
    assert not store.is_started(guild.id)
    assert keys(panel) == ["salons", "options", "menu"]


def test_new_order_during_draft_waits_for_a_new_launch(league):
    bot, store, guild, gm_laval, _, selections = league
    admin = admin_of(guild)

    async def scenario():
        await confirm(await command(bot, "draft", FakeInteraction(guild, gm_laval), "Roy"))
        assert len(selections.with_button()) == 1
        i = FakeInteraction(guild, admin)
        await fill(OrderModal(bot), teams="Granby\nLaval", rounds="1", snake=["non"]).on_submit(i)
        assert "1 choix déjà faits seront effacés" in i.last
        await confirm(i)
        refused = await command(bot, "draft", FakeInteraction(guild, gm_laval), "Lemieux")
        panel = (await open_panel(bot, guild, admin)).view
        return refused, panel
    refused, panel = run(scenario())
    assert selections.with_button() == []  # l'ancien bouton « Faire mon choix » est retiré
    assert "pas encore commencé" in refused.last
    assert store.made_picks_count(guild.id) == 0
    assert keys(panel) == ["lancer", "options", "menu"]


def test_channels_must_differ_and_bot_must_have_access(empty_league):
    bot, store, guild, admin, liste, selections = empty_league
    hidden = FakeChannel("cache", bot_allowed=False)
    guild.channels[hidden.id] = hidden

    async def scenario():
        same = FakeInteraction(guild, admin)
        await fill(ChannelsModal(bot, None), list_channel=[liste], picks_channel=[liste]).on_submit(same)
        blocked = FakeInteraction(guild, admin)
        await fill(ChannelsModal(bot, None), list_channel=[liste], picks_channel=[hidden]).on_submit(blocked)
        return same, blocked
    same, blocked = run(scenario())
    assert "deux salons différents" in same.last
    assert "🔒" in blocked.last and "#cache" in blocked.last
    assert store.get_channels(guild.id) is None


def test_players_need_channels_first(empty_league):
    bot, store, guild, admin, _, _ = empty_league

    async def scenario():
        panel = (await open_panel(bot, guild, admin)).view
        assert panel.button("joueurs") is None  # pas affiché avant les salons
        await click(panel, button(panel, "options"), FakeInteraction(guild, admin))
        return await click(panel, button(panel, "joueurs"), FakeInteraction(guild, admin))
    i = run(scenario())
    assert i.response.modal is None and "Choisis d'abord les salons" in i.last


def test_more_options_keeps_every_feature_and_back_returns(league):
    bot, store, guild, _, _, _ = league
    admin = admin_of(guild)

    async def scenario():
        panel_i = await open_panel(bot, guild, admin)
        panel = panel_i.view
        more = await click(panel, button(panel, "options"), FakeInteraction(guild, admin))
        assert keys(panel) == ["salons", "joueurs", "ordre", "delai", "echange", "journal", "retour"]
        assert "Plus d'options" in more.last and "#draft-liste" in more.last and "4 choix" in more.last
        modals = {}
        for key, modal in (("joueurs", PlayersModal), ("ordre", OrderModal),
                           ("delai", DelayModal), ("echange", TradeModal)):
            i = await click(panel, button(panel, key), FakeInteraction(guild, admin))
            assert isinstance(i.response.modal, modal), key
            modals[key] = i.response.modal
        # « Changer les salons » ouvre l'écran des salons : principaux, en plus, remplir automatiquement.
        salons = await click(panel, button(panel, "salons"), FakeInteraction(guild, admin))
        assert keys(panel) == ["principaux", "plus", "auto", "retour"] and "Salons du repêchage" in salons.last
        for key, modal in (("principaux", ChannelsModal), ("plus", ExtraChannelsModal)):
            i = await click(panel, button(panel, key), FakeInteraction(guild, admin))
            assert isinstance(i.response.modal, modal), key
            modals[key] = i.response.modal
        assert modals["principaux"].list_channel.default_values  # les salons actuels sont déjà choisis
        await click(panel, button(panel, "retour"), FakeInteraction(guild, admin))
        assert "journal" in keys(panel)
        back = await click(panel, button(panel, "retour"), FakeInteraction(guild, admin))
        assert keys(panel) == ["choisir", "annuler", "options", "menu"] and "en cours" in back.last
    run(scenario())


def test_other_admins_panel_stays_in_options(league):
    bot, store, guild, gm_laval, _, _ = league
    admin, other = admin_of(guild), admin_of(guild)

    async def scenario():
        mine = (await open_panel(bot, guild, admin)).view
        theirs_i = await open_panel(bot, guild, other)
        theirs = theirs_i.view
        await click(theirs, button(theirs, "options"), FakeInteraction(guild, other))
        await click(mine, button(mine, "options"), FakeInteraction(guild, admin))
        # Un GM fait son choix : les panneaux se mettent à jour sans changer d'écran.
        await confirm(await command(bot, "draft", FakeInteraction(guild, gm_laval), "Roy"))
        assert "retour" in keys(theirs) and "1 déjà faits" in theirs_i.edits[-1]
        # L'admin qui agit revient à l'écran principal ; l'autre reste dans ses options.
        assert mine.button("annuler") is None  # cet admin est encore dans ses options
        await click(mine, button(mine, "retour"), FakeInteraction(guild, admin))
        undo = await click(mine, button(mine, "annuler"), FakeInteraction(guild, admin))
        await confirm(undo)
        assert "retour" in keys(theirs) and "choisir" in keys(mine)
    run(scenario())


def test_bad_player_files_are_refused(league):
    bot, store, guild, _, _, _ = league
    admin = admin_of(guild)

    async def scenario():
        empty = FakeInteraction(guild, admin)
        await fill(PlayersModal(bot), file=[FakeAttachment("\n\n")]).on_submit(empty)
        huge = FakeInteraction(guild, admin)
        await fill(PlayersModal(bot), file=[FakeAttachment("a;b;c", size=50_000_000)]).on_submit(huge)
        return empty, huge
    empty, huge = run(scenario())
    assert "Aucun joueur trouvé" in empty.last and empty.view is None
    assert "trop gros" in huge.last
    assert store.player_count(guild.id) == 3


def test_reimport_warns_about_made_picks(league):
    bot, store, guild, gm_laval, _, _ = league

    async def scenario():
        await confirm(await command(bot, "draft", FakeInteraction(guild, gm_laval), "Roy"))
        i = FakeInteraction(guild, admin_of(guild))
        await fill(PlayersModal(bot), file=[FakeAttachment("Wayne Gretzky;Brantford;C")]).on_submit(i)
        return i
    assert "1 choix déjà faits seront effacés" in run(scenario()).last


def test_order_window_checks_rounds_and_missing_roles(league):
    bot, store, guild, _, _, _ = league
    admin = admin_of(guild)

    async def scenario():
        bad = FakeInteraction(guild, admin)
        await fill(OrderModal(bot), teams="Laval, Granby", rounds="beaucoup", snake=["non"]).on_submit(bad)
        nothing = FakeInteraction(guild, admin)
        await fill(OrderModal(bot), teams=" , \n", rounds="1", snake=["non"]).on_submit(nothing)
        typo = FakeInteraction(guild, admin)
        await fill(OrderModal(bot), teams="Lavall, Granby", rounds="", snake=["non"]).on_submit(typo)
        return bad, nothing, typo
    bad, nothing, typo = run(scenario())
    assert "entre 1 et 50" in bad.last and bad.view is None
    assert "Aucune équipe trouvée" in nothing.last
    assert "**2 choix**" in typo.last and "Lavall" in typo.last and "Vérifie l'orthographe" in typo.last


def test_full_order_with_traded_picks_in_one_round(league):
    bot, store, guild, _, _, _ = league

    async def scenario():
        i = FakeInteraction(guild, admin_of(guild))
        await fill(OrderModal(bot), teams="Laval\nGranby\nGranby\nGranby", rounds="1", snake=["non"]).on_submit(i)
        await confirm(i)
    run(scenario())
    assert [p.team for p in store.upcoming_picks(guild.id, 10)] == ["Laval", "Granby", "Granby", "Granby"]


def test_new_timer_is_announced_during_draft(league):
    bot, store, guild, _, _, selections = league

    async def scenario():
        i = FakeInteraction(guild, admin_of(guild))
        await fill(DelayModal(bot, 0, None), delay="8h", admin_role=[]).on_submit(i)
        return i
    i = run(scenario())
    assert "Nouveau délai : **8 h**" in selections.texts()[-1]
    assert "Temps limite" in selections.texts()[-1]
    assert "Annoncé dans" in i.last and "Aucun rôle choisi" in i.last


def test_bad_or_zero_delay(league):
    bot, store, guild, _, _, _ = league
    store.set_timer(guild.id, 3600, None)

    async def scenario():
        bad = FakeInteraction(guild, admin_of(guild))
        await fill(DelayModal(bot, 3600, None), delay="demain", admin_role=[]).on_submit(bad)
        zero = FakeInteraction(guild, admin_of(guild))
        await fill(DelayModal(bot, 3600, None), delay="0", admin_role=[]).on_submit(zero)
        return bad, zero
    bad, zero = run(scenario())
    assert "Délai non reconnu" in bad.last
    assert "Aucun délai" in zero.last and store.timer(guild.id)[0] == 0


def test_delay_window_shows_the_current_delay():
    async def scenario():
        modal = DelayModal(DraftBot(Store(":memory:"), backup_dir=None), 5400, None)
        assert modal.delay.default == "1h30" and fmt.parse_duration(modal.delay.default) == 5400
    run(scenario())


def test_trade_of_current_pick_pings_new_owner(league):
    bot, store, guild, _, _, selections = league
    granby = next(r for r in guild.roles if r.name == "Granby")

    async def scenario():
        i = FakeInteraction(guild, admin_of(guild))
        await fill(TradeModal(bot), number="#1", team=[granby]).on_submit(i)
        await confirm(i)
    run(scenario())
    public = selections.texts()[-1]
    assert "Échange" in public and granby.mention in public
    assert store.current_pick(guild.id).team == "Granby"
    assert len(selections.with_button()) == 1


def test_bad_trades_are_refused(league):
    bot, store, guild, _, _, _ = league
    laval, granby = guild.roles[:2]

    async def scenario():
        results = []
        for number, role in (("douze", granby), ("99", granby), ("1", laval)):
            i = FakeInteraction(guild, admin_of(guild))
            await fill(TradeModal(bot), number=number, team=[role]).on_submit(i)
            results.append(i)
        return results
    words, unknown, same = run(scenario())
    assert "Écris le numéro" in words.last
    assert "n'existe pas" in unknown.last
    assert "appartient déjà à **Laval**" in same.last
    assert store.current_pick(guild.id).team == "Laval"


def test_admin_picks_for_the_team_and_undoes_from_the_panel(league):
    bot, store, guild, _, _, selections = league
    admin = admin_of(guild)

    async def scenario():
        panel = (await open_panel(bot, guild, admin)).view
        i = await click(panel, button(panel, "choisir"), FakeInteraction(guild, admin))
        assert "pour **Laval**" in i.last
        await choose(i, "Ray Bourque")
        await confirm(i)
        assert "choix fait par un admin" in selections.texts()[-1]
        undo = await click(panel, button(panel, "annuler"), FakeInteraction(guild, admin))
        await confirm(undo)
        await click(panel, button(panel, "options"), FakeInteraction(guild, admin))
        journal = await click(panel, button(panel, "journal"), FakeInteraction(guild, admin))
        return journal
    journal = run(scenario())
    assert store.made_picks_count(guild.id) == 0
    assert [e[2] for e in store.log_entries(guild.id)] == ["choix admin", "annulation"]
    assert "retourne dans la liste" in selections.texts()[-1]
    assert len(selections.with_button()) == 1
    assert "2 actions" in journal.last


def test_panel_is_only_for_its_admin_and_rechecks_permission(league):
    bot, store, guild, gm_laval, _, _ = league
    admin = admin_of(guild)

    async def scenario():
        panel = (await open_panel(bot, guild, admin)).view
        stranger = await click(panel, button(panel, "annuler"), FakeInteraction(guild, admin_of(guild)))
        admin.guild_permissions.manage_guild = False  # la permission est retirée
        demoted = await click(panel, button(panel, "annuler"), FakeInteraction(guild, admin))
        return stranger, demoted
    stranger, demoted = run(scenario())
    assert stranger.sent == []
    assert "réservé aux admins" in demoted.last


def test_panel_warns_about_teams_without_role(league):
    bot, store, guild, _, _, _ = league
    store.set_order(guild.id, ["laval", "boston"])
    store.start_draft(guild.id)
    text = run(open_panel(bot, guild, admin_of(guild))).last
    assert "Aucun rôle Discord pour : Boston" in text


def test_panel_says_when_draft_is_over_and_last_pick_can_still_be_undone(league):
    bot, store, guild, gm_laval, _, _ = league
    store.set_order(guild.id, ["laval"])
    store.start_draft(guild.id)

    async def scenario():
        await confirm(await command(bot, "draft", FakeInteraction(guild, gm_laval), "Roy"))
        panel_i = await open_panel(bot, guild, admin_of(guild))
        panel = panel_i.view
        assert keys(panel) == ["annuler", "options", "menu"]
        await click(panel, button(panel, "options"), FakeInteraction(guild, panel_i.user))
        back = await click(panel, button(panel, "retour"), FakeInteraction(guild, panel_i.user))
        undo = await click(panel, button(panel, "annuler"), FakeInteraction(guild, panel_i.user))
        await confirm(undo)
        return panel_i, back
    panel_i, back = run(scenario())
    assert "Draft** : terminé" in panel_i.sent[0][0] and "draft est terminé" in panel_i.sent[1][0] and "draft est terminé" in back.last
    assert store.made_picks_count(guild.id) == 0 and "en cours" in panel_i.edits[-1]


def test_closed_panel_stops_being_refreshed(league):
    bot, store, guild, gm_laval, _, _ = league

    async def scenario():
        panel_i = await open_panel(bot, guild, admin_of(guild))
        await panel_i.view.on_timeout()
        await confirm(await command(bot, "draft", FakeInteraction(guild, gm_laval), "Roy"))
        return panel_i
    panel_i = run(scenario())
    assert "Panneau fermé" in panel_i.edits[-1]
    assert not bot.panels[guild.id]


def test_windows_respect_discord_limits():
    async def scenario():
        bot = DraftBot(Store(":memory:"), backup_dir=None)
        for modal in (SearchModal(bot, False), SearchModal(bot, True), ChannelsModal(bot, (1, 2)),
                      ChannelsModal(bot, None), PlayersModal(bot), OrderModal(bot), DelayModal(bot, 3600, 5),
                      DelayModal(bot, 0, None), TradeModal(bot), ExtraChannelsModal(bot, {}),
                      ExtraChannelsModal(bot, {"guide": 5}), ChannelsModal(bot, (1, 2), {"board": 3, "round1": 4})):
            data = modal.to_dict()
            assert len(data["title"]) <= 45 and len(data["components"]) <= 5
            for row in data["components"]:
                assert len(row["label"]) <= 45, row["label"]
                assert len(row.get("description") or "") <= 100, row["description"]
        for view in (*all_panel_screens(), PickButtonView(bot)):
            for row in view.to_components():
                assert len(row["components"]) <= 5
                assert all(len(c.get("label") or "") <= 80 for c in row["components"])
    run(scenario())


def all_panel_screens():
    """Le menu de la ligue, l'écran du draft à chaque étape, et ses options."""
    store = Store(":memory:")
    bot = DraftBot(store, backup_dir=None)
    liste, selections = FakeChannel("liste"), FakeChannel("selections")
    guild = FakeGuild([FakeRole("Laval")], [liste, selections])
    screens = []

    def snap(screen="draft"):
        panel = AdminPanel(bot, 1, guild.id)
        panel.screen = screen
        assert panel.build(guild)
        screens.append(panel)

    snap("menu")
    snap()
    store.set_channels(guild.id, liste.id, selections.id)
    snap()
    store.replace_players(guild.id, [("Patrick Roy", "Granby", "G")])
    snap()
    store.set_order(guild.id, ["laval"])
    snap()
    store.start_draft(guild.id)
    snap()
    store.make_pick(guild.id, 1, store.available_players(guild.id)[0].id)
    snap()
    snap("options")
    snap("salons")
    snap("menu")
    return screens


def test_every_panel_screen_shows_few_buttons():
    phases = [[item.key for item in panel.children] for panel in all_panel_screens()]
    assert phases == [
        ["draft", "shm"],
        ["salons", "options", "menu"], ["joueurs", "options", "menu"], ["ordre", "options", "menu"], ["lancer", "options", "menu"],
        ["choisir", "annuler", "options", "menu"], ["annuler", "options", "menu"],
        ["salons", "joueurs", "ordre", "delai", "echange", "journal", "retour"],
        ["principaux", "plus", "auto", "retour"],
        ["draft", "shm"],
    ]


# Démarrage et configuration

def test_paths_on_pc_stay_next_to_the_bot():
    from pathlib import Path
    from draft_bot.bot import resolve_paths
    db, backups = resolve_paths({})
    assert db == Path("draft.db")
    assert backups == Path("draft.db").resolve().parent / "sauvegardes"


def test_paths_on_railway_go_to_the_volume():
    from pathlib import Path
    from draft_bot.bot import resolve_paths
    env = {"RAILWAY_ENVIRONMENT": "production", "RAILWAY_VOLUME_MOUNT_PATH": "/data"}
    assert resolve_paths(env) == (Path("/data/draft.db"), Path("/data/sauvegardes"))


def test_railway_without_volume_refuses_to_start():
    from draft_bot.bot import ConfigError, resolve_paths
    with pytest.raises(ConfigError, match="volume"):
        resolve_paths({"RAILWAY_ENVIRONMENT": "production"})


def test_old_guild_ids_setting_is_harmless(caplog):
    from draft_bot.bot import warn_old_guild_ids
    with caplog.at_level("INFO", logger="draft_bot"):
        warn_old_guild_ids({})
        assert not caplog.records
        warn_old_guild_ids({"GUILD_IDS": "mon serveur"})  # même une valeur invalide ne bloque plus le démarrage
    assert "n'est plus nécessaire" in caplog.text


def test_second_copy_of_the_bot_cannot_open_the_same_database(tmp_path):
    from draft_bot.bot import ConfigError, open_store
    path = tmp_path / "draft.db"
    first = open_store(path)
    with pytest.raises(ConfigError, match="autre copie"):
        open_store(path, wait_seconds=0)
    first.set_channels(1, 10, 20)  # la première copie fonctionne toujours
    first.db.close()
    assert open_store(path, wait_seconds=0).get_channels(1) == (10, 20)


class SyncRecorder:
    """Remplace tree.sync : note ce qui serait publié, global (None) ou par serveur."""

    def __init__(self, tree, refuse=()):
        self.tree = tree
        self.published = {}
        self.calls = []
        self.refuse = dict(refuse)

    async def __call__(self, guild=None):
        key = guild.id if guild else None
        self.calls.append(key)
        if key in self.refuse:
            raise self.refuse[key](FakeHTTPResponse(), "refusé")
        self.published[key] = sorted(c.name for c in self.tree.get_commands(guild=guild))


class SyncGuild:
    def __init__(self, guild_id):
        self.id, self.name = guild_id, f"serveur {guild_id}"
        self.system_channel, self.text_channels, self.member_count, self.owner_id = None, [], 3, None
        self.me = FakeJoinMember(audit=False)

    async def leave(self):
        raise AssertionError("le bot ne doit jamais quitter un serveur tout seul")


def sync_bot(guilds=(), refuse=()):
    bot = DraftBot(Store(":memory:"), backup_dir=None)
    recorder = SyncRecorder(bot.tree, refuse)
    bot.tree.sync = recorder
    joined = [SyncGuild(g) for g in guilds]
    bot.__dict__["joined"] = joined
    return bot, recorder, joined


@pytest.fixture
def fake_guilds(monkeypatch):
    monkeypatch.setattr(DraftBot, "guilds", property(lambda self: self.__dict__["joined"]))


EXPECTED = ["admin", "aide", "draft", "joueur", "roue", "statut"]


def test_global_commands_are_emptied_but_still_answered():
    bot, recorder, _ = sync_bot()
    asyncio.run(bot.clear_global_commands())
    assert recorder.published[None] == []  # les anciennes commandes globales disparaissent chez Discord
    # Le bot garde ses commandes en mémoire pour répondre dans tous les serveurs.
    assert sorted(c.name for c in bot.tree.get_commands()) == EXPECTED


def test_global_cleanup_failure_does_not_lose_the_commands():
    bot, recorder, _ = sync_bot(refuse={None: discord.HTTPException})
    asyncio.run(bot.clear_global_commands())
    assert sorted(c.name for c in bot.tree.get_commands()) == EXPECTED


def test_every_server_gets_the_commands_at_startup(fake_guilds):
    bot, recorder, _ = sync_bot([111, 222, 333])
    asyncio.run(bot.on_ready())
    for guild_id in (111, 222, 333):
        # Discord remplace toute la liste du serveur : /salons, /forcedraft… disparaissent.
        assert recorder.published[guild_id] == EXPECTED
    assert None not in recorder.calls  # rien de global : pas de doublons
    assert bot.synced_guilds == {111, 222, 333}


def test_new_server_is_accepted_and_gets_the_commands(fake_guilds):
    bot, recorder, joined = sync_bot([111])
    asyncio.run(bot.on_ready())
    new = SyncGuild(999)
    joined.append(new)
    asyncio.run(bot.on_guild_join(new))  # SyncGuild.leave échouerait si le bot partait
    assert recorder.published[999] == EXPECTED
    assert recorder.calls.count(999) == 1


def test_reconnect_does_not_republish(fake_guilds):
    bot, recorder, _ = sync_bot([111, 222])
    asyncio.run(bot.on_ready())
    asyncio.run(bot.on_ready())  # Discord renvoie on_ready après une coupure
    assert recorder.calls == [111, 222]


def test_one_refusing_server_does_not_block_the_others(fake_guilds):
    bot, recorder, _ = sync_bot([111, 222, 333], refuse={222: discord.Forbidden})
    asyncio.run(bot.on_ready())
    assert recorder.published[111] == EXPECTED and recorder.published[333] == EXPECTED
    assert 222 not in recorder.published and bot.synced_guilds == {111, 333}
    # Au prochain on_ready (reconnexion), le serveur refusé est réessayé.
    recorder.refuse.clear()
    asyncio.run(bot.on_ready())
    assert recorder.published[222] == EXPECTED


def test_server_error_does_not_crash_startup(fake_guilds):
    bot, recorder, _ = sync_bot([111, 222], refuse={111: discord.HTTPException})
    asyncio.run(bot.on_ready())
    assert recorder.published[222] == EXPECTED


def test_removed_then_reinvited_server_gets_commands_again_and_keeps_its_draft(fake_guilds):
    bot, recorder, _ = sync_bot([111])
    bot.store.set_channels(111, 10, 20)
    asyncio.run(bot.on_ready())
    asyncio.run(bot.on_guild_remove(SyncGuild(111)))
    assert bot.tree.get_commands(guild=SyncGuild(111)) == []
    asyncio.run(bot.on_guild_join(SyncGuild(111)))
    assert recorder.calls.count(111) == 2 and recorder.published[111] == EXPECTED
    assert bot.store.get_channels(111) == (10, 20)  # le draft du serveur n'est pas effacé


def test_joins_during_startup_are_published_one_at_a_time(fake_guilds):
    bot, recorder, joined = sync_bot([111, 222])
    running, overlap = [0], [False]

    async def slow_sync(guild=None):
        running[0] += 1
        overlap[0] |= running[0] > 1
        await asyncio.sleep(0.01)
        running[0] -= 1
        await SyncRecorder.__call__(recorder, guild)
    bot.tree.sync = slow_sync

    async def scenario():
        new = SyncGuild(333)
        joined.append(new)
        await asyncio.gather(bot.on_ready(), bot.on_guild_join(new))
    asyncio.run(scenario())
    assert not overlap[0]
    assert all(recorder.published[g] == EXPECTED for g in (111, 222, 333))
    assert recorder.calls.count(333) == 1


def test_each_server_answers_its_own_commands(fake_guilds):
    """Une commande reçue d'un serveur est trouvée, qu'il ait déjà sa copie ou pas encore."""
    bot, recorder, _ = sync_bot([111])
    asyncio.run(bot.on_ready())
    for guild_id in ("111", "999"):  # 999 : serveur pas encore publié, la copie de secours répond
        command, _ = bot.tree._get_app_command_options({"name": "draft", "guild_id": guild_id})
        assert command.name == "draft"


def test_old_discord_library_gives_a_clear_message(monkeypatch):
    from draft_bot.bot import ConfigError, check_library
    check_library()
    monkeypatch.delattr(discord.ui, "FileUpload")
    with pytest.raises(ConfigError, match="pip install -U"):
        check_library()


def test_discord_finds_the_new_buttons_after_each_screen_change(league):
    """discord.py retrouve un clic par l'identifiant du bouton. Quand le panneau change de boutons,
    ceux qui ont disparu ne doivent plus répondre, et les nouveaux doivent répondre."""
    from discord.ui.view import ViewStore
    bot, store, guild, _, _, _ = league

    async def scenario():
        views = ViewStore(None)
        panel = AdminPanel(bot, 1, guild.id)
        panel.screen = "draft"
        panel.build(guild)
        views.add_view(panel, 42)  # comme à l'envoi du panneau
        main = set(views._views[42])
        panel.screen = "options"
        panel.build(guild)
        views.add_view(panel, 42)  # comme à chaque modification du panneau
        more = set(views._views[42])
        panel.stop()
        return main, more, {(2, item.custom_id) for item in panel.children}
    main, more, current = run(scenario())
    assert main == {(2, "admin:choisir"), (2, "admin:annuler"), (2, "admin:options"), (2, "admin:menu")}
    assert more == current and (2, "admin:choisir") not in more and (2, "admin:retour") in more


# Transactions SHM automatiques : le bot lit lui-même l'historique de la ligue sur SHM

from pathlib import Path

from draft_bot import moves, shm, transactions
from draft_bot.bot import ShmModal, SigningsView

SHM_PAGE = (Path(__file__).parent / "fixtures" / "shm_historique.html").read_text(encoding="utf-8")
SHM_WAIVERS = (Path(__file__).parent / "fixtures" / "shm_ballottage.html").read_text(encoding="utf-8")
SHM_HOME = (Path(__file__).parent / "fixtures" / "shm_accueil.html").read_text(encoding="utf-8")
SHM_ROSTER = (Path(__file__).parent / "fixtures" / "shm_effectifs.html").read_text(encoding="utf-8")
SHM_STANDINGS = (Path(__file__).parent / "fixtures" / "shm_classement.html").read_text(encoding="utf-8")
SHM_ROSTER_STATS = (Path(__file__).parent / "fixtures" / "shm_effectifs_stats.html").read_text(encoding="utf-8")
SHM_ROLES = ["Red Wings", "Rangers", "Hurricanes", "Blackhawks", "Islanders", "Sénateurs", "Sabres", "Stars",
             "Kings", "Predators", "Flyers", "Blues", "Golden Knights", "Oilers", "Canadiens", "Sharks", "Admins"]


class FakeShmClient:
    """Le site SHM vu par le bot : des pages qu'on peut changer pendant le test."""

    def __init__(self):
        self.pages = {1: shm.parse_history(SHM_PAGE)}
        self.waiver_page = shm.parse_waivers(SHM_WAIVERS)
        self.home = shm.parse_feed(SHM_HOME)
        self.standings_page = shm.parse_standings(SHM_STANDINGS)
        self.error = self.waivers_error = self.home_error = None
        self.requests = []
        self.other_requests = []
        # Les pages « Effectifs » avec la ligne de chaque joueur, par code d'équipe SHM.
        self.rosters = {}
        self.roster_requests = []
        self.roster_error = None

    async def history(self, slug, page=1):
        self.requests.append((slug, page))
        if self.error:
            raise shm.ShmError(self.error)
        return self.pages.get(page, shm.ShmPage([], {}, False))

    async def waivers(self, slug):
        self.other_requests.append((slug, "ballottage"))
        if self.error or self.waivers_error:
            raise shm.ShmError(self.error or self.waivers_error)
        return shm.WaiversPage(list(self.waiver_page.waivers), self.waiver_page.teams)

    async def feed(self, slug):
        self.other_requests.append((slug, "accueil"))
        if self.error or self.home_error:
            raise shm.ShmError(self.error or self.home_error)
        return list(self.home)

    async def standings(self, slug):
        self.other_requests.append((slug, "classement"))
        if self.error:
            raise shm.ShmError(self.error)
        return self.standings_page

    def set_points(self, team, points, games):
        """Une simulation : les points d'une équipe changent."""
        for _, rows in self.standings_page.groups:
            for i, row in enumerate(rows):
                if row.team == team:
                    rows[i] = shm.Standing(row.position, team, str(games), row.wins, row.losses, row.otl, str(points))

    async def farm(self, slug, code):
        self.other_requests.append((slug, f"effectifs {code}"))
        # Dans ce faux SHM, seul Montréal a un club-école connu : Laval (LAV).
        return ("LAV", "Laval Rocket") if code == "MTL" else None

    async def roster(self, slug, code):
        self.roster_requests.append((slug, code))
        if self.roster_error:
            raise self.roster_error
        return dict(self.rosters.get(code, {}))

    def add_home(self, team, action, text):
        """Une nouvelle ligne en haut des « Changements par équipe » ; la plus vieille disparaît."""
        self.home = [shm.FeedRow(team, action, text)] + self.home[:29]

    def waiver(self, name):
        return next(w for w in self.waiver_page.waivers if w.name == name)

    def end_waiver(self, name):
        self.waiver_page.waivers.remove(self.waiver(name))

    def add_trade(self, sides):
        """Une nouvelle transaction confirmée sur SHM : elle arrive en haut de la page."""
        page = self.pages[1]
        page.trades.insert(0, sides)


def new_trade(left, left_items, right, right_items):
    return [shm.ShmSide(left, [transactions.Item(t) for t in left_items]),
            shm.ShmSide(right, [transactions.Item(t) for t in right_items])]


@pytest.fixture
def shm_league():
    store = Store(":memory:")
    site = FakeShmClient()
    bot = DraftBot(store, backup_dir=None, shm_client=site)
    roles = [FakeRole(name) for name in SHM_ROLES]
    trades = FakeChannel("transactions")
    guild = FakeGuild(roles, [trades])
    store.approve_guild(guild.id, None)
    bot.get_guild = lambda guild_id: guild if guild_id == guild.id else None
    # Seul le créateur du bot branche SHM : ici, c'est lui qui configure.
    admin = admin_of(guild)
    bot.owner_ids = {admin.id}
    return bot, store, guild, admin, trades, {r.name: r for r in roles}, site


SAME = object()


async def setup_shm_from_panel(bot, guild, admin, channel, address, waivers=SAME, buyouts=SAME, standings=None):
    panel = (await open_panel(bot, guild, admin, draft=False)).view
    opened = await click(panel, button(panel, "shm"), FakeInteraction(guild, admin))
    modal = opened.response.modal
    assert isinstance(modal, ShmModal), opened.sent
    i = FakeInteraction(guild, admin)
    as_values = lambda c: [] if c is None else [channel if c is SAME else c]
    await fill(modal, address=address, channel=[channel], waivers=as_values(waivers), buyouts=as_values(buyouts),
               standings=as_values(standings)).on_submit(i)
    return i, panel


async def pick_signings(setup, channel, user=None):
    """Choisit ce salon (None : aucun) dans le menu des signatures, sous le message « C'est branché »."""
    view = setup.view
    assert isinstance(view, SigningsView), setup.last
    i = FakeInteraction(setup.guild, user or setup.user)
    view.menu._values = [] if channel is None else [channel]
    if await view.interaction_check(i):
        await view.chosen(i)
    return i


def test_shm_setup_keeps_old_trades_quiet_then_announces_new_ones(shm_league):
    bot, store, guild, admin, channel, roles, site = shm_league

    async def scenario():
        i, panel = await setup_shm_from_panel(bot, guild, admin, channel,
                                              "https://simulatedhockeymanager.ca/lnhs_2/trades/history")
        quiet = list(channel.texts())
        await bot.check_shm()
        nothing_new = list(channel.texts())
        site.add_trade(new_trade("MTL", ["Cole Caufield"], "EDM", ["Choix de 1re ronde 2027"]))
        site.add_trade(new_trade("STL", ["Jordan Kyrou"], "VGK", ["Jack Eichel"]))
        await bot.check_shm()
        await bot.check_shm()
        return i, quiet, nothing_new
    i, quiet, nothing_new = run(scenario())
    assert "C'est branché" in i.last and "lnhs_2" in i.last and "15 transactions déjà sur SHM" in i.last
    assert store.shm_league(guild.id) == "lnhs_2" and store.shm_channels(guild.id)["trades"] == channel.id
    assert quiet == [] and nothing_new == []
    posted = channel.texts()
    # Les deux nouvelles, une seule fois chacune, la plus ancienne en premier.
    assert posted == [
        f"🔁 **Transaction**\n➡️ {roles['Canadiens'].mention} reçoit : **Cole Caufield**\n"
        f"➡️ {roles['Oilers'].mention} reçoit : **Choix de 1re ronde 2027**",
        f"🔁 **Transaction**\n➡️ {roles['Blues'].mention} reçoit : **Jordan Kyrou**\n"
        f"➡️ {roles['Golden Knights'].mention} reçoit : **Jack Eichel**",
    ]
    assert [a for _, _, a, _ in store.log_entries(guild.id)].count("transaction SHM") == 2


FIALA = ("Kevin Fiala · AG/AD · 24 ans · 4 250 000 $ · 1 an\n"
         "POT FI SH PL ST CH PO HI SK EN PE FA LE SR OFF DEF OA\n"
         " 88 32 89 90 83 83 83 81 87 90 80 70 60 80  87  82 82")
SAMSONOV = ("Ilya Samsonov · G · 24 ans · 2 000 000 $ · 1 an\n"
            "POT FI GL BL ST PA AN AG SK EN PE FA LE SR OFF DEF OA\n"
            " 78 40 79 79 79 78 79 78 79 78 78 79 60 78  79  78 77")


def test_traded_players_are_announced_with_their_shm_line(shm_league):
    bot, store, guild, admin, channel, roles, site = shm_league
    site.rosters["MTL"] = shm.parse_roster(SHM_ROSTER_STATS)

    async def scenario():
        await setup_shm_from_panel(bot, guild, admin, channel, "lnhs_2")
        await bot.check_shm()
        quiet_reads = list(site.roster_requests)
        site.add_trade(new_trade("MTL", ["Kevin Fiala"], "EDM", ["Ilya Samsonov", "Choix de 1re ronde 2027"]))
        await bot.check_shm()
        reads = list(site.roster_requests)
        await bot.check_shm()
        return quiet_reads, reads
    quiet_reads, reads = run(scenario())
    # Rien à annoncer : aucune page « Effectifs » lue. Une transaction : les pages de ses deux équipes.
    assert quiet_reads == []
    assert reads == [("lnhs_2", "MTL"), ("lnhs_2", "EDM")] and site.roster_requests == reads
    assert channel.texts() == [
        f"🔁 **Transaction**\n➡️ {roles['Canadiens'].mention} reçoit :\n```\n{FIALA}\n```\n"
        f"➡️ {roles['Oilers'].mention} reçoit :\n```\n{SAMSONOV}\n\nChoix de 1re ronde 2027\n```"]


def test_trade_is_announced_without_lines_when_shm_rosters_fail(shm_league):
    bot, store, guild, admin, channel, roles, site = shm_league
    site.rosters["MTL"] = shm.parse_roster(SHM_ROSTER_STATS)

    async def scenario():
        await setup_shm_from_panel(bot, guild, admin, channel, "lnhs_2")
        site.roster_error = shm.ShmError("SHM ne répond pas.")
        site.add_trade(new_trade("MTL", ["Kevin Fiala"], "EDM", ["Evan Bouchard"]))
        await bot.check_shm()
        site.roster_error = RuntimeError("bogue imprévu")
        site.add_trade(new_trade("STL", ["Jordan Kyrou"], "VGK", ["Jack Eichel"]))
        await bot.check_shm()
    run(scenario())
    assert channel.texts() == [
        f"🔁 **Transaction**\n➡️ {roles['Canadiens'].mention} reçoit : **Kevin Fiala**\n"
        f"➡️ {roles['Oilers'].mention} reçoit : **Evan Bouchard**",
        f"🔁 **Transaction**\n➡️ {roles['Blues'].mention} reçoit : **Jordan Kyrou**\n"
        f"➡️ {roles['Golden Knights'].mention} reçoit : **Jack Eichel**",
    ]


def test_player_not_found_on_shm_is_announced_without_a_line(shm_league):
    bot, store, guild, admin, channel, roles, site = shm_league
    site.rosters["MTL"] = shm.parse_roster(SHM_ROSTER_STATS)

    async def scenario():
        await setup_shm_from_panel(bot, guild, admin, channel, "lnhs_2")
        site.add_trade(new_trade("MTL", ["Kevin Fiala", "Joueur Inconnu"], "EDM", ["Evan Bouchard"]))
        await bot.check_shm()
    run(scenario())
    assert channel.texts()[0] == (
        f"🔁 **Transaction**\n➡️ {roles['Canadiens'].mention} reçoit :\n```\n{FIALA}\n\nJoueur Inconnu\n```\n"
        f"➡️ {roles['Oilers'].mention} reçoit :\n```\nEvan Bouchard\n```")


def test_trade_is_announced_with_its_image_when_the_bot_can_attach_files(shm_league):
    bot, store, guild, admin, channel, roles, site = shm_league
    site.rosters["MTL"] = shm.parse_roster(SHM_ROSTER_STATS)
    channel.attach_files = True

    async def scenario():
        await setup_shm_from_panel(bot, guild, admin, channel, "lnhs_2")
        site.add_trade(new_trade("MTL", ["Kevin Fiala"], "EDM", ["Ilya Samsonov", "Choix de 1re ronde 2027"]))
        await bot.check_shm()
    run(scenario())
    message = list(channel.messages.values())[-1]
    # Le texte court mentionne les équipes ; les cotes sont dans l'image.
    assert message.content == (
        f"🔁 **Transaction**\n➡️ {roles['Canadiens'].mention} reçoit : **Kevin Fiala**\n"
        f"➡️ {roles['Oilers'].mention} reçoit : **Ilya Samsonov**, **Choix de 1re ronde 2027**")
    assert message.file is not None and message.file.filename == "transaction.png"
    assert message.file.fp.read(8) == b"\x89PNG\r\n\x1a\n"
    assert channel.mentions()[-1] is bot_module.PINGS


def test_trade_falls_back_to_text_blocks_when_the_image_fails(shm_league, monkeypatch, caplog):
    bot, store, guild, admin, channel, roles, site = shm_league
    site.rosters["MTL"] = shm.parse_roster(SHM_ROSTER_STATS)
    channel.attach_files = True

    def broken(*args):
        raise RuntimeError("bogue imprévu dans l'image")
    monkeypatch.setattr(bot_module.trade_card, "render_png", broken)

    async def scenario():
        await setup_shm_from_panel(bot, guild, admin, channel, "lnhs_2")
        site.add_trade(new_trade("MTL", ["Kevin Fiala"], "EDM", ["Choix de 1re ronde 2027"]))
        await bot.check_shm()
    with caplog.at_level(logging.ERROR):
        run(scenario())
    message = list(channel.messages.values())[-1]
    assert message.file is None
    assert message.content == (
        f"🔁 **Transaction**\n➡️ {roles['Canadiens'].mention} reçoit :\n```\n{FIALA}\n```\n"
        f"➡️ {roles['Oilers'].mention} reçoit :\n```\nChoix de 1re ronde 2027\n```")
    assert "Image de la transaction impossible" in caplog.text
    assert store.is_announced(guild.id, shm.shm_key(new_trade("MTL", ["Kevin Fiala"], "EDM",
                                                             ["Choix de 1re ronde 2027"])))


def test_trade_falls_back_to_text_when_discord_refuses_the_image(shm_league):
    bot, store, guild, admin, channel, roles, site = shm_league
    site.rosters["MTL"] = shm.parse_roster(SHM_ROSTER_STATS)
    channel.attach_files = True
    channel.refuse_files = True

    async def scenario():
        await setup_shm_from_panel(bot, guild, admin, channel, "lnhs_2")
        site.add_trade(new_trade("MTL", ["Kevin Fiala"], "EDM", ["Evan Bouchard"]))
        await bot.check_shm()
        # Une seule annonce, en texte : jamais en double.
        await bot.check_shm()
    run(scenario())
    trades = [m for m in channel.messages.values() if m.content.startswith("🔁")]
    assert len(trades) == 1 and trades[0].file is None and FIALA in trades[0].content


def test_trade_is_announced_with_an_image_even_without_shm_lines(shm_league):
    bot, store, guild, admin, channel, roles, site = shm_league
    channel.attach_files = True

    async def scenario():
        await setup_shm_from_panel(bot, guild, admin, channel, "lnhs_2")
        site.roster_error = shm.ShmError("SHM ne répond pas.")
        site.add_trade(new_trade("MTL", ["Kevin Fiala"], "EDM", ["Evan Bouchard"]))
        await bot.check_shm()
    run(scenario())
    message = list(channel.messages.values())[-1]
    assert message.file is not None and message.content.endswith("reçoit : **Evan Bouchard**")


def test_shm_status_is_shown_in_the_league_menu(shm_league):
    bot, store, guild, admin, channel, roles, site = shm_league

    async def scenario():
        before = (await open_panel(bot, guild, admin, draft=False)).last
        await setup_shm_from_panel(bot, guild, admin, channel, "lnhs_2")
        panel_i = await open_panel(bot, guild, admin, draft=False)
        panel = panel_i.view
        ok = panel_i.last
        site.error = "Je n'arrive pas à joindre SHM en ce moment."
        await bot.check_shm()
        await click(panel, button(panel, "draft"), FakeInteraction(guild, admin))
        failing = await click(panel, button(panel, "menu"), FakeInteraction(guild, admin))
        return before, ok, failing.last
    before, ok, failing = run(scenario())
    assert "État : pas activées" in before
    assert "État : ligue `lnhs_2` (✅ lu à l'instant)" in ok
    assert "Transactions → #transactions · Ballottage → #transactions · Rachats → #transactions · Signatures → non · Mouvements AHL/NHL → non · Classement → non" in ok
    assert "⚠️ Je n'arrive pas à joindre SHM" in failing


def test_trade_already_announced_before_is_not_repeated(shm_league):
    """Une transaction annoncée autrefois avec l'ancien bouton « Annoncer une transaction »."""
    bot, store, guild, admin, channel, roles, site = shm_league

    async def scenario():
        await setup_shm_from_panel(bot, guild, admin, channel, "lnhs_2")
        sides = new_trade("MTL", ["Cole Caufield"], "EDM", ["Evan Bouchard"])
        trade = shm.to_trade(sides, site.pages[1].teams)
        transactions.resolve(trade, guild.roles)
        store.mark_announced(guild.id, transactions.fingerprint(trade))
        site.add_trade(sides)
        await bot.check_shm()
    run(scenario())
    assert channel.texts() == []


def test_renaming_a_role_does_not_announce_old_trades_again(shm_league):
    bot, store, guild, admin, channel, roles, site = shm_league

    async def scenario():
        await setup_shm_from_panel(bot, guild, admin, channel, "lnhs_2")
        roles["Red Wings"].name = "Les Red Wings de Détroit"
        await bot.check_shm()
    run(scenario())
    assert channel.texts() == []


def test_shm_long_outage_warns_once_then_says_it_is_back(shm_league, monkeypatch):
    bot, store, guild, admin, channel, roles, site = shm_league
    now = [1_000_000.0]
    monkeypatch.setattr(bot_module.time, "time", lambda: now[0])

    async def scenario():
        await setup_shm_from_panel(bot, guild, admin, channel, "lnhs_2")
        site.error = "SHM ne répond pas bien en ce moment (erreur 502)."
        await bot.check_shm()
        now[0] += 30 * 60
        await bot.check_shm()
        assert channel.texts() == []
        now[0] += 31 * 60
        await bot.check_shm()
        now[0] += 5 * 60
        await bot.check_shm()
        site.error = None
        await bot.check_shm()
        await bot.check_shm()
    run(scenario())
    posted = channel.texts()
    assert len(posted) == 2
    assert posted[0].startswith("⚠️ Je n'arrive plus à lire SHM depuis une heure")
    assert "erreur 502" in posted[0]
    assert posted[1] == "✅ Je lis de nouveau SHM : les annonces reprennent."


def test_after_a_long_break_the_next_pages_are_read_too(shm_league):
    bot, store, guild, admin, channel, roles, site = shm_league

    async def scenario():
        await setup_shm_from_panel(bot, guild, admin, channel, "lnhs_2")
        # Pendant que le bot était éteint, 15 transactions ont poussé les anciennes en page 2.
        old = site.pages[1]
        site.pages[2] = shm.ShmPage(old.trades[:5], old.teams, True)
        site.pages[1] = shm.ShmPage(
            [new_trade("MTL", [f"Joueur {n}"], "EDM", [f"Espoir {n}"]) for n in range(15, 0, -1)], old.teams, True)
        site.requests.clear()
        await bot.check_shm()
    run(scenario())
    assert site.requests == [("lnhs_2", 1), ("lnhs_2", 2)]
    posted = channel.texts()
    assert len(posted) == 15
    assert "Joueur 1**" in posted[0] and "Joueur 15**" in posted[-1]


def test_two_servers_on_the_same_league_read_it_once(shm_league):
    bot, store, guild, admin, channel, roles, site = shm_league
    other_channel = FakeChannel("transactions")
    other = FakeGuild([FakeRole("Canadiens"), FakeRole("Oilers")], [other_channel])
    guilds = {guild.id: guild, other.id: other}
    bot.get_guild = guilds.get

    store.approve_guild(other.id, None)
    other_admin = admin_of(other)
    bot.owner_ids.add(other_admin.id)

    async def scenario():
        await setup_shm_from_panel(bot, guild, admin, channel, "lnhs_2")
        await setup_shm_from_panel(bot, other, other_admin, other_channel, "lnhs_2")
        site.add_trade(new_trade("MTL", ["Cole Caufield"], "EDM", ["Evan Bouchard"]))
        site.requests.clear()
        site.other_requests.clear()
        await bot.check_shm()
    run(scenario())
    assert site.requests == [("lnhs_2", 1)]
    assert site.other_requests == [("lnhs_2", "ballottage"), ("lnhs_2", "accueil")]
    assert len(channel.texts()) == 1 and len(other_channel.texts()) == 1


def test_shm_setup_problems_are_explained(shm_league):
    bot, store, guild, admin, channel, roles, site = shm_league
    locked = FakeChannel("verrouille", bot_allowed=False)
    guild.channels[locked.id] = locked

    async def scenario():
        bad = (await setup_shm_from_panel(bot, guild, admin, channel, "https://exemple.com/lnhs_2"))[0]
        no_access = (await setup_shm_from_panel(bot, guild, admin, locked, "lnhs_2"))[0]
        site.error = "Je ne trouve pas le tableau des transactions sur SHM. Le compte SHM du bot est-il bien membre ?"
        not_member = (await setup_shm_from_panel(bot, guild, admin, channel, "lnhs_2"))[0]
        return bad.last, no_access.last, not_member.last
    bad, no_access, not_member = run(scenario())
    assert "simulatedhockeymanager.ca" in bad
    assert "ne peut pas écrire" in no_access
    assert "membre" in not_member and "Rien n'a été changé" in not_member
    assert store.shm_league(guild.id) is None


def test_shm_can_be_turned_off(shm_league):
    bot, store, guild, admin, channel, roles, site = shm_league

    async def scenario():
        await setup_shm_from_panel(bot, guild, admin, channel, "lnhs_2")
        off = (await setup_shm_from_panel(bot, guild, admin, channel, ""))[0]
        site.add_trade(new_trade("MTL", ["Cole Caufield"], "EDM", ["Evan Bouchard"]))
        await bot.check_shm()
        return off.last
    assert "sont arrêtées" in run(scenario())
    assert store.shm_league(guild.id) is None and channel.texts() == []


def test_shm_button_explains_when_the_bot_has_no_shm_account(league):
    bot, store, guild, _, _, _ = league
    admin = admin_of(guild)
    bot.owner_ids = {admin.id}

    async def scenario():
        panel = (await open_panel(bot, guild, admin, draft=False)).view
        return await click(panel, button(panel, "shm"), FakeInteraction(guild, admin))
    i = run(scenario())
    assert i.response.modal is None and "SHM_USERNAME" in i.last


def test_shm_account_comes_from_env():
    assert bot_module.shm_client_from_env({}) is None
    client = bot_module.shm_client_from_env({"SHM_USERNAME": " HockeySimsTools ", "SHM_PASSWORD": "secret"})
    assert client.username == "HockeySimsTools" and client.password == "secret" and client.key == ""
    with pytest.raises(bot_module.ConfigError):
        bot_module.shm_client_from_env({"SHM_USERNAME": "HockeySimsTools"})
    # La clé convenue avec les admins de SHM, pour passer Cloudflare.
    keyed = bot_module.shm_client_from_env({"SHM_USERNAME": "a", "SHM_PASSWORD": "b", "SHM_BOT_KEY": " k3y-Xy9 "})
    assert keyed.key == "k3y-Xy9"
    with pytest.raises(bot_module.ConfigError):
        bot_module.shm_client_from_env({"SHM_USERNAME": "a", "SHM_PASSWORD": "b", "SHM_BOT_KEY": "clé secrète"})


# Les emotes d'équipe

class FakeEmoji:
    def __init__(self, name, available=True):
        self.id, self.name, self.available = next(ids), name, available

    def __str__(self):
        return f"<:{self.name}:{self.id}>"


def test_team_emotes_are_found_by_code_or_nickname():
    emotes = [FakeEmoji("PIT"), FakeEmoji("canadiens"), FakeEmoji("Toronto_Maple_Leafs"), FakeEmoji("NAS"),
              FakeEmoji("PIT2"), FakeEmoji("hockey"), FakeEmoji("BOS", available=False)]
    found = transactions.team_emojis(emotes)
    assert found == {"PIT": str(emotes[0]), "MTL": str(emotes[1]), "TOR": str(emotes[2]), "NSH": str(emotes[3])}


def test_shm_announcement_shows_team_emotes(shm_league):
    bot, store, guild, admin, channel, roles, site = shm_league
    mtl, edm = FakeEmoji("MTL"), FakeEmoji("oilers")
    guild.emojis = [mtl, edm]

    async def scenario():
        await setup_shm_from_panel(bot, guild, admin, channel, "lnhs_2")
        site.add_trade(new_trade("MTL", ["Cole Caufield"], "EDM", ["Evan Bouchard"]))
        await bot.check_shm()
    run(scenario())
    assert channel.texts() == [
        f"🔁 **Transaction**\n➡️ {mtl} {roles['Canadiens'].mention} reçoit : **Cole Caufield**\n"
        f"➡️ {edm} {roles['Oilers'].mention} reçoit : **Evan Bouchard**"]


# Le ballottage SHM : un joueur soumis, puis réclamé ou pas

def test_waivers_already_on_shm_are_quiet_then_new_ones_are_announced(shm_league):
    bot, store, guild, admin, channel, roles, site = shm_league
    mtl = FakeEmoji("MTL")
    guild.emojis = [mtl]

    async def scenario():
        i, _ = await setup_shm_from_panel(bot, guild, admin, channel, "lnhs_2")
        await bot.check_shm()
        quiet = list(channel.texts())
        site.waiver_page.waivers.append(shm.ShmWaiver(
            "999:MTL", "Brendan Gallagher", "MTL", None, "AD", "33", "6 500 000", "2", "UFA", "dans 1 jour"))
        site.waiver_page.waivers.append(shm.ShmWaiver("998:NYI", "Pierre Engvall", "NYI", dest="AHL"))
        await bot.check_shm()
        await bot.check_shm()
        return i, quiet
    i, quiet = run(scenario())
    assert "Ballottage : #transactions" in i.last
    assert quiet == []
    assert channel.texts() == [
        f"⚠️ **Ballottage** : {mtl} {roles['Canadiens'].mention} place **Brendan Gallagher** au ballottage.\n"
        "AD · 33 ans · 6 500 000 $ · 2 ans de contrat\n"
        "⏳ Se termine dans 1 jour. S'il n'est pas réclamé, il deviendra joueur autonome.",
        f"⚠️ **Ballottage** : {roles['Islanders'].mention} place **Pierre Engvall** au ballottage.\n"
        "S'il n'est pas réclamé, il sera envoyé dans la LAH.",
    ]
    # Pas de notification pour un joueur soumis : la mention du rôle s'affiche sans sonner.
    assert all(m == bot_module.NO_PINGS for m in channel.mentions())
    assert [a for _, _, a, _ in store.log_entries(guild.id)].count("ballottage SHM") == 2


def test_claimed_waiver_is_announced_with_the_claiming_team(shm_league):
    bot, store, guild, admin, channel, roles, site = shm_league

    async def scenario():
        await setup_shm_from_panel(bot, guild, admin, channel, "lnhs_2")
        await bot.check_shm()
        # Nils Aman (EDM) était réclamé par NAS sur la page du ballottage.
        site.end_waiver("Nils Aman")
        site.add_home("NAS", "check", "Nils Aman a été réclamé au ballotage")
        await bot.check_shm()
        await bot.check_shm()
    run(scenario())
    assert channel.texts() == [
        f"✅ **Réclamé au ballottage** : {roles['Predators'].mention} obtient **Nils Aman** "
        f"(venant de {roles['Oilers'].mention})."]
    assert channel.mentions() == [bot_module.PINGS]


def test_the_home_page_decides_who_really_claimed_the_player(shm_league):
    bot, store, guild, admin, channel, roles, site = shm_league

    async def scenario():
        await setup_shm_from_panel(bot, guild, admin, channel, "lnhs_2")
        await bot.check_shm()
        # Personne ne le réclamait à la lecture d'avant, mais MTL l'a réclamé juste avant la fin.
        site.end_waiver("Kevin Lankinen")
        site.add_home("MTL", "check", "Kevin Lankinen a été réclamé au ballotage")
        await bot.check_shm()
    run(scenario())
    assert channel.texts() == [
        f"✅ **Réclamé au ballottage** : {roles['Canadiens'].mention} obtient **Kevin Lankinen** "
        "(venant de **Toronto Maple Leafs**)."]


def test_unclaimed_waiver_is_announced_only_when_nothing_was_missed(shm_league):
    bot, store, guild, admin, channel, roles, site = shm_league

    async def scenario():
        await setup_shm_from_panel(bot, guild, admin, channel, "lnhs_2")
        await bot.check_shm()
        site.end_waiver("Kevin Lankinen")
        site.add_home("TOR", "list", "Alignement mis à jour")
        await bot.check_shm()
        sure = list(channel.texts())
        # Plus de 30 actions entre deux lectures : l'accueil ne montre plus tout, on ne devine pas.
        site.end_waiver("Chris Tanev")
        for n in range(31):
            site.add_home("TOR", "list", f"Action {n}")
        await bot.check_shm()
        return sure
    sure = run(scenario())
    assert sure == ["↩️ **Pas réclamé** : personne n'a réclamé **Kevin Lankinen** (**Toronto Maple Leafs**), "
                    "il devient joueur autonome."]
    assert channel.texts() == sure


def test_unclaimed_waiver_is_still_announced_after_a_restart(shm_league):
    bot, store, guild, admin, channel, roles, site = shm_league

    async def scenario():
        await setup_shm_from_panel(bot, guild, admin, channel, "lnhs_2")
        await bot.check_shm()
        # Le bot est éteint pendant que le ballottage se termine, puis redémarre.
        site.end_waiver("Kevin Lankinen")
        restarted = DraftBot(store, backup_dir=None, shm_client=site)
        restarted.get_guild = bot.get_guild
        await restarted.check_shm()
    run(scenario())
    assert len(channel.texts()) == 1 and "personne n'a réclamé **Kevin Lankinen**" in channel.texts()[0]


def test_waivers_and_trades_do_not_block_each_other(shm_league):
    bot, store, guild, admin, channel, roles, site = shm_league

    async def scenario():
        await setup_shm_from_panel(bot, guild, admin, channel, "lnhs_2")
        await bot.check_shm()
        site.waivers_error = "La page du ballottage a changé."
        site.add_trade(new_trade("MTL", ["Cole Caufield"], "EDM", ["Evan Bouchard"]))
        await bot.check_shm()
        trade_only = list(channel.texts())
        site.waivers_error = None
        site.home_error = "L'accueil a changé."
        site.waiver_page.waivers.append(shm.ShmWaiver("999:MTL", "Brendan Gallagher", "MTL"))
        site.end_waiver("Nils Aman")
        await bot.check_shm()
        return trade_only
    trade_only = run(scenario())
    assert len(trade_only) == 1 and "Cole Caufield" in trade_only[0]
    later = channel.texts()[1:]
    # Sans l'accueil, la page du ballottage suffit : NAS le réclamait à la lecture d'avant.
    assert len(later) == 2
    assert "obtient **Nils Aman**" in later[0] and "place **Brendan Gallagher**" in later[1]
    # L'accueil ne sert qu'à confirmer : son erreur n'est pas affichée aux admins.
    assert bot.shm_status[guild.id].error is None


def test_changing_league_forgets_the_old_waivers(shm_league):
    bot, store, guild, admin, channel, roles, site = shm_league

    async def scenario():
        await setup_shm_from_panel(bot, guild, admin, channel, "lnhs_2")
        site.waiver_page.waivers.clear()
        await setup_shm_from_panel(bot, guild, admin, channel, "autre_ligue")
        await bot.check_shm()
    run(scenario())
    # Les joueurs de l'ancienne ligue ne sont pas annoncés comme « pas réclamés ».
    assert channel.texts() == []
    assert store.shm_waivers(guild.id) == []


# Les rachats SHM, lus sur l'accueil de la ligue

def test_buyouts_already_on_shm_are_quiet_then_new_ones_are_announced(shm_league):
    bot, store, guild, admin, channel, roles, site = shm_league
    nyi = FakeEmoji("NYI")
    guild.emojis = [nyi]

    async def scenario():
        await setup_shm_from_panel(bot, guild, admin, channel, "lnhs_2")
        await bot.check_shm()
        quiet = list(channel.texts())
        site.add_home("MTL", "gavel", "Josh Anderson a été racheté au salaire de 2 750 000$")
        # Le logo du club-école de NYI : l'équipe LNH a été apprise plus tôt sur l'accueil.
        site.add_home("BRG", "gavel", "Pierre Engvall a été racheté au salaire de 1 000 000$")
        site.add_home("SPR", "gavel", "Jake Neighbours a été racheté au salaire de 900 000$")
        await bot.check_shm()
        await bot.check_shm()
        return quiet
    quiet = run(scenario())
    assert quiet == []
    assert channel.texts() == [
        f"💸 **Rachat** : {roles['Canadiens'].mention} rachète le contrat de **Josh Anderson** "
        "(montant du rachat : 2 750 000 $).",
        f"💸 **Rachat** : {nyi} {roles['Islanders'].mention} rachète le contrat de **Pierre Engvall** "
        "(montant du rachat : 1 000 000 $).",
        # Un club-école inconnu : nommé tel quel, sans deviner l'équipe.
        "💸 **Rachat** : Le club-école **SPR** rachète le contrat de **Jake Neighbours** "
        "(montant du rachat : 900 000 $).",
    ]
    assert all(m == bot_module.NO_PINGS for m in channel.mentions())
    assert [a for _, _, a, _ in store.log_entries(guild.id)].count("rachat SHM") == 3


def test_unknown_farm_club_is_found_on_the_roster_pages_once(shm_league):
    bot, store, guild, admin, channel, roles, site = shm_league

    async def scenario():
        await setup_shm_from_panel(bot, guild, admin, channel, "lnhs_2")
        site.other_requests.clear()
        site.add_home("LAV", "gavel", "Josh Anderson a été racheté au salaire de 2 750 000$")
        await bot.check_shm()
        first = [r for r in site.other_requests if r[1].startswith("effectifs")]
        site.other_requests.clear()
        site.add_home("LAV", "gavel", "Rafael Harvey-Pinard a été racheté au salaire de 800 000$")
        await bot.check_shm()
        again = [r for r in site.other_requests if r[1].startswith("effectifs")]
        return first, again
    first, again = run(scenario())
    assert ("lnhs_2", "effectifs MTL") in first and len(first) <= 30
    # Déjà appris : aucune page « Effectifs » relue.
    assert again == []
    assert [t.split(" rachète")[0] for t in channel.texts()] == [f"💸 **Rachat** : {roles['Canadiens'].mention}"] * 2


def test_buyout_still_on_the_home_page_after_a_restart_is_not_repeated(shm_league):
    bot, store, guild, admin, channel, roles, site = shm_league

    async def scenario():
        await setup_shm_from_panel(bot, guild, admin, channel, "lnhs_2")
        site.add_home("MTL", "gavel", "Josh Anderson a été racheté au salaire de 2 750 000$")
        await bot.check_shm()
        restarted = DraftBot(store, backup_dir=None, shm_client=site)
        restarted.get_guild = bot.get_guild
        await restarted.check_shm()
    run(scenario())
    assert len(channel.texts()) == 1


# Les signatures SHM, lues sur l'accueil de la ligue

def signed_line(player, salary, years, level="NHL"):
    return f"{player} ({level}) a signé un nouveau contrat de {salary}$ d'une durée de {years} ans."


def test_signings_already_on_shm_are_quiet_then_new_ones_are_announced(shm_league):
    bot, store, guild, admin, channel, roles, site = shm_league
    nyi = FakeEmoji("NYI")
    guild.emojis = [nyi]
    # Des signatures déjà sur l'accueil quand la ligue est branchée : jamais annoncées.
    site.add_home("NYI", "file-signature", signed_line("Matthew Barzal", "5 250 000", 8))

    async def scenario():
        i, _ = await setup_shm_from_panel(bot, guild, admin, channel, "lnhs_2")
        await pick_signings(i, channel)
        await bot.check_shm()
        quiet = list(channel.texts())
        site.add_home("MTL", "file-signature", signed_line("Josh Anderson", "2 000 000", 1, "AHL"))
        # Le logo du club-école de NYI : l'équipe LNH a été apprise plus tôt sur l'accueil.
        site.add_home("BRG", "file-signature", signed_line("David Rittich", "1 250 000", 7))
        await bot.check_shm()
        await bot.check_shm()
        return quiet
    quiet = run(scenario())
    assert quiet == []
    assert channel.texts() == [
        f"✍️ **Signature** : {roles['Canadiens'].mention} signe **Josh Anderson** : 1 an à 2 000 000 $ par saison."
        "\n-# Il joue dans la LAH.",
        f"✍️ **Signature** : {nyi} {roles['Islanders'].mention} signe **David Rittich** : 7 ans à 1 250 000 $ "
        "par saison.\n-# Il joue dans la LNH.",
    ]
    # Pas de notification : plusieurs joueurs signent souvent en même temps.
    assert all(m == bot_module.NO_PINGS for m in channel.mentions())
    assert [a for _, _, a, _ in store.log_entries(guild.id)].count("signature SHM") == 2


def test_existing_league_does_not_flood_old_signings_after_the_update(shm_league):
    bot, store, guild, admin, channel, roles, site = shm_league

    async def scenario():
        i, _ = await setup_shm_from_panel(bot, guild, admin, channel, "lnhs_2")
        await pick_signings(i, channel)
        # Comme un serveur branché avant cette mise à jour : les signatures n'ont jamais été retenues.
        with store.db:
            store.db.execute("UPDATE config SET shm_signings_primed = 0")
        for i in range(5):
            site.add_home("MTL", "file-signature", signed_line(f"Joueur {i}", "750 000", 1, "AHL"))
        await bot.check_shm()
        quiet = list(channel.texts())
        site.add_home("MTL", "file-signature", signed_line("Cole Caufield", "7 850 000", 8))
        await bot.check_shm()
        return quiet
    quiet = run(scenario())
    assert quiet == []
    assert len(channel.texts()) == 1 and "Cole Caufield" in channel.texts()[0]


def test_signing_is_announced_with_its_image_and_shm_ratings(shm_league, monkeypatch):
    bot, store, guild, admin, channel, roles, site = shm_league
    site.rosters["MTL"] = shm.parse_roster(SHM_ROSTER_STATS)
    channel.attach_files = True
    drawn = []
    real = bot_module.contract_card.render_png

    def spy(*args):
        drawn.append(args)
        return real(*args)
    monkeypatch.setattr(bot_module.contract_card, "render_png", spy)

    async def scenario():
        i, _ = await setup_shm_from_panel(bot, guild, admin, channel, "lnhs_2")
        await pick_signings(i, channel)
        site.roster_requests.clear()
        site.add_home("MTL", "file-signature", signed_line("Kevin Fiala", "6 000 000", 4))
        await bot.check_shm()
        reads = list(site.roster_requests)
        await bot.check_shm()
        return reads
    reads = run(scenario())
    # Seule la page « Effectifs » de l'équipe qui signe est lue, une seule fois.
    assert reads == [("lnhs_2", "MTL")] and site.roster_requests == reads
    message = list(channel.messages.values())[-1]
    assert message.content.startswith(f"✍️ **Signature** : {roles['Canadiens'].mention} signe **Kevin Fiala**")
    assert message.file is not None and message.file.filename == "signature.png"
    assert message.file.fp.read(8) == b"\x89PNG\r\n\x1a\n"
    kind, team, _, player, salary, years, line = drawn[0]
    # Le nouveau contrat vient de l'accueil ; la position, l'âge et les cotes, de la page « Effectifs ».
    assert (kind, team, player, salary, years) == ("signature", "MTL", "Kevin Fiala", "6 000 000", "4")
    assert line.position == "AG/AD" and dict(line.ratings)["OA"] == "82"


def test_signing_is_announced_in_text_when_the_image_or_shm_fails(shm_league, monkeypatch, caplog):
    bot, store, guild, admin, channel, roles, site = shm_league
    channel.attach_files = True

    def broken(*args):
        raise RuntimeError("bogue imprévu dans l'image")
    monkeypatch.setattr(bot_module.contract_card, "render_png", broken)

    async def scenario():
        i, _ = await setup_shm_from_panel(bot, guild, admin, channel, "lnhs_2")
        await pick_signings(i, channel)
        site.roster_error = shm.ShmError("SHM ne répond pas.")
        site.add_home("MTL", "file-signature", signed_line("Kevin Fiala", "6 000 000", 4))
        await bot.check_shm()
        channel.refuse_files = True
        monkeypatch.setattr(bot_module.contract_card, "render_png", lambda *args: b"png")
        site.add_home("MTL", "file-signature", signed_line("Nick Suzuki", "7 875 000", 8))
        await bot.check_shm()
        await bot.check_shm()
    with caplog.at_level(logging.ERROR):
        run(scenario())
    messages = list(channel.messages.values())
    # Une annonce par signature, en texte, jamais en double.
    assert [m.file for m in messages] == [None, None]
    assert "Kevin Fiala" in messages[0].content and "Nick Suzuki" in messages[1].content
    assert "Image de la signature impossible" in caplog.text


def test_signings_have_their_own_channel_separate_from_buyouts(shm_league):
    bot, store, guild, admin, channel, roles, site = shm_league
    buyouts, signings = FakeChannel("rachats"), FakeChannel("signatures")
    guild.channels.update({buyouts.id: buyouts, signings.id: signings})

    async def scenario():
        i, _ = await setup_shm_from_panel(bot, guild, admin, channel, "lnhs_2", buyouts=buyouts)
        # Pas encore de salon des signatures : elles sont retenues sans être annoncées, ni lire SHM pour rien.
        site.add_home("MTL", "file-signature", signed_line("Brendan Gallagher", "6 500 000", 6))
        await bot.check_shm()
        before = list(site.roster_requests)
        chosen = await pick_signings(i, signings)
        menu = (await open_panel(bot, guild, admin, draft=False)).last
        site.add_home("MTL", "file-signature", signed_line("Kevin Fiala", "6 000 000", 4))
        site.add_home("MTL", "gavel", "Josh Anderson a été racheté au salaire de 2 750 000$")
        await bot.check_shm()
        stopped = await pick_signings(i, None)
        site.roster_requests.clear()
        site.add_home("MTL", "file-signature", signed_line("Nick Suzuki", "7 875 000", 8))
        await bot.check_shm()
        return i.last, before, chosen.last, menu, stopped.last
    setup, before, chosen, menu, stopped = run(scenario())
    assert "• Signatures : pas annoncé" in setup and "dans les menus juste en dessous" in setup
    assert before == []
    assert chosen.startswith("✅ Les nouvelles signatures de contrat seront annoncées dans #signatures.")
    assert "Rachats → #rachats · Signatures → #signatures" in menu
    assert stopped == "🔕 Les signatures ne seront plus annoncées."
    assert channel.texts() == []
    assert len(signings.texts()) == 1 and "Kevin Fiala" in signings.texts()[0]
    assert len(buyouts.texts()) == 1 and "Josh Anderson" in buyouts.texts()[0]
    # Arrêtées : aucune page « Effectifs » lue pour rien, Suzuki retenu sans être annoncé.
    assert site.roster_requests == []
    assert store.shm_channels(guild.id)["signings"] is None


def test_signings_channel_is_for_the_bot_owner_and_must_be_usable(shm_league):
    bot, store, guild, admin, channel, roles, site = shm_league
    locked = FakeChannel("verrouillé", bot_allowed=False)
    guild.channels[locked.id] = locked

    async def scenario():
        i, _ = await setup_shm_from_panel(bot, guild, admin, channel, "lnhs_2")
        refused = await pick_signings(i, locked)
        # Le menu ne répond qu'à la personne qui a branché SHM.
        stranger = await pick_signings(i, channel, user=FakeMember(guild, [], admin=True))
        bot.owner_ids = set()
        other = await pick_signings(i, channel)
        return refused.last, stranger, other
    refused, stranger, other = run(scenario())
    assert refused.startswith("🔒 Le bot ne peut pas écrire dans #verrouillé")
    assert stranger.sent == []
    assert "seulement par" in other.last
    assert store.shm_channels(guild.id)["signings"] is None


# Chaque sorte d'annonce SHM dans son salon, et le classement

def test_each_kind_of_announcement_goes_to_its_own_channel(shm_league):
    bot, store, guild, admin, channel, roles, site = shm_league
    waivers, buyouts = FakeChannel("ballottage"), FakeChannel("rachats")
    guild.channels.update({waivers.id: waivers, buyouts.id: buyouts})

    async def scenario():
        i, _ = await setup_shm_from_panel(bot, guild, admin, channel, "lnhs_2", waivers=waivers, buyouts=buyouts)
        site.add_trade(new_trade("MTL", ["Cole Caufield"], "EDM", ["Evan Bouchard"]))
        site.waiver_page.waivers.append(shm.ShmWaiver("999:MTL", "Brendan Gallagher", "MTL"))
        site.add_home("MTL", "gavel", "Josh Anderson a été racheté au salaire de 2 750 000$")
        await bot.check_shm()
        return i.last
    text = run(scenario())
    assert "Ballottage : #ballottage" in text and "Rachats : #rachats" in text and "Classement : pas annoncé" in text
    assert len(channel.texts()) == 1 and "Cole Caufield" in channel.texts()[0]
    assert len(waivers.texts()) == 1 and "Brendan Gallagher" in waivers.texts()[0]
    assert len(buyouts.texts()) == 1 and "Josh Anderson" in buyouts.texts()[0]


def test_turned_off_kind_is_remembered_quietly_and_not_flooded_when_turned_back_on(shm_league):
    bot, store, guild, admin, channel, roles, site = shm_league

    async def scenario():
        await setup_shm_from_panel(bot, guild, admin, channel, "lnhs_2", waivers=None)
        site.waiver_page.waivers.append(shm.ShmWaiver("999:MTL", "Brendan Gallagher", "MTL"))
        site.end_waiver("Nils Aman")
        await bot.check_shm()
        off = list(channel.texts())
        await setup_shm_from_panel(bot, guild, admin, channel, "lnhs_2")
        site.waiver_page.waivers.append(shm.ShmWaiver("998:NYI", "Pierre Engvall", "NYI"))
        await bot.check_shm()
        return off
    off = run(scenario())
    assert off == []
    # Rallumé : seul le joueur soumis ensuite est annoncé, pas ce qui s'est passé pendant l'arrêt.
    assert len(channel.texts()) == 1 and "Pierre Engvall" in channel.texts()[0]
    assert store.shm_channels(guild.id)["waivers"] == channel.id


def test_standings_are_posted_then_edited_after_each_simulation(shm_league):
    bot, store, guild, admin, channel, roles, site = shm_league
    standings = FakeChannel("classement")
    guild.channels[standings.id] = standings
    ari = FakeEmoji("ARI")
    guild.emojis = [ari]

    def west():
        return site.standings_page.groups[1][1]

    async def scenario():
        i, _ = await setup_shm_from_panel(bot, guild, admin, channel, "lnhs_2", standings=standings)
        first = list(standings.texts())
        await bot.check_shm()
        unchanged = list(standings.texts())
        # Simulation : Arizona (1er) recule au 3e rang, San Jose et Edmonton montent.
        rows = west()
        rows[0], rows[1], rows[2] = rows[1], rows[2], replace(rows[0], points="2", games="1")
        await bot.check_shm()
        after_sim = list(standings.texts())
        await bot.check_shm()
        same = list(standings.texts())
        # Sans nouvelle partie jouée, SHM change l'ordre de deux équipes à égalité : pas de flèche de plus.
        rows = west()
        rows[3], rows[4] = rows[4], rows[3]
        await bot.check_shm()
        shuffled = list(standings.texts())
        return i.last, first, unchanged, after_sim, same, shuffled
    text, first, unchanged, after_sim, same, shuffled = run(scenario())
    assert "Classement : #classement" in text
    assert len(first) == 1 and first == unchanged
    assert first[0].startswith("📊 **Classement**")
    assert "**Association de l'Ouest**\n` 1.` " + str(ari) + " Arizona Coyotes — **0 pt** · 0 PJ · 0-0-0\n" in first[0]
    assert "▲" not in first[0].split("\n", 2)[2]
    # Le même message est modifié, pas un nouveau, avec une flèche pour qui a bougé.
    assert len(after_sim) == 1 and len(standings.texts()) == 1
    lines = after_sim[0].splitlines()
    assert f"` 3.` {ari} Arizona Coyotes — **2 pts** · 1 PJ · 0-0-0 🔴 ▼2" in lines
    assert any(line.startswith("` 1.`") and line.endswith("🟢 ▲1") for line in lines)
    assert same == after_sim
    assert len(shuffled) == 1
    assert shuffled[0].count("▲") + shuffled[0].count("▼") == after_sim[0].count("▲") + after_sim[0].count("▼")
    assert channel.texts() == []


def test_standings_deleted_by_hand_are_posted_again_and_moved_with_the_channel(shm_league):
    bot, store, guild, admin, channel, roles, site = shm_league
    first, second = FakeChannel("classement"), FakeChannel("classement-2")
    guild.channels.update({first.id: first, second.id: second})

    async def scenario():
        await setup_shm_from_panel(bot, guild, admin, channel, "lnhs_2", standings=first)
        first.messages.clear()
        site.set_points("ARI", 2, 1)
        await bot.check_shm()
        reposted = list(first.texts())
        await setup_shm_from_panel(bot, guild, admin, channel, "lnhs_2", standings=second)
        return reposted
    reposted = run(scenario())
    assert len(reposted) == 1 and "Arizona Coyotes — **2 pts**" in reposted[0]
    # Nouveau salon : l'ancien classement est effacé.
    assert first.texts() == [] and len(second.texts()) == 1


def test_shm_settings_window_fits_discord_limits(shm_league):
    bot, store, guild, admin, channel, roles, site = shm_league
    data = ShmModal(bot, guild.id).to_dict()
    assert len(data["title"]) <= 45 and len(data["components"]) == 5
    for row in data["components"]:
        assert len(row["label"]) <= 45 and len(row.get("description") or "") <= 100


def test_long_standings_are_split_without_cutting_a_division():
    rows = [shm.Standing(str(n), "ARI", "82", "41", "30", "11", "93") for n in range(1, 9)]
    page = shm.StandingsPage([(f"Division {n}", rows) for n in range(8)], {"ARI": "Arizona Coyotes"})
    emojis = {"ARI": "<:ARI:123456789012345678>"}
    messages = moves.standings(page, emojis)
    assert len(messages) > 1 and all(len(m) <= 2000 for m in messages)
    assert sum(m.count("**Division ") for m in messages) == 8
    assert all(m.count("Arizona Coyotes") % 8 == 0 for m in messages)
    # La ligne du bas n'est jamais seule dans un message.
    assert all("**Division " in m for m in messages)
    assert messages[-1].endswith(moves.STANDINGS_FOOTER)


def test_draft_pick_announcement_shows_the_team_emote(league):
    bot, store, guild, gm_laval, gm_granby, selections = league
    penguins = FakeRole("Penguins")
    guild.roles.append(penguins)
    emote = FakeEmoji("PIT")
    guild.emojis = [emote]
    store.set_order(guild.id, ["Penguins", "laval"])
    store.start_draft(guild.id)
    gm = FakeMember(guild, [penguins])

    async def scenario():
        i = await command(bot, "draft", FakeInteraction(guild, gm), "Mario Lemieux")
        await confirm(i)
    run(scenario())
    assert any(t.startswith(f"🏒 {emote} **Penguins** est fier de sélectionner **Mario Lemieux**")
               for t in selections.texts())


# Un nouveau serveur invite le bot : bienvenue chez eux, « Nouveau client » en privé au créateur du bot,
# et le panneau /admin reste bloqué tant que le créateur n'a pas activé le serveur.

from draft_bot.bot import ApproveServerButton  # noqa: E402


class FakeUser:
    def __init__(self, name, refuse_dm=False):
        self.id = next(ids)
        self.name = name
        self.dms = []
        self.refuse_dm = refuse_dm

    async def send(self, content, **kwargs):
        if self.refuse_dm:
            raise discord.Forbidden(FakeHTTPResponse(), "messages privés fermés")
        self.dms.append((content, kwargs.get("view")))


class FakeJoinPermissions:
    def __init__(self, write=True, invite=False, audit=False):
        self.view_channel = self.send_messages = write
        self.create_instant_invite = invite
        self.view_audit_log = audit


class FakeJoinMember:
    def __init__(self, audit):
        self.guild_permissions = FakeJoinPermissions(audit=audit)


class FakeInvite:
    url = "https://discord.gg/abc123"


class FakeJoinChannel(FakeChannel):
    def __init__(self, name, position, write=True, invite=False):
        super().__init__(name, bot_allowed=write)
        self.position, self.invite = position, invite
        self.invites = []

    def permissions_for(self, member):
        return FakeJoinPermissions(write=self.bot_allowed, invite=self.invite)

    async def create_invite(self, **kwargs):
        self.invites.append(kwargs)
        return FakeInvite()


class FakeAuditEntry:
    def __init__(self, target, user):
        self.target, self.user = target, user


class FakeJoinGuild:
    """Un serveur qui vient d'inviter le bot."""

    def __init__(self, name, channels, system_channel=None, audit_entries=None, owner=None):
        self.id = next(ids)
        self.name = name
        self.text_channels = channels
        self.channels = {c.id: c for c in channels}
        self.system_channel = system_channel
        self.member_count = 42
        self.owner_id = owner.id if owner else None
        self.audit_entries = audit_entries
        self.me = FakeJoinMember(audit=audit_entries is not None)
        self.roles = []

    def get_channel(self, channel_id):
        return self.channels.get(channel_id)

    def get_role(self, role_id):
        return None

    def get_member(self, user_id):
        return None

    async def audit_logs(self, limit, action):
        assert action == discord.AuditLogAction.bot_add
        for entry in self.audit_entries or []:
            yield entry


@pytest.fixture
def welcome():
    """Le bot, son créateur (William) et un serveur qui vient de l'inviter."""
    store = Store(":memory:")
    bot = DraftBot(store, backup_dir=None, support_url="https://discord.gg/support")
    bot.backup = lambda reason: None
    william, bot_user, commissioner, guild_owner = (FakeUser("william"), FakeUser("Hockey Sims Tools"),
                                                    FakeUser("tyler"), FakeUser("patron"))
    users = {u.id: u for u in (william, commissioner, guild_owner)}
    bot.get_user = users.get
    bot._connection.user = bot_user
    bot.owner_ids, bot.owner_name = {william.id}, "william"
    general = FakeJoinChannel("général", position=0, invite=True)
    guild = FakeJoinGuild("Ligue LHJMQ", [FakeJoinChannel("règlements", 1, write=False), general],
                          system_channel=general, owner=guild_owner,
                          audit_entries=[FakeAuditEntry(FakeUser("autre bot"), guild_owner),
                                         FakeAuditEntry(bot_user, commissioner)])
    guilds = {guild.id: guild}
    bot.get_guild = guilds.get
    bot.sync_guild = lambda g: asyncio.sleep(0, result=True)
    return bot, store, guild, william, general


def test_new_server_gets_a_welcome_and_william_gets_new_client_dm(welcome):
    bot, store, guild, william, general = welcome
    run(bot.on_guild_join(guild))
    # Chez le client : un seul message, qui dit de passer par William et comment le joindre.
    [text] = general.texts()
    assert "Merci d'avoir ajouté Hockey Sims Tools" in text and "**william**" in text
    assert "https://discord.gg/support" in text
    assert general.sent_mentions == [bot_module.NO_PINGS]
    # Chez William : « Nouveau client » avec tout ce qu'il faut pour aller les voir.
    [(dm, view)] = william.dms
    assert "Nouveau client" in dm and "Ligue LHJMQ" in dm
    assert "Membres : 42" in dm and "Propriétaire du serveur : **patron**" in dm
    assert "Ajouté par : **tyler**" in dm  # pas « autre bot » : la bonne ligne du journal
    assert "https://discord.gg/abc123" in dm
    assert general.invites[0]["max_age"] == 7 * 24 * 3600
    [item] = view.children
    assert item.custom_id == f"serveur:activer:{guild.id}"
    assert store.was_notified(guild.id) and not store.is_approved(guild.id)


def test_new_server_without_permissions_still_warns_william(welcome):
    bot, store, guild, william, general = welcome
    general.bot_allowed, general.invite = False, False
    guild.audit_entries = None
    guild.me = FakeJoinMember(audit=False)
    run(bot.on_guild_join(guild))
    assert general.texts() == []
    [(dm, _)] = william.dms
    assert "Ajouté par : inconnu" in dm and "demande-leur un lien" in dm
    assert "n'ont pas reçu le message de bienvenue" in dm


def test_welcome_goes_to_first_writable_channel_when_no_system_channel(welcome):
    bot, store, guild, william, general = welcome
    guild.system_channel = None
    later = FakeJoinChannel("discussion", position=5)
    guild.text_channels = [later, general]
    run(bot.on_guild_join(guild))
    assert len(general.texts()) == 1 and later.texts() == []


def test_william_with_closed_dms_does_not_break_the_join(welcome):
    bot, store, guild, william, general = welcome
    william.refuse_dm = True
    run(bot.on_guild_join(guild))
    assert len(general.texts()) == 1 and store.was_notified(guild.id)


def test_admin_panel_is_locked_until_william_activates_the_server(welcome):
    bot, store, guild, william, general = welcome
    run(bot.on_guild_join(guild))
    admin = FakeMember(guild, [], admin=True)
    i = run(command(bot, "admin", FakeInteraction(guild, admin)))
    assert not isinstance(i.view, AdminPanel) and i.view is None
    assert "pas encore activé" in i.last and "**william**" in i.last and "https://discord.gg/support" in i.last
    # Un admin du serveur ne peut pas cliquer sur le bouton d'activation (s'il le voyait).
    item = ApproveServerButton(guild.id)
    refused = FakeInteraction(guild, admin)
    refused.client = bot
    assert not run(item.interaction_check(refused))
    assert "Seul le créateur" in refused.last and not store.is_approved(guild.id)


def test_william_activates_from_admin_in_their_server_and_gets_the_panel(welcome):
    bot, store, guild, william, general = welcome
    william.guild_permissions = FakePermissions(manage_guild=True)
    i = run(command(bot, "admin", FakeInteraction(guild, william)))
    assert "Tu es le créateur du bot" in i.last
    [item] = i.view.children
    click_i = FakeInteraction(guild, william)
    click_i.client, click_i.message = bot, None
    assert run(item.interaction_check(click_i))
    run(item.callback(click_i))
    assert store.is_approved(guild.id) and isinstance(click_i.view, AdminPanel)
    assert "est activé" in click_i.last
    # Maintenant, les admins du serveur ont le panneau normal.
    admin = FakeMember(guild, [], admin=True)
    assert isinstance(run(command(bot, "admin", FakeInteraction(guild, admin))).view, AdminPanel)
    assert store.log_entries(guild.id)[-1][2:] == ("serveur", "activé par le créateur du bot")


def test_william_activates_from_the_private_message(welcome):
    bot, store, guild, william, general = welcome
    run(bot.on_guild_join(guild))
    [(dm, view)] = william.dms
    [item] = view.children

    class DM:
        content = dm
    click_i = FakeInteraction(guild, william)
    click_i.guild, click_i.guild_id, click_i.client, click_i.message = None, None, bot, DM()
    run(item.callback(click_i))
    assert store.is_approved(guild.id)
    assert click_i.last.startswith("🔔 **Nouveau client !**") and "**Ligue LHJMQ** est activé" in click_i.last
    assert click_i.view is None  # le bouton disparaît
    again = FakeInteraction(guild, william)
    again.guild, again.guild_id, again.client, again.message = None, None, bot, DM()
    run(ApproveServerButton(guild.id).callback(again))
    assert "était déjà activé" in again.last


def test_activation_button_works_after_a_restart():
    template = ApproveServerButton.__discord_ui_compiled_template__
    match = template.fullmatch("serveur:activer:1564525571302629456")
    item = run(ApproveServerButton.from_custom_id(None, None, match))
    assert item.guild_id == 1564525571302629456 and item.item.custom_id == "serveur:activer:1564525571302629456"
    assert template.fullmatch("draft:faire-mon-choix") is None


def test_first_start_keeps_existing_servers_working_but_not_later_ones(welcome, fake_guilds):
    bot, store, guild, william, general = welcome
    old_league = FakeJoinGuild("Ligue de William", [FakeJoinChannel("général", 0)])
    bot.__dict__["joined"] = [old_league]
    run(bot.on_ready())
    assert store.is_approved(old_league.id) and william.dms == [] and old_league.text_channels[0].texts() == []
    # Un serveur qui invite le bot pendant qu'il est éteint : accueilli au démarrage suivant, une seule fois.
    bot.__dict__["joined"] = [old_league, guild]
    run(bot.on_ready())
    run(bot.on_ready())  # reconnexion
    assert not store.is_approved(guild.id)
    assert len(william.dms) == 1 and len(general.texts()) == 1


def test_reinvited_active_server_is_not_welcomed_again(welcome):
    bot, store, guild, william, general = welcome
    store.approve_guild(guild.id, william.id)
    run(bot.on_guild_join(guild))
    assert general.texts() == []
    [(dm, view)] = william.dms
    assert "réinvité" in dm and view is None


def test_william_is_told_when_the_bot_is_removed(welcome):
    bot, store, guild, william, general = welcome
    bot.tree.clear_commands = lambda guild: None
    run(bot.on_guild_remove(guild))
    assert "retiré du serveur **Ligue LHJMQ**" in william.dms[0][0]


def test_only_william_can_connect_shm(shm_league):
    bot, store, guild, william, channel, roles, site = shm_league
    bot.owner_name = "william"
    server_admin = admin_of(guild)

    async def scenario():
        panel = (await open_panel(bot, guild, server_admin, draft=False)).view
        opened = await click(panel, button(panel, "shm"), FakeInteraction(guild, server_admin))
        # Même avec une vieille fenêtre ouverte, l'envoi est revérifié.
        direct = FakeInteraction(guild, server_admin)
        await bot_module.setup_shm(bot, direct, "lnhs_2", channel)
        stop = FakeInteraction(guild, server_admin)
        await bot_module.setup_shm(bot, stop, "", channel)
        return opened, direct, stop
    store.set_shm_league(guild.id, "lnhs_2")
    opened, direct, stop = run(scenario())
    assert opened.response.modal is None and "seulement par **william**" in opened.last
    assert "seulement par **william**" in direct.last and "seulement par **william**" in stop.last
    assert store.shm_league(guild.id) == "lnhs_2" and site.requests == []
    # William, lui, branche la ligue normalement.
    i, _ = run(setup_shm_from_panel(bot, guild, william, channel, "lnhs_2"))
    assert "C'est branché" in i.last


# Les bugs arrivent en message privé chez William.

def test_bot_errors_reach_william_in_private_without_spam(welcome):
    bot, store, guild, william, general = welcome
    bot.install_owner_alerts()
    logger = logging.getLogger("draft_bot")

    async def scenario():
        for _ in range(3):  # la même erreur trois fois : un seul message
            try:
                raise ValueError("mot de passe secret dans le détail")
            except ValueError:
                logger.exception("Annonces SHM impossibles sur le serveur %s", 123)
        logger.warning("Un simple avertissement")  # pas une erreur : rien
        for n in range(10):  # dix erreurs différentes : au plus 5 messages par heure en tout
            logger.error(f"Autre erreur {n}")
        await asyncio.sleep(0.05)
        await bot.close()
        logger.error("Après l'arrêt")  # le bot est arrêté : plus rien
        await asyncio.sleep(0)

    run(scenario())
    texts = [dm for dm, _ in william.dms]
    assert len(texts) == 5
    assert "Le bot a eu un problème" in texts[0]
    assert "Annonces SHM impossibles sur le serveur 123" in texts[0] and "`ValueError`" in texts[0]
    assert all("secret" not in t for t in texts)
    assert "Autre erreur 3" in texts[-1]


def test_no_private_message_about_bugs_before_the_bot_runs(welcome):
    bot, store, guild, william, general = welcome
    bot.install_owner_alerts()
    try:
        logging.getLogger("draft_bot").error("Erreur au démarrage")
    finally:
        logging.getLogger("draft_bot").removeHandler(bot.owner_alerts)
    assert william.dms == []


# Les mouvements de personnel SHM (montés dans la LNH, descendus dans la LAH), lus sur l'accueil

async def pick_moves(setup, channel, user=None):
    """Choisit ce salon (None : aucun) dans le menu des mouvements AHL/NHL, sous « C'est branché »."""
    view = setup.view
    assert isinstance(view, SigningsView), setup.last
    i = FakeInteraction(setup.guild, user or setup.user)
    view.moves_menu._values = [] if channel is None else [channel]
    if await view.interaction_check(i):
        await view.moves_chosen(i)
    return i


def up(player):
    return f"{player} a été monté en NHL"


def down(player):
    return f"{player} a été descendu en AHL"


def test_moves_already_on_shm_are_quiet_then_new_ones_are_announced_by_team(shm_league):
    bot, store, guild, admin, channel, roles, site = shm_league
    moves_channel = FakeChannel("mouvements")
    guild.channels[moves_channel.id] = moves_channel
    nyi = FakeEmoji("NYI")
    guild.emojis = [nyi]

    async def scenario():
        i, _ = await setup_shm_from_panel(bot, guild, admin, channel, "lnhs_2")
        chosen = await pick_moves(i, moves_channel)
        # L'accueil contient déjà Rittich, Gauthier, Bjornfot et Gadjovich : jamais annoncés.
        await bot.check_shm()
        quiet = list(moves_channel.texts())
        site.add_home("MTL", "arrow-circle-up", up("Joshua Roy"))
        site.add_home("NYI", "list", "Alignement mis à jour")
        site.add_home("MTL", "arrow-circle-down", down("Jake Evans"))
        site.add_home("BRG", "arrow-circle-up", up("Ethan Bear"))
        site.add_home("MTL", "graduation-cap", "Owen Beck (JNR) a été monté en AHL")
        await bot.check_shm()
        await bot.check_shm()
        return i.last, chosen.last, quiet
    setup, chosen, quiet = run(scenario())
    assert "• Mouvements AHL/NHL : pas annoncé" in setup and "Salon des mouvements AHL/NHL" in setup
    assert chosen.startswith("✅ Les joueurs rappelés de la LAH ou renvoyés dans la LAH seront annoncés dans "
                             "#mouvements.")
    assert quiet == []
    # Un message par équipe, du plus ancien au plus récent ; BRG est le club-école de NYI (appris sur l'accueil).
    assert moves_channel.texts() == [
        f"🔄 **Mouvements de personnel** : {roles['Canadiens'].mention}\n"
        "⬆️ **Joshua Roy** est rappelé de la LAH.\n⬇️ **Jake Evans** est renvoyé dans la LAH.",
        f"🔄 **Mouvements de personnel** : {nyi} {roles['Islanders'].mention}\n⬆️ **Ethan Bear** est rappelé de la LAH.",
    ]
    assert channel.texts() == []
    assert all(m == bot_module.NO_PINGS for m in moves_channel.mentions())
    assert [a for _, _, a, _ in store.log_entries(guild.id)].count("mouvement SHM") == 3


def test_a_player_going_up_and_down_again_is_announced_each_time(shm_league):
    bot, store, guild, admin, channel, roles, site = shm_league

    async def scenario():
        i, _ = await setup_shm_from_panel(bot, guild, admin, channel, "lnhs_2")
        await pick_moves(i, channel)
        await bot.check_shm()
        for move in (up, down, up):
            site.add_home("MTL", "arrow-circle-up", move("Joshua Roy"))
            await bot.check_shm()
        # Deux fois de suite dans la même lecture aussi.
        site.add_home("MTL", "arrow-circle-down", down("Joshua Roy"))
        site.add_home("MTL", "arrow-circle-up", up("Joshua Roy"))
        await bot.check_shm()
    run(scenario())
    texts = channel.texts()
    assert len(texts) == 4
    assert [t.count("Joshua Roy") for t in texts] == [1, 1, 1, 2]
    assert "renvoyé" in texts[1] and texts[3].index("renvoyé") < texts[3].index("rappelé")


def test_moves_made_while_the_bot_was_off_are_announced_once(shm_league):
    bot, store, guild, admin, channel, roles, site = shm_league

    async def scenario():
        i, _ = await setup_shm_from_panel(bot, guild, admin, channel, "lnhs_2")
        await pick_moves(i, channel)
        await bot.check_shm()
        # Le bot est éteint pendant un mouvement, puis redémarre.
        site.add_home("MTL", "arrow-circle-up", up("Joshua Roy"))
        restarted = DraftBot(store, backup_dir=None, shm_client=site)
        restarted.get_guild = bot.get_guild
        await restarted.check_shm()
        await restarted.check_shm()
        # Plus de 30 actions pendant une panne : les mouvements visibles sont annoncés, mais un
        # mouvement déjà annoncé il y a moins de 24 heures n'est pas répété.
        site.add_home("MTL", "arrow-circle-down", down("Jake Evans"))
        for n in range(30):
            site.add_home("MTL", "list", f"Alignement mis à jour {n}")
        site.home[5] = shm.FeedRow("MTL", "arrow-circle-up", up("Joshua Roy"))
        site.home[6] = shm.FeedRow("MTL", "arrow-circle-down", down("Cole Caufield"))
        await restarted.check_shm()
        await restarted.check_shm()
    run(scenario())
    texts = channel.texts()
    assert texts == [f"🔄 **Mouvements de personnel** : {roles['Canadiens'].mention}\n⬆️ **Joshua Roy** est rappelé de la LAH.",
                     f"🔄 **Mouvements de personnel** : {roles['Canadiens'].mention}\n"
                     "⬇️ **Cole Caufield** est renvoyé dans la LAH."]


def test_moves_are_not_announced_without_a_channel_and_can_be_stopped(shm_league):
    bot, store, guild, admin, channel, roles, site = shm_league

    async def scenario():
        i, _ = await setup_shm_from_panel(bot, guild, admin, channel, "lnhs_2")
        await bot.check_shm()
        site.add_home("MTL", "arrow-circle-up", up("Joshua Roy"))
        await bot.check_shm()
        nothing = list(channel.texts())
        await pick_moves(i, channel)
        site.add_home("MTL", "arrow-circle-down", down("Jake Evans"))
        await bot.check_shm()
        menu = (await open_panel(bot, guild, admin, draft=False)).last
        stopped = await pick_moves(i, None)
        site.add_home("MTL", "arrow-circle-up", up("Cole Caufield"))
        await bot.check_shm()
        return nothing, menu, stopped.last
    nothing, menu, stopped = run(scenario())
    assert nothing == []
    assert "Mouvements AHL/NHL → #transactions" in menu
    assert stopped == "🔕 Les mouvements AHL/NHL ne seront plus annoncés."
    assert len(channel.texts()) == 1 and "Jake Evans" in channel.texts()[0]
    assert store.shm_channels(guild.id)["moves"] is None


def test_moves_channel_is_for_the_bot_owner_and_must_be_usable(shm_league):
    bot, store, guild, admin, channel, roles, site = shm_league
    locked = FakeChannel("verrouillé", bot_allowed=False)
    guild.channels[locked.id] = locked

    async def scenario():
        i, _ = await setup_shm_from_panel(bot, guild, admin, channel, "lnhs_2")
        refused = await pick_moves(i, locked)
        stranger = await pick_moves(i, channel, user=FakeMember(guild, [], admin=True))
        bot.owner_ids = set()
        other = await pick_moves(i, channel)
        return refused.last, stranger, other
    refused, stranger, other = run(scenario())
    assert refused.startswith("🔒 Le bot ne peut pas écrire dans #verrouillé")
    assert stranger.sent == []
    assert "seulement par" in other.last
    assert store.shm_channels(guild.id)["moves"] is None


def test_a_second_server_joining_the_league_does_not_hide_moves_from_the_first(shm_league):
    bot, store, guild, admin, channel, roles, site = shm_league
    other_channel = FakeChannel("transactions")
    other = FakeGuild([FakeRole(name) for name in SHM_ROLES], [other_channel])
    store.approve_guild(other.id, None)
    guilds = {guild.id: guild, other.id: other}
    bot.get_guild = guilds.get
    other_admin = admin_of(other)
    bot.owner_ids.add(other_admin.id)

    async def scenario():
        i, _ = await setup_shm_from_panel(bot, guild, admin, channel, "lnhs_2")
        await pick_moves(i, channel)
        await bot.check_shm()
        site.add_home("MTL", "arrow-circle-up", up("Joshua Roy"))
        # L'autre serveur se branche à la même ligue entre deux lectures.
        j, _ = await setup_shm_from_panel(bot, other, other_admin, other_channel, "lnhs_2")
        await pick_moves(j, other_channel)
        await bot.check_shm()
    run(scenario())
    assert len(channel.texts()) == 1 and "Joshua Roy" in channel.texts()[0]


# La fiche de joueur (/joueur)

def card_league(shm_league):
    bot, store, guild, admin, channel, roles, site = shm_league
    store.set_shm_league(guild.id, "lnhs_2")
    site.rosters["COL"] = shm.parse_roster(SHM_ROSTER_STATS)
    gm = FakeMember(guild, [roles["Canadiens"]])
    return bot, store, guild, gm, site


def test_player_card_is_a_public_image_from_shm(shm_league):
    from PIL import Image
    bot, store, guild, gm, site = card_league(shm_league)
    i = run(command(bot, "joueur", FakeInteraction(guild, gm), "COL|kevin fiala"))
    assert i.response.deferred.get("ephemeral") is not True  # tout le monde voit la fiche
    files = i.edit_kwargs[-1]["attachments"]
    assert len(files) == 1 and files[0].filename == "fiche-kevin-fiala.png"
    assert Image.open(files[0].fp).format == "PNG"
    assert i.last == "🏒 **Kevin Fiala** · Avalanche du Colorado"
    # Une proposition choisie : une seule page lue sur SHM, sans faire toute la liste.
    assert site.roster_requests == [("lnhs_2", "COL")]


def test_player_card_with_a_typed_name_reads_the_league_once(shm_league):
    bot, store, guild, gm, site = card_league(shm_league)
    i = run(command(bot, "joueur", FakeInteraction(guild, gm), "samsonov"))
    assert i.edit_kwargs[-1]["attachments"][0].filename == "fiche-ilya-samsonov.png"
    # Chaque équipe du classement une fois (30 dans cette ligue), et la page de COL pas relue.
    assert len(site.roster_requests) == 30 and len(set(site.roster_requests)) == 30
    run(command(bot, "joueur", FakeInteraction(guild, gm), "fiala"))
    assert len(site.roster_requests) == 30


def test_player_card_falls_back_to_text_if_the_image_fails(shm_league, monkeypatch):
    bot, store, guild, gm, site = card_league(shm_league)

    def broken(*args):
        raise OSError("police introuvable")
    monkeypatch.setattr(bot_module.player_card, "render_png", broken)
    i = run(command(bot, "joueur", FakeInteraction(guild, gm), "COL|kevin fiala"))
    assert "attachments" not in i.edit_kwargs[-1]
    assert "**Kevin Fiala**" in i.last and "4 250 000 $ par saison" in i.last and "```" in i.last


def test_player_card_explains_unknown_and_ambiguous_names(shm_league):
    bot, store, guild, gm, site = card_league(shm_league)
    i = run(command(bot, "joueur", FakeInteraction(guild, gm), "Gretzky"))
    assert "Aucun joueur de la ligue" in i.last and "Gretzky" in i.last
    i = run(command(bot, "joueur", FakeInteraction(guild, gm), "an"))
    assert "Plusieurs joueurs correspondent" in i.last and "liste proposée" in i.last


def test_player_card_when_shm_does_not_answer(shm_league):
    bot, store, guild, gm, site = card_league(shm_league)
    site.roster_error = shm.ShmBlocked(shm.BLOCKED_MESSAGE)
    i = run(command(bot, "joueur", FakeInteraction(guild, gm), "COL|kevin fiala"))
    assert i.last.startswith("❌ Je n'arrive pas à lire SHM") and "anti-robots" in i.last


def test_player_card_needs_shm(shm_league, league):
    # Un serveur pas branché sur SHM, et un bot sans compte SHM.
    bot, store, guild, admin, channel, roles, site = shm_league
    i = run(command(bot, "joueur", FakeInteraction(guild, admin), "fiala"))
    assert "pas encore branché sur SHM" in i.last and "/admin" in i.last and site.roster_requests == []
    bot, store, guild, gm_laval, _, _ = league
    i = run(command(bot, "joueur", FakeInteraction(guild, gm_laval), "fiala"))
    assert "pas encore branché sur SHM" in i.last


def test_player_suggestions_while_typing(shm_league):
    bot, store, guild, gm, site = card_league(shm_league)
    complete = bot.tree.get_command("joueur")._params["joueur"].autocomplete

    async def scenario():
        waiting = await complete(FakeInteraction(guild, gm), "fia")
        await bot.players.load("lnhs_2")
        return waiting, await complete(FakeInteraction(guild, gm), "fia")
    waiting, ready = run(scenario())
    assert len(waiting) == 1 and "Je prépare la liste" in waiting[0].name and waiting[0].value == "fia"
    assert [(c.name, c.value) for c in ready] == [("Kevin Fiala · COL · AG/AD", "COL|kevin fiala")]


def test_no_suggestions_without_shm(league):
    bot, store, guild, gm_laval, _, _ = league
    complete = bot.tree.get_command("joueur")._params["joueur"].autocomplete
    assert run(complete(FakeInteraction(guild, gm_laval), "fia")) == []
