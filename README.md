# diaspora

**Bring fixes home from your peers: picked, ported and tested by an agent.**

A fork that has gone its own way cannot merge from where it came from any
more, and the project it came from is not going to merge the fork. diaspora
stops treating that as an upstream/downstream problem. Every repository
that shares your history is a **peer**: Nick's nvc is a peer of our nvc,
Sandia's Xyce is a peer of our Xyce, and our repositories are peers of
theirs. Fixes and features move between peers one at a time, by choice,
and only after they pass your tests.

You say who your peers are in a `diaspora.conf` at the top of your
repository. Then:

```
$ diaspora
Fetching nickg (https://github.com/nickg/nvc.git master) ...

nickg: 644 commits to look at: 219 suggested, 413 to review, 12 ignored by policy
  not listed: 19 excluded paths, 4 imported earlier, 2 same patch already here

  1 [x] 3cb89e1f0f 2026-01-06 bugfix   +47 -7     Parse Verilog pulse control specparams
  2 [x] d95d3e6808 2026-01-07 bugfix   +36 -33    Handle 'b' symbol in Verilog sequential UDP
  3 [ ] 5769d74252 2026-01-08 feature  +189 -38   Correctly implement x/z transitions in Verilog ...
  4 [x] df04425a0c 2026-01-08 bugfix   +23 -0     Handle empty named port connections
  ...
Import 3 of 50?  [Enter = go, numbers toggle, ? = help]
```

Pick, press Enter, and each chosen commit is applied on an import branch,
ported by the agent where it does not apply, tested as `diaspora.conf`
demands, and, if it passes, copied to your branch with a note of where it
came from. What you turn down is remembered and not offered again.

## Install

Python 3 (standard library only; tested with 3.13) and git. Run it from a
checkout (`bin/diaspora`), or:

```
make install                # under /usr/local; PREFIX=... for elsewhere
make link PREFIX=~/.local   # or a symlink to this checkout
make check                  # the tests
```

Both install the man page too (`man diaspora`; `MANDIR=...` to put it
elsewhere than `$(PREFIX)/share/man`).

