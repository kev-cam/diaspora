# SPDX-License-Identifier: GPL-3.0-or-later
"""Run the AI agent that triages and ports commits.

Two protocols:

  claude  `claude -p` (Claude Code, headless).  The prompt goes in on
          stdin; the answer comes back as JSON checked against a schema.
  plain   any other command.  It is run as `<command> <mode>` (mode is
          triage, discuss, port or fix) in the directory to work in, gets the
          prompt on stdin and the JSON schema in $DIASPORA_SCHEMA, and
          must print one JSON object on stdout.
"""

import glob
import json
import os
import re
import signal
import subprocess
import threading
import time
import uuid

TRIAGE_TOOLS = ["Read", "Grep", "Glob", "Bash(git show *)", "Bash(git log *)",
                "Bash(git diff *)", "Bash(git grep *)", "Bash(git ls-tree *)",
                "Bash(git cat-file *)", "Bash(git blame *)"]
PORT_TOOLS = ["Read", "Edit", "Write", "Grep", "Glob", "Bash(git *)"]
PORT_DENY = ["Bash(git push *)", "Bash(git commit *)", "Bash(git checkout -b *)",
             "Bash(git switch *)", "Bash(git branch *)", "Bash(git rebase *)",
             "Bash(git merge *)", "Bash(git remote *)", "Bash(git config *)",
             "Bash(git worktree *)"]


