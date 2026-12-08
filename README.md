# dashboard

A Textual TUI that keeps track of what I'm working on:

- **Bugzilla** (bugzilla.suse.com): open bugs assigned to me, plus any bug with a
  needinfo request for me.
- **Jira** (jira.suse.com): issues matching a JQL query (default: unresolved and
  assigned to me).
- **OBS** (build.opensuse.org): packages I maintain, their build status, and open
  requests involving me.
- **CVEs**: kernel CVE backports for the CVE bugs assigned to me, per branch
  (needed / local / pushed / merged), from a kernel-source checkout.
- **Git-fixes**: upstream fixes for patches already in my kernel branches, and
  whether they apply.
- **GitHub**: issues, pull requests and notifications of my accounts.
- **Git**: local repositories, their uncommitted and unpushed work.
- **Topics**: my own work items, with markdown notes and an open/active/done status.

The **Overview** tab collects everything that needs attention (needinfo, failed
builds, requests from others), active topics, and anything I've pinned.
Any row can carry a local note. On top of that: a weekly report (optionally
written by a local AI model and mailed with msmtp), a commit viewer with an AI
review, and a backport helper for kernel-source.

![The Overview tab](docs/screenshots/overview.svg)

The screenshots show made-up demo data; `python3 scripts/screenshots.py`
makes them again.

## Weekly report

![The report screen, with a change for the AI typed under it](docs/screenshots/report.svg)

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
- **Your comments** in Bugzilla (private ones too) and Jira are read, not
  just counted. The plain draft shows each one as a short quote:
  `Commented: "The patches requested by Intel are now in the SL-16.1
  branch."`. Quoted text from others, Jira markup and long code or log
  blocks are left out.
- **OBS**: commits to my packages, and requests I submitted, accepted,
  declined or reviewed. Requests are filed under the package they touch.
- **CVEs**: "Pushed to for-next: SL-16.0" and "Merged into: SL-16.0", dated
  from the git commits, under the CVE's bug.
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

### Mailing the report

`ctrl+e` in the report screen mails the draft with msmtp. Nothing is sent
without you choosing the address and confirming:

1. **Choose:** the test address, the list, another address, or a dry run.
   A dry run shows the email and msmtp's settings (`msmtp --pretend`, no
   connection) and sends nothing.
2. **Preview and send:** the whole email (From, To, Subject, Date, the body
   as it is in the editor) and the msmtp command it will be sent with.
   Unsaved edits are saved first, so the file matches what was sent. The line
   under it says what to do: `s` sends, Esc doesn't. If it was already sent
   there, it says when.
3. **The list:** after `s`, you also type `send`.
4. **Send:** the message is piped to `msmtp -a <account>
   --read-envelope-from -- <addresses>`. Errors are explained (VPN down,
   login refused, certificate). The heading then shows "mailed to … <when>".

`M` in the main window lists every mailed report, newest first: when, the
period, test or list and the address, the subject. Enter shows the text as
it was mailed. For mails sent before the dashboard kept the text, it shows
the saved report file instead, which may have changed since.

On the command line it mails the saved report file:

```sh
dashboard report --weeks last --mail test --dry-run   # show it, send nothing
dashboard report --weeks last --mail test             # asks y/N first
dashboard report --weeks last --mail list             # asks you to type "send"
```

```toml
[mail]
account = "suse"                       # msmtp account (~/.msmtprc)
sender = "pjakobsson@suse.de"          # empty: the account's from
to = "suse-labs@suse.de"
test_to = "you@example.com"
cc = []
subject = "{first_line}"               # the report's header line
```

Settings → Mail → Test runs `msmtp --pretend` and `--serverinfo`, which
connects to the server but sends nothing. The doctor checks the account.

### AI-written descriptions

With a model set under `[ollama]`, `ctrl+g` in the report screen (or
`dashboard report --ai`) has a model on an Ollama server write each item's
description. The layout, ratings and `[Bug …]` heading lines stay as above:
the model is asked about one item at a time and only writes the text under
its heading. It gets the item's activity, your journal notes and the full
text of your comments (these two weigh highest), the item's current state
and details, and your local notes on it. It's asked to say what the
comments show was found, done or proposed, not to retell them.
Items the model fails on keep their plain activity lines.

