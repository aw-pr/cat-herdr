"""Autometta dispatch identities for the ALS Runs list."""

import calendar
import json
import os
import re
import subprocess
import time
from collections import defaultdict
from datetime import datetime, timezone
from functools import lru_cache
from pathlib import Path

from .als_alerts import controller_home, document, subscribers


@lru_cache(maxsize=64)
def read_card_parts(path, mtime_ns, size):
    text = path.read_text(encoding="utf-8")
    sections = re.split(r"^##[ \t]+(.+?)[ \t]*$", text, flags=re.M)
    bodies = {heading.strip().rstrip(":").casefold(): body.strip()
              for heading, body in zip(sections[1::2], sections[2::2])}
    title = re.search(r"^#[ \t]+(.+)$", text, re.M)
    title = re.sub(r"^Stage card\s+[^:]+:\s*", "", title[1], flags=re.I).strip() if title else ""
    objective = next((bodies[k] for k in ("objective", "goal", "description", "summary") if bodies.get(k)), "")
    return title, " ".join(objective.replace("`", "").split())


@lru_cache(maxsize=64)
def read_card_ceiling(path, mtime_ns, size):
    found = re.search(r"^\s*[-*]?\s*\*\*Recovery attempts:\*\*\s*(\d+)\s*$",
                      path.read_text(encoding="utf-8"), re.M | re.I)
    return int(found[1]) if found else None


def card_ceiling(path):
    """The card's attempt ceiling, its Recovery attempts field, or None without one."""
    try:
        stat = path.stat()
        return read_card_ceiling(path, stat.st_mtime_ns, stat.st_size)
    except (OSError, ValueError):
        return None


EFFORT_TAGS = {"minimal": "min", "low": "L", "medium": "M", "high": "H", "xhigh": "xH", "max": "max"}


@lru_cache(maxsize=64)
def read_card_efforts(path, mtime_ns, size):
    text = path.read_text(encoding="utf-8")
    efforts = {}
    for seat in ("worker", "verifier"):
        found = re.search(rf"^\s*[-*]?\s*\*\*{seat} effort:\*\*\s*([a-z]+)\b", text, re.M | re.I)
        tag = EFFORT_TAGS.get(found[1].lower()) if found else None
        if tag:
            efforts[seat] = tag
    return efforts


def card_efforts(path):
    """{seat: short effort tag} from the card's Worker effort and Verifier effort fields."""
    try:
        stat = path.stat()
        return read_card_efforts(path, stat.st_mtime_ns, stat.st_size)
    except (OSError, ValueError):
        return {}


def card_parts(path):
    try:
        stat = path.stat()
        return read_card_parts(path, stat.st_mtime_ns, stat.st_size)
    except (OSError, ValueError):
        return "", ""


def card_brief(path):
    title, objective = card_parts(path)
    return objective or title


def failure_card(alert):
    repo, stage = Path(alert["repo"]), alert.get("stage")
    stages = document(repo / "state/state.yaml").get("stages") or []
    if not isinstance(stages, list):
        return "", ""
    for item in reversed(stages):
        if (isinstance(item, dict) and item.get("id") == stage
                and (not alert.get("run_id") or item.get("run_id") == alert["run_id"])):
            path = item.get("card") or item.get("card_path")
            return card_parts(repo / path) if isinstance(path, str) and path else ("", "")
    return "", ""


def fix_loop_open(stage):
    fix_loop = stage.get("fix_loop")
    return isinstance(fix_loop, dict) and fix_loop.get("state") == "open"


def orchestrators(now=None):
    """{scope: owner} for chats registered for Autometta wake-ups, scope "fleet" or a repo path.

    An owner is its family, session id and whether it is listening: its
    registration neither closed nor past its expiry.
    """
    state = document(controller_home() / "wakeups" / "state.json")
    owners = state.get("owners") if isinstance(state, dict) else None
    now = time.time() if now is None else now
    found = {}
    for scope, owner in (owners or {}).items():
        if not isinstance(owner, dict) or not isinstance(owner.get("session"), str):
            continue
        expires = owner.get("expires_at")
        listening = (bool(state.get("enabled")) and not owner.get("closed")
                     and isinstance(expires, (int, float)) and expires > now)
        key = scope if scope == "fleet" else os.path.realpath(scope)
        found[key] = dict(family=owner.get("family") or "", session=owner["session"], listening=listening)
    return found


