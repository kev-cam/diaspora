# SPDX-License-Identifier: GPL-3.0-or-later
"""The diaspora command line."""

import argparse
import json
import os
import sys
import time

from . import __version__, scan, triage
from . import discuss as D
from . import needs as NE
from . import notify as N
from . import plan as P
from . import ledger as L
from . import tried as T
from .agent import Agent
from .config import CONF_NAME, KINDS, LOCAL_NAME, Config, parse_cost
from .gitutil import DiasporaError, NotARepo, NotYours, Repo, me
from .session import Session, record, run_busy
from .ui import UI
from .userconf import UserConf
from .workspace import Tester, Workspace

COMMANDS = ("import", "auto", "list", "export", "status", "show", "discuss",
            "continue", "skip",
            "abort", "promote", "reject", "defer", "reopen", "withhold",
            "fetch", "log", "test", "init", "gui", "repos", "help")


# -- shared helpers -------------------------------------------------------------

def make_agent(repo, conf, ui, args):
    enabled = not getattr(args, "no_agent", False)
    agent = Agent(conf.agent, repo.state_dir("logs", "triage"),
                  verbose=getattr(args, "verbose", False), enabled=enabled)
    if getattr(args, "max_cost", None) is not None:
        agent.max_cost = args.max_cost
    if enabled and conf.agent.enabled and not conf.agent.found:
        name = conf.agent.command[0]
        if name == "claude":
            ui.warn("the agent, Claude Code (`claude`), is not installed for "
                    "%s: not on PATH, nor in ~/.local/bin.  No agent triage, "
                    "no porting.  Install it (curl -fsSL "
                    "https://claude.ai/install.sh | bash) and run `claude` "
                    "once to log in; or name it in %s: [agent] command = "
                    "/path/to/claude" % (me() or "you", UserConf.load().source))
        else:
            ui.warn("agent command %r not found: no agent triage, no porting"
                    % name)
    return agent


def pick_target(repo, conf, args):
    target = getattr(args, "target", None) or (
        None if getattr(args, "here", False) else conf.target) \
        or repo.current_branch()
    if not target:
        raise DiasporaError("HEAD is detached: name the branch imports go "
                            "to with --target or diaspora.target")
    if not repo.rev(target):
        raise DiasporaError("target branch %s does not exist" % target)
    return target


def pick_peers(conf, names):
    if not conf.peers:
        raise DiasporaError("%s names no peers; add a [peer \"name\"] "
                            "section" % CONF_NAME)
    return [conf.peer(n) for n in names] if names \
        else list(conf.peers.values())


def gather(repo, conf, ui, agent, peers, target, args, direction="import",
           progress=None):
    """Fetch, scan and triage; returns [(peer, commits, dropped)].
    `progress(peer, commits)`, if given, hears of each peer's commits as
    soon as they are read, and again as the agent answers for them."""
    ledger = L.Ledger.at(repo, target, conf.ledger)
    quiet = getattr(args, "json", False)
    out = []
    for peer in peers:
        if not args.no_fetch:
            if not quiet:
                ui.say("Fetching %s (%s %s) ..." % (peer.name, peer.url,
                                                    peer.branch))
            scan.fetch(repo, peer)
        finder = scan.import_candidates if direction == "import" \
            else scan.export_candidates
        commits, dropped = finder(repo, conf, peer, target, ledger)
        tell = None
        if progress:
            def tell(peer=peer, commits=commits):
                progress(peer, commits)
        triage.triage(repo, conf, peer, target, commits, agent,
                      None if quiet else ui.say, direction,
                      ask=not getattr(args, "pick", None), progress=tell)
        if progress:
            progress(peer, commits)
        out.append((peer, commits, dropped))
    return out


def summarize(ui, peer, commits, dropped, direction):
    counts = {"import": 0, "review": 0, "ignore": 0}
    for commit in commits:
        counts[commit.disposition] += 1
    if direction == "import":
        text = "%s: %d commit%s to look at: %d suggested, %d to review, " \
               "%d ignored by policy" % (
                   peer.name, len(commits), "" if len(commits) == 1 else "s",
                   counts["import"], counts["review"], counts["ignore"])
    else:
        text = "%s: %d of our commits it does not have: %d to offer, %d " \
               "held back by policy" % (
                   peer.name, len(commits), counts["import"],
                   counts["ignore"] + counts["review"])
    ui.say(text)
    if dropped:
        ui.say("  not listed: " + ", ".join(
            "%d %s" % (n, why) for why, n in sorted(dropped.items())))


def visible(found, args):
    """The commits to list, oldest first per peer, and how many were cut."""
    shown = []
    for _peer, commits, _dropped in found:
        for commit in commits:
            if args.all or (commit.disposition != "ignore"
                            and commit.status != L.DEFERRED):
                shown.append(commit)
    cut = 0
    if args.max and len(shown) > args.max:
        cut = len(shown) - args.max
        shown = shown[:args.max]
    return shown, cut


def resolve_picks(found, picks):
    every = [c for _p, commits, _d in found for c in commits]
    out = []
    for pick in picks:
        hits = [c for c in every if c.sha.startswith(pick.lower())]
        if len(hits) != 1:
            raise DiasporaError(
                "%s: %s" % (pick, "matches several candidates" if hits else
                            "not a candidate commit of any peer (already "
                            "decided, already here, or filtered out; see "
                            "`diaspora list --all`)"))
        if hits[0] not in out:
            out.append(hits[0])
    order = {c.sha: n for n, c in enumerate(every)}
    return sorted(out, key=lambda c: order[c.sha])


def agent_cost(ui, agent):
    if agent.cost or agent.budget_hit:
        ui.say("Agent: %d call%s, $%.2f%s." % (
            agent.calls, "" if agent.calls == 1 else "s", agent.cost,
            " - %s; what needed it waits for the next run"
            % agent.budget_note() if agent.budget_hit else ""))


def unwatched(args):
    """Is nobody watching this command (so it should send notices)?"""
    if getattr(args, "notify", False):
        return True
    if getattr(args, "no_notify", False):
        return False
    return not (sys.stdin.isatty() and sys.stdout.isatty())


