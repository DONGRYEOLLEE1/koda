"""Colors of texts that can be read, whatever theme somebody has chosen."""
from __future__ import annotations

from collections.abc import Iterable

from textual.color import BLACK, WHITE, Color

_LEAST = 4.5            # contrast of a text and its ground, https://www.w3.org/TR/WCAG22/#contrast-minimum
_TELLING = ("foreground", "text-primary", "text-secondary", "text-accent", "text-success", "text-warning", "text-error", *(f"markdown-h{n}-color" for n in range(1, 7)))
_FOOTER = ("footer-key-foreground", "footer-description-foreground")
QUIET = "text-quiet"        # what is said in passing. The text-muted of a theme is no color of its own, and pale in the light ones
_ROW = "row"                # the ground of the row that is chosen in a list


def _light(color: Color) -> float:
    r, g, b = (part / 12.92 if part <= .03928 else ((part + .055) / 1.055) ** 2.4 for part in color.normalized)
    return .2126 * r + .7152 * g + .0722 * b


def contrast(a: Color, b: Color) -> float:
    dark, light = sorted((_light(a), _light(b)))
    return (light + .05) / (dark + .05)


def readable(color: Color, grounds: Iterable[Color]) -> Color:
    """This color, or as much darker or lighter as it takes to be read on all of these."""
    grounds = list(grounds)
    goal = max((BLACK, WHITE), key=lambda end: min(contrast(end, ground) for ground in grounds))
    steps = (color.blend(goal, step / 20) for step in range(20))
    return next((step for step in steps if min(contrast(step, ground) for ground in grounds) >= _LEAST), goal)


def of_terminal(theme: dict[str, str]) -> bool:
    """Whether a theme takes the colors of the terminal. Nobody knows what they look like."""
    return any(theme[name].startswith("ansi_") for name in ("background", "foreground"))


def for_texts(theme: dict[str, str]) -> dict[str, str]:
    """What becomes of the variables of a theme."""
    if of_terminal(theme):
        return {QUIET: "ansi_bright_black", _ROW: "ansi_default"}
    ground, text, panel, accent = (Color.parse(theme[name]) for name in ("background", "foreground", "panel", "accent"))
    of_theme = lambda names: {name: Color.parse(theme[name]) for name in names if name in theme and not theme[name].startswith("auto")}
    grounds = [ground, Color.parse(theme["surface"]), panel, panel.blend(text, .1)]             # the last one is the row of the open session
    told = {name: readable(color, grounds) for name, color in (of_theme(_TELLING) | {QUIET: text.blend(ground, .4)}).items()}
    rows = (panel.blend(accent, share / 100) for share in range(30, 10, -2))            # as strong as the words on it allow
    row = next((row for row in rows if min(contrast(color, row) for color in told.values()) >= _LEAST - .2), panel.blend(accent, .12))
    footer = {name: readable(color, [Color.parse(theme.get("footer-background", theme["panel"]))]) for name, color in of_theme(_FOOTER).items()}
    return {name: color.hex for name, color in (told | footer | {_ROW: row}).items()}
