"""La fiche d'un joueur en image (PNG), pour la commande /joueur.

Même style que l'image des transactions (`trade_card`) : un bandeau aux couleurs de l'équipe,
le nom du joueur, sa position et son âge, son contrat, quatre grosses cases (Globale, Potentiel,
Attaque, Défense) puis toutes ses cotes SHM avec leur nom en français et une petite barre.
Si l'image ne peut pas être faite, le bot répond en texte (rien n'est bloqué).
"""

import io

from . import trade_card, transactions
from .storage import normalize
from .trade_card import BACKGROUND, LINE, MARGIN, MUTED, PANEL, TEXT, WIDTH, clean, rating_color, text_on

# Les grosses cases, dans cet ordre : (titre de la colonne SHM, nom affiché).
BIG = (("OA", "GLOBALE"), ("POT", "POTENTIEL"), ("OFF", "ATTAQUE"), ("DEF", "DÉFENSE"))
BIG_LABELS = {"oa", "ovr", "pot", "off", "def"}
# Le nom de chaque cote d'un joueur ; un gardien a ses propres cotes sous les mêmes colonnes.
SKATER_NAMES = {
    "FI": "Bagarre", "SH": "Tir", "PL": "Passes", "ST": "Maniement", "CH": "Intensité",
    "PO": "Positionnement", "HI": "Mise en échec", "SK": "Patin", "EN": "Endurance", "PE": "Pénalité",
    "FA": "Mises au jeu", "LE": "Leadership", "SR": "Force",
}
GOALIE_NAMES = {**SKATER_NAMES, "GL": "Mitaine", "BL": "Bloqueur", "PA": "Jambières", "AN": "Angles",
                "AG": "Agilité", "FA": "Rebonds"}

HEADER_H = 92
BAND_H = 64
PAD = 24
NAME_H = 46
INFO_H = 34
CONTRACT_H = 62
TILES_H = 96
DETAIL_TITLE_H = 46
ROW_H = 36
FOOTER_H = 50
SECTION = "#1F2530"


def is_goalie(line: transactions.PlayerLine) -> bool:
    return line.position.split("/")[0].strip().upper() == "G"


def rating_name(line: transactions.PlayerLine, index: int) -> str:
    """Le nom français d'une cote : le nôtre s'il est connu, sinon celui de SHM, sinon son titre."""
    label = line.ratings[index][0]
    names = GOALIE_NAMES if is_goalie(line) else SKATER_NAMES
    if label.upper() in names:
        return names[label.upper()]
    if index < len(line.titles) and line.titles[index]:
        return clean(line.titles[index])
    return clean(label)


def split_ratings(line: transactions.PlayerLine) -> tuple[list[tuple[str, str]], list[tuple[str, str]]]:
    """(grosses cases, cotes détaillées) : chaque fois (nom affiché, valeur)."""
    by_label = {normalize(label): value for label, value in line.ratings}
    big = [(title, by_label[normalize(label)]) for label, title in BIG if normalize(label) in by_label]
    if not any(title == "GLOBALE" for title, _ in big) and "ovr" in by_label:
        big.insert(0, ("GLOBALE", by_label["ovr"]))
    detail = [(rating_name(line, i), value) for i, (label, value) in enumerate(line.ratings)
              if normalize(label) not in BIG_LABELS]
    return big, detail


def years_left(years: str) -> str:
    try:
        number = int(years)
    except ValueError:
        return ""
    if number <= 0:
        return ""
    plural = "s" if number > 1 else ""
    return f"{number} an{plural} restant{plural}"


def contract_text(line: transactions.PlayerLine) -> str:
    """« 4 250 000 $ par saison  ·  1 an restant », avec seulement ce qui est connu."""
    parts = [f"{line.salary} $ par saison"] if line.salary else []
    if years_left(line.years):
        parts.append(years_left(line.years))
    return "  ·  ".join(parts)