def notify_session(repo, conf, ui, agent, session, status, args=None):
    """Send the notice for a run that ended with `status`, if one is due."""
    if args is not None and not unwatched(args):
        return []
    if not session.data or status in (None, "nothing") and not \
            agent.budget_hit:
        return []
    events, subject, body = N.report(
        os.path.basename(repo.top), session.data["target"], status,
        N.session_rows(session.data), agent,
        log=getattr(session, "log_dir", None))
    if status in ("paused", "blocked", "ready"):
        body += ("\nSee `diaspora -C %s status`, or the `diaspora gui` "
                 "page.\n" % repo.top)
    return N.send(repo, conf, events, subject, body, ui.warn)


def exit_code(session, status):
    if status in ("paused", "blocked"):
        return 3
    if session.data and any(i["state"] == "failed"
                            for i in session.data["items"]):
        return 4
    return 0


# -- commands -------------------------------------------------------------------

def cmd_import(repo, ui, args, direction="import"):
    conf = Config.load(repo)
    agent = make_agent(repo, conf, ui, args)
    target = pick_target(repo, conf, args)
    interactive = sys.stdin.isatty() and sys.stdout.isatty()
    session = Session(repo, conf, ui, agent, interactive=interactive
                      and not args.yes, assume_yes=args.yes,
                      verbose=args.verbose)
    listing = args.cmd == "list"
    if session.exists() and not listing:
        raise DiasporaError(
            "a diaspora run is in progress (see `diaspora status`): "
            "`diaspora continue`, `diaspora promote` or `diaspora abort`")
    if args.strategy:
        conf.strategy = args.strategy
    if args.no_promote:
        conf.promote = "no"

    peers = pick_peers(conf, args.peers)
    if direction == "export":
        if len(peers) != 1:
            raise DiasporaError("name one peer to export to: %s"
                                % " ".join(conf.peers))
    found = gather(repo, conf, ui, agent, peers, target, args, direction)
    shown, cut = visible(found, args)

    if getattr(args, "json", False):
        print(json.dumps({
            "target": target, "direction": direction,
            "peers": [{"name": p.name, "url": p.url, "branch": p.branch,
                       "not_listed": dict(d),
                       "commits": [c.as_dict() for c in commits
                                   if args.all or c in shown]}
                      for p, commits, d in found]}, indent=1))
        return 0

    ui.say("")
    for peer, commits, dropped in found:
        summarize(ui, peer, commits, dropped, direction)
    if direction == "import" and not conf.has_requirements():
        ui.warn("%s requires no testing ([require] default = ...): imports "
                "would land untested" % CONF_NAME)
    ui.say("")

    merges = getattr(args, "merge", None) or []
    picks = (getattr(args, "pick", None) or []) + merges
    how = {c.sha: "merge" for c in resolve_picks(found, merges)} \
        if merges else None
    if picks:
        selected, entries = resolve_picks(found, picks), []
    elif not shown:
        ui.say("Nothing to %s." % direction)
        agent_cost(ui, agent)
        return 0
    elif listing or not (interactive or args.yes):
        marked = {c.sha for c in shown if c.disposition == "import"
                  and c.status == "pending"}
        ui.table(shown, marked)
        if cut:
            ui.say("... and %d more (--max 0 lists everything)" % cut)
        if not listing:
            ui.say("\nNot a terminal: `diaspora %s --yes` takes the [x] "
                   "commits, `--pick <commit>` names them." % direction)
        agent_cost(ui, agent)
        return 0
    elif args.yes:
        selected = [c for c in shown if c.disposition == "import"
                    and c.status == "pending"]
        entries = []
        ui.table(shown, {c.sha for c in selected})
    else:
        if cut:
            ui.say("(the first %d; %d more wait behind them, --max 0 lists "
                   "everything)" % (len(shown), cut))
        selected, entries = ui.choose(repo, shown, direction)
        if selected is None:
            selected = []
            ui.say("Nothing %sed." % direction)

    code = 0
    if selected:
        ui.say("")
        peer = peers[0] if direction == "export" else None
        status = session.start(direction, target, selected, entries, peer,
                               how=how)
        code = exit_code(session, status)
        notify_session(repo, conf, ui, agent, session, status, args)
    elif entries:
        record(repo, conf, ui, agent, target, entries)
    agent_cost(ui, agent)
    return code


def cmd_auto(repo, ui, args):
    """Propose a staged import plan; carry it out when agreed."""
    if args.cron:
        return auto_cron(repo, args)
    if args.dry_run:
        return run_auto(repo, ui, args)["code"]
    lock = P.Lock(repo)
    if not lock.take():
        raise DiasporaError("another `diaspora auto` is running in %s%s"
                            % (repo.top, " (pid %s)" % lock.holder
                               if lock.holder else ""))
    try:
        res = run_auto(repo, ui, args)
        if res["status"] and unwatched(args):
            notify_plan(repo, res, ui.warn)
        return res["code"]
    finally:
        lock.release()


def run_auto(repo, ui, args):
    """The work of `diaspora auto`: {code, target, plan, status}."""
    conf = Config.load(repo)
    agent = make_agent(repo, conf, ui, args)
    target = pick_target(repo, conf, args)
    res = {"code": 0, "target": target, "plan": None, "status": None,
           "conf": conf, "before": repo.rev(target), "agent": agent}
    running = Session(repo, conf, ui, agent, interactive=False).exists()
    if running and not args.dry_run:
        raise DiasporaError(
            "a diaspora run is in progress (see `diaspora status`): finish "
            "it first (`diaspora continue`, `promote` or `abort`)")
    if not conf.has_requirements():
        raise DiasporaError(
            "%s requires no testing ([require] default = ...): an automatic "
            "import would land untested" % CONF_NAME)
    found = gather(repo, conf, ui, agent, pick_peers(conf, args.peers),
                   target, args)
    commits = [c for _peer, got, _dropped in found for c in got]
    plan = res["plan"] = P.propose(repo, conf, target, commits,
                                   size=args.stage_size, review=args.review)
    ui.say("")
    for line in P.describe(plan):
        ui.say(line)
    ui.say("")
    if not plan.stages or args.dry_run:
        if running:
            ui.say("(A run is in progress: it has to be finished before a "
                   "plan can be carried out.)")
        agent_cost(ui, agent)
        return res
    if not args.yes:
        if not (sys.stdin.isatty() and sys.stdout.isatty()):
            ui.say("Not a terminal: `diaspora auto --yes` carries it out.")
            return res
        if not ui.confirm("Carry out this plan?", default=False):
            ui.say("Nothing imported.")
            agent_cost(ui, agent)
            return res
    status, _done = P.carry_out(repo, conf, ui, agent, plan,
                                verbose=args.verbose)
    res["status"] = status
    agent_cost(ui, agent)
    res["code"] = 0 if status == "done" else 3
    return res