def active_runs():
    home = controller_home()
    enabled = set(subscribers(home))
    stages = {}
    card_ids = defaultdict(set)
    unfinished = set()
    receipts = []
    # A disabled subscriber can still have a live dispatch finishing up.
    for repo in set(subscribers(home, enabled_only=False)):
        paths = sorted((repo / "state/active-agents").glob("*.json"))
        if repo not in enabled and not paths:
            continue
        receipts.extend((repo, document(path)) for path in paths)
        halted = document(repo / "state/budget.json").get("halted") is True
        for stage in document(repo / "state/state.yaml").get("stages") or []:
            stage_id = stage.get("id") if isinstance(stage, dict) else None
            if not isinstance(stage_id, str) or not stage_id:
                continue
            stages[repo, stage_id] = stage
            run_id = stage.get("run_id")
            if isinstance(run_id, str) and run_id.strip():
                card_ids[str(repo), run_id].add(stage_id)
            unfinished_status = (stage.get("status") in ("pending", "in_progress")
                                  or (stage.get("status") in ("failed", "verifier_failed", "stalled")
                                      and fix_loop_open(stage)))
            if (repo in enabled and not halted and isinstance(run_id, str) and run_id.strip()
                    and unfinished_status):
                unfinished.add((str(repo), run_id))

    runs = live_dispatches(receipts, stages)
    unfinished.difference_update((run["repo"], run["run_id"]) for run in runs)
    for repo, run_id in unfinished:
        runs.append(dict(key=("waiting", repo, run_id), repo=repo, run_id=run_id, stage="",
                         role="waiting", source="", pids=set(), thread=None))
    for run in runs:
        run["card_ids"] = tuple(card_ids.get((run["repo"], run["run_id"]), ()))
    return sorted(runs, key=lambda r: (r["repo"], r["run_id"], r["stage"], r["role"]))


def live_dispatches(receipts, stages):
    if not receipts:
        return []
    try:
        ps = subprocess.run(["/bin/ps", "-axo", "pid=,ppid=,stat=,lstart="], capture_output=True,
                            text=True, env={**os.environ, "LC_ALL": "C", "TZ": "UTC"})
    except OSError:
        return []
    starts, children = {}, defaultdict(list)
    for line in ps.stdout.splitlines():
        pid, parent, status, stamp = line.strip().split(maxsplit=3)
        if "Z" not in status:
            starts[int(pid)] = stamp
            children[int(parent)].append(int(pid))
    runs = {}
    for repo, receipt in receipts:
        pid, role = receipt.get("pid"), receipt.get("role")
        if pid not in starts or role not in ("worker", "verifier", "fixer", "referee") or not receipt.get("card_path"):
            continue
        try:
            registered = datetime.fromisoformat(receipt["started_at"].replace("Z", "+00:00")).timestamp()
            if calendar.timegm(time.strptime(starts[pid], "%a %b %d %H:%M:%S %Y")) > registered + 1:
                continue  # PID reused after this receipt was written.
        except (AttributeError, KeyError, TypeError, ValueError):
            continue
        card = repo / receipt["card_path"]
        stage_id = card.stem
        stage = stages.get((repo, stage_id), {})
        if role in ("fixer", "referee"):
            # A live repair process counts even after its fix loop has closed: a recovery
            # referee can be sent to a stage the queue still records as failed.
            if stage.get("status") not in ("failed", "verifier_failed", "stalled"):
                continue
        elif stage.get("status") in ("completed", "superseded", "failed", "verifier_failed", "stalled"):
            continue
        if stage.get(role + "_pid") not in (None, pid, str(pid)):
            continue
        dispatch = (repo, stage_id, role, pid)
        if dispatch in runs:
            continue
        pids = {pid}
        frontier = [pid]
        while frontier:
            frontier = [child for parent in frontier for child in children[parent] if child not in pids]
            pids.update(frontier)
        transcript = Path(receipt.get("transcript_path") or "").stem
        thread = re.search(r"[0-9a-f]{8}(?:-[0-9a-f]{4}){3}-[0-9a-f]{12}$", transcript, re.I)
        family = receipt.get("family") or ""
        activity = receipt.get("activity") or {}
        runs[dispatch] = dict(
            key=("dispatch", *dispatch), repo=str(repo), stage=stage_id, run_id=stage.get("run_id") or "",
            description=card_brief(card), role=role, pids=pids, thread=thread.group(0) if thread else None,
            source="cc" if family == "claude" else family,
            last_activity=activity.get("last_at") or receipt.get("started_at"),
            last_tool_detail=activity.get("last_detail") or activity.get("last_tool") or stage_id,
        )
    return list(runs.values())


