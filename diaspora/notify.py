# SPDX-License-Identifier: GPL-3.0-or-later
"""Telling you when a run needs you: by e-mail, or with a command of yours.

A [notify] section, in ~/.config/diaspora (yours alone), in
diaspora.local.conf (this clone) or in diaspora.conf (everyone's):

    [notify]
        email = you@example.org             # repeatable; sent with sendmail
        command = net-chat post Simulator   # repeatable
        on = ready waiting failed budget error

`command` is run with the one-line subject as its last argument and the
whole message on stdin; $DIASPORA_EVENT names the events (comma separated),
$DIASPORA_REPO the repository.  The events:

    ready     a run is finished and waits for you to promote it
    waiting   a run stopped: a conflict to resolve, or the tests do not
              run without the import (blocked)
    failed    commits failed (conflicts, or new failing tests)
    budget    the agent's cost limit was reached; the rest waits
    error     an unattended run could not be done at all
    imported  commits were imported (not on by default)

`on = all` is every one.  Mail goes through `sendmail` (`sendmail = PATH`
names another), or `smtp = HOST[:PORT]` sends it to that server; `from`
sets the sender.

Notices are sent for runs nobody watches: `diaspora auto --cron`, the
`diaspora gui` page, and commands not run at a terminal (or with --notify).
"""

import getpass
import os
import shlex
import shutil
import smtplib
import socket
import subprocess
from dataclasses import dataclass, field
from email.message import EmailMessage

from . import ledger as L
from .config import split_words
from .gitutil import DiasporaError

EVENTS = ("ready", "waiting", "failed", "budget", "error", "imported")
DEFAULT_ON = ("ready", "waiting", "failed", "budget", "error")


@dataclass
class NotifyConf:
    emails: list = field(default_factory=list)
    commands: list = field(default_factory=list)
    on: tuple = DEFAULT_ON
    sender: str = None
    smtp: str = None
    sendmail: str = None

    @property
    def any(self):
        return bool(self.emails or self.commands)


def parse(entries, where="[notify]"):
    """A NotifyConf from [(key, value)]."""
    out = NotifyConf()
    on = []
    for key, value in entries:
        if key == "email":
            out.emails += [w for w in split_words([value])
                           if w not in out.emails]
        elif key == "command":
            try:
                argv = shlex.split(value)
            except ValueError as exc:
                raise DiasporaError("%s command: %s" % (where, exc))
            if argv and argv not in out.commands:
                out.commands.append(argv)
        elif key == "on":
            on += split_words([value])
        elif key == "from":
            out.sender = value.strip() or None
        elif key == "smtp":
            out.smtp = value.strip() or None
        elif key == "sendmail":
            out.sendmail = os.path.expanduser(value.strip()) or None
        else:
            raise DiasporaError("%s: unknown key %r (email, command, on, "
                                "from, smtp, sendmail)" % (where, key))
    if on:
        if on in (["all"], ["*"]):
            out.on = EVENTS
        elif on in (["none"], ["off"]):
            out.on = ()
        else:
            bad = [w for w in on if w not in EVENTS]
            if bad:
                raise DiasporaError("%s on: unknown event %s (events: %s, "
                                    "all)" % (where, ", ".join(bad),
                                              " ".join(EVENTS)))
            out.on = tuple(on)
    return out


def settings(conf):
    """[notify] from the user's file and the repository's, together (the
    user's `on`, `from` and mail settings win)."""
    from .userconf import UserConf
    user = UserConf.load()
    mine = parse(user.notify_entries, "%s [notify]" % user.source)
    theirs = parse(getattr(conf, "notify_entries", None) or [],
                   "diaspora.conf [notify]")
    if not mine.any and not theirs.any:
        return NotifyConf()
    both = NotifyConf(
        emails=theirs.emails + [e for e in mine.emails
                                if e not in theirs.emails],
        commands=theirs.commands + [c for c in mine.commands
                                    if c not in theirs.commands],
        on=mine.on if mine.on != DEFAULT_ON else theirs.on,
        sender=mine.sender or theirs.sender,
        smtp=mine.smtp or theirs.smtp,
        sendmail=mine.sendmail or theirs.sendmail)
    return both


# -- what to say -------------------------------------------------------------------

IMPORTED = (L.APPLIED, L.ADAPTED, "done")