def auto_cron(repo, args):
    """`diaspora auto --cron`: unattended, for cron.

    Says nothing when there is nothing to import (so cron sends no mail);
    otherwise a short summary of what was imported, what failed and where
    the plan stopped.  Everything else (the scan, the plan, the test
    output) goes to a log file.
    """
    if args.dry_run:
        raise DiasporaError("--cron carries the plan out; it cannot be a "
                            "--dry-run")
    args.yes = True
    name = os.path.basename(repo.top)
    lock = P.Lock(repo)
    if not lock.take():
        return 0                       # the last run is still going: fine
    try:
        if run_busy(repo):
            return 0                   # a run is at work (the page?): fine
        state = run_state(repo.top)
        if state:
            text = ("diaspora auto: %s: nothing imported; %s.\nIt needs "
                    "you: diaspora -C %s status, then continue, promote or "
                    "abort." % (name, state, repo.top))
            print(text)
            notify_cron(repo, args, ["waiting"], "diaspora: %s: nothing "
                        "imported; %s" % (name, state), text)
            return 3
        log = os.path.abspath(args.log) if args.log else P.cron_log(repo)
        res, failure = None, None
        with to_log(log):
            try:
                res = run_auto(repo, UI(color=False), args)
            except DiasporaError as exc:
                failure = str(exc)
                print("diaspora: " + failure, file=sys.stderr)
        if failure:
            text = "diaspora auto: %s: %s\nLog: %s" % (name, failure, log)
            print(text, file=sys.stderr)
            notify_cron(repo, args, ["error"], "diaspora: %s: the "
                        "unattended run failed" % name, text)
            return 1
        plan = res["plan"]
        if not plan.stages:
            if res["agent"].budget_hit:
                notify_plan(repo, res, None, log)
            return 0
        for line in cron_summary(repo, name, res):
            print(line)
        agent = res["agent"]
        if agent.calls:
            print("Agent: %d call%s, $%.2f%s." % (
                agent.calls, "" if agent.calls == 1 else "s", agent.cost,
                " - %s" % agent.budget_note() if agent.budget_hit else ""))
        print("Log: %s" % log)
        notify_plan(repo, res, None, log)
        return res["code"]
    finally:
        lock.release()


class to_log:
    """Send stdout and stderr, ours and our children's, to a file."""

    def __init__(self, path):
        self.path = path

    def __enter__(self):
        sys.stdout.flush()
        sys.stderr.flush()
        self.handle = open(self.path, "a", encoding="utf-8")
        self.saved = (sys.stdout, sys.stderr)
        self.fds = []
        for fd in (1, 2):
            try:
                self.fds.append((fd, os.dup(fd)))
                os.dup2(self.handle.fileno(), fd)
            except OSError:
                pass
        sys.stdout = sys.stderr = self.handle
        return self

    def __exit__(self, *exc):
        self.handle.flush()
        sys.stdout, sys.stderr = self.saved
        for fd, copy in self.fds:
            os.dup2(copy, fd)
            os.close(copy)
        self.handle.close()


def notify_cron(repo, args, events, subject, text):
    """A notice from `auto --cron` that has no plan to tell of."""
    try:
        conf = Config.load(repo)
    except DiasporaError:
        conf = None
    N.send(repo, conf, events, subject, text + "\n",
           lambda msg: print("diaspora: " + msg, file=sys.stderr))


def notify_plan(repo, res, warn=None, log=None):
    """The notice for a carried-out plan (or one that stopped)."""
    name = os.path.basename(repo.top)
    plan = res["plan"]
    rows = []
    lines = []
    if plan is not None and plan.stages:
        became = P.outcome(repo, res["conf"], plan)
        rows = [("done" if became[c.sha] in (L.APPLIED, L.ADAPTED)
                 else became[c.sha], c.sha, c.peer, c.subject, "")
                for c in plan.commits]
        lines = cron_summary(repo, name, res)
    status = res["status"] or "nothing"
    if status not in ("done", "promoted", "nothing"):
        status = status if status in ("paused", "blocked", "ready") \
            else "waiting"
    events, subject, body = N.report(name, res["target"], status, rows,
                                     res.get("agent"), lines, log)
    return N.send(repo, res["conf"], events, subject, body, warn or (
        lambda msg: print("diaspora: " + msg, file=sys.stderr)))


def cron_summary(repo, name, res):
    """The lines an unattended run reports."""
    plan, status = res["plan"], res["status"]
    became = P.outcome(repo, res["conf"], plan)
    imported = [c for c in plan.commits
                if became[c.sha] in (L.APPLIED, L.ADAPTED)]
    after = repo.rev(plan.target)
    out = ["diaspora auto: %s %s: %d of %d planned commit%s imported%s." % (
        name, plan.target, len(imported), len(plan.commits),
        "" if len(plan.commits) == 1 else "s",
        " (%s..%s)" % (res["before"][:10], after[:10])
        if after and res["before"] and after != res["before"] else "")]
    width = max(len(v) for v in became.values())
    for c in plan.commits:
        out.append("  %-*s  %s %-8s %s" % (width, became[c.sha], c.short,
                                          c.peer, c.subject[:60]))
    if status != "done":
        out.append("The plan stopped: the run is %s.  Finish it: diaspora "
                   "-C %s status, then continue, promote or abort."
                   % (status, repo.top))
    return out


def cmd_export(repo, ui, args):
    return cmd_import(repo, ui, args, direction="export")


