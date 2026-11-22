# SPDX-License-Identifier: GPL-3.0-or-later
"""What a peer commit builds on that we do not have.

A cherry-pick conflicts where the lines a commit changes are not the same
here as in the peer.  Often that is because an earlier commit of the peer
changed them, and that commit was never imported here (rejected, deferred,
failed, or not picked).  `prerequisites()` names those commits: it blames
the lines the commit changes (and the lines next to them), on the peer
side, and keeps the commits that are not in our history nor imported.

What was found is kept in .git/diaspora/needs.json ({sha: [...]}) for the
page and `diaspora show`.
"""

import json
import os
import re

from . import ledger as L
from . import scan

HUNK = re.compile(r"^@@ -(\d+)(?:,(\d+))? \+", re.M)
HERE = (L.APPLIED, L.ADAPTED, L.SUPERSEDED, L.NOT_APPLICABLE)
NAME = "needs.json"
MAX_RANGES = 60             # blame at most this many hunks per commit


def _ranges(repo, sha, path):
    """(first, last) lines of `path` in sha^ that `sha` changes, each with
    a line of context either side."""
    proc = repo.proc("show", "%s^:%s" % (sha, path), check=False)
    if proc.returncode:
        return []                       # a new file: nothing it builds on
    size = len(proc.stdout.splitlines())
    if not size:
        return []
    diff = repo.git("diff", "-U0", "--no-color", "--no-ext-diff",
                    sha + "^", sha, "--", path)
    out = []
    for match in HUNK.finditer(diff):
        start = int(match.group(1))
        count = 1 if match.group(2) is None else int(match.group(2))
        if count == 0:                  # lines added after line `start`
            first, last = start, start + 1
        else:
            first, last = start, start + count - 1
        first, last = max(1, first - 1), min(size, last + 1)
        if first <= last:
            out.append((first, last))
    return out[:MAX_RANGES]


def _blame(repo, sha, path, ranges):
    """{commit: lines} that last changed those lines, on the peer side."""
    args = ["blame", "--porcelain"]
    for first, last in ranges:
        args += ["-L", "%d,%d" % (first, last)]
    proc = repo.proc(*(args + [sha + "^", "--", path]), check=False)
    counts = {}
    if proc.returncode:
        return counts
    for line in proc.stdout.splitlines():
        match = re.match(r"^([0-9a-f]{40}) \d+ \d+ (\d+)$", line)
        if match:
            counts[match.group(1)] = counts.get(match.group(1), 0) + \
                int(match.group(2))
    return counts


def prerequisites(repo, conf, peer, sha, target, files, present=(),
                  limit=3):
    """Peer commits that `sha`'s changes to `files` build on and that are
    not here: [{"sha", "subject", "lines", "verdict"}], most lines first.

    `present`: commits imported in the run so far (not yet on `target`).
    verdict: the ledger's latest word on it (rejected, deferred, failed,
    withheld), or "not imported".
    """
    counts = {}
    for path in files:
        for commit, lines in _blame(repo, sha, path,
                                    _ranges(repo, sha, path)).items():
            counts[commit] = counts.get(commit, 0) + lines
    if not counts:
        return []
    verdicts = L.Ledger.at(repo, target, conf.ledger).latest("import")
    taken = None
    out = []
    for commit, lines in sorted(counts.items(), key=lambda kv: -kv[1]):
        if commit == sha or commit in present or repo.is_ancestor(commit,
                                                                  target):
            continue
        verdict = (verdicts.get(commit) or {}).get("verdict")
        if verdict in HERE:
            continue
        if taken is None:
            taken = scan.origins(repo, target, "^" + peer.ref)
        if scan._taken(commit, taken):
            continue
        try:
            subject = scan.one(repo, commit).subject
        except Exception:               # (a merge commit: say so plainly)
            subject = repo.git("show", "-s", "--format=%s", commit)
        out.append({"sha": commit, "subject": subject, "lines": lines,
                    "verdict": verdict if verdict and verdict != L.PENDING
                    else "not imported"})
        if len(out) >= limit:
            break
    if out:
        # (patch-ids last: the slowest test, and for few commits)
        same = scan.equivalents(repo, target, peer.ref)
        out = [n for n in out if n["sha"] not in same]
    return out


def describe(needs, width=10):
    """'builds on 3f2a1c9d10 "Rename x" (rejected), ...'"""
    if not needs:
        return ""
    return "builds on " + ", ".join(
        "%s \"%s\" (%s)" % (n["sha"][:width], n["subject"][:50],
                            n["verdict"]) for n in needs)


class Store:
    """.git/diaspora/needs.json: what each commit was found to build on."""

    def __init__(self, repo):
        self.path = os.path.join(repo.state, NAME)
        self.data = {}
        try:
            with open(self.path, encoding="utf-8") as handle:
                data = json.load(handle)
            if isinstance(data, dict):
                self.data = data
        except (OSError, ValueError):
            pass

    def get(self, sha):
        return list(self.data.get(sha) or [])

    def put(self, sha, needs):
        if needs:
            self.data[sha] = needs
        elif sha in self.data:
            del self.data[sha]
        else:
            return
        os.makedirs(os.path.dirname(self.path), exist_ok=True)
        tmp = self.path + ".tmp"
        with open(tmp, "w", encoding="utf-8") as handle:
            json.dump(self.data, handle, indent=1)
        os.replace(tmp, self.path)
