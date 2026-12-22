"""Curses presentation layer for the Fleetwright Home console (no IO outside curses)."""
import curses
import unicodedata
from collections.abc import Sequence

_DROP = {"Cc", "Cf", "Cs", "Co", "Cn", "Zl", "Zp"}
_MIN_H, _MIN_W, _WIDE = 8, 24, 96


def _clean(text: str) -> str:
    out = []
    for ch in str(text):
        if ch in "\t\n\r\v\f":
            out.append(" ")
        elif unicodedata.category(ch) not in _DROP:  # drops ESC and other controls
            out.append(ch)
    return "".join(out)


def _cw(ch: str) -> int:
    if unicodedata.combining(ch) or unicodedata.category(ch) in ("Mn", "Me"):
        return 0
    return 2 if unicodedata.east_asian_width(ch) in "WF" else 1


def _width(text: str) -> int:
    return sum(_cw(ch) for ch in text)


def fit(text: str, width: int) -> str:
    clean = _clean(text)
    if width <= 0:
        return ""
    if _width(clean) <= width:
        return clean
    used, out = 0, []
    for ch in clean:
        used += _cw(ch)
        if used > width - 1:
            break
        out.append(ch)
    return "".join(out) + "…"


def _pad(text: str, width: int) -> str:
    fitted = fit(text, width)
    return fitted + " " * max(0, width - _width(fitted))


def wrap(text: str, width: int) -> list[str]:
    if width <= 0:
        return []
    out, line = [], ""
    for word in _clean(text).split():
        while _width(word) > width:  # hard-break words longer than the pane
            if line:
                out.append(line)
                line = ""
            used = n = 0
            for ch in word:
                if used + _cw(ch) > width and n:
                    break
                used, n = used + _cw(ch), n + 1
            out.append(word[:n])
            word = word[n:]
        candidate = f"{line} {word}" if line and word else line or word
        if _width(candidate) <= width:
            line = candidate
        else:
            out.append(line)
            line = word
    if line or not out:
        out.append(line)
    return out


def palette() -> dict[str, int]:
    colors = {"header": curses.A_BOLD, "active": curses.A_REVERSE, "muted": curses.A_DIM,
              "selected": curses.A_REVERSE, "accent": curses.A_BOLD,
              "detail": curses.A_NORMAL, "normal": curses.A_NORMAL}
    try:
        curses.start_color()
        if not curses.has_colors() or curses.COLORS < 8:
            return colors
        try:
            curses.use_default_colors()
            background = -1
        except curses.error:
            background = curses.COLOR_BLACK
        curses.init_pair(1, curses.COLOR_CYAN, background)
        curses.init_pair(2, curses.COLOR_BLACK, curses.COLOR_CYAN)
        curses.init_pair(3, curses.COLOR_WHITE, curses.COLOR_BLUE)
        colors.update(header=curses.color_pair(1) | curses.A_BOLD, active=curses.color_pair(2),
                      selected=curses.color_pair(3) | curses.A_BOLD, accent=curses.color_pair(1))
    except curses.error:
        pass
    return colors


def write_line(window, y: int, x: int, text: str, width: int, attr: int = 0) -> None:
    height, total = window.getmaxyx()
    if not (0 <= y < height and 0 <= x < total):
        return
    limit = min(width, total - x - (1 if y == height - 1 else 0))  # skip lower-right cell
    fitted = fit(text, limit)
    if fitted:
        try:
            window.addstr(y, x, fitted, attr)
        except (curses.error, ValueError):
            pass


def _too_small(window, colors) -> bool:
    height, width = window.getmaxyx()
    if height >= _MIN_H and width >= _MIN_W:
        return False
    write_line(window, 0, 0, "Terminal too small", width, colors.get("muted", 0))
    return True