def report(name, target, status, rows, agent=None, lines=(), log=None):
    """(events, subject, body) for the end of a run or of a plan.

    status: what the run (or plan) came to: promoted, done, ready, paused,
    blocked, nothing, exported, error.  rows: [(state, sha, peer, subject,
    note)] for its commits.  `lines` go first in the body.
    """
    failed = [r for r in rows if r[0] == "failed"]
    imported = [r for r in rows if r[0] in IMPORTED]
    events = []
    if status in ("paused", "blocked", "waiting"):
        events.append("waiting")
    if status == "ready":
        events.append("ready")
    if failed:
        events.append("failed")
    if agent is not None and getattr(agent, "budget_hit", False):
        events.append("budget")
    if status == "error":
        events.append("error")
    if imported and status in ("promoted", "done"):
        events.append("imported")
    if status == "paused":
        head = "a run waits for you at a conflict"
    elif status in ("blocked", "waiting"):
        head = "a run is stopped and needs you"
    elif status == "ready":
        head = "%d imported, %sready to promote" % (
            len(imported), "%d failed; " % len(failed) if failed else "")
    elif status == "error":
        head = "the run could not be done"
    elif imported:
        head = "%d imported into %s%s" % (
            len(imported), target, ", %d failed" % len(failed)
            if failed else "")
    elif failed:
        head = "%d failed" % len(failed)
    else:
        head = status
    if "budget" in events:
        head += " (agent cost limit reached)"
    subject = "diaspora: %s: %s" % (name, head)
    body = list(lines)
    if rows and not lines:
        width = max(len(r[0]) for r in rows)
        body += ["  %-*s  %s %-8s %s" % (width, r[0], r[1][:10], r[2],
                                        r[3][:60]) for r in rows]
        notes = [r for r in rows if r[0] == "failed" and r[4]]
        if notes:
            body.append("")
            body += ["  %s: %s" % (r[1][:10], r[4][:300]) for r in notes]
    if agent is not None and getattr(agent, "calls", 0):
        body.append("")
        body.append("Agent: %d call%s, $%.2f%s." % (
            agent.calls, "" if agent.calls == 1 else "s", agent.cost,
            " - %s" % agent.budget_note() if "budget" in events else ""))
    if log:
        body.append("Log: %s" % log)
    return events, subject, "\n".join(body).strip("\n") + "\n"


def session_rows(data):
    """report() rows for a run's items."""
    return [(i["state"], i["sha"], i["peer"], i["subject"], i.get("note", ""))
            for i in data["items"]]


# -- sending -----------------------------------------------------------------------

def send(repo, conf, events, subject, body, warn=None):
    """Send the notice if [notify] wants one of `events`; returns the
    events it went out for ([] if none).  Never raises: a notice that
    cannot be sent is a warning."""
    warn = warn or (lambda msg: None)
    try:
        nconf = settings(conf)
    except DiasporaError as exc:
        warn("no notice sent: %s" % exc)
        return []
    hit = [e for e in events if e in nconf.on]
    if not hit or not nconf.any:
        return []
    env = dict(os.environ, DIASPORA_EVENT=",".join(hit),
               DIASPORA_REPO=getattr(repo, "top", "") or "",
               DIASPORA_SUBJECT=subject)
    for argv in nconf.commands:
        try:
            proc = subprocess.run(argv + [subject], input=body, text=True,
                                  capture_output=True, timeout=120, env=env)
            if proc.returncode:
                warn("notice: %s: exit %d %s" % (
                    argv[0], proc.returncode,
                    (proc.stderr or proc.stdout).strip()[-200:]))
        except (OSError, subprocess.SubprocessError) as exc:
            warn("notice: %s: %s" % (argv[0], exc))
    if nconf.emails:
        try:
            mail(nconf, subject, body)
        except (OSError, smtplib.SMTPException,
                subprocess.SubprocessError) as exc:
            warn("notice: mail to %s not sent: %s" % (
                ", ".join(nconf.emails), exc))
    return hit


def mail(nconf, subject, body):
    msg = EmailMessage()
    msg["Subject"] = subject
    msg["To"] = ", ".join(nconf.emails)
    msg["From"] = nconf.sender or "%s@%s" % (getpass.getuser(),
                                              socket.getfqdn())
    msg.set_content(body)
    if nconf.smtp:
        host, _, port = nconf.smtp.partition(":")
        with smtplib.SMTP(host, int(port or 25), timeout=60) as server:
            server.send_message(msg)
        return
    sendmail = nconf.sendmail or shutil.which("sendmail") or next(
        (p for p in ("/usr/sbin/sendmail", "/usr/lib/sendmail")
         if os.access(p, os.X_OK)), None)
    if sendmail:
        proc = subprocess.run([sendmail, "-t", "-oi"], input=msg.as_bytes(),
                              capture_output=True, timeout=120)
        if proc.returncode:
            raise OSError("%s: exit %d %s" % (
                sendmail, proc.returncode,
                proc.stderr.decode(errors="replace").strip()[-200:]))
        return
    with smtplib.SMTP("localhost", 25, timeout=60) as server:
        server.send_message(msg)