It also gets your **kernel-source history** for the period:

- **Which commits:** yours on origin, either pushed to
  `users/<you>/<branch>/…` (shown as for-next) or merged into `<branch>`.
  They're dated by commit date, so a patch counts in the week it was
  committed, rebased or pushed.
- **Where they go:** under the bug or Jira issue their `bsc#`, `jsc#` or
  CVE tag names. Items not otherwise in the report are added for the AI.
  Other commits (git-fixes, `blacklist.conf`, …) go to one "Kernel
  backports and maintenance" item.
- **Not in the plain draft:** the history is only for the AI. An item it
  added is left out if the AI writes nothing for it.
- **You see what's passed:** with `ctrl+g`, a read-only pane next to the
  draft lists, per item, the commits and branches given to the AI. It's
  filled before the AI starts writing, and `ctrl+k` shows or hides it.
  `dashboard report --ai` prints the same list to stderr.

**Asking for changes:** when the AI has written the report, an input opens
under it (`ctrl+a` opens it any time; Esc hides it). Type what you want
changed, e.g. "make the CVE items shorter" or "say bug 123 waits for the
customer", and press Enter. The model gets the report as it is now, your
own edits included, and the facts the items were written from. It returns
the whole report with only that change made, which replaces the draft; one
`ctrl+z` in the report undoes it. Later requests continue the same
conversation, so "shorter still" works. It's told not to add facts that
aren't there, but check the result before sending.

```toml
[ollama]
url = "http://ollama.lan:11434"
fallback_urls = ["http://localhost:11434"]
model = "qwen3.8:27b"
```

**Fallback servers** (`fallback_urls`, Settings → Ollama): each AI task (the
report, a review or question, a backport adaptation) uses the first server that
answers and has the model it needs; the choice is kept for five minutes. If a
server stops answering during a task, the work goes on with the next one: the
report's remaining items, or the conversation of a review or a backport. The
Test button in Settings checks every server. Without fallbacks nothing extra
is probed.

Read the result before sending: the prompt forbids inventing facts, but
models still do.

## CVE tracking

![The CVEs tab](docs/screenshots/cves.svg)

For every CVE in an open bug assigned to me, the CVEs tab shows per branch:

| State | Meaning |
|-------|---------|
| needed | `scripts/check-kernel-fix` asks for a backport, nothing done yet (`maybe` for "might need") |
| local | your local `<branch>-for-next` has it (backported, waiting for you to push it) |
| pushed | `origin/users/<me>/<branch>/for-next` has the fix, `origin/<branch>` doesn't yet |
| merged | `origin/<branch>` has it |

"Has the fix" means a patch with `References: … CVE-…`, or a `blacklist.conf`
entry for the CVE. Every check starts with `git fetch origin` (ssh in batch mode,
so it fails instead of prompting). Only refs are read; the checkout and its
branches are never touched. `check-kernel-fix` takes 10–20 s per CVE, so its
result is cached for `refresh_hours`. The check runs after a Bugzilla refresh
at most hourly. `c` checks now and re-runs the script. When a backport
finishes, the states are read again right away (from the refs, no fetch), so a
fix you just backported shows as `local`. "Mark handled" still needs every
branch pushed or merged.

**Does it apply?** Each branch that still needs the fix also shows whether the
upstream commit from `check-kernel-fix` applies there, e.g. `SL-16.1 needed
(conflicts)`: `clean`, `fuzz`, `conflicts` or `breaks`, the same test as on the
Git-fixes tab (below). It's tried during the CVE check, only when your
kernel-source checkout has no uncommitted changes. A result is kept while the
branch doesn't move, and for `refresh_hours` after it does. Nothing is shown
when the commit isn't in your upstream clone yet.

**View the commit** with Enter or a double click: the upstream fix (and any
other commit `check-kernel-fix` names) opens in the viewer (see below).

**Deadline:** the CVE bug's Bugzilla deadline is shown in its own column,
e.g. `2026-12-01 in 3d`, and your CVEs are sorted by it, soonest first.

