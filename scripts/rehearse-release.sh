#!/usr/bin/env bash
set -euo pipefail
IFS=$'\n\t'

# Local release rehearsal: builds a clean sdist and wheel from a
# private-path-stripped export of HEAD, then installs the wheel into a
# throwaway venv and runs a read-only install smoke. No live provider
# accounts, no forge writes, and no git ref is created or moved: the export
# comes from `git archive`, which only reads local objects.
#
# Usage: scripts/rehearse-release.sh <output-dir>
#
# The private-path exclusions mirror this repo's `publishguard.privatefile`
# git config (docs/private, docs/requirements, stage-cards, contracts,
# templates, state, the Autometta vendor stamp and local config, and any
# HANDOFF/RUNBOOK/runs/archive material). See docs/private/release-boundary.md.

usage() {
  echo "usage: $(basename "$0") <output-dir>" >&2
  exit 1
}

[ "$#" -eq 1 ] || usage
out_dir="$1"

repo_root="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
mkdir -p "$out_dir"
out_dir="$(cd "$out_dir" && pwd)"

export_dir="$(mktemp -d "${TMPDIR:-/tmp}/cat-herdr-release-src.XXXXXX")"
build_venv="$(mktemp -d "${TMPDIR:-/tmp}/cat-herdr-release-build-venv.XXXXXX")"
smoke_venv="$(mktemp -d "${TMPDIR:-/tmp}/cat-herdr-release-smoke-venv.XXXXXX")"
smoke_home="$(mktemp -d "${TMPDIR:-/tmp}/cat-herdr-release-smoke-home.XXXXXX")"
build_log="$(mktemp "${TMPDIR:-/tmp}/cat-herdr-release-build-log.XXXXXX")"
cleanup() { rm -rf "$export_dir" "$build_venv" "$smoke_venv" "$smoke_home" "$build_log"; }
trap cleanup EXIT

echo "rehearse-release: exporting HEAD (git archive, no transport, no ref change)"
(cd "$repo_root" && git archive --format=tar HEAD) | tar -x -C "$export_dir"

private_paths=(
  docs/private docs/requirements stage-cards contracts templates state
  HANDOFF.md RUNBOOK.md runs archive
  .autometta-vendor .autometta.local.yaml
  scripts/check-contract-test-gate.sh scripts/autometta-vendor-check.sh
)
for path in "${private_paths[@]}"; do
  rm -rf "$export_dir/$path"
done

echo "rehearse-release: building sdist and wheel into $out_dir"
python3 -m venv "$build_venv"
"$build_venv/bin/python" -m pip install --quiet --upgrade pip build
"$build_venv/bin/python" -m build --sdist --wheel --outdir "$out_dir" "$export_dir" | tee "$build_log"

# `build`'s own summary line names the exact artifacts it just produced
# ("Successfully built ... and <wheel>"); reading it back, rather than
# globbing $out_dir, keeps a reused output directory from picking up a
# leftover wheel from an earlier invocation.
wheel_name="$(grep -oE 'cat_herdr-[^ ]*\.whl' "$build_log" | tail -n1)"
wheel="$out_dir/$wheel_name"
[ -n "$wheel_name" ] && [ -f "$wheel" ] || { echo "rehearse-release: no wheel produced" >&2; exit 1; }

echo "rehearse-release: installing the built wheel into a clean venv for the smoke"
python3 -m venv "$smoke_venv"
"$smoke_venv/bin/python" -m pip install --quiet "$wheel"

echo "rehearse-release: smoke: cat-herdr --help"
"$smoke_venv/bin/cat-herdr" --help >/dev/null

echo "rehearse-release: smoke: cat-herdr --version"
"$smoke_venv/bin/cat-herdr" --version >/dev/null

man_page="$(find "$smoke_venv" -name 'cat-herdr.1' -path '*man1*' -print -quit)"
[ -n "$man_page" ] || { echo "rehearse-release: installed man page not found" >&2; exit 1; }
echo "rehearse-release: smoke: installed man page at $man_page"
MANPATH="$(dirname "$(dirname "$man_page")")" man cat-herdr >/dev/null

echo "rehearse-release: smoke: cat-herdr config --check (read-only, no config present)"
HOME="$smoke_home" XDG_CONFIG_HOME="$smoke_home/.config" "$smoke_venv/bin/cat-herdr" config --check >/dev/null
[ ! -e "$smoke_home/.config/cat-herdr/config.toml" ] || {
  echo "rehearse-release: config --check wrote a config file" >&2
  exit 1
}

echo "rehearse-release: done — archives in $out_dir, smoke passed"
