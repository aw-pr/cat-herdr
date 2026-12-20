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


def bar_spans(window, palette, now, dim=0):
    """The cells of one bar: its label over a fill of percent used, with pace on a weekly window."""
    used = min(1.0, window.percent / 100)
    shown = round(window.percent)
    colour = curses.COLOR_RED if shown >= 90 else "orange" if shown >= 70 else curses.COLOR_BLUE
    fill = palette.get(colour, 0) | curses.A_REVERSE
    filled = round(used * BAR_CELLS)
    gap_end, gap = filled, 0
    if window.weekly:
        elapsed = min(1.0, max(0.0, (WEEK - (window.reset - now)) / WEEK))
        paced = round(elapsed * BAR_CELLS)
        if used > elapsed:
            gap = palette.get(curses.COLOR_RED, 0) | curses.A_REVERSE | curses.A_BOLD
        else:
            gap = palette.get("pace", palette.get(curses.COLOR_GREEN, 0) | curses.A_DIM) | curses.A_REVERSE
        filled, gap_end = min(filled, paced), max(filled, paced)
        # A gap too small for a whole cell still gets one, so being slightly ahead or behind shows.
        # Taking that cell from a one-cell fill would make a used window look untouched.
        if filled == gap_end and filled and abs(used - elapsed) >= PACE_VISIBLE:
            if filled == 1 and used < elapsed:
                gap_end += 1
            else:
                filled -= 1
    text = f"{shown}% {time_left(window.reset - now)}".center(BAR_CELLS)[:BAR_CELLS]
    spans = [("▕", dim)]
    for start, end, style in ((0, filled, fill), (filled, gap_end, gap), (gap_end, BAR_CELLS, 0)):
        if end > start:
            spans.append((text[start:end], style | dim))
    return spans + [("▏", dim)]


def vendor_spans(vendor, palette, now, tags, fullest, stale_note):
    stale = now - vendor.observed > STALE_AFTER
    dim = curses.A_DIM if stale else 0
    windows = vendor.windows
    if fullest:
        windows = (max(windows, key=lambda item: item.percent),)
    spans = [(vendor.name, palette.get(("provider", vendor.source), 0) | dim)]
    for window in windows:
        spans.append((f" {window.tag}" if tags else " ", dim))
        spans.extend(bar_spans(window, palette, now, dim))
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

    def line(chosen, tags, fullest, stale_note):
        spans = []
        for vendor in chosen:
            if spans:
                spans.append(("  ", 0))
            spans.extend(vendor_spans(vendor, palette, now, tags, fullest, stale_note))
        return spans

    most_used = max(vendors, key=lambda vendor: max(window.percent for window in vendor.windows))
    for chosen, tags, fullest, stale_note in ((vendors, True, False, True), (vendors, False, False, True),
                                               (vendors, False, True, True), (vendors, False, True, False),
                                               ([most_used], False, True, False)):
        spans = line(chosen, tags, fullest, stale_note)
        if sum(len(text) for text, _ in spans) <= width:
            return spans
    return None