class Agent:
    def __init__(self, conf, log_dir, verbose=False, enabled=True):
        self.conf = conf                   # config.AgentConf
        self.log_dir = log_dir
        self.verbose = verbose
        self.enabled = enabled and conf.found
        self.cost = 0.0
        self.calls = 0
        self.last_error = None
        self.max_cost = conf.max_cost   # dollars for this Agent (None: any)
        self.budget_hit = False
        self._lock = threading.Lock()     # triage batches run in parallel

    @property
    def triage_enabled(self):
        return self.enabled and self.conf.triage != "off"

    @property
    def port_enabled(self):
        return self.enabled and self.conf.port

    @property
    def over_budget(self):
        """Has the cost limit been reached?  Then no more calls are made."""
        return self.max_cost is not None and \
            self.cost >= self.max_cost - 0.005

    def budget_note(self):
        return "the agent's cost limit ($%.2f) is reached" % self.max_cost

    def _command(self, mode, schema):
        conf = self.conf
        if conf.protocol == "plain":
            return conf.argv + [mode]
        cmd = conf.argv + ["-p", "--output-format", "json",
                              "--json-schema", json.dumps(schema)]
        model = conf.triage_model if mode == "triage" else conf.model
        if model:
            cmd += ["--model", model]
        if mode in ("triage", "discuss"):         # reading only
            cmd += conf.triage_args if conf.triage_args is not None else \
                ["--allowedTools"] + TRIAGE_TOOLS
        else:
            cmd += conf.port_args if conf.port_args is not None else \
                ["--permission-mode", "acceptEdits",
                 "--allowedTools"] + PORT_TOOLS + \
                ["--disallowedTools"] + PORT_DENY
        return cmd

    def ask(self, mode, prompt, schema, cwd, about="", sha=""):
        """Run the agent; return its JSON answer as a dict, or None.

        While it runs, <log_dir>/<stamp>.running says so (pid, session,
        what it is about), for `calls()`, `transcript()` and `kill()`;
        afterwards the same record is <stamp>.call.
        """
        self.last_error = None
        if not self.enabled:
            self.last_error = "no agent"
            return None
        if self.over_budget:
            self.budget_hit = True
            self.last_error = self.budget_note()
            return None
        cmd = self._command(mode, schema)
        session = None
        if self.conf.protocol != "plain":
            session = str(uuid.uuid4())       # names its transcript
            cmd += ["--session-id", session]
            if self.max_cost is not None:     # one call cannot overspend
                cmd += ["--max-budget-usd", "%.2f" % max(
                    0.01, self.max_cost - self.cost)]
        env = dict(os.environ, DIASPORA_AGENT_MODE=mode,
                   DIASPORA_SCHEMA=json.dumps(schema))
        with self._lock:
            self.calls += 1
            stamp = "%s-%d-%03d-%s" % (time.strftime("%H%M%S"), os.getpid(),
                                       self.calls, mode)
        os.makedirs(self.log_dir, exist_ok=True)
        base = os.path.join(self.log_dir, stamp)
        with open(base + ".prompt", "w", encoding="utf-8") as handle:
            handle.write(prompt)
        try:
            # its own process group: Kill stops what it started too
            proc = subprocess.Popen(cmd, cwd=cwd, env=env, text=True,
                                    errors="replace", stdin=subprocess.PIPE,
                                    stdout=subprocess.PIPE,
                                    stderr=subprocess.PIPE,
                                    start_new_session=True)
        except OSError as exc:
            self.last_error = str(exc)
            return None
        record = {"mode": mode, "about": about, "sha": sha,
                  "session": session, "pid": proc.pid, "cwd": cwd,
                  "started": time.time(), "protocol": self.conf.protocol}
        _write_json(base + ".running", record)
        timed_out = False
        try:
            out, err = proc.communicate(prompt, timeout=self.conf.timeout)
        except subprocess.TimeoutExpired:
            timed_out = True
            _killpg(proc.pid)
            out, err = proc.communicate()
        killed = _read_json(base + ".running").get("killed")
        cost = None
        if self.conf.protocol != "plain":     # (the claude envelope says)
            try:
                cost = float((_json_object(out) or {}).get("total_cost_usd"))
            except (TypeError, ValueError):
                cost = None
        with self._lock:
            self.cost += cost or 0.0
        if self.over_budget:
            self.budget_hit = True
        record.update(ended=time.time(), rc=proc.returncode,
                      killed=bool(killed), timed_out=timed_out, cost=cost)
        _write_json(base + ".call", record)
        try:
            os.unlink(base + ".running")
        except OSError:
            pass
        with open(base + ".answer", "w", encoding="utf-8") as handle:
            handle.write(out)
            if err:
                handle.write("\n--- stderr ---\n" + err)
        if killed:
            self.last_error = "stopped by you (Kill)"
            return None
        if timed_out:
            self.last_error = "timed out after %ds" % self.conf.timeout
            return None
        proc = subprocess.CompletedProcess(cmd, proc.returncode, out, err)
        if self.verbose and proc.stderr:
            print(proc.stderr, end="")
        if proc.returncode:
            self.last_error = "exit %d: %s" % (
                proc.returncode,
                (proc.stderr or proc.stdout).strip()[-300:])
            return None
        answer = self._parse(proc.stdout)
        if answer is None and not self.last_error:
            self.last_error = "answer is not a JSON object"
        return answer

    def _parse(self, text):
        data = _json_object(text)
        if data is None:
            return None
        if self.conf.protocol == "plain":
            return data
        # the `claude -p --output-format json` envelope (its cost: ask())
        if data.get("is_error"):
            self.last_error = str(data.get("result") or "agent error")[:300]
            return None
        out = data.get("structured_output")
        if isinstance(out, dict):
            return out
        return _json_object(str(data.get("result") or ""))


def _json_object(text):
    text = text.strip()
    try:
        data = json.loads(text)
        return data if isinstance(data, dict) else None
    except ValueError:
        pass
    # tolerate chatter around the object: take the last {...} that parses
    end = text.rfind("}")
    while end != -1:
        start = text.rfind("{", 0, end)
        while start != -1:
            try:
                data = json.loads(text[start:end + 1])
                if isinstance(data, dict):
                    return data
            except ValueError:
                pass
            start = text.rfind("{", 0, start)
        end = text.rfind("}", 0, end)
    return None


# -- the calls, for the page: what is running, its transcript, Kill ---------------

def _write_json(path, data):
    tmp = path + ".tmp"
    with open(tmp, "w", encoding="utf-8") as handle:
        json.dump(data, handle)
    os.replace(tmp, path)


