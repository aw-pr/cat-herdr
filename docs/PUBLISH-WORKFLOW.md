# Publishing Cat Herdr

Cat Herdr develops on private `dev`. The maintainer seeds the mirror once
from a reviewed orphan commit while the mirror is private. Subsequent
updates to public `main` go through a human-reviewed pull request from the
curated `publish` line. The local rehearsal can run before a mirror exists.

## One-time setup

Run `scripts/install-guards.sh`. It arms the git hooks that keep private-tier
material off the public mirror and seeds a gitignored `.publish-guard.local`
from the committed `.example`. The gate stays inert until you set the local
(never committed) git config it needs:

```sh
git config publishguard.publicmatch  'YOUR_ORG/YOUR_REPO'
git config publishguard.publicremote 'YOUR_PUBLIC_REMOTE_NAME'
git config publishguard.publishbranch 'publish'
git config publishguard.privateremote 'origin'   # optional, default origin
```

With those values set and the PR boundary active, rerun the installer to
write the `git publish` alias. For an approved update to the existing mirror:

1. The alias pushes the curated `publish` branch to the private remote.
2. It pushes the same commit to the mirror's PR source branch
   (`publishguard.prsource`, default `publish`). On a public mirror that
   source branch is immediately visible.
3. The alias prints `gh pr create --base main --head <pr-source>`. A human
   creates the PR, reviews the forge diff and merges it. The pre-push hook
   enforces the PR boundary on the default branch.

## Private-tier paths

A path never reaches `publish` or the mirror once it is declared with
`git config --add publishguard.privatefile <path>` (repeatable). For Cat
Herdr this covers `docs/private/`, `docs/requirements/`, `stage-cards/`,
`contracts/`, `templates/`,
the Autometta vendor stamp and local config, `HANDOFF.md`, `RUNBOOK.md`,
`runs/` and `archive/`, plus any local runtime state. The pre-push hook fails
closed if a commit reaching the publish boundary still carries one of them.
Maintainers keep the release policy in `docs/private/release-boundary.md`
and the Mac cutover and rollback checklist in
`docs/private/mac-cutover-rollback.md` in the private checkout.

## Advancing the publish line

`scripts/publish-sync.sh` replays `dev`'s new commits onto `publish`, dropping
the declared private-tier paths from each replayed commit, then fast-forwards
`publish`. It is a dry run by default; pass `--apply` once the replay preview
looks right. See the script's own header for the base-commit rules and
conflict handling. This only ever touches the local `publish` branch; it is
`git publish` (above) that sends it anywhere.

## First publication

1. **Back up the private repository.** Create a bundle of all private refs
   in a private location. Run `git bundle verify` on the bundle and compare
   its listed heads with the refs being backed up. Resolve any omission or
   verification failure before preparing the mirror.
2. **Approve the seed.** Export only audited release paths to a fresh orphan
   root. Review the tree, commit metadata and all reachable history. Build
   and inspect the source archive and wheel from that exact root. Keep the
   bundle and private evidence outside the seed. Record the reviewed commit
   and artifact digests. The maintainer approves this candidate for seeding.
3. **Seed a private mirror.** Confirm the new mirror is private before
   seeding its default branch with the single approved orphan commit.
   Check the remote default branch and reachable refs against the audit.
   Restore the PR boundary and verify that updates to the default branch
   require a pull request. Keep the mirror private throughout this step.
4. **Approve the visibility change.** Keep the mirror private until PR
   protection is verified and the Ghostty, provider hook and hosted CI
   checks below all pass for the candidate. The maintainer may then make
   the audited mirror public. This visibility change is the first public
   exposure. Record the public commit and confirm the PR boundary.
5. **Verify public installation and sign off.** Once the release archive
   is publicly accessible, verify its URL and SHA-256 and test the first
   public install. Submit the formula through the tap's own review process.
   Homebrew reads the copy in the `aw-pr/homebrew-cat-herdr` tap, where each
   push runs a hosted install test; change it there first, then copy it to
   `Formula/cat-herdr.rb`.
   When that formula is available, verify the public Homebrew install below.
   Upload the wheel and source archive whose digests step 2 recorded to the
   package index with `uv publish`. Use a trusted publisher or a
   project-scoped token from your secret manager, never one written into the
   repository. The `Publish to PyPI` workflow uploads the files attached to
   a release through a trusted publisher: a maintainer starts it by hand
   with the release tag, it prints the files' digests, and the `pypi`
   environment holds the upload for approval.
   An index version number cannot be reused, so upload only the
   approved artifacts, then verify the public index install below.
   Final release sign-off requires a passing result for every row. A failed
   or missing result keeps the release open. The Autometta README link
   follows its own review process after a successful public install.