def cmd_fetch(repo, ui, args):
    conf = Config.load(repo)
    for peer in pick_peers(conf, args.peers):
        ui.say("Fetching %s (%s %s) ..." % (peer.name, peer.url,
                                            peer.branch))
        scan.fetch(repo, peer)
    return 0


def cmd_status(repo, ui, args):
    conf = Config.load(repo)
    target = pick_target(repo, conf, args)
    ledger = L.Ledger.at(repo, target, conf.ledger)
    ui.say("Target branch: %s (%s)" % (target, repo.rev(target)[:10]))
    ui.say("Workspace:     %s%s" % (
        Workspace(repo, conf).path,
        " (inplace)" if conf.workspace == "inplace" else ""))
    for peer in conf.peers.values():
        ui.say("")
        ui.say("Peer %s: %s %s" % (peer.name, peer.url, peer.branch))
        tip = repo.rev(peer.ref)
        if not tip:
            ui.say("  not fetched yet (`diaspora fetch %s`)" % peer.name)
            continue
        ahead = repo.git("rev-list", "--count", "--no-merges", peer.ref,
                         "^" + target, *scan.since_args(repo, peer))
        behind = repo.git("rev-list", "--count", "--no-merges", target,
                          "^" + peer.ref)
        ui.say("  at %s (%s); it has %s commits we lack, we have %s it "
               "lacks" % (tip[:10], repo.git(
                   "show", "-s", "--format=%cs", tip), ahead, behind))
        for direction in ("import", "export"):
            counts = {}
            for item in ledger.latest(direction, peer.name).values():
                counts[item["verdict"]] = counts.get(item["verdict"], 0) + 1
            if counts:
                ui.say("  %s ledger: %s" % (direction, ", ".join(
                    "%d %s" % (n, v) for v, n in sorted(counts.items()))))
        ui.say("  imports: %s; ignores: %s; exports: %s" % (
            " ".join(peer.imports) or "nothing",
            " ".join(peer.ignore) or "nothing",
            " ".join(peer.exports) or "nothing"))
    ui.say("")
    if conf.tests:
        ui.say("Test levels: " + ", ".join(conf.tests))
        ui.say("Required for a bugfix: %s" % (" ".join(
            conf.chain(conf.levels_for(next(iter(conf.peers), ""),
                                       "bugfix"))) or "nothing"))
    session = Session(repo, conf, ui, make_agent(repo, conf, ui, args))
    if session.exists():
        data = session.load().data
        ui.say("")
        ui.say("Run %s in progress (%s, stage %s) on branch %s:" % (
            data["id"], data["dir"], data["stage"], data["branch"]))
        for item in data["items"]:
            ui.say("  %-9s %s %s  %s" % (
                item["state"], item["sha"][:10], item["subject"][:50],
                item.get("note") or ""))
        if any(i["state"] == "paused" for i in data["items"]):
            ui.say("Resolve the paused commit in %s, `git add`, then "
                   "`diaspora continue` (or `diaspora skip`)."
                   % session.ws.path)
        elif data["stage"] == "ready":
            ui.say("`diaspora promote` copies it to %s; `diaspora abort` "
                   "drops it." % data["target"])
        else:
            ui.say("`diaspora continue` goes on; `diaspora abort` drops it.")
    else:
        ui.say("No run in progress.")
    return 0


def cmd_show(repo, ui, args):
    conf = Config.load(repo)
    commit = scan.one(repo, repo.rev(args.commit) or args.commit)
    commit.kind, commit.confidence = triage.classify(commit)
    cached = triage.Cache(repo).data.get(commit.sha)
    if cached:
        triage._apply(commit, cached)
    ui.show(repo, commit, full=args.diff)
    target = pick_target(repo, conf, args)
    ledger = L.Ledger.at(repo, target, conf.ledger)
    for direction in ("import", "export"):
        item = ledger.latest(direction).get(commit.sha)
        if item:
            ui.say("\nledger (%s): %s %s%s" % (
                direction, item["verdict"], item["date"],
                " - " + item["note"] if item.get("note") else ""))
    for text in T.Log.at(repo, target, conf.log).about(commit.sha):
        ui.say("\ntried before (%s):\n%s" % (conf.log, text.rstrip()))
    thread = D.Discussion(repo).thread(commit.sha)
    if thread:
        ui.say("\ndiscussed (`diaspora discuss`):\n" + D.as_text(thread))
    needs = NE.Store(repo).get(commit.sha)
    if needs:
        ui.say("\nwhen it last conflicted, it %s" % NE.describe(needs))
    if not cached:
        ui.say("\nkind (from the message): %s" % commit.kind)
    return 0


def cmd_discuss(repo, ui, args):
    """Say how a commit should be imported; the agent can answer."""
    conf = Config.load(repo)
    sha = repo.rev(args.commit)
    if not sha:                        # a peer commit not fetched yet?
        for peer in conf.peers.values():
            scan.fetch(repo, peer)
        sha = repo.rev(args.commit)
    if not sha:
        raise DiasporaError("%s: no such commit, here or on any peer"
                            % args.commit)
    disc = D.Discussion(repo)
    if args.clear:
        disc.clear(sha)
        ui.say("Forgot the discussion of %s." % sha[:10])
        return 0
    if args.message:
        disc.add(sha, "you", args.message)
    if args.ask:
        peer = next((p for p in conf.peers.values()
                     if repo.rev(p.ref) and repo.is_ancestor(sha, p.ref)),
                    None)
        if peer is None:
            raise DiasporaError("%s is on no peer branch in %s" % (
                sha[:10], CONF_NAME))
        agent = make_agent(repo, conf, ui, args)
        if not agent.enabled:
            raise DiasporaError("no agent to ask")
        ui.say("Asking the agent about %s ..." % sha[:10])
        try:
            D.reply(repo, conf, agent, peer, sha, pick_target(repo, conf,
                                                               args))
        except (ValueError, RuntimeError) as exc:
            raise DiasporaError(str(exc))
        agent_cost(ui, agent)
    thread = disc.thread(sha) if not args.ask else \
        D.Discussion(repo).thread(sha)
    if not thread:
        ui.say("No discussion of %s yet: `diaspora discuss %s -m \"how\"`."
               % (sha[:10], args.commit))
        return 0
    ui.say(scan.one(repo, sha).subject)
    ui.say("")
    ui.say(D.as_text(thread))
    ui.say("")
    ui.say("Whenever it is imported, the agent porting it is given this.")
    return 0