def _read_json(path):
    try:
        with open(path, encoding="utf-8") as handle:
            data = json.load(handle)
        return data if isinstance(data, dict) else {}
    except (OSError, ValueError):
        return {}


def _killpg(pid):
    try:
        os.killpg(pid, signal.SIGTERM)
    except OSError:
        try:
            os.kill(pid, signal.SIGTERM)
        except OSError:
            pass


def _alive(pid):
    try:
        os.kill(int(pid), 0)
        return True
    except (OSError, ValueError, TypeError):
        return False


CALL_ID = re.compile(r"^[\w.-]+/[\w.-]+$")


def _call_path(logs, call_id):
    """The record of call `call_id` ("<log dir>/<stamp>") under `logs`."""
    if not CALL_ID.match(call_id or "") or ".." in call_id:
        return None
    for ext in (".running", ".call"):
        path = os.path.join(logs, call_id + ext)
        if os.path.isfile(path):
            return path
    return None


def _summary(logs, path):
    data = _read_json(path)
    call_id = os.path.relpath(path, logs).rsplit(".", 1)[0]
    running = path.endswith(".running") and _alive(data.get("pid"))
    end = data.get("ended") or (None if running else os.path.getmtime(path))
    return {"id": call_id, "mode": data.get("mode", "?"),
            "about": data.get("about", ""), "sha": data.get("sha", ""),
            "started": data.get("started"), "ended": end,
            "running": running, "killed": bool(data.get("killed")),
            "transcript": bool(data.get("session")),
            "cost": data.get("cost"),
            "status": "working" if running else "stopped by you"
            if data.get("killed") else "timed out" if data.get("timed_out")
            else "gone" if path.endswith(".running") else
            "done" if data.get("rc") == 0 else "failed (exit %s)"
            % data.get("rc")}


def running_calls(logs):
    """The agent calls at work now, under .git/diaspora/logs."""
    out = [_summary(logs, p) for p in glob.glob(os.path.join(
        logs, "*", "*.running"))]
    return sorted((c for c in out if c["running"]),
                  key=lambda c: c["started"] or 0)


def recent_calls(logs, limit=20):
    """The calls at work, then the latest finished ones."""
    paths = glob.glob(os.path.join(logs, "*", "*.running")) + \
        sorted(glob.glob(os.path.join(logs, "*", "*.call")),
               key=os.path.getmtime, reverse=True)[:limit]
    out = [_summary(logs, p) for p in paths]
    return sorted(out, key=lambda c: (not c["running"],
                                      -(c["started"] or 0)))


def spent(logs, since=None):
    """(dollars, calls) the agent's finished calls under `logs` cost since
    `since` (epoch seconds; default: the start of today).  Calls whose
    cost is not known (killed, timed out, `plain` agents) count as calls."""
    if since is None:
        now = time.localtime()
        since = time.mktime((now.tm_year, now.tm_mon, now.tm_mday, 0, 0, 0,
                             0, 0, -1))
    total, count = 0.0, 0
    for path in glob.glob(os.path.join(logs, "*", "*.call")):
        try:
            if os.path.getmtime(path) < since:
                continue
        except OSError:
            continue
        data = _read_json(path)
        if (data.get("ended") or 0) < since:
            continue
        count += 1
        total += float(data.get("cost") or 0)
    return total, count


def kill(logs, call_id):
    """Stop a call at work; False if it is not running."""
    path = _call_path(logs, call_id)
    if not path or not path.endswith(".running"):
        return False
    data = _read_json(path)
    if not _alive(data.get("pid")):
        return False
    data["killed"] = True
    _write_json(path, data)
    _killpg(int(data["pid"]))
    return True


def _transcript_file(session):
    home = os.environ.get("CLAUDE_CONFIG_DIR") or os.path.expanduser(
        "~/.claude")
    hits = glob.glob(os.path.join(home, "projects", "*", session + ".jsonl"))
    return hits[0] if hits else None


