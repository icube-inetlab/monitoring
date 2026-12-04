# ADR 0025 -- Publish on GitHub: a fresh history, GitHub Actions on a self-hosted runner, the release's `.run`

Status: Accepted (maintainer, 2026-12-04); the workflows are in place and run
from the first push to GitHub. Completes ADR 0002's phase 2; changes where ADR
0004's default tier runs.

## Context

The project and its four drivers were developed on the laboratory's internal
GitLab forge, where the repositories were private. Publishing them under
[github.com/icube-inetlab](https://github.com/icube-inetlab), which the
documentation already names, needed three decisions: which history goes
public, where CI runs, and how the install wizard's `.run` (ADR 0019) is
distributed.

The development history holds files that are no longer tracked (agent
instructions, notes on the benches), commit messages that cite bench runs,
and older revisions of most documents that name private hosts and paths. ADR
0002 left a phase 2: the PPK2 driver as a GitHub fork of
[IRNAS/ppk2-api-python](https://github.com/IRNAS/ppk2-api-python) that keeps
the upstream history.

## Decision

1. **A fresh history.** Each repository but the PPK2 driver (decision 2)
   starts on GitHub from one root commit of its curated tree. The development
   history stays in the laboratory's internal repository; the documents that
   cite its commits or its `legacy/*` branches say so. Rewriting the whole history (`git filter-repo`) was
   rejected: every older revision of every document would have had to be
   scrubbed.
2. **The PPK2 driver as a fork of IRNAS/ppk2-api-python** (ADR 0002, phase 2),
   named `ppk2-api-python` under the same owner as this project. On top of
   upstream `master` as the driver was copied from it (`a686f1c`), its history
   replays each revision of the driver file made in this project from
   2025-03-14, at the upstream path and with its date, then the driver
   repository's own commits; its README lists the changes by month, so an
   archive without Git history carries their dates too (GPL-2.0, section
   2(a); ADR 0002, amendment 1). With the same owner and name, `.gitmodules`
   keeps its relative URL, where ADR 0002 expected an absolute one.
3. **GitHub is the primary forge** after the first push; the GitLab projects
   become the archive of the development history.
4. **CI on GitHub Actions** (`.github/workflows/`), on a self-hosted runner of
   the laboratory (the machine of the former GitLab runner), registered for
   the organization with the label `monitoring-ci` under an account of its
   own. The jobs are those of the former `.gitlab-ci.yml` files: the default
   tier, ruff and the wizard's `.run` in containers of the uv image, as root;
   the `install` tier (ADR 0004) on demand, on the runner's host with its
   Docker daemon (`install-tier.yml`). The public repositories need no
   job-token allowlist for the submodule clones. The workflows run on pushes
   to the repositories' own branches and on demand, never on `pull_request`:
   a fork's pull request would run its code on that runner, so the
   organization requires approval of every external contributor's run, which
   is not given; a fork's change is reviewed, then pushed to a branch of the
   repository.
5. **The release's `.run`.** A release is a `v*` tag on a commit of `main`
   that passed CI there: `release.yml` builds `monitoring.run` from it, attaches
   it to a draft release, then publishes the release: such a release is
   never public without the file, so `releases/latest/download/monitoring.run`
   (README, `docs/installation.md`) serves it whenever the latest release was
   made that way. A tag with a hyphen makes a
   pre-release, never the latest.

## Consequences

- The development history's commit hashes and `legacy/*` branches cited in
  the documents do not resolve in the public repositories; each document says
  where they live. The upstream commit of decision 2 does, in the PPK2 fork.
- The first push goes driver first (the PPK2 fork's default branch set to the
  replayed `main`), then `monitoring`, whose root pins the drivers' new
  commits.
- One runner serves every repository. A container job gives the runner's work
  directory back to the runner's user when it ends; the job logs, public,
  show the runner machine's name.
- A branch's `.run` is its CI run's artifact once the tests and ruff pass
  (30 days, downloaded signed in);
  GitLab's stable per-branch URL has no counterpart, the stable URL being the
  latest release's.
- The opt-in hardware tiers stay manual (ADR 0004): the runner has no bench
  hardware.
- Contributors clone this repository, not a fork (`CONTRIBUTING.md`): the
  relative submodule URLs resolve beside the clone.
