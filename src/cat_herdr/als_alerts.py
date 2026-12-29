"""Read the Autometta operator inbox and live integration requests."""

import json
import os
import subprocess
from datetime import datetime, timedelta, timezone
from pathlib import Path


LABELS = {"verifier_failed": "verifier fail", "failed": "failed", "stalled": "stalled",
          "halted": "halted", "awaiting": "integrate", "queue-successor": "next card"}


def load_document(path):
    if path.suffix == ".md":
        with path.open(encoding="utf-8") as stream:
            if stream.readline().strip() != "---":
                return {}
            fields = {}
            for line in stream:
                if line.strip() == "---":
                    break
                key, sep, value = line.partition(":")
                if sep:
                    value = value.strip()
                    fields[key] = json.loads(value) if value.startswith('"') else value
            fields["body"] = stream.read().strip()
            fields["summary"] = next(iter(fields["body"].splitlines()), "").strip()
            return fields
    if path.suffix == ".json":
        data = json.loads(path.read_text())
    else:
        proc = subprocess.run(["yq", "-o=json", ".", str(path)], capture_output=True,
                              text=True, timeout=3, check=True)
        data = json.loads(proc.stdout)
    return data if isinstance(data, dict) else {}


# One reading per file: state files change every minute, and keeping each version grew without limit.
_documents = {}


def document(path):
    try:
        stat = path.stat()
        stamp = stat.st_ino, stat.st_mtime_ns, stat.st_size
        held = _documents.get(path)
        if held is None or held[0] != stamp:
            held = _documents[path] = stamp, load_document(path)
        return held[1]
    except (OSError, ValueError, subprocess.SubprocessError):
        _documents.pop(path, None)
        return {}


def controller_home():
    default = Path.home() / ".autometta"
    legacy = Path.home() / ".phat-controller"
    return Path(os.environ.get("AUTOMETTA_HOME") or os.environ.get("PHAT_CONTROLLER_HOME")
                or (legacy if legacy.exists() and not default.exists() else default)).expanduser()


def subscribers(home, enabled_only=True):
    for path in sorted((home / "subscribers").glob("*.yaml")):
        if path.name == "template.yaml":
            continue
        config = document(path)
        if config.get("repo_path") and (not enabled_only or config.get("enabled") is True):
            yield Path(config["repo_path"])


def current_alerts():
    home = controller_home()
    inbox = Path(os.environ.get("AUTOMETTA_ESCALATIONS") or home / "escalations") / "pending"
    alerts = {}
    for path in sorted(inbox.glob("*.md")):
        entry = document(path)
        if not entry.get("repo") or not entry.get("kind"):
            continue
        repo = Path(entry["repo"])
        stage, kind = entry.get("stage", ""), entry["kind"]
        if stage and kind in ("failed", "verifier_failed", "stalled"):
            stages = document(repo / "state/state.yaml").get("stages")
            if isinstance(stages, list) and not any(s.get("id") == stage and s.get("status") == kind
                                                    and (not entry.get("run_id") or s.get("run_id") == entry["run_id"])
                                                    for s in stages if isinstance(s, dict)):
                continue
        if kind == "halted" and document(repo / "state/budget.json").get("halted") is False:
            continue
        alerts[(str(repo), stage, kind, entry.get("run_id"))] = entry

    for repo in subscribers(home):
        budget = document(repo / "state/budget.json")
        if budget.get("halted") is True:
            key = (str(repo), "", "halted", None)
            event = alerts.get(key, {})
            alerts[key] = dict(event, repo=str(repo), stage="", kind="halted",
                               created=budget.get("halted_at") or event.get("created") or "",
                               summary=budget.get("halt_reason") or event.get("summary") or "")
        stages = document(repo / "state/state.yaml").get("stages") or []
        for stage in stages:
            if not isinstance(stage, dict) or not stage.get("id") or stage.get("status") != "completed":
                continue
            integration = stage.get("integration") or {}
            if not isinstance(integration, dict):
                continue
            if integration.get("state") == "awaiting":
                kind, summary = "awaiting", "Verifier passed. Integration is waiting for a decision."
            elif (stage is stages[-1] and stage.get("landing_action") == "queue-successor"
                  and integration.get("state") == "merged" and stage.get("run_id")
                  and not any(s.get("run_id") == stage["run_id"] and s.get("status") in ("pending", "in_progress")
                              for s in stages if isinstance(s, dict))):
                kind, summary = "queue-successor", "Stage landed. The run is waiting for a successor card."
            else:
                continue
            alerts[(str(repo), stage["id"], kind)] = dict(repo=str(repo), stage=stage["id"],
                kind=kind, created=stage.get("completed_at") or "", summary=summary)
    return sorted(alerts.values(), key=lambda a: (a.get("created") or "", a["repo"], a.get("stage", "")))


def _notice_timestamp(entry):
    try:
        stamp = datetime.fromisoformat(entry["created_at"].replace("Z", "+00:00"))
        return stamp.astimezone(timezone.utc) if stamp.tzinfo is not None else None
    except (AttributeError, KeyError, TypeError, ValueError, OverflowError):
        return None


def _valid_notice_repo(entry, enabled):
    repo = entry.get("repo")
    if repo == "fleet":
        kind = entry.get("kind")
        return isinstance(kind, str) and kind.startswith("quota")
    return isinstance(repo, str) and repo in enabled


def current_notices(home=None):
    home = home or controller_home()
    enabled = {str(path) for path in subscribers(home)}
    cutoff = datetime.now(timezone.utc) - timedelta(days=7)
    best = {}
    for path in (home / "lifecycle-events").glob("*.json"):
        entry = document(path)
        notice_id, kind, summary = entry.get("id"), entry.get("kind"), entry.get("summary")
        if not isinstance(notice_id, str) or not isinstance(kind, str):
            continue
        if summary is not None and not isinstance(summary, str):
            continue
        stage = entry.get("stage")
        if stage is not None and not isinstance(stage, str):
            continue
        if not _valid_notice_repo(entry, enabled):
            continue
        created = _notice_timestamp(entry)
        if created is None or created < cutoff:
            continue
        current = best.get(notice_id)
        if current is None or created > _notice_timestamp(current):
            best[notice_id] = entry
    return sorted(best.values(), key=_notice_timestamp, reverse=True)
