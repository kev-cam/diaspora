# SPDX-License-Identifier: GPL-3.0-or-later
"""diaspora gui: the pick list and the run, in a browser.

A small web server on 127.0.0.1 (standard library only) serves one page.
Every candidate commit can be marked accept (import it, through the test
gate), retry (import again a commit that failed before; diaspora.log tells
the agent how it went), merge (import it, and where it does not apply have
the agent combine it with our code, best effort), discuss (say how it
should be imported, ask the agent how it would do it, then import it so),
reject (never suggest it again) or defer (hide it until asked).  Apply
records the rejections and deferrals and starts one import run with the
others.  The run is left on its branch;
the page promotes it to the target ("accept the run") or drops it.

Requests must carry the token printed in the URL, and a Host of this
machine, so other users of the machine and web pages cannot drive it.
"""

import argparse
import collections
import copy
import http.server
import json
import os
import re
import secrets
import subprocess
import threading
import time
import types
import urllib.parse
import webbrowser

from . import agent as A
from . import discuss as D
from . import ledger as L
from . import needs as NE
from . import plan as P
from . import scan, triage
from . import tried as T
from .config import KINDS, LOCAL_NAME, Config
from .gitutil import DiasporaError, Repo
from .session import Session, record
from .ui import UI
from .userconf import UserConf
from .workspace import Tester, Workspace, fmt_secs

MARKS = ("accept", "retry", "merge", "discuss", "reject", "defer")
IMPORTS = ("accept", "retry", "merge", "discuss")


class PageUI(UI):
    """What a job says, kept for the page instead of printed."""

    def __init__(self):
        super().__init__(color=False)
        self.width = 160
        self.lines = collections.deque(maxlen=5000)
        self.count = 0              # lines ever said: the page asks for more
        self.lock = threading.Lock()

    def _add(self, text):
        with self.lock:
            for line in str(text).splitlines() or [""]:
                self.lines.append(line)
                self.count += 1

    def say(self, msg=""):
        self._add(msg)

    def step(self, msg):
        self._add("      " + msg)

    def warn(self, msg):
        self._add("diaspora: " + msg)

    def item(self, num, total, item):
        self._add("[%d/%d] %s %s  %s" % (num, total, item["peer"],
                                         item["sha"][:10], item["subject"]))

    def confirm(self, question, default=True):
        return False                # the page asks, with buttons

    def since(self, num):
        with self.lock:
            first = self.count - len(self.lines)
            return self.count, list(self.lines)[max(0, num - first):]


class App:
    """The page's server side.  Every repository opened on the page gets
    a Desk of its own (its list, marks, job and log), so switching to
    another loses nothing, and a job in one goes on while you work in
    another: vamos spans nvc, VACASK, iverilog and xyce at once."""

    def __init__(self, repo, args):
        from . import cli           # (cli imports this module)
        self.cli, self.args = cli, args
        self.desks = {}             # realpath of the top -> Desk
        self.current = None
        self.lock = threading.Lock()
        self.idle_ui = PageUI()     # what is said before one is picked
        if repo is not None:
            self.current = self._desk(repo, first=True)

    def _desk(self, repo, first=False):
        key = os.path.realpath(repo.top)
        with self.lock:
            desk = self.desks.get(key)
            if desk is None:
                desk = self.desks[key] = Desk(repo, self.args, self.cli,
                                              first)
            return desk

    def __getattr__(self, name):
        # (what the page does is done at the repository it shows)
        current = self.__dict__.get("current")
        if current is None:
            raise AttributeError(name)
        return getattr(current, name)

    @property
    def repo(self):
        return self.current.repo if self.current is not None else None

    def desk(self):
        if self.current is None:
            raise DiasporaError("pick a repository first")
        return self.current

    def busy_desks(self):
        return [d for d in list(self.desks.values()) if d.busy()]

    # -- which repository ----------------------------------------------------------
    def repos(self):
        """The repositories of ~/.config/diaspora (and those open now),
        with what each is doing on the page."""
        user = UserConf.load()
        here = os.path.realpath(self.repo.top) if self.repo else None
        out, seen = [], set()
        for name, where, note in user.listing():
            key = os.path.realpath(where)
            seen.add(key)
            out.append(self._entry(name, where, note, key, key == here))
        for key, desk in list(self.desks.items()):
            if key not in seen:
                top = desk.repo.top
                out.insert(0, self._entry(os.path.basename(top), top, "",
                                          key, key == here))
        return out

    def _entry(self, name, where, note, key, current):
        desk = self.desks.get(key)
        run = "" if note == "missing" else self.cli.run_state(where)
        return {"name": name, "path": where, "note": note, "run": run,
                "current": current,
                "job": desk.job["name"] if desk and desk.busy() else "",
                "marked": len(desk.marks) if desk else 0}

    def switch(self, name):
        """Show another repository (one of repos()); whatever runs in the
        one shown before goes on."""
        hit = [r for r in self.repos() if r["name"] == name]
        if not hit:
            raise DiasporaError("no repository called %r" % name)
        if hit[0]["note"]:
            raise DiasporaError("%s: %s" % (name, hit[0]["note"]))
        desk = self.desks.get(os.path.realpath(hit[0]["path"]))
        if desk is None:
            repo = Repo(hit[0]["path"])
            repo.check_writable()
            Config.load(repo)              # it must have a diaspora.conf
            desk = self._desk(repo)
            desk.ui.say("== working on %s" % repo.top)
        self.current = desk
        if desk.scanned is None and not desk.busy():
            desk.start("fetch and scan" if desk.fetch else "scan",
                       desk.do_scan, desk.fetch)

    def state(self, since=0, repo=None):
        """What the page shows.  `repo`: the repository whose log the page
        has up to `since` (another's, just after a switch: all of it)."""
        if self.current is None:
            count, lines = self.idle_ui.since(since)
            return {"repo": None, "repos": self.repos(), "commits": [],
                    "run": None, "busy": False, "log": lines,
                    "log_count": count, "scanned": None, "job": None,
                    "peers": [], "tests": [], "agent_cost": 0,
                    "elsewhere": []}
        desk = self.current
        if repo is not None and repo != desk.repo.top:
            since = 0
        out = desk.state(since)
        out["repos"] = self.repos()
        out["elsewhere"] = ["%s: %s" % (r["name"], r["job"])
                            for r in out["repos"]
                            if r["job"] and not r["current"]]
        return out