def _session(repo, ui, args):
    conf = Config.load(repo)
    interactive = sys.stdin.isatty() and sys.stdout.isatty()
    yes = getattr(args, "yes", False)
    session = Session(repo, conf, ui, make_agent(repo, conf, ui, args),
                      interactive=interactive and not yes, assume_yes=yes,
                      verbose=getattr(args, "verbose", False))
    return session.load()


def cmd_continue(repo, ui, args):
    session = _session(repo, ui, args)
    status = session.resume()
    notify_session(repo, session.conf, ui, session.agent, session, status,
                   args)
    return exit_code(session, status)


def cmd_skip(repo, ui, args):
    session = _session(repo, ui, args)
    status = session.skip()
    notify_session(repo, session.conf, ui, session.agent, session, status,
                   args)
    return exit_code(session, status)


def cmd_abort(repo, ui, args):
    _session(repo, ui, args).abort(keep_log=not args.no_log)
    return 0


def cmd_promote(repo, ui, args):
    session = _session(repo, ui, args)
    for choice in ("include", "reject", "defer"):
        for sha in getattr(args, choice) or []:
            session.choose(sha, choice)
    session.promote()
    return 0


def cmd_verdict(repo, ui, args):
    conf = Config.load(repo)
    target = pick_target(repo, conf, args)
    verdict = {"reject": L.REJECTED, "defer": L.DEFERRED,
               "reopen": L.PENDING, "withhold": L.WITHHELD}[args.cmd]
    direction = "export" if args.cmd == "withhold" or args.export \
        else "import"
    entries = []
    for name in args.commits:
        sha = repo.rev(name)
        if not sha:
            raise DiasporaError("%s: no such commit (fetch the peer first?)"
                                % name)
        if args.peer:
            peer = conf.peer(args.peer)
        elif direction == "export" and len(conf.peers) == 1:
            peer = next(iter(conf.peers.values()))
        elif direction == "export":
            raise DiasporaError("say which peer with --peer")
        else:
            homes = [p for p in conf.peers.values() if repo.rev(p.ref)
                     and repo.is_ancestor(sha, p.ref)]
            if len(homes) != 1:
                raise DiasporaError(
                    "%s is %s; say which with --peer" % (
                        name, "on several peers" if homes
                        else "not on any fetched peer branch"))
            peer = homes[0]
        commit = scan.one(repo, sha)
        commit.kind, _ = triage.classify(commit)
        entries.append(L.entry(peer.name, sha, verdict, commit.subject,
                               commit.kind, note=args.message,
                               direction=direction))
    record(repo, conf, ui, make_agent(repo, conf, ui, args), target, entries)
    return 0


def cmd_log(repo, ui, args):
    conf = Config.load(repo)
    target = pick_target(repo, conf, args)
    ledger = L.Ledger.at(repo, target, conf.ledger)
    rows = []
    for direction in ("import", "export"):
        rows += ledger.latest(direction, args.peer).values()
    rows.sort(key=lambda e: e.get("date", ""))
    if args.json:
        print(json.dumps(rows, indent=1))
        return 0
    for item in rows:
        ui.say("%s %-6s %-14s %s@%s %s%s" % (
            item.get("date", ""), item.get("dir", "import"), item["verdict"],
            item["peer"], item["commit"][:10], item.get("subject", "")[:60],
            "  [%s]" % item["note"] if item.get("note") else ""))
    if not rows:
        ui.say("The ledger (%s on %s) is empty." % (conf.ledger, target))
    return 0


def cmd_gui(repo, ui, args):
    from . import gui
    if repo is not None:
        Config.load(repo)             # fail here, not in the page
    return gui.serve(repo, args, ui)


def run_state(where):
    """'' or what the diaspora run in progress in a checkout is doing."""
    try:
        repo = Repo(where)
        with open(os.path.join(repo.state, "session.json"),
                  encoding="utf-8") as handle:
            data = json.load(handle)
    except (DiasporaError, OSError, ValueError):
        return ""
    return "run %s %s" % (data.get("id", "?"), run_word(repo, data))


def run_word(repo, data):
    """running (a process is at it), waiting (for a person), ready, ..."""
    stage = data.get("stage", "?")
    if stage == "running":
        if run_busy(repo):
            return "running"
        items = data.get("items") or []
        if any(i.get("state") == "paused" for i in items):
            return "waiting at a conflict"
        return "stopped (blocked, or interrupted)"
    if stage == "ready":
        return "ready to promote"
    return stage


def cmd_repos(repo, ui, args):
    user = UserConf.load()
    here = repo.top if repo is not None else None
    rows = []
    for name, where, note in user.listing():
        rows.append({"name": name, "path": where, "note": note,
                     "run": "" if note == "missing" else run_state(where),
                     "current": where == here})
    if args.json:
        print(json.dumps({"config": user.source, "repos": rows}, indent=1))
        return 0
    if not rows:
        ui.say("No repositories in %s.  Add them like this:\n\n"
               "[repo \"name\"]\n\tpath = /path/to/checkout" % user.source)
        return 0
    width = max(len(r["name"]) for r in rows)
    for row in rows:
        extra = ", ".join(x for x in (row["note"], row["run"]) if x)
        ui.say("%s %-*s  %s%s" % ("*" if row["current"] else " ", width,
                                  row["name"], row["path"],
                                  "  (%s)" % extra if extra else ""))
    return 0


# commands that need no repository, or that offer a choice of their own
NO_REPO = ("repos", "gui")
# commands that write nothing to the repository
READ_ONLY = ("repos", "status", "show", "log")


def note_added(user, added, args=None):
    # (not on stdout: --json; not at all for cron, which mails any output)
    if added and not getattr(args, "cron", False):
        print('(added %s to %s as "%s")' % (user.repos[added], user.source,
                                            added), file=sys.stderr)


