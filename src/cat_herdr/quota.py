"""Read-only quota bars from files another tool writes: one JSON file per vendor."""

import curses
import json
import os
import re
import time
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path

VENDORS = (("Claude", "claude.json", "cc"), ("Codex", "codex.json", "codex"))
MAX_FILE_BYTES = 64 * 1024
MAX_WINDOWS = 6
STALE_AFTER = 15 * 60
WEEK = 7 * 86400
BAR_CELLS = 12
MAX_BAR_CELLS = 36
BLOCKS = " ▏▎▍▌▋▊▉"
PLATE, BLUE, ORANGE, RED, OVER, UNDER = 235, 25, 130, 160, 88, 65
PACE_VISIBLE = 0.02
UNPRINTABLE = re.compile(r"[^\x20-\x7e]")


@dataclass(frozen=True)
class QuotaWindow:
    tag: str
    percent: float
    reset: float
    weekly: bool


@dataclass(frozen=True)
class Vendor:
    name: str
    source: str
    observed: float
    windows: tuple


def quota_dir():
    override = os.environ.get("AI_QUOTA_DIR")
    if override:
        return Path(override).expanduser()
    base = os.environ.get("XDG_STATE_HOME") or Path.home() / ".local" / "state"
    return Path(base) / "ai-quota"


def instant(value):
    if not isinstance(value, str) or len(value) > 40:
        return None
    try:
        moment = datetime.fromisoformat(value.replace("Z", "+00:00"))
        return moment.timestamp() if moment.tzinfo else None
    except (ValueError, OverflowError):
        return None


def window_tag(label):
    label = label.strip()
    lowered = label.lower()
    if lowered == "5-hour":
        return "5h"
    if lowered == "weekly":
        return "wk"
    scoped = re.fullmatch(r"weekly \((.+)\)", lowered)
    return (label[8:-1].strip() if scoped else label)[:8]


def read_vendor(path, name, source, now):
    try:
        with path.open("rb") as stream:
            data = json.loads(stream.read(MAX_FILE_BYTES))
    except (OSError, ValueError, RecursionError):
        return None
    if not isinstance(data, dict) or not isinstance(data.get("windows"), list):
        return None
    observed = instant(data.get("observed_at"))
    if observed is None:
        return None
    windows = []
    for entry in data["windows"][:MAX_WINDOWS]:
        if not isinstance(entry, dict):
            return None
        label, percent, reset = entry.get("label"), entry.get("utilization"), instant(entry.get("resets_at"))
        if (not isinstance(label, str) or type(percent) not in (int, float) or not 0 <= percent <= 1000
                or reset is None or UNPRINTABLE.search(label) or not window_tag(label)):
            return None
        if reset > now:
            windows.append(QuotaWindow(window_tag(label), percent, reset, label.strip().lower().startswith("weekly")))
    return Vendor(name, source, observed, tuple(windows)) if windows else None


def read_quota(now=None):
    """The vendors with a readable quota file and a window still running; none when there is no such file."""
    now = time.time() if now is None else now
    folder = quota_dir()
    found = (read_vendor(folder / filename, name, source, now) for name, filename, source in VENDORS)
    return tuple(vendor for vendor in found if vendor)