class Desk:
    """One repository on the page: its candidates, marks, job and log."""

    def __init__(self, repo, args, cli, first=True):
        self.cli = cli
        self.repo, self._args, self.first = repo, args, first
        self.ui = PageUI()
        self.lock = threading.Lock()
        self.job = None             # {"name", "started", "done", "error"}
        self.thread = None
        self.commits = []           # the last scan
        self.scanned = None
        self.marks = {}             # sha -> mark
        self.reading = 0            # commits the agent is reading
        self.notes = {}             # sha -> why (for reject and defer)
        self.agent_cost = 0.0
        self.extra = {}             # sha -> (Commit, for sha): Bring both in
        self.fetch = not getattr(args, "no_fetch", False)

    @property
    def args(self):
        """The page's options (--target and --here name the branch of the
        repository it was started in, not of the others)."""
        if self.first:
            return self._args
        args = copy.copy(self._args)
        args.target, args.here = None, False
        return args

    # -- helpers ----------------------------------------------------------------
    def conf(self):
        conf = Config.load(self.repo)
        conf.promote = "no"         # the page promotes, when asked
        return conf

    def target(self, conf):
        return self.cli.pick_target(self.repo, conf, self.args)

    def agent(self, conf):
        agent = self.cli.make_agent(self.repo, conf, self.ui, self.args)
        return agent

    def session(self, conf=None):
        conf = conf or self.conf()
        return Session(self.repo, conf, self.ui, self.agent(conf),
                       interactive=False, assume_yes=False)

    def session_file(self):
        if self.repo is None:
            raise DiasporaError("pick a repository first")
        return os.path.join(self.repo.state, "session.json")

    # -- jobs (one at a time per repository, in a thread) ----------------------
    def busy(self):
        return self.job is not None and not self.job["done"]

    def start(self, name, func, *fargs):
        with self.lock:
            if self.busy():
                raise DiasporaError("busy: %s is still running"
                                    % self.job["name"])
            self.job = {"name": name, "started": time.time(), "done": False,
                        "error": None, "result": None}
        self.ui.say("")
        self.ui.say("== %s (%s)" % (name, time.strftime("%H:%M:%S")))

        def body():
            try:
                self.job["result"] = func(*fargs)
            except DiasporaError as exc:
                self.job["error"] = str(exc)
                self.ui.warn(str(exc))
            except Exception as exc:          # keep serving the page
                self.job["error"] = "%s: %s" % (type(exc).__name__, exc)
                self.ui.warn("internal error: %s" % self.job["error"])
            finally:
                self.job["done"] = True
                self.ui.say("== %s: %s" % (name, "failed" if
                                           self.job["error"] else "done"))

        self.thread = threading.Thread(target=body, daemon=True)
        self.thread.start()

    def wait(self, timeout=600):
        if self.thread:
            self.thread.join(timeout)

    # -- what the jobs do -------------------------------------------------------
    def do_scan(self, fetch):
        conf = self.conf()
        agent = self.agent(conf)
        target = self.target(conf)
        opts = argparse.Namespace(no_fetch=not fetch, json=False, pick=None)
        old, seen = list(self.commits), {}

        def progress(peer, commits):
            # the page lists what is read so far (the other peers as they
            # were until their turn comes)
            seen[peer.name] = list(commits)
            self.commits = [c for got in seen.values() for c in got] + [
                c for c in old if c.peer not in seen]
            self.reading = sum(c.asking for c in self.commits)

        self.reading = 0
        try:
            found = self.cli.gather(
                self.repo, conf, self.ui, agent,
                self.cli.pick_peers(conf, self.args.peers), target, opts,
                progress=progress)
        finally:
            self.reading = 0
            for commit in self.commits:
                commit.asking = False
        for peer, commits, dropped in found:
            self.cli.summarize(self.ui, peer, commits, dropped, "import")
        self.commits = [c for _p, commits, _d in found for c in commits]
        self._keep_extra()
        self.scanned = time.time()
        shas = {c.sha for c in self.commits}
        self.marks = {s: m for s, m in self.marks.items() if s in shas}
        self.agent_cost += agent.cost
        return "scanned"

    def _keep_extra(self):
        """Put the commits brought in for another (Bring both in) back in
        the list, before the one that builds on them, while marked."""
        listed = {c.sha for c in self.commits}
        for sha, (commit, for_sha) in list(self.extra.items()):
            if sha in listed or self.marks.get(sha) not in IMPORTS or \
                    for_sha not in listed:
                del self.extra[sha]
                continue
            at = next(n for n, c in enumerate(self.commits)
                      if c.sha == for_sha)
            self.commits.insert(at, commit)
            listed.add(sha)

    def bring(self, sha):
        """Bring both in: mark what `sha` was found to build on for import,
        together with it (the next Import takes them in peer order)."""
        if self.busy():
            raise DiasporaError("busy: %s is still running" % self.job["name"])
        commit = next((c for c in self.commits if c.sha == sha), None)
        if commit is None:
            raise DiasporaError("%s is not in the list" % sha[:10])
        needs = NE.Store(self.repo).get(sha)
        if not needs:
            raise DiasporaError("nothing is known that %s builds on" % sha[:10])
        conf = self.conf()
        log = T.Log.at(self.repo, self.target(conf), conf.log)

        def mark(c):
            if self.marks.get(c.sha) not in IMPORTS:
                self.marks[c.sha] = "retry" if c.status == L.FAILED or \
                    log.about(c.sha) else "accept"
                self.notes.pop(c.sha, None)

        for need in needs:
            dep = next((c for c in self.commits if c.sha == need["sha"]), None)
            if dep is None:
                dep = scan.one(self.repo, need["sha"])
                dep.peer = commit.peer
                dep.kind, dep.confidence = triage.classify(dep)
                dep.disposition = "review"
                dep.why = "brought in with %s, which builds on it (%s)" % (
                    commit.short, need["verdict"])
                self.extra[dep.sha] = (dep, sha)
                at = self.commits.index(commit)
                self.commits.insert(at, dep)
            mark(dep)
        mark(commit)

    def do_apply(self):
        conf = self.conf()
        target = self.target(conf)
        by_sha = {c.sha: c for c in self.commits}
        selected, entries, how = [], [], {}
        for commit in self.commits:            # in the scan's order
            mark = self.marks.get(commit.sha)
            if mark in IMPORTS:
                selected.append(commit)
                if mark == "merge":
                    how[commit.sha] = "merge"
            elif mark in ("reject", "defer"):
                entries.append(L.entry(
                    commit.peer, commit.sha,
                    L.REJECTED if mark == "reject" else L.DEFERRED,
                    commit.subject, commit.kind,
                    note=self.notes.get(commit.sha) or None))
        if not selected and not entries:
            raise DiasporaError("nothing is marked")
        agent = self.agent(conf)
        if selected:
            session = Session(self.repo, conf, self.ui, agent,
                              interactive=False, assume_yes=False)
            status = session.start("import", target, selected, entries,
                                   how=how)
            self.cli.notify_session(self.repo, conf, self.ui, agent, session,
                                    status)
        else:
            record(self.repo, conf, self.ui, agent, target, entries)
            status = "recorded"
        self.agent_cost += agent.cost
        for sha in list(self.marks):
            if sha in by_sha:
                del self.marks[sha]
        self.notes.clear()
        self.do_scan(fetch=False)
        return status

    def plan(self, review=False, size=8):
        """The auto-import plan for the commits on the page."""
        conf = self.conf()
        target = self.target(conf)
        plan = P.propose(self.repo, conf, target, self.commits, size=size,
                         review=review)
        out = plan.as_dict()
        out["running"] = Session(self.repo, conf, self.ui,
                                 types.SimpleNamespace(log_dir=None),
                                 interactive=False).exists()
        out["untested"] = not conf.has_requirements()
        out["scanned"] = bool(self.scanned)
        return out

    def do_auto(self, review, size, shown):
        """Carry out the plan the page showed (`shown`: its commits)."""
        conf = self.conf()
        target = self.target(conf)
        if not conf.has_requirements():
            raise DiasporaError("diaspora.conf requires no testing: an "
                                "automatic import would land untested")
        plan = P.propose(self.repo, conf, target, self.commits, size=size,
                         review=review)
        if [c.sha for c in plan.commits] != list(shown):
            raise DiasporaError("the candidates changed since the plan was "
                                "shown: look at the plan again")
        if not plan.stages:
            raise DiasporaError("nothing to import")
        agent = self.agent(conf)

        def on_stage(num, total, stage):
            self.job["name"] = "auto-import: stage %d of %d" % (num, total)

        lock = P.Lock(self.repo)
        if not lock.take():
            raise DiasporaError("`diaspora auto` is running already (pid %s, "
                                "from cron?)" % (lock.holder or "?"))
        before = self.repo.rev(target)
        try:
            status, done = P.carry_out(self.repo, conf, self.ui, agent, plan,
                                       verbose=self.args.verbose,
                                       on_stage=on_stage)
            self.cli.notify_plan(self.repo, {
                "plan": plan, "status": status, "conf": conf,
                "target": target, "before": before, "agent": agent},
                self.ui.warn)
        finally:
            lock.release()
            self.agent_cost += agent.cost
            self.do_scan(fetch=False)
        if status != "done":
            raise DiasporaError(
                "the plan stopped at stage %d of %d: the run is %s; finish "
                "it above, then look at the plan again" % (
                    done + 1, len(plan.stages), status))
        return status

    def do_run(self, action, keep_log=True):
        session = self.session().load()
        if action == "promote":
            out = session.promote()
        elif action == "abort":
            out = session.abort(keep_log=keep_log)
        elif action == "continue":
            out = session.resume()
        elif action == "skip":
            out = session.skip()
        else:
            raise DiasporaError("unknown action %r" % action)
        if action in ("continue", "skip"):
            self.agent_cost += session.agent.cost
            self.cli.notify_session(self.repo, session.conf, self.ui,
                                    session.agent, session, out)
        self.do_scan(fetch=False)
        return out

    # -- what the page sees ------------------------------------------------------
    def state(self, since=0):
        conf = self.conf()
        target = self.target(conf)
        log = T.Log.at(self.repo, target, conf.log)
        disc = D.Discussion(self.repo)
        needs = NE.Store(self.repo)
        commits = []
        for commit in self.commits:
            item = commit.as_dict()
            item["short"] = commit.short
            item["tried"] = log.about(commit.sha)
            item["discussion"] = disc.thread(commit.sha)
            item["needs"] = needs.get(commit.sha)
            item["brought"] = commit.sha in self.extra
            item["mark"] = self.marks.get(commit.sha)
            item["why_mark"] = self.notes.get(commit.sha, "")
            commits.append(item)
        run = None
        # (no agent: looking must not warn about a missing one every time)
        session = Session(self.repo, conf, self.ui,
                          types.SimpleNamespace(log_dir=None),
                          interactive=False)
        if session.exists():
            data = session.load().data
            choices = data.get("choices") or {}
            items = []
            for i in data["items"]:
                item = {k: i.get(k) for k in (
                    "peer", "sha", "subject", "state", "note", "mode",
                    "how", "needs")}
                if i["state"] == "failed":
                    item["choice"] = choices.get(i["sha"], "failed")
                    item["can_include"] = bool(
                        data["stage"] == "ready" and session.attempt(i))
                    item["log"] = bool(self._test_log(i))
                items.append(item)
            run = {"id": data["id"], "dir": data["dir"],
                   "stage": data["stage"], "branch": data["branch"],
                   "target": data["target"], "workspace": session.ws.path,
                   "items": items}
        count, lines = self.ui.since(since)
        return {
            "repo": self.repo.top, "target": target,
            "head": self.repo.rev(target)[:10],
            "peers": [{"name": p.name, "url": p.url, "branch": p.branch,
                       "imports": list(p.imports), "ignore": list(p.ignore),
                       "max_lines": p.max_lines}
                      for p in conf.peers.values()],
            "tests": conf.chain(conf.levels_for(next(iter(conf.peers), ""),
                                                "bugfix")),
            "strategy": conf.strategy,
            "scanned": self.scanned, "commits": commits, "run": run,
            "reading": self.reading,
            "job": dict(self.job) if self.job else None,
            "busy": self.busy(), "log": lines, "log_count": count,
            "agent_cost": round(self.agent_cost, 2),
            "agent_calls": A.running_calls(self.logs()),
        }

    # -- the agent's calls: what it is doing, its transcript, Kill -------------
    def logs(self):
        return os.path.join(self.repo.state, "logs")

    def calls(self):
        cost, count = A.spent(self.logs())
        limit = getattr(self.args, "max_cost", None)
        if limit is None:
            limit = self.conf().agent.max_cost
        return {"calls": A.recent_calls(self.logs()),
                "today": {"cost": round(cost, 2), "calls": count},
                "limit": limit}

    def transcript(self, call_id):
        try:
            return A.transcript(self.logs(), call_id)
        except ValueError as exc:
            raise DiasporaError(str(exc))

    def kill(self, call_id):
        if not A.kill(self.logs(), call_id):
            raise DiasporaError("that agent call is not running")

    def _test_log(self, item):
        """The test log a failed item's note names, if it is one of ours."""
        match = re.search(r"\(log: ([^)\s]+)", item.get("note") or "")
        if not match:
            return None
        where = os.path.realpath(match.group(1))
        logs = os.path.realpath(self.repo.state_dir("logs"))
        if not where.startswith(logs + os.sep) or not os.path.isfile(where):
            return None
        return where

    def tests_text(self):
        """What an import must pass here, as the testing will run it."""
        conf = self.conf()
        target = self.target(conf)
        notes = conf.comments()
        out = ["What an import must pass before it can go to %s" % target,
               "(from %s%s)" % (conf.path, " and %s" % LOCAL_NAME
                                if os.path.exists(os.path.join(
                                    self.repo.top, LOCAL_NAME)) else ""),
               ""]
        if not conf.tests:
            out.append("No [test] levels: imports are not tested.")
            return {"text": "\n".join(out)}

        # which levels, for which peer and kind
        out.append("Required")
        chains = []
        for peer in conf.peers.values():
            groups = collections.OrderedDict()
            for kind in KINDS:
                if kind in peer.ignore:
                    continue
                levels = tuple(conf.chain(conf.levels_for(peer.name, kind)))
                groups.setdefault(levels, []).append(kind)
            for levels, kinds in groups.items():
                which = ("every import" if len(groups) == 1 else
                         "imports of kind %s" % ", ".join(kinds))
                out.append("  %s from %s: %s" % (
                    which, peer.name, " -> ".join(levels) or "no testing"))
                if levels not in chains:
                    chains.append(levels)
        if not conf.peers:
            chains.append(tuple(conf.chain(conf.levels_for("", "bugfix"))))
        out.append("  (a level's `needs` run first; each level runs only "
                   "once the one before it passed)")
        out.append("")

        ws = Workspace(self.repo, conf)
        out.append("Where")
        if ws.inplace:
            out.append("  in this checkout ($DIASPORA_SRC = %s), which must "
                       "be clean" % ws.path)
        else:
            out.append("  in the import workspace, a worktree of this "
                       "repository:\n    $DIASPORA_SRC   = %s" % ws.path)
        if ws.build:
            out.append("    $DIASPORA_BUILD = %s (kept between runs)"
                       % ws.build)
        out.append("  %s" % (
            "each imported commit is tested on its own"
            if conf.strategy == "each" else
            "the imports are tested together, and one by one only if "
            "that fails"))
        out.append("")

        def secs(value):
            return re.sub(r"(\d)h00m$", r"\1h", fmt_secs(value))

        tester = Tester(conf, ws, None, lambda *a, **k: None)
        used = [name for name in conf.tests
                if any(name in levels for levels in chains)]
        unused = [name for name in conf.tests if name not in used]
        for n, name in enumerate(used, 1):
            level = conf.tests[name]
            out.append("%d. %s%s" % (n, name, "  (needs %s)" % ", ".join(
                level.needs) if level.needs else ""))
            note = notes.get(("test", name))
            if note:
                out.extend("   # " + line if line else "   #"
                           for line in note.splitlines())
            out.append("   runs:")
            out.extend("     $ " + run for run in level.runs or [level.run])
            if level.compares:
                out.append(
                    "   passes when no test fails that did not already fail "
                    "on %s before the import (the command lists the "
                    "failing tests in $DIASPORA_FAILURES)" % target)
                ref = None
                try:
                    if os.path.isdir(ws.path):
                        ref = tester.load(target, name)
                except DiasporaError:
                    pass
                out.append(
                    "   reference for %s: %s" % (target, (
                        "measured, %d test%s listed as failing there" % (
                            len(ref), "" if len(ref) == 1 else "s"))
                        if ref is not None else
                        "none current; the next run measures it first") +
                    (" (good for %s)" % secs(level.reference_age)
                     if level.reference_age else ""))
            else:
                out.append("   passes when every command exits 0")
            extra = ["time limit %s" % secs(level.timeout)
                     if level.timeout else "no time limit"]
            if level.retry:
                extra.append("a failure is run %d more time%s before it "
                             "counts" % (level.retry,
                                         "" if level.retry == 1 else "s"))
            out.append("   " + "; ".join(extra))
            out.append("")
        if unused:
            out.append("Defined but not required: %s" % ", ".join(unused))
        note = notes.get(("require", ""))
        if note:
            if unused:
                out.append("")
            out.extend("# " + line if line else "#"
                       for line in note.splitlines())
        return {"text": "\n".join(out).rstrip() + "\n"}

    def run_log(self, sha):
        session = self.session()
        if not session.exists():
            raise DiasporaError("no run")
        item = next((i for i in session.load().data["items"]
                     if i["sha"] == sha), None)
        where = item and self._test_log(item)
        if not where:
            raise DiasporaError("no test log for %s" % sha[:10])
        with open(where, encoding="utf-8", errors="replace") as handle:
            text = handle.read()
        if len(text) > 400000:
            text = "... (the start cut)\n" + text[-400000:]
        return {"text": text, "path": where}

    def choose(self, sha, choice):
        if self.busy():
            raise DiasporaError("busy: %s is still running" % self.job["name"])
        session = self.session()
        if not session.exists():
            raise DiasporaError("no run")
        session.load().choose(sha, choice)

    def show(self, sha, diff=False):
        commit = next((c for c in self.commits if c.sha == sha), None)
        if commit is None:
            raise DiasporaError("%s is not in the list" % sha)
        args = ["git", "--no-pager", "show", "--format=fuller", "--no-color"]
        if not diff:
            args.append("--stat")
        proc = subprocess.run(args + [sha], cwd=self.repo.top,
                              capture_output=True, text=True)
        text = proc.stdout
        if len(text) > 400000:
            text = text[:400000] + "\n... (cut)"
        return {"text": text}

    def discussion(self, sha):
        commit = next((c for c in self.commits if c.sha == sha), None)
        if commit is None:
            raise DiasporaError("%s is not in the list" % sha)
        return {"commit": sha, "short": commit.short,
                "subject": commit.subject, "peer": commit.peer,
                "thread": D.Discussion(self.repo).thread(sha),
                "mark": self.marks.get(sha)}

    def discuss(self, sha, text="", ask=False, clear=False):
        """Add to the discussion of `sha`; with `ask`, the agent answers
        (this takes as long as the agent does: the page waits)."""
        commit = next((c for c in self.commits if c.sha == sha), None)
        if commit is None:
            raise DiasporaError("%s is not in the list" % sha)
        disc = D.Discussion(self.repo)
        if clear:
            disc.clear(sha)
            if self.marks.get(sha) == "discuss":
                self.marks.pop(sha, None)
            return self.discussion(sha)
        disc.add(sha, "you", text)
        if ask:
            conf = self.conf()
            agent = self.agent(conf)
            if not agent.enabled:
                raise DiasporaError("no agent to ask")
            try:
                D.reply(self.repo, conf, agent, conf.peer(commit.peer), sha,
                        self.target(conf), commit)
            except (ValueError, RuntimeError) as exc:
                raise DiasporaError(str(exc))
            finally:
                self.agent_cost += agent.cost
        return self.discussion(sha)

    def mark(self, shas, mark, why=""):
        known = {c.sha: c for c in self.commits}
        for sha in shas:
            if sha not in known:
                raise DiasporaError("%s is not in the list" % sha)
            if mark in (None, "", "clear"):
                self.marks.pop(sha, None)
                self.notes.pop(sha, None)
            elif mark in MARKS:
                if mark == "discuss" and not D.Discussion(
                        self.repo).thread(sha):
                    raise DiasporaError("say how it should be imported "
                                        "first")
                self.marks[sha] = mark
                if why:
                    self.notes[sha] = why
                else:
                    self.notes.pop(sha, None)
            else:
                raise DiasporaError("unknown mark %r" % mark)