- **Red:** it's past and not every branch is pushed or merged yet. This also
  sets the attention mark `!`.
- **Yellow:** due within a week.
- **Dimmed:** every branch is pushed or merged, so the deadline is met.

The Overview tab has the same Deadline column, for CVEs and for Bugzilla bugs
with a deadline. Within "needs attention" and "pinned/active", the soonest
deadline comes first.

**CVEs stay on the list** once their bug has been assigned to you, mine
first:

- **`[handed back]`:** you marked it as handled (below). It's still checked,
  every `watch_refresh_hours` (24 by default). It gets the attention mark
  `!` again if a branch needs the fix again, for example a newly affected
  branch or a push that was dropped.
- **`[reassigned]`:** someone else has the bug now. It's still checked and
  shown, but it isn't flagged, since it's theirs to finish.
- **Assigned again:** if the bug comes back to you, the CVE is yours again.

Bugs listed only because of a needinfo for you don't count as yours.

**`h` Mark as handled** (CVEs tab) is b2tf's "Mark as handled". It hands the
bug back to the security team:

1. It checks the CVE again (`git fetch` and `check-kernel-fix`).
2. It refuses unless every branch is **pushed** or **merged**, and lists the
   ones that aren't. A blacklist entry counts once it's pushed.
3. It shows the bug and every branch, and asks you to confirm.
4. It runs kernel-source's `scripts/python/modify-bugs -B <bug>
   --resolved-cve`. That reassigns the bug to
   kernel-security-sentinel@lists.suse.com and adds the private comment "All
   branches handled", using your `~/.bugzillarc` key.

The CVE then stays on the list as `[handed back]`.

```toml
[kernel]
repo = "~/suse/kernel/kernel-source"
# user = "pjakobsson"   # default: local part of the repo's git user.email
refresh_hours = 6         # re-run check-kernel-fix for my CVEs after this long
watch_refresh_hours = 24  # ... and for the ones that were mine once
```

## Git-fixes

![The Git-fixes tab](docs/screenshots/gitfixes.svg)

The Git-fixes tab (`8`) lists upstream commits that fix patches *you* backported
and that the branch doesn't have yet. It needs the `git-fixes` package and an
upstream clone (`linux_git` or `$LINUX_GIT`).

- **Checking:** once a day in the background, or with `c` on the tab. It reads
  `origin/<branch>`, so your checkout isn't touched. Blacklisted commits are left
  out. The upstream clone is fetched first (remote refs only).
  While it runs, a line above the list shows the progress and the tab title ⟳.
- **Applies:** whether the fix applies to the branch on its own, at its sorted place
  in `series.conf`: `clean`, `fuzz` (not as it is, since the series allows no
  fuzz, but with fuzz 2: only its context needs refreshing, which the backport
  helper can do), `conflicts` (needs adapting), `breaks` (applies, but a later
  patch then fails) or `?` (not checked). It's only tried when your
  kernel-source checkout has no uncommitted changes, in a temporary worktree in
  `scratch_dir` (about 2 GB, removed afterwards). Needs `rapidquilt`. Results are
  kept until the branch moves.
- **States per branch:** needed, local (in `<branch>-for-next`), pushed (in your
  for-next on origin). Merged ones disappear.
- **Category:** the SUSE subsystem, e.g. GRAPHICS or COMPUTE ACCELERATION, from
  `suse-get-maintainers`. The line above the list has them all with their number
  of fixes: `g` shows the next one, `G` the previous, or click one. "All" shows
  everything.
- **Filter** with `/`: words, a category, a branch, `:clean`, `:fuzz`, `:conflicts`,
  `:breaks`, `:stable` (tagged for stable) or `:hidden`. Enter or Esc goes back to the list.
- **View** with Enter or a double click: the upstream commit opens in the viewer
  (see below).
- **Backport** with `b`: the selected fixes (`space`), or the one under the
  cursor, with `git-fixes` as References. A fix for a CVE you track is labelled
  and gets the CVE's references, so it's backported on its own.
- **Hide** with `h`. `:hidden` finds it again, and `h` brings it back.

The Overview has one line with the totals; pin (`p`) single fixes to see them there.

```toml
[kernel]
gitfix_branches = ["SL-16.1", "SL-16.0"]
gitfix_hours = 24
gitfix_fetch = true
```

## GitHub

The GitHub tab (`9`) works through the `gh` CLI, with one stored login per
account. Add your accounts in Settings (`S` → GitHub, comma separated) and log in
to each once with `gh auth login` (gh keeps several accounts side by side).
Private repositories are left out everywhere.

- **Listed:** open issues and pull requests that involve an account (author,
  assignee, mentioned, commented) or ask for its review, open pull requests to
  your own repositories, and unread
  notifications (switch them off with `notifications = false`).
- **Attention `!`:** a review requested from you; a pull request from someone
  else to a repository you maintain (admin or maintain rights) that nobody has
  reviewed yet ("needs review"); your PR with failing checks or changes requested; an unread notification that mentions you, assigns you,
  asks for a review, or reports CI.
- **View** with Enter or a double click: the issue or pull request in the viewer
  (see below): its description, the comments and reviews by date, and for a
  pull request the diff. Rows without one (a release, a CI run) open in the browser.
- **Work report:** only repositories in `report_repos` (`owner/name`, or
  `owner/*` for all of an owner's) go into it. In Settings, **Choose repos…**
  lists your public repositories (own, member of, contributed to; archived
  ones left out) to tick, with a filter. `R` on a row adds its repo or
  takes it out again; the details pane says whether it's included. From
  those repos the report gets your comments, reviews, issues and pull requests
  opened/closed/merged, releases, and commits per repo (with their headlines).
  Comments go to the AI in full, as for Bugzilla and Jira.

Activity comes from GitHub's event list, which holds your last 300 events (at
most 90 days), so reports far back may miss some.

```toml
[github]
accounts = ["octocat"]
notifications = true
report_repos = ["octocat/dashboard", "SUSE/*"]
```

## Local git repositories

Add the paths of local repositories in Settings (`S` → Git repos, comma
separated), or with **Add repository…**: a directory tree where git
repositories are marked, and only a git repository can be added (browse to
it, or type a path and press Enter). The Git tab (`0`) has one row per repository:
- the branch
- uncommitted changes, and commits not pushed to (or not pulled from) its upstream
- the last commit

A path that isn't a repository gets the attention mark.

- **Enter** opens the repository in the viewer: `git status`, the uncommitted
  changes (`]`/`[` change their context) and the latest 15 commits. `a` reviews
  the uncommitted work and suggests a commit message.
- **Report:** your commits in the period, on any branch, per repository. The
  report itself says how many ("5 commits"); their subjects go only to the AI
  (ctrl+g), so it can say what the work was. They are found by each repository's
  `user.email`, plus any emails under "More author emails".

```toml
[git]
repos = ["~/src/dashboard", "~/work/tool"]
emails = ["old.address@example.com"]
```

## The viewer

![An upstream commit in the viewer](docs/screenshots/viewer.svg)

CVEs, git-fixes and GitHub items open in the dashboard's own viewer, coloured
like tig's pager, with a cursor line:

| Key | Action |
|-----|--------|
| ↑/↓ | scroll (shift: 10 lines at a time; ←/→ sideways) |
| j/k | move the cursor |
| space / b | page down / up |
| g / G | top / bottom |
| ) / ( | next / previous file |
| } / { (or @) | next / previous hunk |
| ] / [ | more / less context, like tig (commits only: GitHub serves PR diffs with 3 lines) |
| / then n / N | search, next / previous match |
| a | AI review |
| tab | between the text and the question prompt |
| o | open in the browser |
| q / Esc | close |

**AI review** (`a`, when an Ollama model is set) uses the backport model and its
thinking/timeout settings. For an upstream kernel commit it explains what is
fixed and how, judges whether the fix is right and complete, and what to expect
when backporting; it can read the code in your upstream clone (at the commit and
just before it, file history, other commits), read-only. A pull request gets a
maintainer's review with a suggested reply; an issue a summary, likely cause and
next steps. The review appears under the text, with a prompt for follow-up
questions in the same conversation.

The backport helper in the TUI uses it too (for an upstream commit with ]/[ and the AI review with
code lookups). `dashboard backport` on the command line pipes patches into `viewer` (default `tig`).

## Backporting

`b` (on a CVE row it is pre-filled from `check-kernel-fix`) or
`dashboard backport` backports upstream commits to a kernel-source branch the
way `b2tf suse-fixes` does. **It never pushes**; it ends by printing the push
command for you to run.

```sh
dashboard backport --cve CVE-2026-74419                 # asks which needed branch
dashboard backport -b SL-16.0 --refs "CVE-… bsc#…" 960c4a8069bf [more hashes]
```

- Work goes to the local branch `<branch>-for-next` in its own git worktree
  (`worktree_dir`). It is created from `origin/<branch>`, or rebased onto it
  when it fell behind. Your own checkout is never touched. The run refuses
  to start if the worktree has uncommitted changes.
- When rebasing, local commits whose change is already in `origin/<branch>`
  (pushed and merged, maybe with other lines added around it since) are
  dropped, and the log says so; the rest are replayed on top. If that fails,
  the branch is left exactly as it was and the error names the commit.
- Per commit:
  1. Skipped when already backported (`Git-commit`/`Alt-commit`/`No-fix`),
     blacklisted, or part of the base kernel. Siblings come from kernel-source's
     `scripts/alt-commits/alt-lookup`: cherry-picks, identical diffs, and the
     same subject plus author date. Its own "(cherry picked from …)" lines count
     too. When SUSE has a sibling, the commit is offered as an `Alt-commit` on
     that patch, and a blacklisted sibling is reported. Missing prerequisites
     that SUSE has under a sibling hash count as backported.
     alt-lookup keeps its database in the main checkout's
     `.git/alt-commits.db`. With `alt_scan` (default) it builds and refreshes
     it by itself; a full scan takes about 30 s.
  2. Otherwise format-patched from the upstream clone (`linux_git`, default
     `$LINUX_GIT`), tagged with `Git-commit`, `Patch-mainline` (first mainline
     tag, never a stable one), `References` and `Acked-by`, and inserted with
     `series_insert`.
  3. Checked in `scratch_dir` (default `/dev/shm/{user}`, i.e. RAM rather
     than disk) with `sequence-patch --rapid`: one run over the whole series,
     naming the failing patch with per-hunk hints. Without rapidquilt (or with
     `rapid = false`) it falls back to `--fast`: sequence up to the patch,
     dry-run it with patch(1), then sequence the whole series.
  4. When it applies, the `.c` files it touches are compiled in that tree
     (`make O=<scratch>/build olddefconfig` with the `config/x86_64/default`
     that sequence-patch copies in, then the objects). It takes seconds. If
     it fails, the compiler errors are shown and "keep for fixing by hand"
     becomes the default; "AI adapt" gets the errors as its task. Objects
     this config doesn't build are skipped. Turn it off with `compile = false`.
- Then you choose:
  - **backport**: commit with `scripts/log`.
  - **blacklist**: commit a `blacklist.conf` entry with a reason.
  - **Alt-commit**: offered when a patch with the same subject and identical
    diff is already there.
  - **keep**: leave the patch in the worktree to fix by hand, and stop.
  - **skip** or **abort**.
- `--yes` commits what applies and skips the rest.
- **Edit by hand** (`e`, on a patch that fails, doesn't compile, or after the
  AI's adaptation):
  1. The patch opens in your editor (`editor` in Settings; otherwise
     `$VISUAL`, `$EDITOR`, nvim, vim or vi).
  2. When you quit the editor, it's checked again: does it apply, does it
     compile.
  3. Then you choose: commit, edit again, view, keep it in the worktree for
     later, or discard your edits (the previous version comes back).

  `k` keeps the patch in the worktree without opening an editor.
- **Questions** come as a list. Use ↑/↓ and Enter, or press an answer's key.
- **Backing out:**
  - Esc at any question asks "Abort the backport?" (the default is to go
    back);
  - Esc while a step runs (sequence-patch, a compile, the AI) asks the same
    and then stops it, including everything it started;
  - Ctrl-C does the same in `dashboard backport`.

  Either way the patch being worked on is taken out of the worktree again.
  Commits already made in the run stay, and so does a patch you chose to
  keep for fixing by hand.
- **view** opens the patch in the dashboard's viewer (see "The viewer"), with
  more or less context and an AI review on `a`. On the command line
  (`dashboard backport`) it is piped into `viewer` (default `tig`).

### When a patch doesn't apply

The failure menu has three extra helpers:

- **(f) refresh with fuzz.** Offered, and the default, when the patch doesn't
  apply as it is (the series allows no fuzz) but does with fuzz 2: only its
  context differs. The tree is sequenced up to the patches before it, the patch
  is applied with fuzz, and it is made again from the result (`git diff` of the
  touched files), keeping its header. The refreshed patch is checked and built
  like one edited by hand, then you commit, edit, view, keep or discard it. The
  log shows patch(1)'s "succeeded with fuzz" lines.
- **(p) backport prerequisites first.** No AI involved. The helper looks for
  upstream commits since the base kernel that the patch needs. Missing ones are
  listed, each with its reason. This choice queues them, oldest first, before
  the failing commit. Two kinds of evidence count:
  - lines a failed hunk expects that the SUSE tree lacks (`git log -S` on
    those lines);
  - identifiers the added lines use (called functions, struct members,
    macros and enum constants, struct/union/enum names) that occur nowhere in
    the SUSE tree, traced to the commits that added them.

  The identifier check also runs when a patch applies cleanly, because a patch
  can apply and still not build. Then (p) becomes the default.
- **(i) AI adapt.** A model on Ollama (`[ollama] backport_model`, default
  `model`) adapts the failed hunks.
  - **No whole files.** Instead of being sent whole files, it uses read-only
    lookup tools on three trees (`suse`, `upstream_before`, `upstream_fix`):
    `get_function`, `find_symbol`, `read_lines`, `get_definition`, `history`
    (upstream commits that changed a file or function since the base kernel,
    marked backported or not), `show_commit` and `suse_patches_for`.
    `tool_budget` limits the lookups.
  - **Edits, not diffs.** It answers with exact old/new text edits. The
    dashboard applies them, rebuilds the patch with `diff -u` and adds the
    model's note as `[user: …]` above `Acked-by`. Edits may also touch files
    outside the upstream patch (e.g. a header) or create new ones. They are
    added to the patch the way `quilt add` would add them.
  - **No repeats.** A lookup it already made (or a line range it has already
    read) gets a pointer to the earlier result instead of the same text again,
    and doesn't count against `tool_budget`.
  - **Checked.** The rebuilt patch is checked with sequence-patch and, with
    `compile_check`, by building the touched objects. Problems go back to the
    model, for up to `attempts` tries.
  - **No silent drops.** A failed hunk whose change isn't in the result counts
    as dropped. Each dropped hunk must be listed by the model with a reason
    (e.g. the function doesn't exist in this kernel), or the proposal is
    rejected. The review shows "Dropped n of m failed hunks; this is a partial
    backport" with every hunk and its reason.
  - **Reviewed.** You see the result and the change against the upstream
    patch, then commit, edit by hand, retry with a hint, or discard.
    Nothing is committed without you.
  - **Progress:** while the backport works (a fetch, applying the series, the
    AI), a line at the bottom of its screen shows a spinner, the current step
    and how long it and the whole run have taken. It's hidden while the
    backport waits for you.
  - **Side by side.** In the review, `(s) side by side` compares the suggestion
    with the original in `diff_viewer` (default `nvim -R -O {left} {right}`:
    both files as they are, read-only, with no lines inserted to align them;
    `nvim -d -R {left} {right}` gives an aligned diff instead). There are
    three views:
    1. upstream file with the fix | SUSE file with the adapted patch (the
       default);
    2. upstream patch | adapted patch;
    3. SUSE before | after.

    The files are read-only copies, so editing them changes nothing. Without a
    viewer, a built-in two-column view shows both files, line next to line.
  - **Description.** When the session ends, the assistant is always asked
    to describe what it did, in its own conversation: per file, what it
    adapted and why, what it dropped, and what to check before committing.
    If it gave up, it describes what it tried and what blocked it. The
    description goes into the backport log.
  - **Questions.** After that, whether with an adapted patch or after
    giving up, an "Ask about this backport" line appears at the bottom of the
    backport log, right under what the AI wrote. The answers appear in the log
    above it. The model answers in the same conversation, so it remembers what
    it looked at, and it can look up more code (read-only). An empty line or
    Esc continues; `(q) ask about it` in the review menu comes back to it.

`num_ctx = 0` uses the model's full context window. It is one value for all
requests because Ollama reloads the model when it changes. On a machine
without a big GPU, expect minutes per model reply (`backport_timeout`).

## Install & run

```sh
pip install --user -e .      # or: uv tool install -e .
dashboard
```

or, without installing: `python3 -m dashboard`.

## Configuration

Press `S` for the settings screen. It has a tab per service with every
option, notes on where empty values come from (e.g. the key in `~/.bugzillarc`),
and a **Test** button that tries the values you entered. Testing doesn't save
them. `ctrl+s` saves to `~/.config/dashboard/config.toml` (mode 600, since it
can hold keys and tokens) and reloads. Only values that differ from the default
are written. The file can also be edited by hand.

| Source   | Needs                                                                 |
|----------|-----------------------------------------------------------------------|
| Bugzilla | `email`; the API key is read from `~/.bugzillarc` or `$BUGZILLA_API_KEY` |
| Jira     | a personal access token (`token`, or `$JIRA_TOKEN`)                   |
| Ollama   | optional; a `model` for AI-written report text                        |
| CVEs     | a kernel-source checkout (`[kernel] repo`) and Bugzilla               |
| OBS      | a working `osc` setup; the user comes from `oscrc`                    |

OBS goes through osc and its stored credentials. Background commands never get
the terminal, so when osc's credentials expire (e.g. the kernel keyring backend)
the OBS tab shows "osc needs your password" instead of osc silently waiting for
a password and swallowing your keys. Run `osc api /about` once in a terminal,
then refresh with `r`.

For OBS, `projects = [...]` adds every package in those projects (e.g. projects
where you are a project-level maintainer).

**Home projects** (`home = true`, the default; Settings → OBS → My home projects):
`home:<user>` and all its subprojects are included too. Their packages show in
the OBS tab with their builds, and the work in them goes into the report: your
commits ("Created the package" for a new one, "Branched from …" for an
`osc branch`). For packages OBS syncs from git (`<scmsync>`, e.g.
src.opensuse.org) the report uses your commits in that repository instead,
read from its public API, since OBS only mirrors them.

To track only some of them, list them under **Home packages to track**
(`home_packages`, `project/package` or patterns like `home:me:rocm/*`), or press
**Choose packages…** to tick them in a list of every package in your home
projects. With none chosen, all are tracked.

The `[report]` section sets the header template, the output directory and the
line width. Header placeholders: `{name}`, `{weeks}` ("week 48" / "weeks 46-48"),
`{week}` ("48" / "46-48"), `{year}`, `{start}`, `{end}`.

Data is fetched on start and every 15 minutes. The last successful result is
cached in `~/.local/share/dashboard/dashboard.db` (along with topics and notes),
so the dashboard shows data immediately and works offline.

## Keys

| Key   | Action                                   |
|-------|------------------------------------------|
| 1–9, 0 | switch tab                              |
| r     | refresh all sources                      |
| o / y | open in browser / copy URL               |
| p     | pin / unpin (pinned rows go to Overview) |
| e     | edit topic or journal entry, or note on a remote item |
| n     | new topic                                |
| j     | log work (on the selected row, if any)   |
| w / W | last week's report / report for a chosen period |
| s     | cycle topic status (open → active → done) |
| c     | check CVEs now (fetch + check-kernel-fix) |
| b     | backport (pre-filled on a CVE row)       |
| h     | mark a CVE as handled (CVEs tab)         |
| R     | GitHub tab: the row's repo in or out of the work report |
| ctrl+e | mail the report (report screen)         |
| M     | mailed reports (Enter shows what was sent) |
| S     | settings                                 |
| D     | doctor: check the setup                  |
| x     | delete topic or journal entry            |
| q     | quit                                     |

Row markers: `★` pinned, `!` needs attention, `✎` has a note.

## Passphrases and passwords

Commands the dashboard runs in the background have no terminal, so they can't
steal its keys. When one of them needs a secret, the dashboard asks in a
dialog instead. Enter sends the answer and Esc cancels.

- **ssh key passphrase:**
  - before the first `git fetch` (CVE check or backport) the dashboard makes
    sure an ssh-agent holds your key;
  - if no agent is running, it starts one for the session and stops it on
    exit;
  - so you're asked once per session, not on every fetch;
  - an agent you already run is used as is.
- **ssh host-key questions** (yes/no) come in the same dialog, shown in
  plain text.
- **OBS password:** when osc's stored password has expired, the dashboard
  asks for it, checks it against the API and hands it to osc to keep, then
  refreshes OBS. If you cancel, it asks again at the next refresh (r).

Answers travel over a private socket in `$XDG_RUNTIME_DIR` (mode 0600). They
are never logged or written to disk by the dashboard. On the command line
(`dashboard report`, `dashboard backport`) there is no dialog, so ssh still
needs an agent there.

## When something doesn't work

- **`dashboard doctor`** (or `D` in the TUI) checks everything the dashboard
  depends on and says what to do about each problem:
  - the config file;
  - Bugzilla, Jira and Ollama logins;
  - osc credentials;
  - whether the kernel git server resolves (VPN);
  - ssh keys (in the TUI, a passphrase-protected key is fine: you're asked);
  - the upstream clone and its base tag;
  - `check-kernel-fix` and alt-lookup;
  - the tools: patch, make, gcc, quilt, rapidquilt, tig and the diff viewer;
  - free space for the scratch trees.

  The quick part runs at startup and only speaks up when something's wrong.
- **Log file:** `~/.local/state/dashboard/dashboard.log`. It records every
  failed command with its output, every error or warning shown, crashed
  background tasks with tracebacks, and the doctor's findings.
- **Errors you can copy:** error popups go away and can't be selected, so
  every error (popups, failed backports, crashed background tasks with their
  traceback) is also kept: `E`, on any screen, lists this session's errors in
  a text view, and when you quit they are printed in the terminal. Questions
  the backport helper asks in a dialog are also written to its log.
- **Config problems** (a syntax error, a wrong type) don't stop the dashboard.
  The affected settings fall back to their defaults and the problems are shown
  at startup. When the settings screen saves over a file it couldn't read, it
  first keeps a copy as `config.toml.broken`.
- **Two dashboards at once:** the second one warns at startup, and a backport
  to a branch another dashboard is already working on is refused.
- **Progress:** while the CVE check or a refresh runs, a line above the key
  hints shows it, e.g. `⟳ CVE check: check-kernel-fix CVE-2026-99148 (2 of 5)…`,
  with a progress bar and the elapsed time. The CVEs tab title shows ⟳, and
  `c` during a check says it's already running instead of starting again.
- **Background tasks never close the app:** errors are shown and logged
  instead.
- **Bugzilla and Jira** requests are retried (3 tries with backoff) on rate
  limits (429), gateway errors (502–504) and network hiccups.
- **RAM:** a backport run removes its expanded trees from the scratch
  directory (tmpfs) when it ends. It keeps only the unpacked vanilla tree
  and the build directory. `dashboard clean` removes those too.
- **A worktree with uncommitted changes**, e.g. after an interrupted run, can
  be viewed or reset from the backport prompt (with a confirmation). That
  is only offered in the dashboard's own worktrees.
- **Assistant transcripts** are kept in `~/.local/state/dashboard/transcripts/`
  (the newest 50). If a session fills the model's context window, the log
  says so and older lookups are trimmed.
- **check-kernel-fix output the dashboard can't read** (ACTION NEEDED with no
  readable branch, or no verdict) is reported as a possible format change
  instead of silently showing nothing to do.

## Tests

```sh
python3 -m pytest
```

## License

GPL-2.0-only; see [LICENSE](LICENSE).