def run_cards(repo, run_id):
    """Every configured stage card for this repo and run, deduped by id in queue order."""
    if not isinstance(run_id, str) or not run_id.strip():
        return []
    stages = document(repo / "state/state.yaml").get("stages") or []
    cards = {}
    for stage in stages:
        if isinstance(stage, dict) and stage.get("run_id") == run_id and isinstance(stage.get("id"), str) and stage.get("id"):
            cards[stage["id"]] = stage
    return list(cards.values())


def card_state(stage):
    integration = stage.get("integration")
    if stage.get("status") == "completed" and isinstance(integration, dict) and integration.get("state") == "awaiting":
        return "awaiting"
    return (stage.get("status") or "").replace("_", " ")


def card_progress(cards):
    """(complete, total, percent) with halves rounded up, or None with no cards."""
    total = len(cards)
    if not total:
        return None
    complete = sum(1 for stage in cards if card_state(stage) == "completed")
    return complete, total, (200 * complete + total) // (2 * total)


@lru_cache(maxsize=64)
def _read_cost_log(path, mtime_ns, size):
    receipts = []
    for line in path.read_text(encoding="utf-8").splitlines():
        line = line.strip()
        if not line:
            continue
        try:
            entry = json.loads(line)
        except ValueError:
            continue
        if isinstance(entry, dict):
            receipts.append(entry)
    return tuple(receipts)


def cost_log(repo):
    """Every dispatch receipt this subscriber's own log has recorded."""
    path = repo / "state/cost-log.jsonl"
    try:
        stat = path.stat()
    except OSError:
        return ()
    try:
        return _read_cost_log(path, stat.st_mtime_ns, stat.st_size)
    except (OSError, ValueError):
        return ()


def _median(values):
    ordered = sorted(values)
    if not ordered:
        return None
    mid = len(ordered) // 2
    if len(ordered) % 2:
        return ordered[mid]
    return (ordered[mid - 1] + ordered[mid] + 1) // 2