class Handler(http.server.BaseHTTPRequestHandler):
    app = None
    token = None
    hosts = ()

    def log_message(self, fmt, *args):        # quiet
        pass

    def _send(self, code, body, kind="application/json"):
        data = body.encode("utf-8") if isinstance(body, str) else body
        self.send_response(code)
        self.send_header("Content-Type", kind + "; charset=utf-8")
        self.send_header("Content-Length", str(len(data)))
        self.send_header("Cache-Control", "no-store")
        self.send_header("X-Content-Type-Options", "nosniff")
        self.send_header("Referrer-Policy", "no-referrer")
        self.end_headers()
        self.wfile.write(data)

    def _json(self, code, obj):
        self._send(code, json.dumps(obj))

    def _allowed(self, query):
        if self.headers.get("Host", "") not in self.hosts:
            return False
        got = self.headers.get("X-Diaspora-Token") or \
            (query.get("token") or [""])[0]
        return secrets.compare_digest(got, self.token)

    def do_GET(self):
        url = urllib.parse.urlsplit(self.path)
        query = urllib.parse.parse_qs(url.query)
        if not self._allowed(query):
            return self._send(403, "forbidden: open the URL diaspora "
                              "printed\n", "text/plain")
        try:
            if url.path == "/":
                return self._send(200, PAGE.replace("@TOKEN@", self.token),
                                  "text/html")
            if url.path == "/api/state":
                since = int((query.get("since") or ["0"])[0])
                return self._json(200, self.app.state(
                    since, (query.get("repo") or [None])[0]))
            desk = self.app.desk()      # (this request's, if you switch)
            if url.path == "/api/plan":
                return self._json(200, desk.plan(
                    (query.get("review") or ["0"])[0] == "1",
                    int((query.get("size") or ["8"])[0] or 0)))
            if url.path == "/api/tests":
                return self._json(200, desk.tests_text())
            if url.path == "/api/runlog":
                return self._json(200, desk.run_log(
                    (query.get("commit") or [""])[0]))
            if url.path == "/api/calls":
                return self._json(200, desk.calls())
            if url.path == "/api/transcript":
                return self._json(200, desk.transcript(
                    (query.get("call") or [""])[0]))
            if url.path == "/api/discuss":
                return self._json(200, desk.discussion(
                    (query.get("commit") or [""])[0]))
            if url.path == "/api/show":
                return self._json(200, desk.show(
                    (query.get("commit") or [""])[0],
                    (query.get("diff") or ["0"])[0] == "1"))
            return self._send(404, "not found\n", "text/plain")
        except DiasporaError as exc:
            return self._json(400, {"error": str(exc)})

    def do_POST(self):
        url = urllib.parse.urlsplit(self.path)
        if not self._allowed({}):
            return self._json(403, {"error": "forbidden"})
        if self.headers.get("Content-Type", "").split(";")[0] != \
                "application/json":
            return self._json(415, {"error": "send JSON"})
        try:
            size = int(self.headers.get("Content-Length") or 0)
            body = json.loads(self.rfile.read(size) or b"{}")
        except ValueError:
            return self._json(400, {"error": "bad JSON"})
        try:
            if url.path == "/api/repo":
                return self._json(200, self.app.switch(body.get("name", ""))
                                  or {"ok": True})
            app = self.app.desk()       # (this request's, if you switch)
            if url.path == "/api/mark":
                app.mark(body.get("commits") or [], body.get("mark"),
                         body.get("why", ""))
            elif url.path == "/api/scan":
                app.start("fetch and scan" if body.get("fetch") else "scan",
                          app.do_scan, bool(body.get("fetch")))
            elif url.path == "/api/apply":
                if os.path.exists(app.session_file()):
                    raise DiasporaError(
                        "a run is waiting: accept (promote) or drop it first")
                app.start("import", app.do_apply)
            elif url.path == "/api/auto":
                if os.path.exists(app.session_file()):
                    raise DiasporaError(
                        "a run is waiting: accept (promote) or drop it first")
                shown = body.get("commits")
                if not isinstance(shown, list) or not shown:
                    raise DiasporaError("no plan to carry out")
                app.start("auto-import", app.do_auto,
                          bool(body.get("review")),
                          int(body.get("size") or 0), shown)
            elif url.path == "/api/discuss":
                return self._json(200, app.discuss(
                    body.get("commit", ""), str(body.get("text") or ""),
                    bool(body.get("ask")), bool(body.get("clear"))))
            elif url.path == "/api/bring":
                app.bring(str(body.get("commit") or ""))
            elif url.path == "/api/kill":
                app.kill(str(body.get("call") or ""))
            elif url.path == "/api/choose":
                app.choose(body.get("commit", ""), body.get("choice", ""))
            elif url.path == "/api/run":
                action = body.get("action")
                app.start(action, app.do_run, action,
                          body.get("keep_log", True))
            else:
                return self._json(404, {"error": "not found"})
        except DiasporaError as exc:
            return self._json(400, {"error": str(exc)})
        return self._json(200, {"ok": True})


def serve(repo, args, ui):
    app = App(repo, args)
    token = secrets.token_urlsafe(24)
    server = http.server.ThreadingHTTPServer(("127.0.0.1", args.port),
                                             Handler)
    port = server.server_address[1]
    Handler.app, Handler.token = app, token
    Handler.hosts = ("127.0.0.1:%d" % port, "localhost:%d" % port)
    url = "http://127.0.0.1:%d/?token=%s" % (port, token)
    if repo is not None:
        desk = app.desk()
        desk.start("fetch and scan" if desk.fetch else "scan", desk.do_scan,
                   desk.fetch)
        ui.say("diaspora gui for %s at" % repo.top)
    else:
        ui.say("diaspora gui (pick the repository on the page) at")
    ui.say("  " + url)
    ui.say("(only this machine can reach it; over ssh: ssh -L %d:127.0.0.1:"
           "%d ...).  Ctrl-C stops it." % (port, port))
    if not args.no_browser:
        try:
            webbrowser.open(url)
        except webbrowser.Error:
            pass
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        for desk in app.busy_desks():
            ui.warn("%s: stopped while %s was running; `diaspora status` "
                    "there shows where the run is" % (desk.repo.top,
                                                       desk.job["name"]))
    finally:
        server.server_close()
    return 0


