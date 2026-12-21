# Contributing

## Commit messages (Conventional Commits)

Versioning, `CHANGELOG.md`, and GitHub Releases are generated automatically
by [release-please](https://github.com/googleapis/release-please) from
commit messages on `main` — see **Release process** below. For that to work,
commits merged to `main` need to follow
[Conventional Commits](https://www.conventionalcommits.org/):

```
<type>[optional scope]: <description>

[optional body]

[optional footer(s)]
```

Types that matter for versioning/changelog:

| Type | Effect | Changelog section |
|---|---|---|
| `fix:` | Patch bump (0.1.0 → 0.1.1) | Bug Fixes |
| `feat:` | Minor bump (0.1.0 → 0.2.0) | Features |
| `fix!:` / `feat!:` / a `BREAKING CHANGE:` footer | Major bump once past 1.0.0 (pre-1.0, see note below) | called out at the top of the entry |
| `perf:` | Patch bump | Performance |
| `docs:` | No version bump | Documentation |
| `deps:` | No version bump | Dependencies |
| `chore:`, `refactor:`, `test:`, `build:`, `ci:` | No version bump | Miscellaneous (kept out of the changelog by default) |

Examples:

```
fix: correct duration calc when a run has no start_ts
feat(worker): add heartbeat liveness file for Go workers
docs: add Windows Service (NSSM) instructions
fix!: require domain header on all non-admin requests

BREAKING CHANGE: requests without x-domain now return 401 instead of
falling back to the "prod" domain.
```

This repo currently sits pre-1.0 (`0.x.y`); release-please is configured
with `bump-minor-pre-major: true`, so `feat:` bumps the minor version
(`0.1.0 → 0.2.0`) rather than the major version, consistent with SemVer's
guidance for initial development.

A `Commitlint` CI check (`.github/workflows/commitlint.yml`, config in
`commitlint.config.cjs` at the repo root) enforces this format on every PR,
checking the *entire* commit range — this repo merges PRs with a real merge
commit rather than squashing, so every individual commit reaching `main` is
scanned by release-please on its own, and a bad commit buried in an
otherwise-fine PR would otherwise slip through invisibly. The allowed
`type-enum` is kept in sync with `release-please-config.json`'s
`changelog-sections` list (including the non-standard `deps:` type) so
commitlint never accepts a type release-please can't parse, or vice versa.

**Merge strategy matters here**: this repo merges PRs with a merge commit
(not squash), so it's each individual commit that reaches `main` that gets
scanned — write each commit message as if it stands alone, not just the PR
title.

## Running CI locally

Before pushing, run the same checks CI will: `python scripts/ci_local.py --fast` (lint, Python tests, UI, Go worker) or `--list` to see every job. It reads `.github/workflows/python-ci.yml`, so it stays in step with CI; see [`docs/development/testing.md`](docs/development/testing.md) for flags and what it skips.

## Release process

1. Every PR merged to `main` (with at least one `fix:`/`feat:`/etc. commit)
   causes the `release-please` workflow to open or update a single standing
   "release PR" — title like `chore(main): release 0.2.0` — containing the
   version bump (`pyproject.toml`, `ui/package.json`,
   `deploy/helm/hydra/Chart.yaml`, `.release-please-manifest.json`) and the
   accumulated `CHANGELOG.md` entry.
2. Merging that release PR (same as any other PR) triggers the workflow
   again, which tags the release (`vX.Y.Z`) and publishes a GitHub Release
   with the changelog entry as its notes.
3. Repeat — a new release PR starts accumulating the next round of changes.

No manual version bumping or changelog editing needed; just use Conventional
Commits and merge the release PR whenever you're ready to cut a release.

### Run the generated release PR's checks

By default release-please uses `GITHUB_TOKEN`. GitHub creates its
pull-request checks in an approval-required state rather than executing
them automatically. When the release PR shows **Approve workflows to
run**, a repository maintainer with write access should review the revision
and approve the workflows. Recheck after new commits. Don't merge while
checks are waiting or failing; the release PR's acceptance suite tests the
deployment, not just the individual changes.

For unattended approval of this trusted workflow, have a repository owner
configure a scoped GitHub App token or a fine-grained PAT (`Contents: write`
and `Pull requests: write`, restricted to Hydra) as the
`RELEASE_PLEASE_TOKEN` repository secret. Prefer the GitHub App with an
installation token where possible. Don't paste credentials into a PR or chat.
See [GitHub's workflow trigger documentation](https://docs.github.com/en/actions/how-tos/write-workflows/choose-when-workflows-run/trigger-a-workflow#triggering-a-workflow-from-a-workflow).
