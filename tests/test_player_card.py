"""La fiche d'un joueur en image (/joueur)."""

import io
from pathlib import Path

from PIL import Image

from draft_bot import player_card, shm, trade_card
from draft_bot.transactions import PlayerLine

ROSTER = shm.parse_roster((Path(__file__).parent / "fixtures" / "shm_effectifs_stats.html").read_text(encoding="utf-8"))


def open_png(data):
    assert data[:8] == b"\x89PNG\r\n\x1a\n"
    return Image.open(io.BytesIO(data))


def colors(image):
    return {color for _, color in image.convert("RGB").getcolors(1_000_000)}


def test_card_of_a_skater_has_the_team_colors_and_every_rating():
    fiala = ROSTER["kevin fiala"]
    image = open_png(player_card.render_png(fiala, "COL", "Colorado Avalanches", "COL"))
    assert image.width == trade_card.WIDTH
    assert trade_card.hex_rgb(trade_card.TEAM_COLORS["COL"][0]) in colors(image)
    big, detail = player_card.split_ratings(fiala)
    assert big == [("GLOBALE", "82"), ("POTENTIEL", "88"), ("ATTAQUE", "87"), ("DÉFENSE", "82")]
    assert [name for name, _ in detail] == ["Bagarre", "Tir", "Passes", "Maniement", "Intensité", "Positionnement",
                                            "Mise en échec", "Patin", "Endurance", "Pénalité", "Mises au jeu",
                                            "Leadership", "Force"]


def test_goalie_ratings_have_goalie_names_and_his_hand():
    samsonov = ROSTER["ilya samsonov"]
    _, detail = player_card.split_ratings(samsonov)
    names = [name for name, _ in detail]
    assert names[1:3] == ["Mitaine", "Bloqueur"] and "Jambières" in names and "Rebonds" in names
    assert "Tir" not in names and "Mises au jeu" not in names
    assert player_card.info_text(samsonov) == "G · 24 ans · Gaucher"
    open_png(player_card.render_png(samsonov, "COL", "Colorado Avalanches", "COL"))


def test_farm_and_junior_players_say_where_they_play():
    assert ROSTER["andrew mangiapane"].level == "AHL"
    assert player_card.info_text(ROSTER["andrew mangiapane"]) == "AG/AD · 24 ans · San Antonio Rampages (AHL)"
    assert ROSTER["daniel griesser"].level == "Junior"
    assert player_card.level_text(ROSTER["daniel griesser"]) == "JUNIOR"


def test_contract_text():
    assert player_card.contract_text(ROSTER["kevin fiala"]) == "4 250 000 $ par saison  ·  1 an restant"
    assert player_card.contract_text(ROSTER["pavel buchnevich"]) == "4 250 000 $ par saison  ·  7 ans restants"
    # Un junior (0 an) : seulement le salaire.
    assert player_card.contract_text(ROSTER["daniel griesser"]) == "100 000 $ par saison"
    assert player_card.contract_text(PlayerLine("X", "C", "", "", "", ())) == ""
    assert player_card.years_left("?") == ""


def test_unusual_players_still_give_an_image():
    cases = [
        # Équipe inconnue (pas de couleurs connues), aucune cote, aucun contrat.
        (PlayerLine("Joueur 🏒 Inconnu", "", "", "", "", ()), None, "🐻 Ours"),
        # Un nom très long, des cotes qui ne sont pas des nombres, une cote inconnue.
        (PlayerLine("X" * 200, "D", "33", "1 000 000", "3", (("OA", "??"), ("ZZ", "abc"), ("SH", "150"))),
         "MTL", "Montréal"),
        # Seulement les cotes détaillées, sans grosses cases, nombre impair.
        (PlayerLine("Y", "C", "20", "", "2", (("SH", "70"), ("PL", "65"), ("SK", "0"))), "EDM", None),
        # Une ligue où la cote globale s'appelle OVR.
        (PlayerLine("Z", "C", "20", "", "", (("OVR", "77"), ("SH", "70"))), "TOR", "Toronto"),
    ]
    heights = []
    for line, team, name in cases:
        image = open_png(player_card.render_png(line, team, name))
        heights.append(image.height)
    assert heights[0] < heights[1]  # sans cotes, l'image est plus petite
    assert player_card.split_ratings(cases[3][0])[0] == [("GLOBALE", "77")]


def test_unknown_label_uses_the_shm_title_then_the_label():
    line = PlayerLine("X", "C", "", "", "", (("QQ", "50"), ("RR", "60")), titles=("Vitesse", ""))
    assert [name for name, _ in player_card.split_ratings(line)[1]] == ["Vitesse", "RR"]


def test_text_answer_when_the_image_cannot_be_made():
    text = player_card.text_answer(ROSTER["kevin fiala"], "Avalanche du Colorado")
    assert text.startswith("🏒 **Kevin Fiala** · Avalanche du Colorado (NHL)")
    assert "4 250 000 $ par saison" in text and "```" in text and " 82" in text
    assert len(text) < 2000