def time_left(seconds):
    minutes = max(0, int(seconds // 60))
    days, hours = divmod(minutes // 60, 24)
    if days:
        return f"{days}d {hours}h"
    return f"{minutes // 60}h {minutes % 60}m" if minutes >= 60 else f"{minutes}m"


def quota_palette(first):
    """White labels on dark tracks, plus two-colour cells at fractional boundaries."""
    if curses.COLORS < 256:
        return {}
    fills = (BLUE, ORANGE, RED)
    pairs = [(231, bg) for bg in (*fills, OVER, UNDER, PLATE)]
    pairs.extend((fg, bg) for fg in fills for bg in (OVER, UNDER, PLATE))
    pairs.extend([(OVER, PLATE), (UNDER, PLATE)])
    if first + len(pairs) > min(256, curses.COLOR_PAIRS):
        return {}
    palette = {}
    for pair, (fg, bg) in enumerate(pairs, first):
        curses.init_pair(pair, fg, bg)
        palette[fg, bg] = curses.color_pair(pair)
    return palette


def coloured_bar(text, used, elapsed, fill, palette, dim=0):
    """A block can split a space into two colours, but cannot share a cell with a digit."""
    gap = OVER if used > elapsed else UNDER

    def boundary(fraction):
        position = fraction * len(text)
        if position < len(text) and text[int(position)] != " ":
            return round(position) * 8
        return round(position * 8)

    shared, end = sorted(map(boundary, (used, elapsed)))
    if shared == end and shared >= 8 and abs(used - elapsed) >= PACE_VISIBLE:
        # A small pace difference under the label still needs a visible band.
        shared -= 8
    spans = []
    for index, char in enumerate(text):
        start = index * 8
        left = min(8, max(0, shared - start))
        right = min(8, max(0, end - start))
        if 0 < left < right and right >= 6:
            # Both boundaries can land in one cell early in the week. Keep both colours.
            char, colours = BLOCKS[left], (fill, gap)
        elif 0 < right < 8:
            # For a short three-colour cell preserve the outer edge and the larger band.
            char, colours = BLOCKS[right], (fill if left >= right - left else gap, PLATE)
        else:
            colours = (231, fill if left >= 4 else gap if right >= 4 else PLATE)
        # Dimming a fractional block blends its foreground fill into the pace band.
        style = palette[colours] | (dim if colours[0] == 231 else 0)
        if spans and spans[-1][1] == style:
            spans[-1] = (spans[-1][0] + char, style)
        else:
            spans.append((char, style))
    return spans


def bar_spans(window, palette, now, dim=0, cells=BAR_CELLS, countdown=True):
    used = min(1.0, window.percent / 100)
    elapsed = min(1.0, max(0.0, 1 - (window.reset - now) / WEEK)) if window.weekly else used
    shown = round(window.percent)
    label = f"{shown}%"
    if countdown:
        label += " " + time_left(window.reset - now)
    text = label.center(cells)[:cells]
    if (231, PLATE) in palette:
        fill = RED if shown >= 90 else ORANGE if shown >= 70 else BLUE
        body = coloured_bar(text, used, elapsed, fill, palette, dim)
    else:
        body = [(part, style | dim) for part, style in basic_bar(text, used, elapsed, shown, palette)]
    return [("▕", dim), *body, ("▏", dim)]


def basic_bar(text, used, elapsed, shown, palette):
    """Terminals without distinct foreground/background pairs use whole reversed cells."""
    colour = curses.COLOR_RED if shown >= 90 else "orange" if shown >= 70 else curses.COLOR_BLUE
    fill = palette.get(colour, 0) | curses.A_REVERSE
    filled, gap_end = sorted(round(f * len(text)) for f in (used, elapsed))
    if used > elapsed:
        gap = palette.get(curses.COLOR_RED, 0) | curses.A_REVERSE | curses.A_BOLD
    else:
        gap = palette.get("pace", palette.get(curses.COLOR_GREEN, 0) | curses.A_DIM) | curses.A_REVERSE
    if filled == gap_end and filled and abs(used - elapsed) >= PACE_VISIBLE:
        if filled == 1 and used < elapsed:
            gap_end += 1
        else:
            filled -= 1
    return [(part, style) for part, style in ((text[:filled], fill), (text[filled:gap_end], gap),
                                               (text[gap_end:], 0)) if part]


def vendor_spans(vendor, palette, now, tags, fullest, stale_note, cells=BAR_CELLS):
    stale = now - vendor.observed > STALE_AFTER
    dim = curses.A_DIM if stale else 0
    windows = vendor.windows
    if fullest:
        windows = (max(windows, key=lambda item: item.percent),)
    spans = [(vendor.name, palette.get(("provider", vendor.source), 0) | dim)]
    weekly_resets = {w.reset for w in windows if w.weekly and w.tag == "wk"}
    for window in windows:
        spans.append((f" {window.tag}" if tags else " ", dim))
        duplicate = (tags and window.weekly and window.tag.lower() == "fable"
                     and window.reset in weekly_resets)
        spans.extend(bar_spans(window, palette, now, dim, cells, countdown=not duplicate))
    if stale and stale_note:
        spans.append((" (stale)", dim))
    return spans


def quota_header(vendors, width, palette, now=None):
    """The header line as (text, style) spans, or None when not even one vendor's fullest bar fits."""
    now = time.time() if now is None else now
    vendors = [vendor for vendor in vendors
               if any(window.reset > now for window in vendor.windows)]
    vendors = [Vendor(v.name, v.source, v.observed, tuple(w for w in v.windows if w.reset > now)) for v in vendors]
    if not vendors:
        return None

    def line(chosen, tags, fullest, stale_note, cells=BAR_CELLS):
        spans = []
        for vendor in chosen:
            if spans:
                spans.append(("  ", 0))
            spans.extend(vendor_spans(vendor, palette, now, tags, fullest, stale_note, cells))
        return spans

    most_used = max(vendors, key=lambda vendor: max(window.percent for window in vendor.windows))
    for chosen, tags, fullest, stale_note in ((vendors, True, False, True), (vendors, False, False, True),
                                               (vendors, False, True, True), (vendors, False, True, False),
                                               ([most_used], False, True, False)):
        spans = line(chosen, tags, fullest, stale_note)
        room = width - sum(len(text) for text, _ in spans)
        if room >= 0:
            count = sum(1 if fullest else len(v.windows) for v in chosen)
            cells = min(MAX_BAR_CELLS, BAR_CELLS + room // count)
            return spans if cells == BAR_CELLS else line(chosen, tags, fullest, stale_note, cells)
    return None
