# dashboard

A terminal dashboard for a SUSE kernel engineer's work: bugs, issues, packages,
kernel CVEs and git-fixes in one place, a weekly report that a local AI model
can write and msmtp mails, and a helper that backports upstream fixes into
kernel-source.

![The Overview tab](docs/screenshots/overview.svg)

## What it tracks

| Tab       | What                                                                      |
|-----------|---------------------------------------------------------------------------|
| Overview  | everything that needs you now, pinned rows and active topics              |
| Bugzilla  | bugs assigned to you, and needinfo requests                               |
| Jira      | issues from a JQL query                                                   |
| OBS       | packages you maintain (and your home projects), builds, requests          |
| CVEs      | kernel CVE backports per branch: needed, local, pushed, merged; deadlines |
| Topics    | your own work items with notes                                            |
| Journal   | what you logged (`j`), used by the report                                 |
| Git-fixes | upstream fixes for patches in your branches, and whether they apply       |
| GitHub    | issues, PRs and notifications of your accounts                            |
| Git       | local repositories: uncommitted and unpushed work                         |

![The CVEs tab](docs/screenshots/cves.svg)

## Highlights

- **Weekly report** (`w`): built from your activity everywhere. `ctrl+g` lets an
  Ollama model write each item from the facts; then type changes for it
  ("make the CVE items shorter"). `ctrl+e` mails it with msmtp, always after a
  preview; `M` lists what was mailed and can send it again.
- **Viewer**: Enter on a CVE or git-fix shows the upstream commit, tig-style,
  with `[`/`]` for context and `a` for an AI review that can read the kernel tree.
- **Backports** (`b`): puts upstream commits into kernel-source as patches on a
  local `<branch>-for-next` worktree, checks that the series still applies,
  refreshes fuzz, and can let a local AI adapt a patch that doesn't apply. You
  review every step; it never pushes.
- **Apply check**: CVEs and git-fixes show whether the fix applies cleanly, with
  fuzz, conflicts, or breaks a later patch.

![The Git-fixes tab](docs/screenshots/gitfixes.svg)
![An upstream commit in the viewer](docs/screenshots/viewer.svg)
![The report screen with a change for the AI](docs/screenshots/report.svg)

## Install

```sh
pip install --user -e .      # Python 3.11+; or: uv tool install -e .
dashboard
```

Optional tools, each for its own feature: `osc` (OBS), `gh` (GitHub), `msmtp`
(mail), a kernel-source checkout plus an upstream Linux clone, `git-fixes`
and `rapidquilt` (Git-fixes, apply checks), and an Ollama server (AI).

## Setup

Press `S`. Each service has its own section with a **Test** button; `ctrl+s`
saves to `~/.config/dashboard/config.toml`. `D` (or `dashboard doctor`) checks
the whole setup and says what's missing.

Data is refreshed every 15 minutes and cached in
`~/.local/share/dashboard/dashboard.db`, so it starts instantly and works
offline. Errors go to `~/.local/state/dashboard/dashboard.log`; `E` lists this
session's.

## Keys

| Key       | Action                             | Key       | Action                             |
|-----------|------------------------------------|-----------|------------------------------------|
| 1–9, 0    | switch tab                         | w / W     | report: last week / pick a period  |
| r         | refresh                            | M         | mailed reports                     |
| Enter     | view (CVE, git-fix, GitHub, repo)  | c         | check CVEs / git-fixes now         |
| o / y     | open in browser / copy URL         | b         | backport                           |
| p         | pin to Overview                    | h         | CVE: mark handled; git-fix: hide   |
| e         | note on a row, edit topic or entry | space     | git-fix: select                    |
| n / s / x | new topic / its status / delete    | /         | git-fixes: filter                  |
| j         | log work                           | S / D / E | settings / doctor / errors         |

In the report: `ctrl+g` AI write, `ctrl+a` ask the AI for a change, `ctrl+e`
mail, `ctrl+s` save. In the viewer: `a` AI review, `[`/`]` context, `/` search.

## Command line

```sh
dashboard report [--weeks 2026-W48] [--ai] [--save] [--mail test|list|ADDRESS]
dashboard backport --cve CVE-2026-1234          # or: -b SL-16.1 <commit>...
dashboard doctor
dashboard clean                                 # free the backport scratch space
```

## Development

`python3 -m pytest` runs the tests; `python3 scripts/screenshots.py` remakes the
screenshots from demo data.

## License

GPL-2.0-only; see [LICENSE](LICENSE).