The agent is [Claude Code](https://claude.com/claude-code) run headless
(`claude -p`); any other command can stand in for it (see [The
agent](#the-agent)). Without an agent diaspora still works: it classifies
commits from their messages and stops at conflicts for you to resolve.

## Getting started

```
cd ~/src/nvc
diaspora init          # writes a starting diaspora.conf from your remotes
$EDITOR diaspora.conf  # peers, test commands, what testing is required
diaspora test          # do the test levels pass on your branch as it is?
diaspora               # list what the peers have, pick, import
```

Commit `diaspora.conf`: it is part of the repository, and peers that run
diaspora read it too (your `[export]` rules tell them what you do not
offer).

## What a run does

1. **Fetch** each peer's branch into `refs/diaspora/<peer>/<branch>`. Your
   remotes and tags are not touched.
2. **Scan.** Every peer commit you do not have, minus what is already
   settled: the same patch is already in your tree, you imported it before,
   the ledger has a verdict, it only touches paths you excluded or code you
   removed. A commit that only changes files you do not have is set aside
   (`--all` shows it).
3. **Triage.** Each remaining commit gets a kind (`bugfix`, `feature`,
   `docs`, ...). A fast pass reads paths and messages; the agent then looks
   at the commits that pass leaves open, with your tree at hand, and says
   whether the change is relevant here, how risky it is, and why. Your
   policy turns that into *suggested* (`[x]`), *to review* (`[ ]`) or
   *ignored* (not listed).
4. **Pick.** The list is interactive: toggle numbers, `s 3` shows a commit,
   `r 3 why` rejects it for good, `l 3` puts it off until later.
5. **Import** on a branch of its own, `diaspora/import/<time>`, in a
   separate worktree (your checkout and your uncommitted work are left
   alone). Per commit:
   - `git cherry-pick`. If it applies, good.
   - If it conflicts, or it touches code you have declared rewritten, the
     agent ports the *intent* of the change into your code, tests included.
     With no agent, the run stops and you resolve it by hand
     (`diaspora continue`).
   - A conflict is also looked into: which of the peer's earlier commits
     last changed the conflicting lines and are not here (rejected,
     deferred, never picked)? Those are named ("builds on 3f2a1c9d10
     "Rename x" (rejected)") in the run's output, the ledger note,
     `diaspora.log`, `diaspora show` and the page, and the agent is told
     of them. The page's **Bring both in** marks them for the next import
     with the commit; on the command line, `diaspora import --pick` both
     (`diaspora reopen` a rejected one first).
   - The **test levels required** for that kind of change are run. On a
     failure the agent gets one attempt to repair the import; if it still
     fails the import is dropped from the branch and recorded as failed.
6. **Promote.** What passed is fast-forwarded onto your target branch
   (`main`, or whichever branch you were on), together with the ledger
   entries. If your branch moved in the meantime, the imports are replayed
   on it and tested again first.

Nothing reaches your branch untested, and nothing is ever pushed.

If a required test fails *without* the import, diaspora says so and stops:
no import can be validated against a broken baseline. A regression suite
that has failures of its own is handled differently: the gate is then that
the import adds no failure (see [below](#a-suite-that-already-has-failures)).

## diaspora.conf

It looks like a git config file. Values run to the end of the line and are
taken as written, so shell commands need no quoting; comments are whole
lines starting with `#` or `;`; a trailing `\` continues a line. A repeated
key adds to a list (`run` lines are joined with `&&`).

```ini
[diaspora]
	target = master
	import = bugfix security perf
	ignore = docs ci style
	export = bugfix

[peer "nickg"]
	url = https://github.com/nickg/nvc.git
	branch = master
	exclude = www/** NEWS.md .github/**

[test "compile"]
	run = mkdir -p "$DIASPORA_BUILD" && cd "$DIASPORA_BUILD"
	run = { [ -f Makefile ] || "$DIASPORA_SRC/configure"; } && make -j"$(nproc)"

[test "full-regression"]
	needs = compile
	run = make -C "$DIASPORA_BUILD" check
	timeout = 3h

[require]
	default = full-regression
	docs = none
```

[`examples/`](examples) has the `diaspora.conf` of four real forks: nvc,
Xyce, Icarus Verilog and VACASK. In all of them the full regression is the
gate for every kind of change, and since their suites have failures of
their own, it is a [no-new-failures](#a-suite-that-already-has-failures)
gate, fed by a regression harness for the first three and by `ctest` for
VACASK, which must also pass a second level, `mixed-signal`: vamos's tests
and the VACASK/nvc co-simulation demos, through the same harness. Between them they show a separate build tree and an in-tree build,
autotools and CMake, and a fork that shares no git history with its peer
(`since`).

### `[diaspora]`

| key | meaning | default |
|-----|---------|---------|
| `target` | branch that imports land on | the branch you are on |
| `import` | kinds suggested for import | `bugfix security perf` |
| `ignore` | kinds not listed at all | `docs ci style` |
| `export` | kinds offered to peers | `bugfix security perf` |
| `max-lines` | a bigger change is listed for review, not suggested | no limit |
| `strategy` | `each`: test every import; `batch`: test them together, and if that fails find the import that breaks them by bisecting | `each` |
| `promote` | `ask`, `yes` or `no`: copy what passed to the target | `ask` |
| `workspace` | `worktree` (separate, kept between runs) or `inplace` (your checkout, which must be clean) | `worktree` |
| `worktree`, `build` | where the worktree and its build directory live | `~/.cache/diaspora/<repo>/` |
| `ledger` | the ledger file | `diaspora.ledger` |
| `log` | the account of what was tried and did not work | `diaspora.log` |

Kinds: `bugfix security perf feature test refactor docs build ci style
other`; `all` and `none` also work. Kinds in neither `import` nor `ignore`
are listed for review.

### `[peer "name"]`

| key | meaning |
|-----|---------|
| `url` | where the peer lives (or `remote = upstream` to use a git remote) |
| `branch` | its branch (default: its `HEAD`) |
| `since` | a commit or a date: ignore the peer's history before it |
| `import`, `ignore`, `export`, `max-lines` | this peer's policy, instead of the `[diaspora]` one |
| `review` | kinds to list for review even if policy would suggest or ignore them |
| `paths` | only commits touching these paths are considered |
| `exclude` | paths that are never taken; a commit touching nothing else is dropped, and these files are left out of a mixed commit |
| `test` | test levels required for imports from this peer |
| `export-paths`, `export-exclude` | which of our paths this peer is offered |
| `export-test` | test levels an export branch must pass (default: none) |

Path lists are globs: `src/**` is everything under `src`, `*.md` matches
at any depth, `*` stays within one directory.

### `[test "level"]` and `[require]`: what testing is required

A test level is a named command. `needs` puts levels in order;
`timeout` (`90s`, `45m`, `2h`) and `retry` (for a flaky suite) are
optional. Commands run in the import workspace with:

| variable | |
|----------|---|
| `DIASPORA_SRC` | the source tree under test (the workspace) |
| `DIASPORA_BUILD` | a build directory kept between runs |
| `DIASPORA_REPO` | your checkout |
| `DIASPORA_PEER`, `DIASPORA_COMMIT` | what is being imported |
| `DIASPORA_FAILURES` | where a `pass = no-new-failures` level lists the failing tests |

A level tests whatever its command builds, so the build has to pick up
everything an import can change: generated sources, a new file in the
build system, a changed configure script. A stale build passes anything.
A build that runs in the source tree may rewrite tracked files there (a
regenerated `configure`); diaspora puts them back before the next import
and keeps them out of what it commits.
(nvc's `configure`, for one, turns maintainer mode off in a git worktree,
after which make no longer regenerates its lexers;
[`examples/nvc.diaspora.conf`](examples/nvc.diaspora.conf) shows the way
round it.)

`[require]` says which level an import must pass, by kind of change:

```ini
[require]
	default = full-regression
	docs = none
	test = unit

[require "nickg"]
	feature = full-regression
```

Everything passes `full-regression` except documentation (no testing) and
test-only changes (`unit`); the second section is stricter or looser for
one peer. The most specific line wins: the peer's kind, the kind, the
peer's default (`test =` in its `[peer]` section), the default. With just
`default = full-regression`, the full regression is the gate for
everything.

#### `strategy = batch`: one run of the suite, and bisecting

With `batch` the imports are tested together, once. When that fails,
diaspora bisects them: it tests the first half, then a quarter, and so on
(about log2 N runs for N imports) to find the first import with which the
suite fails. That one, on top of the imports before it (which passed
together), gets the agent's repair attempts; if it still fails it is left
out. The imports after it are put back on top and tested again, and
bisected again if they fail. The imports before it are done. For a suite
that takes hours this is the difference between a night and a week.

#### A suite that already has failures

A regression in which some tests fail on your own branch cannot be a gate
by exit status. Such a level compares instead:

```ini
[test "full-regression"]
	needs = compile
	run = ./run-suite --failures-to "$DIASPORA_FAILURES"
	pass = no-new-failures
	retry = 1
```

The command runs the suite and writes the names of the failing tests, one
per line, to the file `$DIASPORA_FAILURES`; it exits 0 if the suite ran at
all. The level passes when no test fails that did not already fail on the
code before the import.

That reference is measured by running the same level on the code before
the import. It is kept in `.git/diaspora/results/`, per source tree, and
what a passing import measured is the reference for the next one, so in
the steady state an import costs one run of the suite. A reference older
than `reference-age` (default `1d`; `0` never expires) is measured again,
because the tools around the suite move too. `diaspora test
full-regression` measures the reference for your branch ahead of time.

Suites have tests that come and go. An import is blamed for a failure
only if it stands up to two checks: the code *without* the import is
measured once more (the failure may simply have been absent from the one
run that made the reference; measurements of a tree add up, a test that
failed there once counts as failing there), and with `retry` the import
itself is run again and the failure has to come back. So a refused import
costs up to two extra runs of the suite; a passing one costs none.

### `[divergence]`

```ini
[divergence]
	rewritten = src/jit/**
	removed = contrib/**
	lists = test/regress/testlist.txt NEWS.md
```

Commits touching only `removed` paths are not applicable and never listed.
A commit touching `rewritten` paths is handed to the agent even when the
diff applies: a diff that applies to rewritten code is often wrong.

Each candidate is checked against the files our own commits have changed
since this repository parted from the peer (on the target, not imports
from the peer, not patches it has too). The page labels it **touches
ours: N** or **no overlap**, and its tip names the files and which of our
commits changed them; on the terminal it is a note under the commit. A
repository that was copied rather than cloned shares no history with the
peer: then the peer's `since` is taken as the commit it was copied from,
and a file counts as ours when one of our commits (after the copy) changed
it and it differs from the peer's both then and now. With neither, there
is no label. `lists` names files that nearly every commit adds a line to
(test lists, NEWS): both sides changing one is not counted as an overlap,
though the tip still mentions it.

### `[export]`

`exclude` and `paths` say what never leaves this repository. They hold for
`diaspora export`, and a peer running diaspora honours them when it scans
you.

### `diaspora.local.conf`

Same syntax, next to `diaspora.conf`, not committed (`diaspora init` adds
it to `.git/info/exclude`). A key set there replaces that key from
`diaspora.conf`. Use it for what is true of one machine only: build
directory, job counts, which agent.

## The agent

```ini
[agent]
	command = claude
	triage = auto
	triage-model = haiku
	fix-attempts = 1
```

| key | meaning | default |
|-----|---------|---------|
| `command` | the agent; `none` for no agent | `[agent] command` in `~/.config/diaspora`, else `claude` (on `PATH`, or in `~/.local/bin`) |
| `triage` | `auto`: ask about commits the message pass is unsure of; `all`; `off` | `auto` |
| `triage-batch`, `triage-max`, `triage-jobs` | commits per question (each answer is cached in `.git/diaspora/triage.json` as it comes, and that commit is never asked about again), commits per run, questions asked at once | 1, 100, 4 |
| `port` | let the agent port conflicts and repair test failures | `true` |
| `fix-attempts` | repair attempts after a failed test | 1 |
| `model`, `triage-model` | models for porting and for triage | the agent's own default |
| `timeout` | per agent call | `30m` |
| `max-cost` | dollars the agent may spend in one diaspora command (an import, a plan, a job of the page); `--max-cost` overrides it | `[agent] max-cost` in `~/.config/diaspora`, else no limit |
| `triage-args`, `port-args` | replace the tool permissions passed to `claude` | see below |

Triage answers are cached in `.git/diaspora/triage.json`, so a commit is
asked about once. Triage is read-only (`Read`, `Grep`, `git show/log/grep`).
For porting the agent may edit files and run git, but not commit, push or
switch branches; diaspora commits and runs the tests itself. If you want
the agent to build and run tests while porting, widen `port-args`.

Prompts and answers are kept under `.git/diaspora/logs/`, with a record of
each call (`*.running` while it works: its pid, Claude Code session and
what it is about; `*.call` after, with what it cost), and the cost of a
run is printed at its end. The page's **Agent** button shows them, with
what each cost and what today's calls came to, live transcripts and a
Kill.

**A cost limit.** With `max-cost` (or `--max-cost 5`) diaspora stops
calling the agent once its calls in that command reach the limit, and
tells Claude Code what is left of it on every call (`--max-budget-usd`),
so that no single call runs far past it. Commits that apply as they are
still go in and are tested. Those that need the agent (a conflict, code
rewritten here, a discussion to follow) are left out as "left for later",
offered again next time and not entered in `diaspora.log` (they were not
tried). A failing test is not repaired. The run's summary, the cron
report and the notice say that the limit was reached.

Any other program can be the agent. It is run as `<command> triage|port|fix`
in the directory to work in, gets the prompt on standard input and the
JSON schema of the answer in `$DIASPORA_SCHEMA`, and prints one JSON
object. [`tests/fake_agent.py`](tests/fake_agent.py) is a small one.

### Running diaspora from inside an agent session

An agent session can drive diaspora instead of being called by it:

```
diaspora list --json                    # candidates, with triage
diaspora show <commit>
diaspora import --pick <commit> --no-agent
                                        # exit 3: stopped at a conflict
(resolve in the workspace, git add)
diaspora continue                       # tests, records
diaspora promote                        # copy to the target branch
diaspora reject <commit> -m "why"
```

Without a terminal and without `--yes`, `import` only lists; with `--pick`
it applies and tests but leaves the result on the import branch for
`diaspora promote`. Exit status: 0 done, 3 waiting (conflict, or the
baseline fails), 4 some imports failed, 1 error.

## Provenance and the ledger

Every imported commit keeps its author and date and says where it came
from:

```
Diaspora-Origin: nickg@df04425a0c8b... (adapted)
```

`applied` means the cherry-pick went in as it was; `adapted` means the
agent or you ported it.

`diaspora.ledger`, committed next to `diaspora.conf`, has one JSON line per
decision:

```json
{"commit": "df04425a0c...", "date": "2026-11-17", "dir": "import", "kind": "bugfix", "peer": "nickg", "subject": "Handle empty named port connections", "tests": ["compile", "full-regression"], "verdict": "adapted"}
```

| verdict | |
|---------|---|
| `applied`, `adapted` | imported, with the test levels it passed |
| `rejected` | not wanted; not offered again |
| `not-applicable` | the code it changes is not here |
| `superseded` | already here in another form |
| `failed` | conflict nobody resolved, or a test failure; listed again, flagged `[!]`, never preselected |
| `deferred` | later; hidden until `--all` |
| `exported`, `withheld` | our commits, offered to a peer or held back |

Because the ledger travels with the branch, another clone, another machine
or another agent sees the same decisions, and a release branch can have a
different history of imports than `main`. `diaspora log` prints it;
`diaspora reopen <commit>` takes a verdict back. If two branches both add
lines, `diaspora.ledger merge=union` in `.gitattributes` merges them.

To set a whole stretch of a peer's history aside, give the peer a `since`.

### What did not work: `diaspora.log`

The ledger says what became of a commit; `diaspora.log`, committed next to
it, says how an attempt went wrong. It is plain text, appended to and
never rewritten: one block for each import that failed, or that passed
only after the agent repaired it, with the conflicts and what the agent
made of them, each test level that failed with its new failures by name,
and each repair the agent tried (a made-up example, the commit shortened):

```
2026-11-17 run 20261117-210412 import nickg@df04425a0c... Handle empty named port connections
  cherry-pick: conflicts in src/elab.c; agent: ported - re-did the check in our elab_ports()
  test full-regression failed: 2 new failures: nvc/regr:issue812, nvc/regr:ports7
  agent repair: fixed - an empty connection is open, not missing
  => passed after the repair (adapted)
```

It goes into the same commit as the ledger entries, and it is kept even
when a run is aborted (`diaspora abort --no-log` drops it too): the
attempt still happened. When a commit is tried again, `diaspora show`
prints what went wrong before, and the agent porting or repairing it is
told, so it need not repeat it. Imports that pass at the first try, and
commits the agent finds superseded or not applicable, leave no block; the
ledger has those.

## Trust

Importing a commit means running a peer's code in your tests, and letting
an agent read a peer's commit messages and diffs. Name as peers only
repositories you would take a patch from. The agent works in the import
worktree with file edits and git, without commit or push; whatever it
produces lands on your branch only after your tests pass, as an ordinary
commit you can read.

## Export

```
diaspora export nickg
```

lists the commits on your branch that the peer lacks and that you are
willing to offer (your own work only: imports from other peers are not
passed on; `[export]` paths and the peer's `export` kinds apply; fixes to
files the peer does not have are held back). The ones
you pick are put on `diaspora/export/<peer>/<time>`, based on the peer's
branch, ported by the agent where they do not apply, without diaspora's
own files and trailers. Nothing is pushed: push the branch to your fork
and open a pull request, or `git format-patch` it. The ledger notes what
has been offered so it is not offered twice.

## Commands

| | |
|---|---|
| `diaspora` / `diaspora import [peer...]` | list, pick, import, test, promote |
| `diaspora auto [peer...]` | propose a staged import plan, carry it out if you agree; `--cron` for cron (below) |
| `diaspora list [peer...]` | list only; `--json`, `--all`, `--max N` |
| `diaspora export <peer>` | prepare a branch of our commits for a peer |
| `diaspora status` | peers, ledger counts, the run in progress |
| `diaspora show <commit>` | a candidate, with its triage, verdict, earlier attempts and discussion |
| `diaspora discuss <commit> [-m text] [--ask]` | say how a commit should be imported; the agent answers how it would do it |
| `diaspora continue` / `skip` / `abort` | after a conflict: go on, leave the commit out, drop the run (what did not work is still recorded) |
| `diaspora promote` | copy a finished run to the target branch |
| `diaspora reject` / `defer` / `reopen` / `withhold <commit...>` | record a verdict without importing |
| `diaspora test [level...]` | run test levels on the target branch in the workspace |
| `diaspora gui [peer...]` | the same in a browser page: accept, reject, defer, retry (below) |
| `diaspora repos` | the repositories in `~/.config/diaspora` |
| `diaspora fetch`, `diaspora log`, `diaspora init` | |

Useful options to `import`: `--yes` (take the suggested commits and promote
without asking), `--pick <commit>`, `--merge <commit>` (take it and combine
it with our code where it does not apply), `--no-agent`, `--no-fetch`,
`--strategy batch`, `--no-promote`, `--target <branch>`, `--here` (import
into the branch you are on, whatever `target` says), `-v` (show test
output as it runs).

## Auto-import: `diaspora auto`

`diaspora auto` scans as `import` does, then proposes a plan instead of a
pick list: the commits it would suggest anyway, in stages, safest first.

1. suggested commits that touch none of our own files;
2. suggested commits that touch files we changed too (or whose overlap
   is not known, or that the agent calls high-risk);
3. with `--review`, commits listed for review that the agent says to
   import.

A commit goes no earlier than one it needs (the agent's `depends`), and
is left out when what it needs is. A stage holds at most `--stage-size`
commits (default 8; `0`, no limit), split evenly. Commits that failed
before or were tried and did not work are never in a plan (they need a
Retry, with someone looking), nor are deferred, ignored or ones in a run
in progress; the plan says how many of each it left out.

Nothing happens until you agree (`Carry out this plan? [y/N]`; `--yes`
agrees in advance, `--dry-run` only shows it). Then each stage is an
ordinary import run: each commit applied (ported by the agent if it does
not apply) and tested at the levels it requires; what passes is promoted to
the target before the next stage starts, so a later, riskier stage can
never hold back an earlier one. A commit that fails is left out and offered
again. The plan stops if a run cannot go on by itself (the tests cannot
run, or fail on the target without the import); the run then waits as any
other, and once it is finished `diaspora auto` proposes what is left.

In the page, **Auto-import…** shows the same plan in a dialog (stage size
and the review stage can be changed there); **Carry out** runs it as one
job, stage by stage, and the run panel shows the stage in progress. The
page carries out only the plan it showed: if the candidates changed in the
meantime it says so and asks you to look again.

Only one `diaspora auto` (or the page's Carry out) runs at a time in a
repository: a second one says so and stops.

### From cron: `diaspora auto --cron`

`--cron` is `--yes` made for cron, which mails whatever a job prints:

- nothing to import: it prints nothing;
- a plan carried out: one line per planned commit with what became of it,
  the range now on the target, where the plan stopped and why, and the log;
- a run waiting for a person (a conflict, a failing baseline, a run that
  was interrupted): it imports nothing and says so, every time, until the
  run is finished (exit 3);
- the previous `diaspora auto` in that repository still going (a full
  regression takes hours), or another run at work there (from the page,
  say): it exits quietly;
- an error: on stderr, with the log (exit 1).

```
diaspora auto: VACASK master: 7 of 9 planned commits imported (21ade86c4e..9f03b1d7aa).
  applied  79eea5c015 arpad    Fix ...
  adapted  b83841c4ed arpad    ...
  failed   7c38094790 arpad    ...
Log: /home/me/.cache/diaspora/VACASK-1a2b3c4d/auto/20261121-013000.log
```

The scan, the plan, each stage and the test and agent output go to the
log (`--log FILE`, else a new file under
`~/.cache/diaspora/<repo>-<hash>/auto/`, the last 30 kept). cron starts
jobs with almost no environment, and the test levels need what they get
on your terminal (their tools on `PATH`, variables such as
`VAMOS_VACASK_HOME`), and the agent must be logged in for that user: run
it through a script that sets these up.
[`examples/cron/`](examples/cron) has one, `diaspora-cron REPO...`, and
a crontab that uses it:

```
MAILTO=me@example.org
30 1 * * *  $HOME/bin/diaspora-cron VACASK xyce
```

### Notices: e-mail, net-chat, ...

A `[notify]` section, in `~/.config/diaspora` (yours alone), in
`diaspora.local.conf` (this clone) or in `diaspora.conf` (everyone's), says
whom to tell when a run needs someone:

```
[notify]
	email = me@example.org             # repeatable; through sendmail
	command = net-chat post Simulator  # repeatable
	on = ready waiting failed budget error
```

| event | when |
|-------|------|
| `ready` | a run is finished and waits to be promoted |
| `waiting` | a run stopped: a conflict to resolve, a test that fails without the import, a run interrupted (told every night until it is finished) |
| `failed` | commits failed: conflicts, new failing tests |
| `budget` | the agent's cost limit was reached |
| `error` | the unattended run could not be done |
| `imported` | commits were imported (off by default; `on = all` is every event) |

A `command` gets the one-line subject as its last argument and the whole
notice (what the cron report says) on standard input, with
`$DIASPORA_EVENT` and `$DIASPORA_REPO` set. Mail goes through `sendmail`;
`smtp = host[:port]` sends it to a server instead, `from = ...` sets the
sender, `sendmail = PATH` names another program. Notices go out for runs
nobody is watching: `diaspora auto --cron`, the page (`diaspora gui`),
and commands not run at a terminal; `--notify` sends them from a terminal
too, `--no-notify` not at all. A notice that cannot be sent is a warning,
never a failed run.

## Your repositories: `~/.config/diaspora`

List the repositories diaspora looks after in `~/.config/diaspora` (same
syntax as `diaspora.conf`):

```
[repo "nvc"]
	path = /usr/local/src/nvc
[repo "xyce"]
	path = /usr/local/src/xyce
```

Then `diaspora -C xyce status` works from anywhere, `diaspora repos` lists
them (with any run in progress: running, waiting at a conflict, stopped,
ready to promote), and diaspora started outside a repository,
or in one without a `diaspora.conf`, asks which of them to work on (on a
terminal; otherwise it says to use `-C`). `diaspora gui` started that way
offers the list on the page, and its header switches between them.
Each repository keeps its own list, marks, log and job on the page:
switching loses none of them, and a scan or run in one goes on while
you work in another (the switcher says what each is doing). A project
that spans several repositories can be imported into all of them
from one page.
You need not write it: the first time diaspora is used in a repository
that has a `diaspora.conf` (from inside it, or a worktree of it, or with
`-C <path>`), it adds the repository under its directory name, making the
file if there is none, and says so on stderr.

Another user's repository: git refuses to work in a repository owned by
someone else ("dubious ownership"), and diaspora needs to write to the
checkout and its `.git` for everything but `status`, `show`, `log` and
`repos`. To share one, give it a group you are both in, as root:
`chgrp -R <group> DIR && chmod -R g+rwX DIR && find DIR -type d -exec
chmod g+s {} + && git -C DIR config core.sharedRepository group`. A
repository in one of your groups that the group may write is as much
yours as its owner's, so diaspora tells git it is safe (for its own run
and what it starts; your git config is not changed: for git by hand, add
it with `git config --global --add safe.directory DIR`). Otherwise
diaspora says what is missing (including "you joined the group after
logging in") and stops, still listing the repository.
The agent runs as whoever runs diaspora, so each user needs Claude Code
installed and logged in (`curl -fsSL https://claude.ai/install.sh | bash`,
then `claude` once). diaspora finds it on `PATH` or in `~/.local/bin`; if
it is elsewhere, name it in `~/.config/diaspora` (a `diaspora.conf` that
names its own agent wins):

```
[agent]
	command = /opt/claude/bin/claude
```

`~/.config/diaspora` may also be a directory with a file `config` in it;
`$XDG_CONFIG_HOME` and `$DIASPORA_CONFIG` are honoured.

## In a browser: `diaspora gui`

`diaspora gui` serves a page on 127.0.0.1 and opens it (`--no-browser`
prints the address; `--port N`; over ssh, forward the port with
`ssh -L`). It fetches and triages as `diaspora list` does and lists the
candidates with their kind, size, the agent's opinion and, for a commit
tried before, the last thing that went wrong (from `diaspora.log`). Each
one can be marked:

| mark | what Apply does |
|---|---|
| Accept | imports it, through the test gate |
| Retry | the same, for a commit that failed before (`[!]`); the agent is told how |
| Merge | imports it, combining the code where it does not apply (below) |
| Discuss | opens a discussion: you say how it should come in, the agent can answer; then imports it so (below) |
| Reject | records `rejected` (with the reason you give): never suggested again |
| Defer | records `deferred`: hidden until "show ignored and deferred" |

**Merge.** Where a commit does not apply, the agent normally ports its
*intent* into our code. Merge asks for the other thing: combine the two.
The conflicts are given with the common ancestor (`zdiff3`), and the agent
keeps everything our code does and adds what the commit does, writing code
that does both where both changed the same lines. It is best effort: what
cannot be combined is left out, the agent reports `partial`, and the ledger
note says *merged in part* and what was left. The test gate still applies;
a merge gets at least 3 repair attempts (`fix-attempts` otherwise). On the
command line: `diaspora import --merge <commit>`.

**Discuss.** Say how a commit should come in ("take only the parser
change, keep our error messages", or a question); **Ask the agent** gets
its answer, how it would do it, from reading the commit and our code
(read-only, the porting model). Go back and forth as you like, then
**Import as discussed** marks it for Apply. Whenever the commit is
imported, by any route (Accept, Retry, Merge, auto-import, `--pick`), the
agent porting or repairing it is given the discussion, and looks the
import over against it even when the cherry-pick applied cleanly (if it
changes nothing, the import is still `applied`). The discussion is kept in
`.git/diaspora/discussion.json` (this clone only); the list shows the last
word under the subject. On the command line: `diaspora discuss <commit> -m
"..." [--ask]`, `--clear` to forget it; `diaspora show` prints it.

The gate in the page's header (`compile → full-regression`, say) is a
link: it shows what an import must pass, for each peer and kind of change,
and for each test level its commands, the comment above it in
`diaspora.conf`, what counts as passing, its time limit and retries,
whether a reference is measured for the target yet, and where the commands
run (`$DIASPORA_SRC`, `$DIASPORA_BUILD`).

Apply records the rejections and deferrals and starts one import run with
the accepted commits; its output scrolls under Output. The run is left on
its branch, and the page shows what passed and what failed: **Accept:
promote** copies it to the target, **Drop the run** throws it away
(keeping what did not work in `diaspora.log` unless you untick that). A
run that stopped for a conflict has Continue and Skip, as on the command
line. The page and the command line share the run: either can finish
what the other started.

**Agent** (at the bottom; "Agent · 1 working" while it works) lists the
agent's calls, triage, porting, repairs and discussions, the ones at work
first, from whichever diaspora made them (the page, the command line,
cron). Each has a **Transcript**: the prompt diaspora gave it, then, for
Claude Code, each step as it happens (its thinking, every command with
its output, its answer), following live while it works. **Kill** stops a
call and whatever it started; diaspora carries on as if the agent had
failed: a port or repair counts as failed (the commit is left out and
offered again), a discussion gets no answer. The Discuss dialog and the
run panel link to the transcript of the call they are waiting on. Each
call shows what it cost, and the list starts with what today's calls came
to and the cost limit (`diaspora gui --max-cost 5` sets one for each job
the page starts).

A commit whose cherry-pick conflicted because it builds on earlier peer
commits we do not have shows them ("builds on 3f2a1c9d10 "Rename x"
(rejected)") in its row and in the run panel. **Bring both in** puts them
in the list, just before it, and marks them all for import (a rejected one
too: its import replaces that verdict); Import then takes them in the
peer's order.
(diaspora names each Claude Code session, `--session-id`, so it knows
which transcript under `~/.claude/projects` is whose; another agent
command leaves just its prompt and answer.)

The address carries a random token, and requests must name this machine
as their host, so neither other users of the machine nor other web pages
can drive it.

## Running unattended

`diaspora auto --cron` is the one for cron ([above](#from-cron-diaspora-auto---cron)).
`diaspora import --yes --no-promote` takes the suggested commits and leaves
the tested result on its `diaspora/import/*` branch for a person to look
at; `--yes` alone also promotes. Things to know for scheduled or cloud
runs:

- A fresh clone sees only what is committed: `diaspora.conf`, the
  ledger and `diaspora.log` are there, `diaspora.local.conf` and the triage cache are not.
- diaspora never pushes. If the job pushes, push `diaspora/*` branches,
  not the default branch, and protect the default branch as a backstop.
- The first build in a new workspace is a full build. Choose the required
  test levels with the machine in mind; a level that cannot run there will
  stop every import.

## Status

Version 0.1.

- `make check` (tests on scratch repositories, with a stand-in agent)
  covers scanning and policy; clean, conflicting and failing imports;
  agent porting and repair; stopping for a person and continuing, through
  a real terminal; batch testing; a broken baseline; suites with standing
  failures; a target branch that moves; both workspace kinds; verdicts;
  diaspora.log, also after an abort; the browser page, over HTTP;
  `~/.config/diaspora` and choosing a repository;
  export.
- Tried on a clone of kev-cam/nvc with nickg/nvc as the peer and Claude as
  the agent: the scan of 644 candidate commits takes about 3 seconds;
  agent triage of 40 commits took 34 seconds; two of Nick's fixes that
  conflicted with the fork were ported by the agent, passed a `compile`
  level and landed with their trailers and ledger entries.
- kev-cam/nvc, xyce, iverilog and VACASK carry the `diaspora.conf` files
  in [`examples/`](examples), with the full regression as the gate; what
  has been run with each is in its commit message there.

Not there yet: several branches per peer, agent triage for exports (the
export list is by message and by whether the peer has the files),
opening pull requests, importing a series of commits as one unit.

## License

GPL-3.0-or-later. See [LICENSE](LICENSE).