## Publication evidence

Record results against the release candidate. If it changes, repeat the
affected checks. Results for each release follow the table.

| Check | Evidence required to pass | Action held until it passes |
| --- | --- | --- |
| Apple Silicon Ghostty | A person uses the installed candidate in a real narrow Ghostty pane with tmux. Record passes for preview, popups and status, existing `als`, cctop, Autometta and Help navigation against the private cutover checklist. A failed item keeps this check open and the checklist gives the rollback steps. | Keep the mirror private. |
| Live provider hooks | Record a real event observed by Cat Herdr for each outstanding provider. Codex requires explicit user trust and a restart. Pi requires a live CLI event. OpenCode requires an independent live check. Retain a transcript for each. | Keep the mirror private until all three pass. |
| Hosted CI | Record the run URL and passing macOS and Linux jobs for the audited commit on the private mirror. Inspect the build, installed smoke and inherited test steps. | Keep the mirror private until both hosted jobs pass. |
| Public index install | On a clean machine run `uv tool install cat-herdr` against the public index. Record the uploaded file digests, the installed version and a passing `cat-herdr --version`. | Keep final release sign-off open until the public install passes. |
| Public Homebrew install | On a clean machine run `brew install aw-pr/cat-herdr/cat-herdr` against the public tap. Record the formula revision, released archive checksum, successful install and installed version. | Keep final release sign-off open through bootstrap and public exposure until the public install passes. |

Results for 0.4.0 (release commit `3941523`):

| Check | Result |
| --- | --- |
| Apple Silicon Ghostty | Pending. |
| Live provider hooks | Pending. |
| Hosted CI | Passed on macOS and Linux for the release pull request, including the import check on Python 3.9. |
| Public index install | Passed on macOS: `uv tool install cat-herdr` in a clean home installed 0.4.0 on Python 3.9 and 3.12, and `cat-herdr config --check` exited 0. The PyPI file digests equal the release's: wheel `8ab781a0ff7de9ce99be738fce3a67a0660460dbcced7560b778284742e15a60`, source archive `d1344a2cc20d470ef35ff78af7299eaa8f9449af8b86ba9bdd34605c79d5e786`. Linux not yet run. |
| Public Homebrew install | Passed: the tap's hosted install test installed 0.4.0 from the v0.4.0 archive. |

Results for 0.3.0 (release commit `281994e`):

| Check | Result |
| --- | --- |
| Apple Silicon Ghostty | Pending. |
| Live provider hooks | Pending. |
| Hosted CI | Passed on macOS and Linux for the release pull request. |
| Public index install | Passed on macOS: `uv tool install cat-herdr==0.3.0` in a clean home installed 0.3.0 and `cat-herdr config --check` exited 0. The PyPI file digests equal the release's: wheel `5a7edf05d348817f0e6dc1522b6247eaea110b99dc26f3fd882af55263693a9d`, source archive `89c1c74fef7cdeac5296a584485f9329b7e57c41db9fa7ae9b561b85d48b0ec1`. Linux not yet run. |
| Public Homebrew install | Passed: the tap's hosted install test installed 0.3.0 from the v0.3.0 archive. |

Results for 0.2.0 (release commit `3e14cce`):

| Check | Result |
| --- | --- |
| Apple Silicon Ghostty | Pending. |
| Live provider hooks | Pending. |
| Hosted CI | Passed on macOS and Linux for the release pull request. |
| Public index install | Passed on macOS: `uv tool install cat-herdr==0.2.0` in a clean home installed 0.2.0 and `cat-herdr config --check` exited 0. The PyPI file digests equal the release's: wheel `516ad8b6591d38190dd83eac99f4bc13d6505421b939efb33ef574b1064ebfdc`, source archive `06cce2a8312df2d30bbc92aedcfd52ad388b651f548c352c21a7180efaba498a`. Linux not yet run. |
| Public Homebrew install | Passed: the tap's hosted install test installed 0.2.0 from the v0.2.0 archive and the archive checksum matched. |

## Rehearsing a release locally

Run `scripts/rehearse-release.sh <output-dir>` from the candidate checkout.
It exports `HEAD`, strips private paths, builds the source archive and wheel,
and installs the new wheel in a temporary environment. It checks the
installed command, manual and read-only configuration validation. It uses
local Git objects and leaves refs in place. The hosted macOS and Linux jobs
in `.github/workflows/ci.yml` run the same rehearsal on pushes and pull
requests. Keep the local results with the candidate's private evidence.