def _list_pane(window, colors, y, x, width, height, title, rows, selected):
    position = f"  {selected + 1}/{len(rows)}" if 0 <= selected < len(rows) else ""
    write_line(window, y, x, _clean(title).upper() + position, width, colors.get("accent", 0))
    visible = height - 1
    if not rows and visible > 0:
        write_line(window, y + 1, x, "No items", width, colors.get("muted", 0))
    first = max(0, min(selected - visible // 2, len(rows) - visible))  # keep selection in view
    for line, index in enumerate(range(first, min(len(rows), first + max(0, visible)))):
        chosen = index == selected
        text = _pad(("> " if chosen else "  ") + _clean(rows[index]), width)
        write_line(window, y + 1 + line, x, text, width,
                   colors.get("selected" if chosen else "normal", 0))


def _detail_pane(window, colors, y, x, width, height, details):
    write_line(window, y, x, "DETAILS", width, colors.get("accent", 0))
    lines = [part for item in details for part in wrap(item, width)]
    visible = height - 1
    if len(lines) > visible:
        lines = lines[:max(0, visible - 1)] + ["…"]
    for line, text in enumerate(lines[:max(0, visible)]):
        write_line(window, y + 1 + line, x, text, width, colors.get("detail", 0))


def draw(window, colors: dict[str, int], *, brand: str, tabs: Sequence[str], shortcuts: Sequence[str], active: int, context: str,
         title: str, rows: Sequence[str], selected: int, details: Sequence[str],
         status: str, footer: str) -> None:
    """Render one full frame; the controller is responsible for refreshing the window."""
    window.erase()
    if _too_small(window, colors):
        return
    height, width = window.getmaxyx()
    margin = 3 if width >= _WIDE else 2 if width >= 40 else 1
    inner = width - 2 * margin
    write_line(window, 0, margin, brand, inner, colors.get("header", 0))
    write_line(window, 1, margin, context, inner, colors.get("muted", 0))
    labels = [f" {key} {fit(tab, 18)} " for key, tab in zip(shortcuts, tabs, strict=True)]
    first = 0
    while first < active < len(labels) and sum(_width(s) + 1 for s in labels[first:active + 1]) > inner:
        first += 1
    x = margin
    for index in range(first, len(labels)):
        if x >= margin + inner:
            break
        attr = colors.get("active" if index == active else "muted", 0)
        write_line(window, 2, x, labels[index], margin + inner - x, attr)
        x += _width(labels[index]) + 1
    top, body = 4, height - 6
    if width >= _WIDE:
        left = inner * 2 // 5
        _list_pane(window, colors, top, margin, left, body, title, rows, selected)
        _detail_pane(window, colors, top, margin + left + 3, inner - left - 3, body, details)
    elif details and body >= 5:  # stack: list above, details below, one spacer line
        upper = max(3, min(len(rows) + 2, body - body // 2))
        _list_pane(window, colors, top, margin, inner, upper - 1, title, rows, selected)
        _detail_pane(window, colors, top + upper, margin, inner, body - upper, details)
    else:
        _list_pane(window, colors, top, margin, inner, body, title, rows, selected)
    write_line(window, height - 2, margin, status, inner, colors.get("accent", 0))
    write_line(window, height - 1, margin, footer, inner, colors.get("muted", 0))


def draw_document(window, colors: dict[str, int], heading: str, lines: Sequence[str],
                  offset: int, footer: str, *, column: int = 0) -> None:
    """Render a full-width document page; the caller owns the scroll offset."""
    window.erase()
    if _too_small(window, colors):
        return
    height, width = window.getmaxyx()
    margin = 2 if width >= 40 else 1
    inner = width - 2 * margin
    start = max(0, min(int(offset), max(0, len(lines) - 1)))
    shown = lines[start:start + height - 4]
    span = f"  {start + 1}-{start + len(shown)}/{len(lines)}" if shown else ""
    write_line(window, 0, margin, _clean(heading).upper() + span, inner, colors.get("header", 0))
    for line, text in enumerate(shown):
        cleaned = _clean(text)
        if column:
            start = 0
            for index, character in enumerate(cleaned):
                start += _cw(character)
                if start > column:
                    cleaned = cleaned[index:]
                    break
            else:
                cleaned = ""
        write_line(window, 2 + line, margin, cleaned, inner, colors.get("normal", 0))
    write_line(window, height - 1, margin, footer, inner, colors.get("muted", 0))