def open_repo(args, ui):
    """The repository to work on: -C (a directory, or a name from
    ~/.config/diaspora), else the one we are in, else the user's choice."""
    user = UserConf.load()
    where, named = args.dir, args.dir != "."
    if named and not os.path.isdir(where):
        found = user.find(where)
        if not found:
            raise DiasporaError(
                "-C %s: no such directory, nor a repository of that name in "
                "%s%s" % (where, user.source, " (%s)" % ", ".join(user.repos)
                          if user.repos else ""))
        where = found
    try:
        repo = Repo(where)
    except NotYours as exc:
        # listed all the same: it may be shared with this user later
        note_added(user, user.remember(exc.top), args)
        raise
    except NotARepo:
        if named or not user.repos:
            if args.cmd in NO_REPO and not named:
                return None
            raise DiasporaError(
                "not inside a git repository: %s%s" % (
                    os.path.abspath(where), "" if named else
                    " (list the repositories diaspora looks after in %s to "
                    "choose one from anywhere)" % user.source))
        repo = None
    if repo is not None and (named or args.cmd == "init" or os.path.isfile(
            os.path.join(repo.top, CONF_NAME)) or not user.repos):
        note_added(user, user.remember(repo), args)
        if args.cmd not in READ_ONLY:
            repo.check_writable()
        return repo
    # not in a repository diaspora looks after: choose one
    if args.cmd in NO_REPO:
        return None
    if sys.stdin.isatty() and sys.stdout.isatty():
        name = ui.pick_repo(user.listing(), run_state)
        if name is None:
            raise DiasporaError("no repository chosen")
        repo = Repo(user.repos[name])
        if args.cmd not in READ_ONLY:
            repo.check_writable()
        return repo
    raise DiasporaError(
        "%s; say which repository with -C NAME: %s" % (
            "no %s here" % CONF_NAME if repo is not None
            else "not inside a git repository", ", ".join(user.repos)))


def cmd_test(repo, ui, args):
    conf = Config.load(repo)
    target = pick_target(repo, conf, args)
    levels = args.levels or conf.levels_for("", "bugfix") or list(conf.tests)
    for name in levels:
        if name not in conf.tests:
            raise DiasporaError("no test level %r in %s (defined: %s)" % (
                name, CONF_NAME, " ".join(conf.tests) or "none"))
    if not levels:
        raise DiasporaError("%s defines no test levels" % CONF_NAME)
    if os.path.exists(os.path.join(repo.state_dir(), "session.json")):
        raise DiasporaError("a diaspora run is in progress; its workspace "
                            "is in use")
    ws = Workspace(repo, conf)
    sid = time.strftime("%Y%m%d-%H%M%S")
    branch = "diaspora/test/" + sid
    ui.say("Running %s on %s in %s" % (" ".join(conf.chain(levels)), target,
                                       ws.path))
    restore = ws.begin(branch, repo.rev(target))
    try:
        tester = Tester(conf, ws, os.path.join(repo.state_dir("logs"),
                                               "test-" + sid),
                        ui.step, verbose=args.verbose)
        ok, level, log = tester.run(levels, "target")
    finally:
        ws.end(restore)
        repo.proc("branch", "-D", branch, check=False)
    if not ok:
        ui.say("Level %s fails on %s; log: %s" % (level, target, log))
        return 1
    ui.say("All passed.")
    return 0


TEMPLATE = """\
# diaspora.conf - the peers of this repository, what moves between them
# and what testing an import must pass.
# Values run to the end of the line, as written (no quoting); comments are
# whole lines.  https://github.com/kev-cam/diaspora

[diaspora]
	# branch that imports land on (default: the branch you are on)
	target = {target}
	# kinds of change suggested for import / never listed; the rest is
	# listed for review.  Kinds: {kinds}
	import = bugfix security perf
	ignore = docs ci style
	# what we offer to peers (diaspora export)
	export = bugfix security perf

{peers}
# Test levels.  Commands run in the import workspace ($DIASPORA_SRC), a
# worktree kept between runs; $DIASPORA_BUILD is a build directory next
# to it.
{tests}
# What testing an import requires, by kind of change.
[require]
	default = {default}
	docs = none

# How this repository has moved away from its peers.
# rewritten: port the intent, the diff will not fit.  removed: changes
# there are not applicable.
#[divergence]
#	rewritten = src/jit/**
#	removed = contrib/**

# Paths that never leave this repository.
#[export]
#	exclude = private/**

# The agent that triages and ports (default: claude).  `command = none`
# runs without one.
#[agent]
#	command = claude
#	triage-model = haiku
"""