def info_text(line: transactions.PlayerLine) -> str:
    """« AG/AD · 24 ans », la main d'un gardien, et le club-école d'un joueur de la AHL."""
    parts = [line.position] if line.position else []
    if line.age:
        parts.append(f"{line.age} ans")
    if line.catch and line.catch != "-":
        parts.append(line.catch)
    if line.level == "AHL" and line.group:
        parts.append(f"{line.group} (AHL)")
    return " · ".join(clean(part) for part in parts)


def level_text(line: transactions.PlayerLine) -> str:
    return (line.level or "").upper()


def text_answer(line: transactions.PlayerLine, team_name: str) -> str:
    """La fiche en texte, quand l'image ne peut pas être faite."""
    contract = contract_text(line)
    lines = [f"🏒 **{line.name}** · {team_name}" + (f" ({line.level})" if line.level else "")]
    if contract:
        lines.append(f"Contrat : {contract}")
    lines.append("```\n" + transactions.player_block(line).replace("`", "'") + "\n```")
    return "\n".join(lines)


def render_png(line: transactions.PlayerLine, team: str | None, team_name: str | None, code: str = "") -> bytes:
    """L'image PNG de la fiche. `team` : le code LNH de l'équipe (pour ses couleurs), ou None ;
    `code` : le code de l'équipe sur SHM, écrit dans l'en-tête."""
    from PIL import Image, ImageDraw, ImageFont

    fonts = trade_card._Fonts()
    name_font = ImageFont.truetype(str(trade_card.BOLD), 34)
    info_font = ImageFont.truetype(str(trade_card.REGULAR), 18)
    contract_font = ImageFont.truetype(str(trade_card.BOLD), 22)
    tile_font = ImageFont.truetype(str(trade_card.BOLD), 36)
    detail_font = ImageFont.truetype(str(trade_card.REGULAR), 17)
    value_font = ImageFont.truetype(str(trade_card.BOLD), 18)

    big, detail = split_ratings(line)
    contract = contract_text(line)
    rows = (len(detail) + 1) // 2
    block_h = (BAND_H + PAD + NAME_H + INFO_H + (CONTRACT_H if contract else 0) + (TILES_H if big else 0)
               + (DETAIL_TITLE_H + rows * ROW_H if detail else 0) + PAD)
    height = HEADER_H + block_h + FOOTER_H
    image = Image.new("RGB", (WIDTH, height), BACKGROUND)
    draw = ImageDraw.Draw(image)
    inner = WIDTH - 2 * MARGIN
    primary, secondary = trade_card.TEAM_COLORS.get(team, trade_card.UNKNOWN_COLORS)
    on_primary = text_on(primary)

    # L'en-tête : « FICHE DE JOUEUR » puis le code de l'équipe.
    label = "FICHE DE JOUEUR"
    label_w = int(draw.textlength(label, font=fonts.label)) + 28
    draw.rounded_rectangle((MARGIN, 26, MARGIN + label_w, 50), radius=5, fill=TEXT)
    draw.text((MARGIN + label_w // 2, 38), label, font=fonts.label, fill=BACKGROUND, anchor="mm")
    draw.text((MARGIN + label_w + 18, 38), clean(code or team or "")[:6], font=fonts.title, fill=TEXT, anchor="lm")
    draw.line((MARGIN, HEADER_H - 16, WIDTH - MARGIN, HEADER_H - 16), fill=LINE, width=2)

    # Le bloc : bandeau aux couleurs de l'équipe, comme pour les transactions.
    y = HEADER_H
    draw.rounded_rectangle((MARGIN, y, WIDTH - MARGIN, y + block_h), radius=14, fill=PANEL)
    draw.rounded_rectangle((MARGIN, y, WIDTH - MARGIN, y + BAND_H - 4), radius=14, fill=primary)
    draw.rectangle((MARGIN, y + BAND_H - 18, WIDTH - MARGIN, y + BAND_H - 4), fill=primary)
    draw.rectangle((MARGIN, y + BAND_H - 4, WIDTH - MARGIN, y + BAND_H), fill=secondary)
    cx, cy, r = MARGIN + 40, y + (BAND_H - 4) // 2, 24
    draw.ellipse((cx - r, cy - r, cx + r, cy + r), fill=secondary, outline=on_primary, width=2)
    draw.text((cx, cy), (team or "?")[:3], font=fonts.badge, fill=text_on(secondary), anchor="mm")
    name = trade_card.FRENCH_NAMES.get(team) or clean(team_name or "") or "Équipe inconnue"
    draw.text((MARGIN + 80, cy), trade_card._fit(draw, name.upper(), fonts.team, inner - 220),
              font=fonts.team, fill=on_primary, anchor="lm")
    draw.text((WIDTH - MARGIN - 20, cy), level_text(line), font=fonts.label, fill=on_primary, anchor="rm")

    x = MARGIN + 24
    right = WIDTH - MARGIN - 24
    ey = y + BAND_H + PAD
    draw.text((x, ey), trade_card._fit(draw, clean(line.name) or "Joueur inconnu", name_font, right - x),
              font=name_font, fill=TEXT)
    ey += NAME_H
    draw.text((x, ey), trade_card._fit(draw, info_text(line), info_font, right - x), font=info_font, fill=MUTED)
    ey += INFO_H

    if contract:
        # Le contrat : une bande discrète avec un liseré à la couleur de l'équipe.
        draw.rounded_rectangle((x, ey, right, ey + CONTRACT_H - 16), radius=8, fill=SECTION)
        draw.rectangle((x, ey, x + 5, ey + CONTRACT_H - 16), fill=primary)
        middle = ey + (CONTRACT_H - 16) // 2
        draw.text((x + 20, middle), "CONTRAT", font=fonts.label, fill=MUTED, anchor="lm")
        draw.text((x + 110, middle), trade_card._fit(draw, contract, contract_font, right - x - 130),
                  font=contract_font, fill=TEXT, anchor="lm")
        ey += CONTRACT_H

    if big:
        # Les grosses cases : la cote globale ressort aux couleurs de l'équipe.
        gap = 12
        tile_w = (right - x - gap * (len(big) - 1)) // len(big)
        for i, (title, value) in enumerate(big):
            left = x + i * (tile_w + gap)
            overall = title == "GLOBALE"
            draw.rounded_rectangle((left, ey, left + tile_w, ey + TILES_H - 12), radius=10,
                                   fill=primary if overall else SECTION)
            draw.text((left + tile_w // 2, ey + 22), title, font=fonts.label,
                      fill=on_primary if overall else MUTED, anchor="mm")
            draw.text((left + tile_w // 2, ey + 54), clean(value)[:3], font=tile_font,
                      fill=on_primary if overall else rating_color(value), anchor="mm")
        ey += TILES_H

    if detail:
        ey += 20
        draw.text((x, ey), "COTES DÉTAILLÉES", font=fonts.label, fill=MUTED)
        ey += DETAIL_TITLE_H - 20
        column_gap = 30
        column_w = (right - x - column_gap) // 2
        name_w = 200
        for i, (title, value) in enumerate(detail):
            column, row = divmod(i, rows)
            left = x + column * (column_w + column_gap)
            top = ey + row * ROW_H
            draw.text((left, top + 12), trade_card._fit(draw, title, detail_font, name_w - 10),
                      font=detail_font, fill=TEXT, anchor="lm")
            bar_x, bar_w = left + name_w, column_w - name_w - 50
            draw.rounded_rectangle((bar_x, top + 6, bar_x + bar_w, top + 18), radius=6, fill=LINE)
            try:
                number = max(0, min(100, int(value)))
            except ValueError:
                number = 0
            if number:
                draw.rounded_rectangle((bar_x, top + 6, bar_x + max(12, bar_w * number // 100), top + 18), radius=6,
                                       fill=rating_color(value) if number >= 60 else "#5A6475")
            draw.text((left + column_w, top + 12), clean(value)[:3], font=value_font, fill=rating_color(value),
                      anchor="rm")

    draw.text((WIDTH // 2, height - 24), "Hockey Sims Tools  ·  données SHM", font=fonts.footer,
              fill=MUTED, anchor="mm")
    out = io.BytesIO()
    image.save(out, format="PNG", optimize=True)
    return out.getvalue()