def _producer_fallback(medians):
    """The producer's role fallback: the upper middle of the sorted per-model medians."""
    ordered = sorted(medians)
    return ordered[len(ordered) // 2] if ordered else None


def _numeric(receipt, key):
    value = receipt.get(key)
    return value if isinstance(value, (int, float)) else None


def _uncached(receipt):
    """Uncached tokens, or None when either half of the breakdown is unavailable."""
    input_tokens, output_tokens = _numeric(receipt, "input_tokens"), _numeric(receipt, "output_tokens")
    if input_tokens is None or output_tokens is None:
        return None
    return input_tokens + output_tokens


def role_estimate(repo, role, identity):
    """Median uncached spend for this role in this subscriber's own log.

    Falls back to the producer's role convention -- the upper middle of the
    per-model medians -- when the named model has no eligible history of its
    own. Receipts without an uncached breakdown are excluded, not zeroed.
    """
    by_identity = defaultdict(list)
    for receipt in cost_log(repo):
        if receipt.get("role") != role:
            continue
        total = _numeric(receipt, "total_tokens")
        if total is None or total <= 0:
            continue
        uncached = _uncached(receipt)
        if uncached is None:
            continue
        by_identity[receipt.get("identity")].append(uncached)
    if identity in by_identity:
        return _median(by_identity[identity])
    medians = [_median(values) for values in by_identity.values() if values]
    return _producer_fallback(medians) if medians else None


def stage_estimate(repo, stage):
    """Combined worker+verifier uncached estimate for a stage, or None if either role is missing."""
    worker = role_estimate(repo, "worker", stage.get("worker"))
    verifier = role_estimate(repo, "verifier", stage.get("verifier"))
    if worker is None or verifier is None:
        return None
    return worker + verifier


def stage_spend(repo, stage_id, run_id):
    """(total cache-inclusive tokens, cumulative uncached tokens, worker attempts).

    Only receipts tagged with this run (or untagged, for the producer's older
    rows) attribute to it, so another run sharing the stage ID never
    contaminates this one. Totals are None when no eligible receipt supplied
    a value at all, so a genuinely observed zero spend is never confused with
    an unavailable one.
    """
    receipts = [r for r in cost_log(repo)
                if r.get("stage_id") == stage_id and r.get("run_id") in (None, run_id)]
    attempts = sum(1 for r in receipts if r.get("role") == "worker")
    if not receipts:
        return None, None, attempts
    totals = [_numeric(r, "total_tokens") for r in receipts]
    uncacheds = [_uncached(r) for r in receipts]
    total = sum(totals) if all(t is not None for t in totals) else None
    uncached = sum(uncacheds) if all(u is not None for u in uncacheds) else None
    return total, uncached, attempts


def worker_in_flight(repo, stage, run_id):
    """1 while this stage's worker is running and has not yet written its receipt, else 0.

    A worker's cost-log receipt lands only when it exits, so without this a
    first attempt would read as no attempt for its whole run.
    """
    started = stage.get("started_at")
    if stage.get("status") != "in_progress" or not stage.get("worker_pid") or not isinstance(started, str):
        return 0
    receipted = any(r.get("stage_id") == stage.get("id") and r.get("role") == "worker"
                    and r.get("run_id") in (None, run_id) and str(r.get("ts") or "") >= started
                    for r in cost_log(repo))
    return 0 if receipted else 1


def card_file(repo, card):
    """This card's file: an explicit state field, then stage-cards/, then docs/stages/."""
    path = card.get("card") or card.get("card_path")
    if isinstance(path, str) and path:
        return path
    for candidate in (f"stage-cards/{card['id']}.md", f"docs/stages/{card['id']}.md"):
        if (repo / candidate).exists():
            return candidate
    return None


def run_card_rows(repo, run_id):
    """Queue-ordered inspection rows for a run: accounting alongside queue state."""
    cards = run_cards(repo, run_id)
    rows = []
    for card in cards:
        total, uncached, attempts = stage_spend(repo, card["id"], run_id)
        attempts += worker_in_flight(repo, card, run_id)
        estimate = stage_estimate(repo, card)
        percent = round(100 * uncached / estimate) if uncached is not None and estimate else None
        path = card_file(repo, card)
        objective = card_parts(repo / path)[1] if path else ""
        efforts = card_efforts(repo / path) if path else {}
        rows.append(dict(id=card["id"], state=card_state(card), total=total, percent=percent,
                         attempts=attempts, ceiling=card_ceiling(repo / path) if path else None,
                         worker=seat_label(card.get("worker"), efforts.get("worker")),
                         verifier=seat_label(card.get("verifier"), efforts.get("verifier")),
                         path=path, objective=objective))
    return rows, card_progress(cards)


def run_figures(repo, run_id, stage_id=None):
    """(total tokens, percent of estimate) for one stage of a run, or across all its cards.

    A card with no receipt yet has spent nothing but still counts towards the
    estimate. Either figure is None when a started card lacks the data, so a
    partial sum never passes for the whole, and both are None before any spend.
    """
    repo = Path(repo)
    cards = [card for card in run_cards(repo, run_id) if stage_id in (None, card["id"])]
    started = {r.get("stage_id") for r in cost_log(repo) if r.get("run_id") in (None, run_id)}
    if not any(card["id"] in started for card in cards):
        return None, None
    spends = [stage_spend(repo, card["id"], run_id) if card["id"] in started else (0, 0, 0)
              for card in cards]
    totals = [spend[0] for spend in spends]
    uncached = [spend[1] for spend in spends]
    estimates = [stage_estimate(repo, card) for card in cards]
    total = sum(totals) if None not in totals else None
    percent = None
    if None not in uncached and None not in estimates and sum(estimates):
        percent = round(100 * sum(uncached) / sum(estimates))
    return total, percent


def stamp(text):
    """A state.yaml timestamp as an aware datetime, or None."""
    try:
        moment = datetime.fromisoformat(str(text).replace("Z", "+00:00"))
    except ValueError:
        return None
    return moment if moment.tzinfo is not None else None


def run_times(cards):
    """(started, finished) for a run: its first stage start and its last recorded event."""
    starts, ends = [], []
    for card in cards:
        integration = card.get("integration") if isinstance(card.get("integration"), dict) else {}
        starts.append(stamp(card.get("started_at")))
        ends.extend(stamp(value) for value in (card.get("started_at"), card.get("completed_at"),
                                               card.get("verifier_completed_at"), integration.get("recorded_at")))
    starts, ends = [s for s in starts if s], [e for e in ends if e]
    return (min(starts) if starts else None), (max(ends) if ends else None)


def finished_state(cards):
    """done when every card completed, failed when one failed, else halted short of the end."""
    states = [card_state(card) for card in cards]
    if all(state == "completed" for state in states):
        return "done"
    if any(card.get("status") in ("failed", "verifier_failed", "stalled") for card in cards):
        return "failed"
    return "halted"


_FINISHED_FIGURES = {}


def finished_figures(repo, run_id):
    """run_figures for a run that no longer changes, kept until its state or cost log does."""
    marks = []
    for path in (repo / "state/state.yaml", repo / "state/cost-log.jsonl"):
        try:
            marks.append(path.stat().st_mtime_ns)
        except OSError:
            marks.append(None)
    cached = _FINISHED_FIGURES.get((repo, run_id))
    if cached is None or cached[0] != marks:
        cached = marks, run_figures(repo, run_id)
        _FINISHED_FIGURES[repo, run_id] = cached
    return cached[1]


def finished_runs(live):
    """Every run a subscriber's state records that is not in live, newest finish first."""
    runs = []
    for repo in sorted(set(subscribers(controller_home(), enabled_only=False))):
        by_run = {}
        for stage in document(repo / "state/state.yaml").get("stages") or []:
            if not isinstance(stage, dict):
                continue
            stage_id, run_id = stage.get("id"), stage.get("run_id")
            if isinstance(stage_id, str) and stage_id and isinstance(run_id, str) and run_id.strip():
                by_run.setdefault(run_id, {})[stage_id] = stage
        for run_id, cards in by_run.items():
            if (str(repo), run_id) in live:
                continue
            card_ids = tuple(cards)
            cards = list(cards.values())
            started, finished = run_times(cards)
            runs.append(dict(repo=str(repo), run_id=run_id, state=finished_state(cards),
                             done=sum(card_state(card) == "completed" for card in cards), total=len(cards),
                             card_ids=card_ids, started=started, finished=finished,
                             figures=finished_figures(repo, run_id)))
    oldest = datetime.min.replace(tzinfo=timezone.utc)
    return sorted(runs, key=lambda run: run["finished"] or oldest, reverse=True)


SEAT_OF_ROLE = {"worker": "worker", "fixer": "worker", "verifier": "verifier", "referee": "verifier"}


def short_model(identity):
    """A card's model identity without its address, and Claude models without the family name."""
    name = identity.split("<")[0].strip() if isinstance(identity, str) else ""
    return name[len("Claude "):] if name.startswith("Claude ") else name


def seat_label(identity, effort):
    """A seat's short model name followed by its card's effort tag, such as "Opus 5.5 xH"."""
    name = short_model(identity)
    return f"{name} {effort}" if name and effort else name


def stage_models(repo, run_id, stage_id, role=None, live_spent=None):
    """[(seat, model, percent of that seat's estimate, active)] for a stage's worker and verifier.

    Without a stage, the run's first unfinished card stands in, with neither seat
    active. A seat's spend is its receipts so far plus, for the active seat,
    live_spent: the uncached tokens of the dispatch still running, which has no
    receipt yet. A seat with neither has no percent.
    """
    repo = Path(repo)
    cards = run_cards(repo, run_id)
    card = next((c for c in cards if c["id"] == stage_id), None) if stage_id else \
        next((c for c in cards if card_state(c) in ("in progress", "pending")), None)
    if card is None:
        return []
    active = SEAT_OF_ROLE.get(role) if stage_id else None
    path = card_file(repo, card)
    efforts = card_efforts(repo / path) if path else {}
    models = []
    for seat in ("worker", "verifier"):
        identity = card.get(seat)
        if not isinstance(identity, str) or not identity.strip():
            continue
        receipts = [r for r in cost_log(repo) if r.get("stage_id") == card["id"]
                    and r.get("run_id") in (None, run_id) and r.get("role") == seat]
        spent = [_uncached(r) for r in receipts]
        if seat == active and live_spent is not None:
            spent.append(live_spent)
        estimate = role_estimate(repo, seat, identity)
        percent = round(100 * sum(spent) / estimate) if spent and None not in spent and estimate else None
        models.append((seat, seat_label(identity, efforts.get(seat)), percent, seat == active))
    return models


def owns_agent(run, row, record):
    if run["source"] != record.get("source"):
        return False
    pane_pid = (row.get("tmux") or {}).get("pid")
    return (pane_pid in run["pids"] or record.get("pid") in run["pids"]
            or bool(run["thread"] and run["thread"] == (record.get("harness_session_id") or record.get("session_id"))))