def _tool_line(name, data):
    data = data if isinstance(data, dict) else {}
    for key in ("description", "command", "pattern", "file_path", "path",
                "prompt"):
        if data.get(key):
            more = ""
            if key == "description" and data.get("command"):
                more = "\n$ " + str(data["command"])
            elif key == "pattern" and data.get("path"):
                more = " in " + str(data["path"])
            return "%s: %s%s" % (name, data[key], more)
    return "%s %s" % (name, json.dumps(data)[:300])


def _result_text(content):
    if isinstance(content, list):
        content = "\n".join(str(c.get("text", "")) for c in content
                            if isinstance(c, dict))
    return str(content or "")


def transcript(logs, call_id, cap=1500):
    """{"call": summary, "steps": [{t, kind, text}]}: what the agent did.

    kind: prompt, thinking, text, tool, result, error, answer, note.  For
    `claude` the steps come from its own session transcript (it writes as
    it goes); other agents leave only the prompt and the answer.
    """
    path = _call_path(logs, call_id)
    if not path:
        raise ValueError("no such agent call")
    data = _read_json(path)
    call = _summary(logs, path)
    base = path.rsplit(".", 1)[0]
    steps = []
    try:
        with open(base + ".prompt", encoding="utf-8") as handle:
            steps.append({"t": data.get("started"), "kind": "prompt",
                          "text": handle.read()})
    except OSError:
        pass
    session = data.get("session")
    found = _transcript_file(session) if session else None
    if session and not found:
        steps.append({"t": None, "kind": "note", "text":
                      "no transcript yet (the agent writes it once it "
                      "starts)" if call["running"] else
                      "the transcript of session %s is not there" % session})
    elif not session:
        steps.append({"t": None, "kind": "note", "text":
                      "this agent (%s protocol) leaves no transcript: only "
                      "its prompt and answer" % data.get("protocol", "plain")})
    if found:
        hidden = set()      # Claude Code's own StructuredOutput: the answer
        with open(found, encoding="utf-8", errors="replace") as handle:
            for line in handle:
                try:
                    row = json.loads(line)
                except ValueError:
                    continue
                if row.get("type") not in ("assistant", "user"):
                    continue
                msg = row.get("message") or {}
                stamp = row.get("timestamp")
                content = msg.get("content")
                if not isinstance(content, list):
                    continue            # (the prompt itself: shown above)
                for part in content:
                    kind = part.get("type")
                    if kind == "thinking" and part.get("thinking"):
                        steps.append({"t": stamp, "kind": "thinking",
                                      "text": part["thinking"][:cap]})
                    elif kind == "text" and msg.get("role") == "assistant":
                        steps.append({"t": stamp, "kind": "text",
                                      "text": part.get("text", "")[:cap]})
                    elif kind == "tool_use" and \
                            part.get("name") == "StructuredOutput":
                        hidden.add(part.get("id"))
                    elif kind == "tool_result" and \
                            part.get("tool_use_id") in hidden:
                        continue
                    elif kind == "tool_use":
                        steps.append({"t": stamp, "kind": "tool", "text":
                                      _tool_line(part.get("name", "?"),
                                                 part.get("input"))[:cap]})
                    elif kind == "tool_result":
                        text = _result_text(part.get("content"))
                        steps.append({
                            "t": stamp, "kind": "error" if part.get(
                                "is_error") else "result",
                            "text": text[:cap] + (" ..." if len(text) > cap
                                                  else "")})
    if not call["running"]:
        try:
            with open(base + ".answer", encoding="utf-8") as handle:
                answer = handle.read()
            parsed = _json_object(answer.split("\n--- stderr ---\n")[0])
            if parsed and "structured_output" in parsed:
                parsed = parsed["structured_output"]
            steps.append({"t": call["ended"], "kind": "answer", "text":
                          json.dumps(parsed, indent=1) if parsed
                          else answer[-cap:]})
        except OSError:
            pass
    return {"call": call, "steps": steps}
