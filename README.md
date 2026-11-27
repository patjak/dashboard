# dashboard

A Textual TUI that keeps track of what I'm working on:

- **Bugzilla** (bugzilla.suse.com): open bugs assigned to me, plus any bug with a
  needinfo request for me.
- **Jira** (jira.suse.com): issues matching a JQL query (default: unresolved and
  assigned to me).
- **OBS** (build.opensuse.org): packages I maintain, their build status, and open
  requests involving me.
- **Topics**: my own work items, with markdown notes and an open/active/done status.

The **Overview** tab collects everything that needs attention (needinfo, failed
builds, requests from others), active topics, and anything I've pinned.
Any row can carry a local note.

## Weekly report

Press `w` for last week's report, the one to send on Monday, or run
`dashboard report [--save]`. `W` (or `--weeks PERIOD`) picks another period.
Weeks run Monday to Sunday.

| Period               | Covers                         |
|----------------------|--------------------------------|
| `last` (default)     | last week                      |
| `this`               | this week so far               |
| `3`                  | the last 3 weeks               |
| `2026-W48`           | that week                      |
| `2026-W46..2026-W48` | that range                     |

The draft is built from:

- **Bugzilla**: comments, status/resolution/assignee changes and answered
  needinfos by me on any bug I'm assigned to, reported or commented on.
- **Jira**: issues I created, commented on or changed.
- **OBS**: commits to my packages, and requests I submitted, accepted,
  declined or reviewed. Requests are filed under the package they touch.
- **Topics**: started, status changes and done.
- **Journal**: press `j` on any row to log what you did, with a
  GREEN/YELLOW/RED rating. Press `j` on the Journal tab for work not tied to an item.

Items are listed under `[RED]`, `[YELLOW]` and `[GREEN]` sections, in that order. An item's
rating is the worst rating among its journal entries. With no journal entry, an
item that currently needs attention is YELLOW and everything else GREEN. Edit
the draft in the report screen, then `ctrl+s` saves it as
`~/.local/share/dashboard/reports/weekly-report-2026-W48.txt` (or
`…-2026-W46-W48.txt` for a range), ready to mail.
Reopening a saved week loads your edited file. `ctrl+r` rebuilds it from scratch.

```
work report - pjakobsson - week 48

[GREEN]

- [Bug 1281143] VUL-0: CVE-2026-89810: kernel: drm/amdkfd: Fix error path
  at svm_migrate_copy_to_ram
  Backported to fixes/linux-6.4 and SL-16.0.

- [Package X11:XOrg/intel-opencl]
  SR#1394890 submit to X11:XOrg: submitted, accepted
  Committed: Update to version 26.40.40196.8
```

### AI-written descriptions

With a model set under `[ollama]`, `ctrl+g` in the report screen (or
`dashboard report --ai`) has a model on an Ollama server write each item's
description. The layout, ratings and `[Bug …]` heading lines stay as above:
the model is asked about one item at a time and only writes the text under
its heading. It gets the item's activity, your journal notes (weighted
highest), the item's current state and details, and your local notes on it.
Items the model fails on keep their plain activity lines.

```toml
[ollama]
url = "http://localhost:11434"
model = "qwen3.8:27b"
```

Read the result before sending: the prompt forbids inventing facts, but
models still do.

## Install & run

```sh
pip install --user -e .      # or: uv tool install -e .
dashboard
```

or, without installing: `python3 -m dashboard`.

## Configuration

On first run a commented config is written to `~/.config/dashboard/config.toml`.

| Source   | Needs                                                                 |
|----------|-----------------------------------------------------------------------|
| Bugzilla | `email`; the API key is read from `~/.bugzillarc` or `$BUGZILLA_API_KEY` |
| Jira     | a personal access token (`token`, or `$JIRA_TOKEN`)                   |
| Ollama   | optional; a `model` for AI-written report text                        |
| OBS      | a working `osc` setup; the user comes from `oscrc`                    |

For OBS, `projects = [...]` adds every package in those projects (e.g. projects
where you are a project-level maintainer).

The `[report]` section sets the header template, the output directory and the
line width. Header placeholders: `{name}`, `{weeks}` ("week 48" / "weeks 46-48"),
`{week}` ("48" / "46-48"), `{year}`, `{start}`, `{end}`.

Data is fetched on start and every 15 minutes. The last successful result is
cached in `~/.local/share/dashboard/dashboard.db` (along with topics and notes),
so the dashboard shows data immediately and works offline.

## Keys

| Key   | Action                                   |
|-------|------------------------------------------|
| 1–6   | switch tab                               |
| r     | refresh all sources                      |
| o / y | open in browser / copy URL               |
| p     | pin / unpin (pinned rows go to Overview) |
| e     | edit topic or journal entry, or note on a remote item |
| n     | new topic                                |
| j     | log work (on the selected row, if any)   |
| w / W | last week's report / report for a chosen period |
| s     | cycle topic status (open → active → done) |
| x     | delete topic or journal entry            |
| q     | quit                                     |

Row markers: `★` pinned, `!` needs attention, `✎` has a note.

## Tests

```sh
python3 -m pytest
```