PAGE = r"""<!doctype html>
<html lang="en">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>diaspora</title>
<style>
:root {
  --bg: #f7f7f5; --panel: #ffffff; --ink: #1d1d1b; --dim: #6b6b66;
  --line: #e2e1dc; --accent: #2f5fd0; --ok: #1f7a3d; --bad: #b3261e;
  --warn: #8a5a00; --defer: #6b5ca5; --mark-bg: #eef2fd; --on-ink: #ffffff;
  --merge: #0f766e;
  --mono: ui-monospace, SFMono-Regular, Menlo, Consolas, monospace;
}
@media (prefers-color-scheme: dark) {
  :root {
    --bg: #161615; --panel: #1f1f1d; --ink: #e8e7e3; --dim: #9a9993;
    --line: #34332f; --accent: #7fa2ff; --ok: #5cc27e; --bad: #ff7b72;
    --warn: #e0b34f; --defer: #b0a2f0; --mark-bg: #232a3d; --on-ink: #10110f;
    --merge: #4fd1c5;
  }
}
* { box-sizing: border-box; }
body { margin: 0; background: var(--bg); color: var(--ink);
  font: 14px/1.45 system-ui, -apple-system, "Segoe UI", sans-serif; }
header { padding: 14px 20px; border-bottom: 1px solid var(--line);
  background: var(--panel); display: flex; flex-wrap: wrap; gap: 10px 24px;
  align-items: baseline; }
header h1 { font-size: 17px; margin: 0; }
header .meta { color: var(--dim); font-size: 13px; }
header .meta code { font-family: var(--mono); color: var(--ink); }
header select { font: inherit; font-weight: 600; background: var(--panel);
  color: var(--ink); border: 1px solid var(--line); border-radius: 6px; padding: 2px 6px; }
#pick .repo { display: flex; gap: 12px; align-items: baseline; padding: 6px 0;
  border-bottom: 1px solid var(--line); }
#pick .repo:last-child { border-bottom: 0; }
#pick .repo button { min-width: 110px; text-align: left; }
#pick .repo code { font-family: var(--mono); font-size: 12.5px; color: var(--dim); flex: 1; }
main { padding: 16px 20px 120px; max-width: 1400px; }
button { font: inherit; border: 1px solid var(--line); background: var(--panel);
  color: var(--ink); border-radius: 6px; padding: 3px 10px; cursor: pointer; }
button:hover:not(:disabled) { border-color: var(--accent); }
button:disabled { opacity: .45; cursor: default; }
button.primary { background: var(--accent); color: var(--on-ink); border-color: var(--accent); }
button.danger { color: var(--bad); }
.toolbar { display: flex; flex-wrap: wrap; gap: 8px 14px; align-items: center;
  margin: 0 0 12px; }
.toolbar label { color: var(--dim); font-size: 13px; }
section.run { background: var(--panel); border: 1px solid var(--line);
  border-radius: 8px; padding: 12px 14px; margin-bottom: 16px; }
section.run h2 { font-size: 15px; margin: 0 0 8px; }
.run .items div.item { font-family: var(--mono); font-size: 12.5px; }
.run .choice { font-family: system-ui, sans-serif; margin: 3px 0 6px 11ch; color: var(--dim); }
.run .choice select { font: inherit; color: var(--ink); background: var(--panel);
  border: 1px solid var(--line); border-radius: 6px; padding: 1px 4px; }
.run .choice select.ch-failed { background: var(--warn); color: var(--on-ink); border-color: var(--warn); }
.run .choice select.ch-reject { background: var(--bad); color: var(--on-ink); border-color: var(--bad); }
.run .choice select.ch-defer { background: var(--defer); color: var(--on-ink); border-color: var(--defer); }
.run .choice select.ch-include { background: var(--ok); color: var(--on-ink); border-color: var(--ok); }
.run .choice option { color: var(--ink); background: var(--panel); }
.run .actions { margin-top: 10px; display: flex; gap: 8px; flex-wrap: wrap;
  align-items: center; }
table { width: 100%; border-collapse: collapse; background: var(--panel);
  border: 1px solid var(--line); border-radius: 8px; overflow: hidden; }
th, td { text-align: left; padding: 6px 8px; border-bottom: 1px solid var(--line);
  vertical-align: top; }
th { font-size: 12px; color: var(--dim); font-weight: 600; }
tr.marked td { background: var(--mark-bg); }
tr:last-child td { border-bottom: 0; }
td.sha { font-family: var(--mono); font-size: 12.5px; white-space: nowrap; }
td.sha a { color: var(--accent); text-decoration: none; cursor: pointer; }
td.subj .note { color: var(--dim); font-size: 12.5px; }
td.subj .tried { color: var(--bad); font-size: 12.5px; }
td.acts { white-space: nowrap; }
td.acts button { padding: 2px 8px; font-size: 12.5px; }
td.acts button.on.accept, td.acts button.on.retry { background: var(--ok); color: var(--on-ink); border-color: var(--ok); }
td.acts button.on.reject { background: var(--bad); color: var(--on-ink); border-color: var(--bad); }
td.acts button.on.defer { background: var(--defer); color: var(--on-ink); border-color: var(--defer); }
td.acts button.on.merge { background: var(--merge); color: var(--on-ink); border-color: var(--merge); }
td.acts button.on.discuss { background: var(--accent); color: var(--on-ink); border-color: var(--accent); }
td.acts button.discuss.has:not(.on) { border-color: var(--accent); color: var(--accent); }
td.subj .disc { color: var(--accent); font-size: 12.5px; }
.needs { color: var(--warn); font-size: 12.5px; }
.needs code { font-family: var(--mono); }
.needs button { font-size: 12px; padding: 1px 8px; margin-left: 4px; }
.item .needs { margin: 2px 0 0 11ch; }
#agentbody .sum { margin: 0 0 8px; }
.run .how { font-family: system-ui, sans-serif; font-size: 11.5px; color: var(--merge); }
#discdlg .thread { padding: 6px 14px; overflow: auto; max-height: calc(88vh - 260px); }
#discdlg .msg { margin: 8px 0; padding: 8px 10px; border-radius: 8px;
  border: 1px solid var(--line); white-space: pre-wrap; font-size: 13px; }
#discdlg .msg.you { background: var(--mark-bg); }
#discdlg .msg .who { font-size: 11.5px; color: var(--dim); margin-bottom: 2px; }
#discdlg .say { padding: 8px 14px 12px; border-top: 1px solid var(--line); }
#discdlg textarea { width: 100%; min-height: 5.5em; font: inherit; color: var(--ink);
  background: var(--bg); border: 1px solid var(--line); border-radius: 6px; padding: 6px 8px; }
#discdlg .row { display: flex; gap: 8px; flex-wrap: wrap; align-items: center; margin-top: 8px; }
#discdlg .row .dim { flex: 1; font-size: 12.5px; }
#discwait a, .run a.agentlink { color: var(--accent); cursor: pointer; text-decoration: underline; }
#agentbtn.working { border-color: var(--accent); color: var(--accent); }
#agentbody { padding: 6px 14px 12px; overflow: auto; max-height: calc(88vh - 56px); font-size: 13px; }
#agentbody table { border-radius: 6px; }
#agentbody td { padding: 4px 8px; font-size: 12.5px; }
#agentbody .st-working { color: var(--accent); font-weight: 600; }
#agentbody .step { margin: 6px 0; }
#agentbody .step .t { color: var(--dim); font-size: 11px; font-family: var(--mono); margin-right: 6px; }
#agentbody .step.tool { font-family: var(--mono); font-size: 12px; white-space: pre-wrap; }
#agentbody .step.tool::before { content: "▸ "; color: var(--accent); }
#agentbody .step.thinking { color: var(--dim); font-style: italic; white-space: pre-wrap; }
#agentbody .step.text, #agentbody .step.answer { white-space: pre-wrap; }
#agentbody .step.answer { border: 1px solid var(--ok); border-radius: 6px; padding: 6px 8px;
  font-family: var(--mono); font-size: 12px; }
#agentbody .step pre { margin: 2px 0 0 1.2em; padding: 4px 8px; background: var(--bg);
  border-radius: 4px; font-size: 11.5px; max-height: 14em; overflow: auto; white-space: pre-wrap; }
#agentbody .step.error pre { color: var(--bad); }
#agentbody .step.note { color: var(--dim); }
#agentbody details summary { cursor: pointer; color: var(--dim); }
.badge { display: inline-block; font-size: 11.5px; padding: 0 6px;
  border-radius: 9px; border: 1px solid var(--line); color: var(--dim);
  margin-left: 4px; white-space: nowrap; }
.badge[data-tip] { cursor: help; }
.badge.failed { color: var(--bad); border-color: var(--bad); }
.badge.suggested { color: var(--ok); border-color: var(--ok); }
.badge.asking { color: var(--accent); border-color: var(--accent); border-style: dashed; }
.badge.deferred { color: var(--defer); border-color: var(--defer); }
.badge.overlap { color: var(--warn); border-color: var(--warn); }
#tip ul { margin: 0 0 5px; padding-left: 18px; } #tip code { font-size: 11.5px; }
#tip .by { opacity: .8; font-size: 12px; }
.dim { color: var(--dim); }
.st-done { color: var(--ok); } .st-failed { color: var(--bad); }
.st-paused { color: var(--warn); }
footer { position: fixed; left: 0; right: 0; bottom: 0; background: var(--panel);
  border-top: 1px solid var(--line); }
footer .bar { display: flex; gap: 14px; align-items: center; padding: 8px 20px;
  flex-wrap: wrap; }
footer .bar .status { color: var(--dim); font-size: 13px; flex: 1; min-width: 200px; }
#log { margin: 0; padding: 0 20px; max-height: 0; overflow: auto;
  font-family: var(--mono); font-size: 12px; white-space: pre-wrap;
  border-top: 1px solid var(--line); transition: max-height .15s; }
#log.open { max-height: 38vh; padding: 8px 20px; }
dialog { border: 1px solid var(--line); border-radius: 10px; background: var(--panel);
  color: var(--ink); width: min(1000px, 94vw); max-height: 88vh; padding: 0; }
dialog .head { display: flex; gap: 8px; padding: 10px 14px; border-bottom: 1px solid var(--line);
  align-items: center; }
dialog .head .t { flex: 1; font-weight: 600; overflow: hidden; text-overflow: ellipsis; white-space: nowrap; }
#plandlg .opts { display: flex; gap: 14px; align-items: center; flex-wrap: wrap;
  padding: 8px 14px; border-bottom: 1px solid var(--line); font-size: 13px; }
#plandlg .opts input[type=number] { width: 4em; }
#plantext { padding: 4px 14px 12px; overflow: auto; max-height: calc(88vh - 100px);
  font-size: 13px; }
#plantext h3 { font-size: 13.5px; margin: 14px 0 4px; }
#plantext table { border-radius: 6px; table-layout: fixed; }
#plantext td:nth-child(1) { width: 7.5em; } #plantext td:nth-child(2) { width: 5.5em; }
#plantext td { padding: 3px 8px; font-size: 12.5px; }
#plantext .why { color: var(--dim); }
#plantext .err { color: var(--bad); }
dialog pre { margin: 0; padding: 12px 14px; font-family: var(--mono); font-size: 12px;
  white-space: pre-wrap; overflow: auto; max-height: calc(88vh - 56px); }
.err { color: var(--bad); }
#tip { position: fixed; z-index: 10; max-width: 360px; padding: 8px 10px;
  background: var(--ink); color: var(--bg); border-radius: 6px;
  font-size: 12.5px; line-height: 1.45; pointer-events: none;
  box-shadow: 0 4px 14px rgba(0,0,0,.25); opacity: 0; transition: opacity .1s; }
#tip.on { opacity: 1; }
#tip b { font-weight: 600; }
#tip p { margin: 0 0 5px; } #tip p:last-child { margin: 0; }
@media (max-width: 760px) {
  .hide-sm { display: none; }
  main, header { padding-left: 16px; padding-right: 16px; }
}
</style>
</head>
<body>
<header>
  <h1>diaspora</h1>
  <select id="repo" title="repository" hidden></select>
  <span class="meta" id="where"></span>
</header>
<main>
  <section class="run" id="pick" hidden></section>
  <div id="work">
  <section class="run" id="run" hidden></section>
  <div class="toolbar">
    <button id="fetch">Fetch and rescan</button>
    <button id="rescan">Rescan</button>
    <button id="auto" data-tip="auto">Auto-import…</button>
    <label><input type="checkbox" id="showall"> show ignored and deferred</label>
    <label>peer <select id="peer"><option value="">all</option></select></label>
    <span class="dim" id="counts"></span>
  </div>
  <table>
    <thead><tr>
      <th>commit</th><th class="hide-sm">date</th><th>kind</th>
      <th class="hide-sm">size</th><th>subject</th><th>decision</th>
    </tr></thead>
    <tbody id="rows"><tr><td colspan="6" class="dim">scanning ...</td></tr></tbody>
  </table>
  </div>
</main>
<footer>
  <div class="bar">
    <span class="status" id="status"></span>
    <button id="agentbtn" data-tip="agentbtn">Agent</button>
    <button id="logbtn">Output</button>
    <button id="clear">Clear marks</button>
    <button id="apply" class="primary" data-tip="apply">Apply</button>
  </div>
  <pre id="log"></pre>
</footer>
<dialog id="dlg">
  <div class="head"><span class="t" id="dlgt"></span>
    <button id="dlgdiff">Diff</button><button id="dlgclose">Close</button></div>
  <pre id="dlgtext"></pre>
</dialog>
<dialog id="plandlg">
  <div class="head"><span class="t">Auto-import: the plan</span>
    <button id="plancancel">Cancel</button>
    <button id="plango" class="primary" disabled>Carry out</button></div>
  <div class="opts">
    <label>at most <input type="number" id="plansize" value="8" min="0"> commits a stage</label>
    <label><input type="checkbox" id="planreview"> also commits listed for review that the agent says to import</label>
  </div>
  <div id="plantext"></div>
</dialog>
<dialog id="agentdlg">
  <div class="head"><span class="t" id="agentt">the agent</span>
    <button id="agentback">All calls</button>
    <button id="agentkill" class="danger" data-tip="kill">Kill</button>
    <button id="agentclose">Close</button></div>
  <div id="agentbody"></div>
</dialog>
<dialog id="discdlg">
  <div class="head"><span class="t" id="disct"></span>
    <button id="discforget" data-tip="forget">Forget</button>
    <button id="discclose">Close</button></div>
  <div class="thread" id="discthread"></div>
  <div class="say">
    <textarea id="disctext" autofocus placeholder="How should this commit come in? e.g. “take only the parser change, keep our error messages”, or ask a question."></textarea>
    <div class="row">
      <span class="dim" id="discstate"></span>
      <button id="discask" data-tip="ask">Ask the agent</button>
      <button id="discmark" class="primary" data-tip="discussmark">Import as discussed</button>
    </div>
  </div>
</dialog>
<div id="tip" role="tooltip"></div>
<script>
"use strict";
const TOKEN = "@TOKEN@";
let S = null, logCount = 0, logOpen = false, wasBusy = false, shown = null;
let logRepo = null;   // whose log the page shows (each repository keeps its own)
const $ = id => document.getElementById(id);
const esc = s => String(s ?? "").replace(/[&<>"']/g,
  c => ({"&":"&amp;","<":"&lt;",">":"&gt;",'"':"&quot;","'":"&#39;"}[c]));

async function api(path, body) {
  const opt = {headers: {"X-Diaspora-Token": TOKEN}};
  if (body !== undefined) {
    opt.method = "POST"; opt.body = JSON.stringify(body);
    opt.headers["Content-Type"] = "application/json";
  }
  const r = await fetch(path, opt);
  const j = await r.json().catch(() => ({error: r.statusText}));
  if (!r.ok) throw new Error(j.error || r.statusText);
  return j;
}
async function act(path, body) {
  try { await api(path, body); } catch (e) { alert(e.message); }
  refresh();
}

function label(c) {
  const b = (cls, text) => `<span class="badge ${cls}" tabindex="0" data-tip="badge" data-sha="${c.commit}">${text}</span>`;
  if (S.run && S.run.items.some(i => i.sha === c.commit)) return b("asking", "in the run above");
  if (c.asking) return b("asking", "agent reading …");
  if (c.status === "failed") return b("failed", "failed before");
  if (c.tried.length) return b("failed", "tried before");
  if (c.status === "deferred") return b("deferred", "deferred");
  if (c.disposition === "import") return b("suggested", "suggested");
  if (c.disposition === "ignore") return b("", "ignored");
  return b("", "review");
}
// does it touch files our own commits changed since we parted from the peer?
function overlap(c) {
  if (c.ours == null) return "";
  const n = c.ours.length;
  return `<span class="badge${n ? " overlap" : ""}" tabindex="0" data-tip="overlap"
    data-sha="${c.commit}">${n ? `touches ours: ${n}` : "no overlap"}</span>`;
}
function overlapHelp(c) {
  const files = c.files.length, n = c.ours.length;
  const since = `since this repository parted from <b>${esc(c.peer)}</b>`;
  const lists = (c.ours_lists || []).length ? `<p>It also adds to ${
    c.ours_lists.map(p => `<code>${esc(p)}</code>`).join(", ")}, which we add
    to too; a list like that (<code>lists =</code> in diaspora.conf) is not
    counted: entries from both sides usually just go together.</p>` : "";
  if (!n) return `<p><b>No overlap.</b> None of the ${files} file${
    files === 1 ? "" : "s"} it changes has been changed by our own commits ${
    since}${lists ? " (but for a list)" : ""}: it should go in as ${
    esc(c.peer)} wrote it.</p>${lists}`;
  const shown = c.ours.slice(0, 8).map(p => `<li><code>${esc(p)}</code>${
    (c.ours_by[p] || []).map(([sha, subj]) =>
      `<br><span class="by">${esc(sha.slice(0, 8))} ${esc(subj)}</span>`).join("")}</li>`);
  if (n > 8) shown.push(`<li>and ${n - 8} more</li>`);
  return `<p><b>Touches files we changed.</b> ${n} of the ${files} file${
    files === 1 ? "" : "s"} it changes ${n === 1 ? "has" : "have"} also been
    changed by our own commits ${since} (imports from it not counted):</p>
    <ul>${shown.join("")}</ul>${lists}
    <p>It may not apply as written (the agent then ports it), and it is worth
    checking it fits with what we did there.</p>`;
}
// why a commit got its label (triage.decide), for the tip over it
function badgeHelp(c) {
  const P = S.peers.find(p => p.name === c.peer) || {imports: [], ignore: []};
  const kinds = P.imports.length ? P.imports.join(", ") : "none";
  const agent = c.triage === "agent";
  const said = agent && (c.reason || c.summary) ?
    `<p>The agent: “${esc(c.reason || c.summary)}”</p>` : "";
  const how = `<p>diaspora sorts each commit by its kind (read from the message${
    agent ? ", and here also by asking the agent" : ""}). This one is
    <b>${esc(c.kind)}</b>; from ${esc(c.peer)} it imports <b>${esc(kinds)}</b>
    by default (<code>import =</code> in diaspora.conf).</p>`;
  const pick = `<p>Labels only advise: nothing is marked until you press a button.</p>`;
  if (S.run && S.run.items.some(i => i.sha === c.commit)) return `<p><b>In the
    run above.</b> It is being imported (or was tried) in the run that is
    waiting; what becomes of it is decided there, when the run is promoted
    or dropped.</p>`;
  if (c.asking) return `<p><b>The agent is reading it.</b> Its message
    did not make clear enough what it is, so diaspora asked the agent. Until the
    answer is in, it is sorted by its message alone: <b>${esc(c.kind)}</b>.</p>
    <p>The answer is kept, so it is never asked about again. You can mark it
    already; the label changes when the agent answers.</p>`;
  if (c.status === "failed") return `<p><b>Failed before.</b> An earlier import
    of this commit did not pass (conflict or new test failures); the ledger
    holds it as <i>failed</i>${c.note ? ": " + esc(c.note) : ""}.</p>
    <p>It stays in the list so you can <b>Retry</b> (the agent is told what went
    wrong), Reject or Defer it.</p>`;
  if (c.tried.length) return `<p><b>Tried before.</b> diaspora.log has
    ${c.tried.length} earlier attempt${c.tried.length > 1 ? "s" : ""} at this
    commit that did not work out; the last one is summed up in red below the
    subject.</p><p><b>Retry</b> tells the agent about them.</p>`;
  if (c.status === "deferred") return `<p><b>Deferred.</b> Someone chose
    <i>Defer</i> for it earlier, so the ledger says “ask again later”. It is
    hidden unless “show ignored and deferred” is ticked.</p>
    <p>Accept, Reject or Defer it again as you like.</p>`;
  if (c.disposition === "import") return `<p><b>Suggested.</b> diaspora
    would import this one: its kind is one imported by default, it is not too
    big${P.max_lines ? " (" + P.max_lines + " lines)" : ""}, and it does not touch
    code marked as rewritten here${agent ? ", and the agent sees no reason not to" : ""}.</p>
    ${how}${said}${pick}`;
  if (c.disposition === "ignore") return `<p><b>Ignored.</b> Not worth
    importing, it seems: ${esc(c.why || "")}.</p>
    <p>Hidden unless “show ignored and deferred” is ticked; you can still
    Accept it.</p>${said}`;
  return `<p><b>Review.</b> Neither suggested nor ignored: a person should
    decide. Here because ${esc(c.why || "the rules do not decide it")}.</p>
    ${how}${said}${pick}`;
}
function lastTry(c) {
  if (!c.tried.length) return c.status === "failed" ? c.note : "";
  const lines = c.tried[c.tried.length - 1].trim().split("\n").slice(1)
    .map(s => s.trim()).filter(s => !s.startsWith("=>"));
  return lines.join("; ");
}

// what the buttons do, shown floating over them
function gate() {
  return S.tests && S.tests.length ? S.tests.join(" then ") : "the test level";
}
function help(what, el) {
  if (what === "badge" || what === "overlap") {
    const c = S.commits.find(x => x.commit === (el && el.dataset.sha));
    return !c ? "" : what === "badge" ? badgeHelp(c) : overlapHelp(c);
  }
  const tgt = `<b>${esc(S.target || "the target branch")}</b>`;
  const later = `<p>Nothing happens until you press <b>Apply</b>; press again to unmark.</p>`;
  const tip = {
    auto: `<p><b>Propose an import plan.</b> diaspora sorts the suggested
      commits into stages, safest first: those touching none of our files,
      then those touching files we changed too.</p><p>You see the plan and
      nothing happens until you press <b>Carry out</b>; then each stage is an
      import run that must pass <b>${esc(gate())}</b>, and what passes goes to
      ${tgt} before the next stage starts.</p>`,
    gate: `<p>The test levels an import must pass before it can go to ${tgt},
      in the order they run.</p><p>Click to see each level's commands, what
      counts as passing, and where they run.</p>`,
    accept: `<p><b>Import it.</b> Apply cherry-picks it onto a test branch in
      diaspora's own workspace (~/.cache/diaspora), not onto ${tgt}. If it does
      not apply cleanly the agent ports it.</p>
      <p>Then <b>${esc(gate())}</b> runs: it passes if no test fails that did not
      fail before the import. ${tgt} changes only when you press
      <b>Accept: promote</b> afterwards. Nothing is ever pushed.</p>`,
    retry: `<p><b>Try it again.</b> As Accept: test branch, agent port if it
      conflicts, <b>${esc(gate())}</b>, then your <b>Accept: promote</b>.</p>
      <p>The agent is told how the earlier attempts went (from diaspora.log),
      so it need not repeat them.</p>`,
    merge: `<p><b>Import it, combining the code.</b> As Accept, but where the
      commit does not apply, the agent merges it with our code instead of
      porting it over: it keeps everything ours does and adds what the commit
      does, writing code that does both where both changed the same lines
      (the conflicts show the common ancestor too).</p>
      <p>Best effort: what cannot be combined is left out and the run says
      what. It still has to pass <b>${esc(gate())}</b>, and the agent gets
      more tries at repairing what the tests find.</p>`,
    discuss: `<p><b>Say how it should come in.</b> Opens a discussion of this
      commit: write what to take, what to adapt, what to leave out, or ask a
      question; <b>Ask the agent</b> gets its answer: how it would do it,
      reading the commit and our code, changing nothing.</p>
      <p><b>Import as discussed</b> marks it: Apply imports it, and the agent
      follows the discussion, looking the import over even when it applies
      cleanly. The discussion is kept, and given to the agent whenever this
      commit is imported.</p>`,
    agentbtn: `<p>What the agent is doing: its calls (triage, porting, repairs,
      discussions), the ones at work first. Each has its transcript, live
      while it works, and one at work can be killed.</p>`,
    bring: `<p>Marks the commits this one builds on for import together
      with it, older first, even one that was rejected or deferred: its
      import then replaces that verdict. Nothing happens until you press
      <b>Import</b> (once the run on show is promoted or dropped).</p>`,
    kill: `<p>Stops this agent call and whatever it started. diaspora carries
      on as if the agent had failed: a port or repair counts as failed (the
      commit is left out and offered again), a discussion gets no answer.</p>`,
    ask: `<p>The agent reads the commit, our code and the discussion, and
      answers your last message: how it would bring the commit in. It changes
      nothing. This takes as long as the agent does (a minute or two).</p>`,
    discussmark: `<p>Marks the commit to be imported following this
      discussion; nothing happens until you press <b>Apply</b>.</p>`,
    forget: `<p>Deletes this commit's discussion (kept in
      .git/diaspora/discussion.json, this clone only).</p>`,
    reject: `<p><b>Not wanted here.</b> Apply records it as <i>rejected</i>,
      with your reason, in diaspora.ledger, committed on ${tgt}.
      diaspora will not suggest it again.</p>
      <p>No code changes. To change your mind: <code>diaspora reopen &lt;commit&gt;</code>.</p>`,
    defer: `<p><b>Not now.</b> Apply records it as <i>deferred</i> in
      diaspora.ledger, committed on ${tgt}.</p>
      <p>No code changes. It drops out of the list but is still a candidate:
      tick “show ignored and deferred” to see it, and Accept it whenever you like.</p>`,
    promote: (() => {
      const R = S.run; if (!R) return "";
      const done = R.items.filter(i => i.state === "done");
      const failed = R.items.filter(i => i.state === "failed");
      const what = {failed: "left out, recorded as <i>failed</i>: it shows again as “failed before”, to Retry",
        reject: "left out, recorded as <i>rejected</i>: not offered again",
        defer: "left out, recorded as <i>deferred</i>",
        include: "<b>included</b> although its tests failed (the ledger says so)"};
      return `<p>Fast-forwards ${tgt} to the run's branch: the ${done.length} that passed
        ${done.length === 1 ? "goes" : "go"} in, each as tested.</p>` +
        (failed.length ? `<p>${failed.map(i => `<code>${esc(i.sha.slice(0, 10))}</code> is ${what[i.choice] || what.failed}`).join("<br>")}.</p>` : "") +
        `<p>What was tried and failed goes into diaspora.log, the verdicts into
        diaspora.ledger, in one more commit. Nothing is pushed.</p>`;
    })(),
    abort: `<p>Throws the run away: ${tgt} is not touched and the ledger is not
      changed, so every commit in it is offered again as before.</p>
      <p>With the box ticked, what failed is still noted in diaspora.log (a
      commit on ${tgt}), so the agent knows next time.</p>`,
    choice: `<p>What becomes of this commit when you promote the run.
      <b>Include it anyway</b> takes the attempt that failed its tests (the
      agent's port and repair, if any) onto the branch after the ones that
      passed, untested together with them; use it when the failure is not
      the commit's fault, e.g. a test that needs something this machine lacks.</p>`,
    apply: `<p>Carries out the marks: <i>reject</i> and <i>defer</i> are recorded
      in diaspora.ledger on ${tgt}; <i>accept</i>, <i>retry</i>,
      <i>merge</i> and <i>discuss</i> start one import run (test branch,
      <b>${esc(gate())}</b>).</p>
      <p>${tgt} itself changes only when you press <b>Accept: promote</b>
      on the finished run.</p>`,
  }[what];
  const wait = what === "apply" && S.run ?
    `<p><b>Finish the run above first</b> (promote it or drop it).</p>` : "";
  const own = ["apply", "promote", "abort", "choice", "ask", "discussmark", "forget",
               "agentbtn", "kill"].includes(what);
  return tip ? wait + tip + (own ? "" : later) : "";
}
let tipFor = null, tipTimer = 0;
function showTip(el) {
  const t = $("tip"), html = help(el.dataset.tip, el);
  if (!html || !el.isConnected) return;
  t.innerHTML = html;
  const r = el.getBoundingClientRect(), w = t.offsetWidth, h = t.offsetHeight;
  let x = Math.min(Math.max(8, r.left + r.width / 2 - w / 2), innerWidth - w - 8);
  let y = r.top - h - 8;
  if (y < 8) y = r.bottom + 8;                 // no room above: below
  t.style.left = x + "px"; t.style.top = y + "px";
  t.classList.add("on");
}
function hideTip() { clearTimeout(tipTimer); tipFor = null; $("tip").classList.remove("on"); }
function tipOn(ev) {
  const el = ev.target.closest && ev.target.closest("[data-tip]");
  if (el === tipFor) return;
  hideTip();
  if (!el) return;
  tipFor = el;
  tipTimer = setTimeout(() => tipFor && showTip(tipFor), ev.type === "focusin" ? 0 : 250);
}
document.addEventListener("mouseover", tipOn);
document.addEventListener("focusin", tipOn);
document.addEventListener("focusout", hideTip);
document.addEventListener("scroll", hideTip, true);
document.addEventListener("keydown", ev => { if (ev.key === "Escape") hideTip(); });

// redraw only what changed: a redraw every poll would lose the focus, the
// tip over a button and what was ticked
const drawn = new WeakMap();
function setHTML(el, html) {
  if (drawn.get(el) === html) return;
  drawn.set(el, html);
  el.innerHTML = html;
}

function needsLine(sha, needs, off) {
  if (!needs || !needs.length) return "";
  return `<div class="needs">builds on ${needs.map(n => `<code>${esc(n.sha.slice(0, 10))}</code> “${
    esc(n.subject.slice(0, 60))}” (${esc(n.verdict)})`).join(", ")}
    <button data-bring="${esc(sha)}" data-tip="bring" ${off ? "disabled" : ""}>Bring both in</button></div>`;
}

function renderRows() {
  const all = $("showall").checked, peer = $("peer").value;
  // marking goes on while a scan fills the list; not while a run works
  const scanning = S.busy && S.job && /scan/.test(S.job.name);
  const busy = S.busy && !scanning, blocked = S.busy || !!S.run;
  const list = S.commits.filter(c => (all || (c.disposition !== "ignore" &&
    c.status !== "deferred") || c.mark) && (!peer || c.peer === peer));
  if (!S.scanned && !S.commits.length) { setHTML($("rows"),
    '<tr><td colspan="6" class="dim">scanning ...</td></tr>'); return; }
  if (!list.length && scanning) { setHTML($("rows"),
    '<tr><td colspan="6" class="dim">scanning ...</td></tr>'); return; }
  if (!list.length) { setHTML($("rows"),
    '<tr><td colspan="6" class="dim">Nothing to import' +
    (all ? "" : " (tick “show ignored and deferred” for the rest)") + '.</td></tr>'); return; }
  const multi = S.peers.length > 1;
  setHTML($("rows"), list.map(c => {
    const again = c.status === "failed" || c.tried.length;
    const opts = [again ? "retry" : "accept", "merge", "discuss", "reject", "defer"];
    const held = S.run && S.run.items.some(i => i.sha === c.commit);
    const has = c.discussion && c.discussion.length;
    const btns = opts.map(m => `<button class="${m}${c.mark === m ? " on" : ""}${m === "discuss" && has ? " has" : ""}"
      data-sha="${c.commit}" data-mark="${m}" data-tip="${m}" ${busy || held ? "disabled" : ""}>${
      m[0].toUpperCase() + m.slice(1)}</button>`).join(" ");
    const agent = c.triage === "agent" ? `agent${c.risk ? ", risk " + esc(c.risk) : ""}: ${
      esc(c.reason || c.summary)}` : (c.why && c.status === "pending" &&
      c.disposition !== "import" ? esc(c.why) : "");
    const t = lastTry(c);
    return `<tr class="${c.mark ? "marked" : ""}">
      <td class="sha">${multi ? esc(c.peer) + " " : ""}<a data-show="${c.commit}">${esc(c.short)}</a></td>
      <td class="hide-sm dim">${esc(c.date)}</td>
      <td>${esc(c.kind)}</td>
      <td class="hide-sm dim">+${c.added} −${c.deleted}</td>
      <td class="subj">${esc(c.subject)} ${label(c)}${overlap(c)}
        ${agent ? `<div class="note">${agent}</div>` : ""}
        ${t ? `<div class="tried">${esc(t)}</div>` : ""}
        ${needsLine(c.commit, c.needs, busy)}
        ${c.why_mark ? `<div class="note">why: ${esc(c.why_mark)}</div>` : ""}
        ${has ? `<div class="disc">discussed (${c.discussion.length}): ${
          esc(c.discussion[c.discussion.length - 1].who)}: ${
          esc(c.discussion[c.discussion.length - 1].text.slice(0, 110))}${
          c.discussion[c.discussion.length - 1].text.length > 110 ? " …" : ""}</div>` : ""}</td>
      <td class="acts">${btns}</td></tr>`;
  }).join(""));
  const n = m => S.commits.filter(c => c.mark === m).length;
  $("counts").textContent = `${list.length} shown of ${S.commits.length}`;
  const a = n("accept") + n("retry") + n("merge") + n("discuss"), r = n("reject"), d = n("defer");
  $("apply").disabled = blocked || !(a + r + d);
  $("apply").textContent = a ? `Import ${a}` + (r + d ? `, record ${r + d}` : "") :
    (r + d ? `Record ${r + d}` : "Apply");
  $("clear").disabled = busy || !(a + r + d);
}

function renderRun() {
  const R = S.run, el = $("run");
  if (!R) { el.hidden = true; return; }
  el.hidden = false;
  const paused = R.items.some(i => i.state === "paused");
  const done = R.items.filter(i => i.state === "done").length;
  const dis = S.busy ? "disabled" : "";
  const failed = R.items.filter(i => i.state === "failed");
  const inc = failed.filter(i => i.choice === "include").length;
  let stage = R.stage === "ready" ? `tested: ${done} of ${R.items.length} passed` :
    paused ? "waiting: a conflict needs a person" :
    S.busy ? "running" : "stopped (blocked or interrupted)";
  let acts = "";
  if (R.stage === "ready") {
    const n = done + inc;
    acts = `<button class="primary" data-run="promote" data-tip="promote" ${dis} ${n || failed.length ? "" : "disabled"}>${
      n ? `Promote ${n} to ${esc(R.target)}` + (inc ? ` (${inc} despite failed tests)` : "")
        : `Record the outcome on ${esc(R.target)}`}</button>
     <button class="danger" data-run="abort" data-tip="abort" ${dis}>Drop the run: nothing goes to ${esc(R.target)}</button>`;
  }
  else if (paused) acts =
    `<span class="dim">Resolve it in <code>${esc(R.workspace)}</code> and <code>git add</code>, then</span>
     <button data-run="continue" ${dis}>Continue</button>
     <button data-run="skip" ${dis}>Skip that commit</button>
     <button class="danger" data-run="abort" ${dis}>Drop the run</button>`;
  else if (!S.busy) acts =
    `<button data-run="continue">Continue</button>
     <button class="danger" data-run="abort">Drop the run</button>`;
  if (acts.includes('data-run="abort"')) acts +=
    ` <label class="dim"><input type="checkbox" id="keeplog" checked> keep what did not work in diaspora.log</label>`;
  const word = {done: "passed", failed: "failed", picked: "testing", queued: "queued",
    paused: "waiting", superseded: "not needed", "not-applicable": "not needed"};
  const choice = i => {
    if (R.stage !== "ready" || i.state !== "failed") return "";
    const opt = (v, t, off) => `<option value="${v}" ${i.choice === v ? "selected" : ""} ${off ? "disabled" : ""}>${t}</option>`;
    return `<div class="choice">on promote:
      <select data-choose="${i.sha}" data-tip="choice" class="ch-${esc(i.choice || "failed")}" ${dis}>
        ${opt("failed", "leave it out, offer it again later (Retry)")}
        ${opt("reject", "leave it out and reject it")}
        ${opt("defer", "leave it out and defer it")}
        ${opt("include", "include it anyway" + (i.can_include ? "" : " (nothing to include: it never got as far as a commit)"), !i.can_include)}
      </select>
      ${i.log ? `<button data-runlog="${i.sha}">Test log</button>` : ""}</div>`;
  };
  setHTML(el, `<h2>Run ${esc(R.id)} <span class="dim">· ${stage} · branch ${esc(R.branch)}</span></h2>
    <div class="items">${R.items.map(i => `<div class="item"><span class="st-${esc(i.state)}">${
      esc((word[i.state] || i.state).padEnd(10))}</span> ${esc(i.sha.slice(0, 10))} ${esc(i.subject)}${
      i.how === "merge" ? ` <span class="how">merge</span>` : ""}${
      (S.agent_calls || []).filter(a => a.sha === i.sha).map(a => ` <a class="agentlink" data-transcript="${
        esc(a.id)}">agent ${esc(a.mode === "fix" ? "repairing" : a.mode === "port" ? "porting" : a.mode)} ${
        since(a.started)}: transcript</a>`).join("")}${
      i.note ? ` <span class="dim">— ${esc(i.note.replace(/ \(log: [^)]*\)/, "").replace(/; builds on .*/, ""))}</span>` : ""}${
      i.state === "failed" ? needsLine(i.sha, i.needs, S.busy) : ""}${choice(i)}</div>`).join("")}</div>
    <div class="actions">${acts}</div>`);
}

function renderRepos() {
  const sel = $("repo"), repos = S.repos || [];
  // what each is doing: a job on the page, a run, marks waiting for Import
  const doing = r => r.job ? r.job + " …" : r.run ? r.run :
    r.marked ? `${r.marked} marked` : "";
  const key = repos.map(r => r.name + (r.current ? "*" : "") + doing(r)).join(",");
  if (sel.dataset.key !== key) {
    sel.dataset.key = key;
    sel.innerHTML = (S.repo ? "" : '<option value="">choose …</option>') +
      repos.map(r => `<option value="${esc(r.name)}" ${r.current ? "selected" : ""} ${
        r.note ? "disabled" : ""}>${esc(r.name)}${r.note ? " (" + esc(r.note) + ")" :
        doing(r) ? " — " + esc(doing(r)) : ""}</option>`).join("");
  }
  sel.hidden = repos.length < 2 && !!S.repo;
  const pick = $("pick");
  pick.hidden = !!S.repo;
  $("work").hidden = !S.repo;
  if (!S.repo) {
    pick.innerHTML = `<h2>Which repository?</h2>` + (repos.length ? repos.map(r =>
      `<div class="repo"><button data-repo="${esc(r.name)}" ${r.note ? "disabled" : ""}>${
        esc(r.name)}</button><code>${esc(r.path)}</code><span class="dim">${
        esc([r.note, doing(r)].filter(Boolean).join(", "))}</span></div>`).join("") :
      `<p class="dim">No repositories listed in ~/.config/diaspora. Add some:</p>
       <pre>[repo "name"]\n    path = /path/to/checkout</pre>`);
  }
}

function render() {
  renderRepos();
  try { renderAll(); } finally { retip(); }
}
// the rows are drawn afresh: keep the tip on the button now in their place
function retip() {
  if (!tipFor || tipFor.isConnected) return;
  const sha = tipFor.dataset.sha, what = tipFor.dataset.tip;
  const now = [...document.querySelectorAll("[data-tip]")].find(b =>
    b.dataset.tip === what && b.dataset.sha === sha);
  if (now && now.matches(":hover")) tipFor = now; else hideTip();
}
function renderAll() {
  if (!S.repo) {
    $("where").textContent = "";
    $("status").textContent = S.job && S.job.error ? S.job.error : "";
    $("apply").disabled = $("clear").disabled = true;
    return;
  }
  $("where").innerHTML = `<code>${esc(S.repo)}</code> → <code>${esc(S.target)}</code> at ${
    esc(S.head)} · peers ${S.peers.map(p => esc(p.name)).join(", ")} · gate: <a href="#" id="gatelink" data-tip="gate">${
    esc(S.tests.join(" → ") || "none")}${S.strategy === "batch" ? " (batch)" : ""}</a>`;
  const sel = $("peer");
  if (sel.options.length !== S.peers.length + 1)
    sel.innerHTML = '<option value="">all</option>' +
      S.peers.map(p => `<option>${esc(p.name)}</option>`).join("");
  renderRun(); renderRows(); renderAgent();
  const j = S.job;
  let st = j ? (j.done ? `${j.name}: ${j.error ? "failed — " + j.error : "done"}` :
    `${j.name} … ${Math.round(Date.now() / 1000 - j.started)}s`) : "";
  if (S.run && !S.busy && S.run.stage !== "ready")
    st = (st ? st + " · " : "") + "a run is waiting";
  if (S.reading) st += ` · the agent is reading ${S.reading} commit${S.reading > 1 ? "s" : ""}`;
  if (S.agent_cost) st += ` · agent $${S.agent_cost.toFixed(2)}`;
  if ((S.elsewhere || []).length) st += " · also running: " + S.elsewhere.join(", ");
  $("status").textContent = st;
  $("status").className = "status" + (j && j.error ? " err" : "");
  $("fetch").disabled = $("rescan").disabled = $("auto").disabled = S.busy;
}

async function refresh() {
  try {
    S = await api("/api/state?since=" + logCount +
      (logRepo ? "&repo=" + encodeURIComponent(logRepo) : ""));
  } catch (e) { $("status").textContent = "lost the server: " + e.message; return; }
  if (S.repo !== logRepo) {          // switched: that repository's log, all of it
    $("log").textContent = "";
    logRepo = S.repo;
    wasBusy = false;
  }
  if (S.log.length) {
    const log = $("log"), stick = log.scrollTop + log.clientHeight >= log.scrollHeight - 4;
    log.textContent += S.log.join("\n") + "\n";
    if (log.textContent.length > 400000) log.textContent = log.textContent.slice(-300000);
    if (stick) log.scrollTop = log.scrollHeight;
  }
  logCount = S.log_count;
  if (S.busy && !wasBusy && !logOpen) toggleLog(true);
  wasBusy = S.busy;
  render();
}

function toggleLog(open) {
  logOpen = open ?? !logOpen;
  $("log").classList.toggle("open", logOpen);
  if (logOpen) $("log").scrollTop = $("log").scrollHeight;
}

async function showCommit(sha, diff) {
  shown = sha;
  const c = S.commits.find(x => x.commit === sha);
  $("dlgt").textContent = `${c.short} ${c.subject}`;
  $("dlgdiff").hidden = false;
  $("dlgdiff").textContent = diff ? "Files" : "Diff";
  $("dlgdiff").dataset.diff = diff ? "0" : "1";
  $("dlgtext").textContent = "…";
  if (!$("dlg").open) $("dlg").showModal();
  try {
    const r = await api(`/api/show?commit=${sha}&diff=${diff ? 1 : 0}`);
    let extra = "";
    if (c.triage === "agent") extra += `\nagent triage: ${c.kind} / relevant: ${c.relevant} / recommend: ${
      c.recommend} / risk: ${c.risk}\n  ${c.summary}\n  ${c.reason}\n`;
    if (c.tried.length) extra += "\ntried before (diaspora.log):\n" + c.tried.join("\n");
    $("dlgtext").textContent = r.text + extra;
  } catch (e) { $("dlgtext").textContent = e.message; }
}

document.addEventListener("click", ev => {
  const b = ev.target.closest("button, a");
  if (!b) return;
  if (b.dataset.show) return showCommit(b.dataset.show, false);
  if (b.dataset.repo) return act("/api/repo", {name: b.dataset.repo});
  if (b.dataset.mark === "discuss") return showDiscuss(b.dataset.sha);
  if (b.dataset.mark) {
    const c = S.commits.find(x => x.commit === b.dataset.sha);
    let mark = b.dataset.mark, why = "";
    if (c.mark === mark) mark = "clear";
    else if (mark === "reject" || mark === "defer") {
      why = prompt(mark === "reject" ? "Why reject it? (optional, goes into the ledger)"
                                     : "Why later? (optional)", "");
      if (why === null) return;
    }
    return act("/api/mark", {commits: [c.commit], mark, why});
  }
  if (b.dataset.runlog) return showRunLog(b.dataset.runlog);
  if (b.dataset.transcript) return showTranscript(b.dataset.transcript);
  if (b.dataset.kill) return killCall(b.dataset.kill);
  if (b.dataset.bring) return act("/api/bring", {commit: b.dataset.bring});
  if (b.dataset.run) {
    const a = b.dataset.run;
    if (a === "abort" && !confirm("Drop the whole run? Imports that passed are thrown away.")) return;
    const keep = $("keeplog") ? $("keeplog").checked : true;
    return act("/api/run", {action: a, keep_log: keep});
  }
});
document.addEventListener("change", ev => {
  const s = ev.target;
  if (s.dataset && s.dataset.choose) {
    s.className = "ch-" + s.value;     // show the choice at once, before the poll
    act("/api/choose", {commit: s.dataset.choose, choice: s.value});
  }
});
async function showRunLog(sha) {
  const i = S.run.items.find(x => x.sha === sha);
  shown = null;
  $("dlgt").textContent = `test log: ${sha.slice(0, 10)} ${i ? i.subject : ""}`;
  $("dlgdiff").hidden = true;
  $("dlgtext").textContent = "loading …";
  $("dlg").showModal();
  try { $("dlgtext").textContent = (await api("/api/runlog?commit=" + sha)).text; }
  catch (e) { $("dlgtext").textContent = e.message; }
}
// discuss: a conversation about how to import one commit
let disc = null;
async function showDiscuss(sha) {
  disc = {commit: sha, thread: [], mark: null};
  $("disct").textContent = "discuss";
  $("discthread").innerHTML = '<p class="dim">loading …</p>';
  $("disctext").value = "";
  $("discstate").textContent = "";
  if (!$("discdlg").open) $("discdlg").showModal();
  $("disctext").focus();
  try { disc = await api(`/api/discuss?commit=${sha}`); renderDiscuss(); }
  catch (e) { $("discthread").innerHTML = `<p class="err">${esc(e.message)}</p>`; }
}
function renderDiscuss(waiting) {
  const d = disc;
  $("disct").textContent = `discuss ${d.short} ${d.subject}`;
  $("discthread").innerHTML = (d.thread.length ? d.thread.map(m =>
    `<div class="msg ${esc(m.who)}"><div class="who">${esc(m.who)} · ${esc(m.date)}</div>${esc(m.text)}</div>`).join("")
    : `<p class="dim">Nothing said yet. Say how this commit should be brought in;
       the agent can answer with how it would do it.</p>`) +
    (waiting ? '<p class="dim" id="discwait">the agent is reading the commit and our code …</p>' : "");
  $("discthread").scrollTop = 1e9;
  const busy = !!waiting || !!(S && S.busy);
  $("discask").disabled = busy;
  $("discmark").disabled = busy;
  $("discforget").disabled = busy || !d.thread.length;
  $("discmark").textContent = d.mark === "discuss" ? "Unmark" : "Import as discussed";
  $("discstate").textContent = d.mark === "discuss" ? "marked: Apply imports it as discussed" : "";
}
function discWait() {
  const w = $("discwait"); if (!w || !disc || !S) return;
  const c = (S.agent_calls || []).find(x => x.mode === "discuss" && x.sha === disc.commit);
  w.innerHTML = c ? `the agent is reading the commit and our code … ${since(c.started)} ·
    <a data-transcript="${esc(c.id)}">see the transcript</a> ·
    <a data-kill="${esc(c.id)}">kill</a>` : "the agent is reading the commit and our code …";
}
async function discSay(ask) {
  const text = $("disctext").value.trim();
  if (ask && !text && !(disc.thread.length && disc.thread[disc.thread.length - 1].who === "you"))
    return alert("Say something first: the agent answers you.");
  renderDiscuss(ask);
  if (ask && text) disc.thread.push({who: "you", date: "now", text}), renderDiscuss(true);
  try {
    disc = await api("/api/discuss", {commit: disc.commit, text, ask});
    $("disctext").value = "";
  } catch (e) { alert(e.message); }
  renderDiscuss();
  refresh();
}
$("discask").onclick = () => discSay(true);
$("discmark").onclick = async () => {
  if (disc.mark === "discuss") {
    await act("/api/mark", {commits: [disc.commit], mark: "clear"});
    disc.mark = null; return renderDiscuss();
  }
  if ($("disctext").value.trim()) await discSay(false);
  if (!disc.thread.length) return alert("Say how it should be imported first.");
  try { await api("/api/mark", {commits: [disc.commit], mark: "discuss"}); }
  catch (e) { return alert(e.message); }
  $("discdlg").close(); refresh();
};
$("discforget").onclick = async () => {
  if (!confirm("Forget this discussion?")) return;
  try { disc = await api("/api/discuss", {commit: disc.commit, clear: true}); }
  catch (e) { alert(e.message); }
  renderDiscuss(); refresh();
};
$("discclose").onclick = () => $("discdlg").close();

// the agent's calls: list, live transcript, kill
let agentView = null;               // null: the list; else a call id
function since(t) {
  if (!t) return "";
  const s = Math.max(0, Math.round(Date.now() / 1000 - t));
  return s < 60 ? s + "s" : Math.floor(s / 60) + "m" + String(s % 60).padStart(2, "0") + "s";
}
function took(c) {
  if (!c.started) return "";
  if (c.running) return since(c.started);
  const s = Math.round((c.ended || c.started) - c.started);
  return s < 60 ? s + "s" : Math.floor(s / 60) + "m" + String(s % 60).padStart(2, "0") + "s";
}
function renderAgent() {
  const n = (S.agent_calls || []).length, b = $("agentbtn");
  b.textContent = n ? `Agent · ${n} working` : "Agent";
  b.classList.toggle("working", !!n);
  discWait();
  if ($("agentdlg").open && !agentTimer) agentTick();
}
let agentTimer = 0;
async function agentTick() {
  agentTimer = 1;
  try { agentView ? await loadTranscript() : await loadCalls(); }
  finally { agentTimer = 0; }
}
async function showAgent() {
  agentView = null;
  if (!$("agentdlg").open) $("agentdlg").showModal();
  $("agentbody").innerHTML = '<p class="dim">loading …</p>';
  await agentTick();
}
async function loadCalls() {
  $("agentt").textContent = "the agent: its calls";
  $("agentback").hidden = $("agentkill").hidden = true;
  let r;
  try { r = await api("/api/calls"); } catch (e) {
    $("agentbody").innerHTML = `<p class="err">${esc(e.message)}</p>`; return; }
  if (agentView) return;
  const usd = v => "$" + Number(v).toFixed(2);
  const sum = `<p class="sum dim">Today: ${r.today.calls} call${r.today.calls === 1 ? "" : "s"}, ${
    usd(r.today.cost)}${r.limit != null ? ` · limit ${usd(r.limit)} per run` : " · no cost limit"}</p>`;
  $("agentbody").innerHTML = sum + (r.calls.length ? `<table>${r.calls.map(c => `<tr>
    <td class="st-${c.running ? "working" : ""}">${esc(c.status)}</td>
    <td>${esc(c.mode)}</td><td>${esc(c.about)}</td>
    <td class="dim">${c.started ? new Date(c.started * 1000).toLocaleTimeString() : ""}</td>
    <td class="dim">${took(c)}</td>
    <td class="dim">${c.cost != null ? usd(c.cost) : ""}</td>
    <td><button data-transcript="${esc(c.id)}">Transcript</button>
      ${c.running ? `<button class="danger" data-kill="${esc(c.id)}">Kill</button>` : ""}</td></tr>`).join("")}</table>`
    : '<p class="dim">No agent calls yet.</p>');
}
async function showTranscript(id) {
  agentView = id;
  if (!$("agentdlg").open) $("agentdlg").showModal();
  $("agentbody").innerHTML = '<p class="dim">loading …</p>';
  await loadTranscript(true);
}
async function loadTranscript(first) {
  const id = agentView, body = $("agentbody");
  let r;
  try { r = await api(`/api/transcript?call=${encodeURIComponent(id)}`); }
  catch (e) { body.innerHTML = `<p class="err">${esc(e.message)}</p>`; return; }
  if (agentView !== id) return;
  const c = r.call;
  $("agentt").textContent = `${c.about || c.mode} · ${c.status}${c.running ? " " + took(c) : ", took " + took(c)}`;
  $("agentback").hidden = false;
  $("agentkill").hidden = !c.running;
  $("agentkill").dataset.id = id;
  const stick = first || body.scrollTop + body.clientHeight >= body.scrollHeight - 8;
  const open = new Set([...body.querySelectorAll("details[open]")].map(d => d.dataset.n));
  // (diaspora's times are epoch seconds; Claude Code's are ISO, in UTC)
  const t = s => s ? `<span class="t">${esc(new Date(typeof s === "number" ? s * 1000 : s)
    .toLocaleTimeString())}</span>` : "";
  body.innerHTML = r.steps.map((s, n) => {
    if (s.kind === "prompt") return `<div class="step"><details data-n="${n}" ${open.has(String(n)) ? "open" : ""}>
      <summary>${t(s.t)}the prompt diaspora gave it</summary><pre>${esc(s.text)}</pre></details></div>`;
    if (s.kind === "result" || s.kind === "error") return `<div class="step ${s.kind}">${
      s.text.length > 300 ? `<details data-n="${n}" ${open.has(String(n)) ? "open" : ""}><summary>${
        s.kind === "error" ? "error" : "output"} (${s.text.length} characters)</summary><pre>${esc(s.text)}</pre></details>`
      : `<pre>${esc(s.text || "(nothing)")}</pre>`}</div>`;
    return `<div class="step ${s.kind}">${t(s.t)}${esc(s.text)}</div>`;
  }).join("") + (c.running ? '<p class="dim">working … (follows live)</p>' : "");
  if (stick) body.scrollTop = body.scrollHeight;
}
async function killCall(id) {
  if (!confirm("Kill this agent call? What it was doing counts as failed.")) return;
  try { await api("/api/kill", {call: id}); } catch (e) { alert(e.message); }
  refresh();
}
$("agentbtn").onclick = showAgent;
$("agentback").onclick = showAgent;
$("agentkill").onclick = () => killCall($("agentkill").dataset.id);
$("agentclose").onclick = () => { $("agentdlg").close(); agentView = null; };

async function showTests() {
  shown = null;
  $("dlgt").textContent = "testing an import must pass";
  $("dlgdiff").hidden = true;
  $("dlgtext").textContent = "loading …";
  if (!$("dlg").open) $("dlg").showModal();
  try { $("dlgtext").textContent = (await api("/api/tests")).text; }
  catch (e) { $("dlgtext").textContent = e.message; }
}
$("where").onclick = e => {
  if (e.target.closest("#gatelink")) { e.preventDefault(); showTests(); }
};
// auto-import: show the plan, carry it out only when told
let plan = null;
const planOpts = () => ({review: $("planreview").checked,
                         size: parseInt($("plansize").value || "0", 10) || 0});
async function showPlan() {
  plan = null;
  $("plango").disabled = true;
  $("plantext").innerHTML = '<p class="dim">working out a plan …</p>';
  if (!$("plandlg").open) $("plandlg").showModal();
  const o = planOpts();
  try {
    plan = await api(`/api/plan?review=${o.review ? 1 : 0}&size=${o.size}`);
    renderPlan();
  } catch (e) { $("plantext").innerHTML = `<p class="err">${esc(e.message)}</p>`; }
}
function renderPlan() {
  const p = plan, n = p.stages.reduce((a, s) => a + s.commits.length, 0);
  const tgt = `<b>${esc(p.target)}</b>`;
  let h = "";
  if (!p.scanned) h += `<p class="dim">The scan has not finished; the plan is of what is read so far.</p>`;
  h += n ? `<p>${n} commit${n === 1 ? "" : "s"} in ${p.stages.length} stage${
    p.stages.length === 1 ? "" : "s"}, into ${tgt}.</p>` :
    `<p>Nothing to import automatically into ${tgt}.</p>`;
  p.stages.forEach((s, i) => {
    h += `<h3>Stage ${i + 1}: ${esc(s.title)}</h3><table>` + s.commits.map(c =>
      `<tr><td class="sha">${esc(c.short)}</td><td>${esc(c.kind)}</td>
       <td>${esc(c.subject)}${s.kind !== "safe" && c.plan_why ?
         `<div class="why">${esc(c.plan_why)}</div>` : ""}</td></tr>`).join("") + `</table>`;
  });
  if (n) {
    h += `<h3>How it runs</h3>` + Object.entries(p.levels).map(([peer, lv]) =>
      `<p>Each commit from ${esc(peer)} must pass <b>${esc(lv.join(" → ") || "no testing")}</b>.</p>`).join("");
    h += `<p>Each stage is one import run. What passes in it is promoted to ${tgt}
      before the next stage starts. A commit that fails (its tests, or a
      conflict the agent cannot resolve) is left out and offered again.</p>
      <p>The plan stops if the tests cannot run, or fail on ${tgt} without the
      import: that run then waits above, as any other.</p>`;
  }
  if (p.left.length) h += `<h3>Not in the plan</h3><ul>` + p.left.map(l =>
    `<li>${l.count} ${esc(l.why)}</li>`).join("") + `</ul>`;
  let stop = "";
  if (p.running) stop = "A run is waiting above: promote or drop it first.";
  else if (p.untested) stop = "diaspora.conf requires no testing: no automatic import.";
  else if (S.busy) stop = `Busy: ${S.job ? S.job.name : "a job"} is running.`;
  if (stop) h += `<p class="err">${esc(stop)}</p>`;
  $("plantext").innerHTML = h;
  $("plango").disabled = !n || !!stop;
  $("plango").textContent = n ? `Carry out (${n} commit${n === 1 ? "" : "s"})` : "Carry out";
}
$("auto").onclick = showPlan;
$("planreview").onchange = showPlan;
$("plansize").onchange = showPlan;
$("plancancel").onclick = () => $("plandlg").close();
$("plango").onclick = () => {
  if (!plan) return;
  const commits = plan.stages.flatMap(s => s.commits.map(c => c.commit));
  $("plandlg").close();
  act("/api/auto", Object.assign(planOpts(), {commits}));
};
$("fetch").onclick = () => act("/api/scan", {fetch: true});
$("rescan").onclick = () => act("/api/scan", {fetch: false});
$("apply").onclick = () => act("/api/apply", {});
$("clear").onclick = () => act("/api/mark", {
  commits: S.commits.filter(c => c.mark).map(c => c.commit), mark: "clear"});
$("logbtn").onclick = () => toggleLog();
$("repo").onchange = () => { if ($("repo").value) act("/api/repo", {name: $("repo").value}); };
$("showall").onchange = $("peer").onchange = () => renderRows();
$("dlgclose").onclick = () => $("dlg").close();
$("dlgdiff").onclick = () => showCommit(shown, $("dlgdiff").dataset.diff === "1");

refresh();
setInterval(() => { if (!document.hidden || (S && S.busy)) refresh(); }, 2000);
</script>
</body>
</html>
"""