def cmd_init(repo, ui, args):
    path = os.path.join(repo.top, CONF_NAME)
    if os.path.exists(path) and not args.force:
        raise DiasporaError("%s already exists (--force overwrites it)"
                            % path)
    peers = []
    for remote in repo.git("remote").split():
        if remote == "origin":
            continue
        url = repo.git("remote", "get-url", remote)
        head = repo.git("symbolic-ref", "-q", "--short",
                        "refs/remotes/%s/HEAD" % remote, check=False)
        branch = head.split("/", 1)[1] if "/" in head else ""
        if not branch:
            for guess in ("main", "master"):
                if repo.rev("refs/remotes/%s/%s" % (remote, guess)):
                    branch = guess
                    break
        peers.append('[peer "%s"]\n\turl = %s\n%s' % (
            remote, url, "\tbranch = %s\n" % branch if branch else ""))
    if not peers:
        peers.append('#[peer "upstream"]\n#\turl = https://example.org/'
                     'project.git\n#\tbranch = main\n#\tsince = 2026-01-01\n')
    top = repo.top

    def has(name):
        return os.path.exists(os.path.join(top, name))

    if has("CMakeLists.txt"):
        build = ('cmake -S "$DIASPORA_SRC" -B "$DIASPORA_BUILD" && '
                 'cmake --build "$DIASPORA_BUILD" -j"$(nproc)"')
        check = 'ctest --test-dir "$DIASPORA_BUILD" -j"$(nproc)"'
    elif has("configure.ac") or has("configure"):
        build = ('mkdir -p "$DIASPORA_BUILD" && cd "$DIASPORA_BUILD" && '
                 '{ [ -f Makefile ] || "$DIASPORA_SRC/configure"; } && '
                 'make -j"$(nproc)"')
        check = 'make -C "$DIASPORA_BUILD" check'
    elif has("Cargo.toml"):
        build, check = "cargo build", "cargo test"
    elif has("pyproject.toml") or has("setup.py"):
        build, check = "python3 -m compileall -q .", "python3 -m pytest -q"
    elif has("Makefile") or has("GNUmakefile"):
        build, check = 'make -j"$(nproc)"', "make check"
    else:
        build, check = "true  # how to compile", "true  # how to test"
    tests = ('[test "compile"]\n\trun = %s\n'
             '[test "full-regression"]\n\tneeds = compile\n\trun = %s\n'
             '\ttimeout = 2h\n'
             '# If the suite has failing tests on your own branch, have the '
             'command list\n# them in "$DIASPORA_FAILURES" and gate on '
             '"none new":\n#\tpass = no-new-failures\n' % (build, check))
    with open(path, "w", encoding="utf-8") as handle:
        handle.write(TEMPLATE.format(
            target=repo.current_branch() or "main", kinds=" ".join(KINDS),
            peers="\n".join(peers), tests=tests,
            default="full-regression"))
    exclude = os.path.join(repo.common, "info", "exclude")
    try:
        os.makedirs(os.path.dirname(exclude), exist_ok=True)
        with open(exclude, "a+", encoding="utf-8") as handle:
            handle.seek(0)
            if LOCAL_NAME not in handle.read():
                handle.write(LOCAL_NAME + "\n")
    except OSError:
        pass
    Config.load(repo)             # fail now if the template does not parse
    ui.say("Wrote %s; edit the peers and the test commands, then run "
           "`diaspora`." % path)
    ui.say("Machine-specific settings can go in %s (not committed)."
           % LOCAL_NAME)
    return 0


# -- argument parsing -----------------------------------------------------------

def dollars(text):
    try:
        return parse_cost(text, "--max-cost")
    except DiasporaError as exc:
        raise argparse.ArgumentTypeError(str(exc))


def build_parser():
    parser = argparse.ArgumentParser(
        prog="diaspora",
        description="Bring fixes and features over from peer repositories "
                    "(and offer ours to them).  Peers, policy and the "
                    "required testing are read from diaspora.conf.",
        epilog="With no command, `import` is run: it lists what the peers "
               "have for us and asks what to take.")
    parser.add_argument("-C", dest="dir", default=".", metavar="DIR",
                        help="run as if started in DIR, or in the repository "
                        "of that name in ~/.config/diaspora")
    parser.add_argument("--version", action="version",
                        version="diaspora " + __version__)
    sub = parser.add_subparsers(dest="cmd", metavar="command")

    def cost_and_notice(p):
        p.add_argument("--max-cost", type=dollars, metavar="DOLLARS",
                       help="stop calling the agent once its calls cost this "
                            "much (default: agent.max-cost, else no limit)")
        p.add_argument("--notify", action="store_true",
                       help="send the [notify] notices even at a terminal")
        p.add_argument("--no-notify", action="store_true",
                       help="send no notices")

    def scanning(p, picks=True):
        p.add_argument("peers", nargs="*", help="peers to look at "
                       "(default: all in diaspora.conf)")
        p.add_argument("--no-fetch", action="store_true",
                       help="use the peer branches as last fetched")
        p.add_argument("--all", action="store_true",
                       help="also list ignored and deferred commits")
        p.add_argument("--max", type=int, default=50, metavar="N",
                       help="list at most N commits (0: no limit; "
                            "default 50)")
        p.add_argument("--no-agent", action="store_true",
                       help="no AI agent: classify from commit messages "
                            "only, stop on conflicts")
        p.add_argument("--target", metavar="BRANCH",
                       help="branch to import into (default: "
                            "diaspora.target, else the current branch)")
        p.add_argument("--here", action="store_true",
                       help="import into the branch you are on, whatever "
                            "diaspora.target says")
        p.add_argument("-v", "--verbose", action="store_true",
                       help="show test and agent output as it runs")
        cost_and_notice(p)
        if picks:
            p.add_argument("-y", "--yes", action="store_true",
                           help="do not ask: take the suggested commits and "
                                "promote what passes")
            p.add_argument("--pick", action="append", metavar="COMMIT",
                           help="take this commit (repeatable); no list")
            p.add_argument("--merge", action="append", metavar="COMMIT",
                           help="take this commit and merge it: the agent "
                                "combines it with our code, best effort, "
                                "where it does not apply (repeatable)")
            p.add_argument("--strategy", choices=("each", "batch"),
                           help="test every import (each) or all together "
                                "(batch)")
            p.add_argument("--no-promote", action="store_true",
                           help="leave the result on the import branch")
        else:
            p.set_defaults(yes=False, pick=None, merge=None, strategy=None,
                           no_promote=False)

    p = sub.add_parser("import", help="list what peers have for us, pick, "
                       "apply, test, copy to the target branch (default)")
    scanning(p)
    p.set_defaults(func=cmd_import)
    p = sub.add_parser("auto", help="propose a staged import plan (the "
                       "safest commits first), and carry it out if you agree")
    scanning(p, picks=False)
    p.add_argument("-y", "--yes", action="store_true",
                   help="carry the plan out without asking")
    p.add_argument("-n", "--dry-run", action="store_true",
                   help="show the plan and stop")
    p.add_argument("--stage-size", type=int, default=8, metavar="N",
                   help="at most N commits per stage (0: no limit; "
                        "default 8)")
    p.add_argument("--review", action="store_true",
                   help="also plan commits listed for review that the "
                        "agent says to import")
    p.add_argument("--cron", action="store_true",
                   help="unattended (implies --yes): silent when there is "
                        "nothing to import, else a short summary; the full "
                        "output goes to a log; skips the night if the last "
                        "run is still going")
    p.add_argument("--log", metavar="FILE",
                   help="with --cron: the log file (default: a new one in "
                        "~/.cache/diaspora/<repo>-<hash>/auto/, the last "
                        "%d kept)" % P.KEEP_LOGS)
    p.set_defaults(func=cmd_auto)
    p = sub.add_parser("list", help="list candidate imports and stop")
    scanning(p, picks=False)
    p.add_argument("--json", action="store_true", help="machine-readable")
    p.set_defaults(func=cmd_import)
    p = sub.add_parser("export", help="put our commits on a branch based "
                       "on a peer, ready to offer")
    scanning(p)
    p.set_defaults(func=cmd_export)

    p = sub.add_parser("status", help="peers, ledger and the run in "
                       "progress")
    p.set_defaults(func=cmd_status)
    p = sub.add_parser("show", help="show a candidate commit")
    p.add_argument("commit")
    p.add_argument("--diff", action="store_true", help="with the full diff")
    p.set_defaults(func=cmd_show)
    p = sub.add_parser("discuss", help="say how a commit should be "
                       "imported; the agent can answer")
    p.add_argument("commit")
    p.add_argument("-m", "--message", metavar="TEXT",
                   help="what to say (how to take it, what to leave out, a "
                        "question)")
    p.add_argument("--ask", action="store_true",
                   help="have the agent answer: how it would do it")
    p.add_argument("--clear", action="store_true",
                   help="forget the discussion")
    p.add_argument("--no-agent", action="store_true")
    p.add_argument("--target", metavar="BRANCH")
    p.add_argument("-v", "--verbose", action="store_true")
    p.set_defaults(func=cmd_discuss, here=False)

    for name, func, text in (
            ("continue", cmd_continue, "go on after resolving a conflict"),
            ("skip", cmd_skip, "leave out the commit that is waiting"),
            ("abort", cmd_abort, "drop the run in progress"),
            ("promote", cmd_promote, "copy a finished run to the target")):
        p = sub.add_parser(name, help=text)
        p.add_argument("-y", "--yes", action="store_true",
                       help="do not ask before promoting")
        p.add_argument("--no-agent", action="store_true")
        p.add_argument("-v", "--verbose", action="store_true")
        cost_and_notice(p)
        if name == "promote":
            p.add_argument("--include", action="append", metavar="COMMIT",
                           help="a commit that failed its tests goes in "
                           "anyway (repeatable)")
            p.add_argument("--reject", action="append", metavar="COMMIT",
                           help="a failed commit is left out as rejected, "
                           "not as failed (repeatable)")
            p.add_argument("--defer", action="append", metavar="COMMIT",
                           help="a failed commit is left out as deferred "
                           "(repeatable)")
        if name == "abort":
            p.add_argument("--no-log", action="store_true",
                           help="do not record in diaspora.log what was "
                           "tried and did not work")
        p.set_defaults(func=func)

    for name, text in (
            ("reject", "never suggest these peer commits again"),
            ("defer", "hide these peer commits until asked (--all)"),
            ("reopen", "forget the verdict on these commits"),
            ("withhold", "never offer these commits of ours to a peer")):
        p = sub.add_parser(name, help=text)
        p.add_argument("commits", nargs="+", metavar="commit")
        p.add_argument("-m", "--message", help="why")
        p.add_argument("--peer", help="the peer concerned")
        p.add_argument("--export", action="store_true",
                       help="the verdict is about offering, not importing")
        p.add_argument("--target", metavar="BRANCH")
        p.set_defaults(func=cmd_verdict)

    p = sub.add_parser("fetch", help="fetch the peer branches")
    p.add_argument("peers", nargs="*")
    p.set_defaults(func=cmd_fetch)
    p = sub.add_parser("log", help="show the ledger")
    p.add_argument("--peer")
    p.add_argument("--json", action="store_true")
    p.add_argument("--target", metavar="BRANCH")
    p.set_defaults(func=cmd_log)
    p = sub.add_parser("test", help="run test levels on the target branch "
                       "in the workspace")
    p.add_argument("levels", nargs="*")
    p.add_argument("--target", metavar="BRANCH")
    p.add_argument("-v", "--verbose", action="store_true")
    p.set_defaults(func=cmd_test)
    p = sub.add_parser("gui", help="the pick list and the run in a browser "
                       "page: accept, reject, defer, retry")
    p.add_argument("peers", nargs="*")
    p.add_argument("--port", type=int, default=0,
                   help="port on 127.0.0.1 (default: any free one)")
    p.add_argument("--no-browser", action="store_true",
                   help="print the URL, do not open a browser")
    p.add_argument("--no-fetch", action="store_true")
    p.add_argument("--no-agent", action="store_true")
    p.add_argument("--target", metavar="BRANCH")
    p.add_argument("--here", action="store_true",
                   help="import into the branch you are on")
    p.add_argument("-v", "--verbose", action="store_true")
    p.add_argument("--max-cost", type=dollars, metavar="DOLLARS",
                   help="cost limit for the agent, per job the page starts")
    p.set_defaults(func=cmd_gui)
    p = sub.add_parser("repos", help="the repositories in "
                       "~/.config/diaspora")
    p.add_argument("--json", action="store_true")
    p.set_defaults(func=cmd_repos)
    p = sub.add_parser("init", help="write a starting diaspora.conf")
    p.add_argument("--force", action="store_true")
    p.set_defaults(func=cmd_init)
    return parser


def main(argv=None):
    argv = list(sys.argv[1:] if argv is None else argv)
    # no command means `import`
    pos = 0
    while pos < len(argv) and argv[pos] == "-C":
        pos += 2
    if pos >= len(argv) or (argv[pos] not in COMMANDS and argv[pos] not in (
            "-h", "--help", "--version")):
        argv.insert(pos, "import")
    parser = build_parser()
    if argv[pos] == "help":
        parser.print_help()
        return 0
    args = parser.parse_args(argv)
    ui = UI()
    try:
        repo = open_repo(args, ui)
        return args.func(repo, ui, args) or 0
    except DiasporaError as exc:
        ui.warn(str(exc))
        return 1
    except KeyboardInterrupt:
        ui.warn("interrupted; `diaspora status` shows where things stand")
        return 130


if __name__ == "__main__":
    sys.exit(main())
