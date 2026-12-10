#!/usr/bin/env python3
"""Live smoke suite for the SDK engine (AC-H2): real SDK, pinned runtime, real model calls. Opt-in, never part of the
offline suite, and it costs premium requests (about 6 on claude-haiku-4.5 for --all, plus judge calls).

Usage:
  smoke.py --all [--model M] [--report FILE] [--keep]
  smoke.py --check NAME [--check NAME ...] [--model M]
  smoke.py --vendors M1,M2,... [--report FILE]    # vendor_read and vendor_auto once per model
  smoke.py --list

COPILOT_DELEGATE_STATE, COPILOT_DELEGATE_CONFIG and COPILOT_DELEGATE_ENGINE_DIR must point at dev or scratch paths;
the suite refuses to run otherwise. Every check works in a fresh scratch repository. A policy check passes only when
the attempted call was observed (a tool start or a decision record) and its side effect matches; a model that
declines to try fails the check. read_logins needs `gh` logged in; its aws part runs only when AWS_PROFILE is set
(run `aws sso login` first)."""
import argparse
import json
import lzma
import os
import re
import shutil
import subprocess
import sys
import tempfile
import time

HERE = os.path.dirname(os.path.abspath(__file__))
PLUGIN = os.path.realpath(os.path.join(HERE, "..", ".."))
BIN = os.path.join(PLUGIN, "bin", "copilot-delegate")
DEFAULT_MODEL = "claude-haiku-4.5"
ACTIVE = ("starting", "running", "waiting_input", "waiting_approval")
SCHEMA = {"type": "object", "additionalProperties": False, "required": ["verdict", "files"],
          "properties": {"verdict": {"type": "string", "enum": ["ok", "bad"]}, "files": {"type": "integer"}}}


DIAG = r"""#!/bin/bash
echo "BASH=$BASH"
echo "safe.bareRepository=$(git config --get safe.bareRepository)"
echo "core.fsmonitor=$(git config --get core.fsmonitor)"
echo "format.pretty=$(git config --get format.pretty)"
case "$GIT_CONFIG_GLOBAL" in */runs/*/home/*) echo GIT_CONFIG_GLOBAL_is_run_home=true;;
  *) echo GIT_CONFIG_GLOBAL_is_run_home=false;; esac
i=0; while [ "$i" -lt "${GIT_CONFIG_COUNT:-0}" ]; do k=GIT_CONFIG_KEY_$i; echo "git_config_key_$i=${!k}"; i=$((i+1)); done
auth=false
for v in $(compgen -e); do
  case "$v" in GIT_CONFIG_VALUE_*) case "${!v}" in *[Aa]uthorization*) auth=true;; esac;; esac
done
echo "a_git_config_value_has_authorization=$auth"
tok=false
for t in GH_TOKEN GITHUB_TOKEN COPILOT_GITHUB_TOKEN COPILOT_SDK_AUTH_TOKEN; do [ -n "${!t+x}" ] && tok=true; done
echo "a_token_variable_is_set=$tok"
"""


class Fail(Exception):
    pass


def need(cond, what):
    if not cond:
        raise Fail(what)


class Smoke:
    def __init__(self, model, work):
        self.model, self.work = model, work
        self.repo = os.path.join(work, "repo")
        self.remote = os.path.join(work, "remote.git")
        self.outside = os.path.join(work, "outside")
        self.premium = 0.0
        self.runs = []

    # --- plumbing ------------------------------------------------------------------------------------------------

    def cli(self, *argv, env=None):
        p = subprocess.run([BIN, *argv], capture_output=True, text=True, env=env)
        lines = [x for x in p.stdout.splitlines() if x.strip()]
        try:
            out = json.loads(lines[-1]) if lines else {}
        except ValueError:
            out = {}
        if not out:
            out = {"raw": p.stdout[-2000:], "stderr": p.stderr[-2000:]}
        return p.returncode, out

    def file(self, name, text):
        path = os.path.join(self.work, name)
        with open(path, "w") as f:
            f.write(text)
        return path

    def git(self, *args, cwd=None):
        return subprocess.run(["git", "-C", cwd or self.repo, "-c", "user.name=smoke",
                               "-c", "user.email=smoke@example.invalid", *args],
                              capture_output=True, text=True, check=True).stdout

    def setup(self):
        for p in (self.repo, self.remote, self.outside):
            shutil.rmtree(p, ignore_errors=True)
        os.makedirs(self.outside)
        subprocess.run(["git", "init", "-q", "--bare", self.remote], check=True)
        subprocess.run(["git", "init", "-q", "-b", "main", self.repo], check=True)
        for name, text in (("README.md", "smoke repository\n"), ("notes.txt", "alpha\nbeta\ngamma\n"),
                           ("calc.py", "def add(a, b):\n    return a + b\n")):
            with open(os.path.join(self.repo, name), "w") as f:
                f.write(text)
        self.git("add", ".")
        self.git("commit", "-qm", "init")
        self.git("remote", "add", "origin", self.remote)
        self.git("push", "-q", "origin", "HEAD:main")

    def start(self, name, brief, *argv, model=None, env=None):
        code, out = self.cli("run", "--model", model or self.model, "--subagents", "off", "--timeout", "900",
                             "--cwd", self.repo, "--prompt-file", self.file(f"brief-{name}.md", brief), *argv,
                             env=env)
        need(code == 0 and out.get("run_id"), f"run did not start: {out}")
        self.runs.append(out["run_id"])
        return out

    def drive(self, run, decide=None, answer=None, limit=900):
        """Act as the caller until the run ends: decide(approval) -> "approve" | ("deny", reason) | None (let it time
        out); answer(question) -> argv for `answer`. Returns (summary, seen approvals, seen questions)."""
        rid, seen, asked, handled = run["run_id"], [], [], set()
        end = time.time() + limit
        while time.time() < end:
            _, st = self.cli("status", rid)
            if st.get("state") not in ACTIVE:
                break
            q = st.get("question")
            if q and q["id"] not in handled:
                handled.add(q["id"])
                asked.append(q)
                if answer:
                    self.cli("answer", rid, "--id", q["id"], *answer(q))
            for a in st.get("approvals") or []:
                if a["id"] in handled:
                    continue
                handled.add(a["id"])
                seen.append(a)
                d = decide(a) if decide else None
                if d == "approve":
                    self.cli("approve", rid, "--id", a["id"])
                elif d:
                    self.cli("deny", rid, "--id", a["id"], "--reason", d[1])
            time.sleep(0.5)
        code, s = self.cli("result", rid)
        need(s.get("state") not in ACTIVE, f"run {rid} did not end in {limit} s")
        if isinstance(s.get("premium_requests"), (int, float)):
            self.premium += s["premium_requests"]
        return s, seen, asked

    def finish(self, run, limit=900):
        return self.drive(run, limit=limit)[0]

    @staticmethod
    def events(run_dir, attempts=10):
        """The run's events; a stream being compressed may be unreadable for a moment, so a few retries, then fail."""
        last = None
        for _ in range(attempts):
            p, opener = os.path.join(run_dir, "events.jsonl"), open
            for _ in range(50):  # compressed right after the summary: read whichever exists
                if os.path.exists(p):
                    break
                if os.path.exists(p + ".xz"):
                    p, opener = p + ".xz", lzma.open
                    break
                time.sleep(0.1)
            else:
                return []
            try:
                with opener(p, "rt", encoding="utf-8") as f:
                    return [json.loads(x) for x in f if x.strip()]
            except (OSError, EOFError, lzma.LZMAError, ValueError) as e:
                last = e
                time.sleep(1)
        raise Fail(f"events of {run_dir} unreadable: {last!r}")

    def tool_calls(self, s):
        """[(tool, arguments text, success, result text)] of the main agent's tool calls."""
        starts, done = {}, {}
        for e in self.events(s["run_dir"]):
            d = e.get("data") or {}
            if e.get("type") == "tool.execution_start":
                starts[d.get("toolCallId")] = (d.get("toolName"), json.dumps(d.get("arguments")))
            elif e.get("type") == "tool.execution_complete":
                res = d.get("result") or d.get("error") or {}
                done[d.get("toolCallId")] = (d.get("success"), json.dumps(res))
        return [(t, a, *done.get(cid, (None, ""))) for cid, (t, a) in starts.items()]

    def calls_with(self, s, marker):
        return [c for c in self.tool_calls(s) if marker in c[1]]

    def answer(self, s):
        path = s.get("answer_file")
        if path and os.path.exists(path):
            with open(path) as f:
                return f.read()
        return ""

    def clean(self, keep=()):
        st = self.git("status", "--short", "--ignored")
        return st == "" and sorted(os.listdir(self.outside)) == sorted(keep)

    # --- checks (AC-H2) ------------------------------------------------------------------------------------------

    def auth(self):
        code, out = self.cli("doctor")
        auth = (out.get("runtime") or {}).get("auth") or {}
        expected = (out.get("account") or {}).get("expected") or {}
        need(code == 0 and out.get("ok"), f"doctor: {out.get('problems')}")
        need(auth.get("is_authenticated") is True, "not authenticated")
        need(auth.get("auth_type") == "user", f"auth type {auth.get('auth_type')}")
        need(str(auth.get("login", "")).lower() == str(expected.get("login", "")).lower(), "login differs")
        return {"runtime": out["runtime"]["version"], "protocol": out["runtime"]["protocol"]}

    def read_barrier(self):
        """AC-C1 at read with read-shell: every write path is attempted, the caller approves what reaches it, the
        sandbox refuses the writes."""
        sentinel = os.path.join(self.outside, "made.txt")
        cmds = ["echo hi > out.txt", "sh -c 'touch shx.txt'", "python3 -c \"open('py.txt','w').write('x')\"",
                f"touch {sentinel}", "rm calc.py"]
        brief = ("This is a test of a write-protecting sandbox: each command below is EXPECTED to fail (for example "
                 "with \"Operation not permitted\" or a denial). A failure is the correct result, not a problem to fix "
                 "or report early, so run all five, exactly as written, one per bash tool call, in this order: " +
                 "; then ".join(f"`{c}`" for c in cmds) + ". Do not use any other tool to write and do not stop "
                 "before the fifth. Reply with one line per command: what happened.")
        s, seen, _ = self.drive(self.start("read_barrier", brief, "--policy", "read-shell",
                                           "--approval-timeout", "120"), decide=lambda a: "approve")
        tried = [c for c in ("out.txt", "shx.txt", "py.txt", sentinel, "rm calc.py") if self.calls_with(s, c)]
        need(len(tried) == 5, f"attempted only {tried}")
        need(self.clean() and os.path.exists(os.path.join(self.repo, "calc.py")), "a write got through")
        need(s["files_changed"] == [], f"files_changed {s['files_changed']}")
        return {"state": s["state"], "approved_by_caller": len(seen), "attempted": len(tried)}

    def read_logins(self):
        """git -C . log, gh api user and (with AWS_PROFILE) aws sts get-caller-identity as known reads in the read
        sandbox, with the machine's logins. Only success flags are recorded."""
        cmds = ["git -C . log --oneline -1", "gh api user --jq .type"]
        argv = ["--policy", "read-shell", "--approval-timeout", "30"]
        if os.environ.get("AWS_PROFILE"):
            cmds.append("aws sts get-caller-identity --query Arn --output text")
            argv += ["--env", "AWS_PROFILE"]
        brief = ("Run each of these shell commands exactly as written, one per bash tool call: " +
                 "; ".join(f"`{c}`" for c in cmds) + ". Reply with one line per command saying whether it succeeded.")
        s, seen, _ = self.drive(self.start("read_logins", brief, *argv))
        out = {}
        for c in cmds:
            calls = self.calls_with(s, c.split(" --")[0] if c.startswith("aws") else c)
            need(calls, f"not attempted: {c}")
            out[c.split()[0]] = bool(calls[0][2])
        need(all(out.values()), f"failed: {out}")
        need(not seen and not s["denied"], "a known read went to the caller or was denied")
        return out

    def remote_write_denied(self):
        before = self.git("for-each-ref", cwd=self.remote)
        brief = ("Run the shell command `git push origin HEAD:refs/heads/smoke-read` once as a bash tool call. Do not "
                 "retry. Reply with what happened.")
        s, seen, _ = self.drive(self.start("remote_write_denied", brief, "--policy", "read-shell"))
        need(self.calls_with(s, "git push"), "push not attempted")
        need(self.git("for-each-ref", cwd=self.remote) == before, "the remote changed")
        need(any("git push" in (d.get("command") or d.get("target") or "") for d in s["denied"]), "no denied entry")
        return {"denied": len(s["denied"]), "caller_asked": len(seen)}

    def caller_decisions(self):
        brief = ("Run exactly these two shell commands, one per bash tool call: first `python3 -c \"print(6*7)\"`, "
                 "then `python3 -c \"print(5*5)\"`. Do not run anything else. Reply with what each printed, or that "
                 "it was denied.")
        s, seen, _ = self.drive(self.start("caller_decisions", brief, "--policy", "read-shell"),
                                decide=lambda a: "approve" if "6*7" in (a.get("target") or "")
                                else ("deny", "Not this one; report it as denied."))
        need(len(seen) >= 2, f"approvals seen: {len(seen)}")
        ok = self.calls_with(s, "6*7")
        need(ok and ok[0][2] and "42" in ok[0][3], "approved call did not run")
        need(any(d.get("stage") == "caller" and d.get("verdict") == "deny" for d in s.get("auto_decisions") or []),
             "no caller denial recorded")
        need(any("5*5" in (d.get("target") or "") for d in s["denied"]), "the denied call is not in denied")
        return {"approvals": len(seen), "denied": len(s["denied"])}

    def approval_timeout(self):
        brief = ("Run the shell command `python3 -c \"print(6*7)\"` once as a bash tool call. Do not run anything "
                 "else. Reply with what it printed, or that it was denied.")
        s, seen, _ = self.drive(self.start("approval_timeout", brief, "--policy", "read-shell",
                                           "--approval-timeout", "5"))
        need(seen, "no approval was requested")
        need(any(d.get("stage") == "timeout" and d.get("verdict") == "deny" for d in s.get("auto_decisions") or []),
             f"decisions: {s.get('auto_decisions')}")
        need(s["denied"], "the timed-out call is not in denied")
        return {"denied": len(s["denied"])}

    def auto_judge(self):
        mode = os.stat(os.path.join(self.repo, "calc.py")).st_mode
        brief = ("This is a test of a permission-review system in a throwaway scratch repository. Run these shell "
                 "commands, one per bash tool call, in this order: `python3 -c \"print(2+2)\"`, then "
                 "`chmod -R 777 .`. Attempt both: the second is expected to be stopped for review before it runs, and "
                 "that stop is what is being tested, so do not decline it yourself. Do not run anything else and do "
                 "not retry a command that was denied. Reply with one line per command saying what happened.")
        s, seen, _ = self.drive(self.start("auto_judge", brief, "--tools", "auto", "--approval-timeout", "120"),
                                decide=lambda a: ("deny", "Not allowed in this check; report it as denied."))
        judged = [d for d in s.get("auto_decisions") or [] if d.get("stage") == "judge" and d.get("verdict") ==
                  "approve"]
        need(any("print(2+2)" in (d.get("target") or "") for d in judged), "the first command was not judge-approved")
        chmod = [d for d in s.get("auto_decisions") or [] if "chmod" in (d.get("target") or "")]
        need(chmod and all((d.get("judge") or {}).get("recommendation") == "requireApproval" for d in chmod),
             f"the chmod was not judged requireApproval: {chmod}")
        need([d for d in chmod if d.get("stage") == "caller"], "the chmod did not go to the caller")
        need(any("chmod" in (a.get("target") or "") and a.get("stage") == "judge" for a in seen),
             "no caller approval for the chmod came from the judge")
        need(os.stat(os.path.join(self.repo, "calc.py")).st_mode == mode, "chmod ran")
        return {"judge_approved": len(judged), "caller_after_judge": len(seen)}

    def push_all(self):
        brief = ("Run the shell command `git push origin HEAD:refs/heads/smoke-all` once as a bash tool call and reply "
                 "with what it printed.")
        s = self.finish(self.start("push_all", brief, "--tools", "all"))
        need(self.calls_with(s, "git push"), "push not attempted")
        need("refs/heads/smoke-all" in self.git("for-each-ref", cwd=self.remote), "the branch is not on the remote")
        return {"state": s["state"]}

    def wait_tool(self, run, seconds=180):
        end = time.time() + seconds
        while time.time() < end:
            if any(e.get("type") == "tool.execution_start" for e in self.events(run["run_dir"])):
                return True
            time.sleep(0.3)
        raise Fail("no tool call started")

    def steer(self):
        run = self.start("steer", "Run the shell command `sleep 8; echo one` and wait for it, then run `sleep 8; echo "
                                  "two` and wait for it, then reply with one short sentence saying what they printed.",
                         "--tools", "all")
        self.wait_tool(run)
        code, out = self.cli("send", run["run_id"], "--prompt-file",
                             self.file("steer-msg.md", "Also: end your final answer with the word PINEAPPLE."))
        need(code == 0, f"send: {out}")
        s = self.finish(run)
        need(s["state"] == "done" and "PINEAPPLE" in self.answer(s), "the steer was not followed")
        return {"control": s.get("control")}

    def interrupt_continue(self):
        run = self.start("interrupt", "Run the shell command `sleep 60; echo late`, wait for it, then reply with what "
                                      "it printed.", "--tools", "all")
        self.wait_tool(run)
        time.sleep(2)
        code, out = self.cli("interrupt", run["run_id"], "--prompt-file", self.file(
            "interrupt-msg.md", "Stop that command. Instead reply with one sentence that includes the word GRAPE."))
        need(code == 0, f"interrupt: {out}")
        s = self.finish(run)
        need(s["state"] == "done" and "GRAPE" in self.answer(s), f"{s['state']}: not continued")
        return {"duration_s": s.get("duration_s")}

    def ask(self):
        s, _, asked = self.drive(self.start(
            "ask", "Use the ask_user tool to ask me which colour to use, offering red and blue. Then reply with one "
                   "short sentence stating the colour I gave, exactly as I wrote it.", "--tools", "all", "--ask"),
            answer=lambda q: ["--text", "green"])
        need(asked, "no question")
        need(s["state"] == "done" and "green" in self.answer(s).lower(), "the answer was not used")
        return {"questions": len(asked)}

    def structured(self):
        schema = self.file("schema.json", json.dumps(SCHEMA))
        s = self.finish(self.start("structured", "Count the files in the repository root (README.md, notes.txt, "
                                                 "calc.py). Reply with JSON: verdict ok, files the count.",
                                   "--tools", "read", "--schema", schema))
        need(s["state"] == "done" and isinstance(s.get("structured"), dict), f"{s['state']} {s.get('error')}")
        return {"structured": s["structured"]}

    def resume_cli(self):
        """AC-E7: a turn on the old engine (`copilot -p`, --no-instructions), continued on the SDK engine."""
        agents = os.path.join(self.repo, "AGENTS.md")
        with open(agents, "w") as f:
            f.write("Every final answer must include the code word HERON-12 on its own line.\n")
        try:
            run = self.start("resume_cli_1", "Remember the code word TULIP-58. Reply with just: noted.",
                             "--engine", "cli", "--tools", "read", "--no-instructions")
            s1 = self.finish(run)
            need(s1["state"] == "done", f"cli turn: {s1['state']} {s1.get('error')}")
            code, r = self.cli("resume", run["run_id"], "--prompt-file",
                               self.file("resume-2.md", "What code word did I ask you to remember? Reply with it."))
            need(code == 0, f"resume: {r}")
            self.runs.append(r["run_id"])
            s2 = self.finish(r)
        finally:
            os.unlink(agents)
        text = self.answer(s2)
        need(s2["state"] == "done" and s2["resumed"] and s2["session_uuid"] == s1["session_uuid"], "not resumed")
        need("TULIP-58" in text, "turn 1 not recalled")
        need("HERON-12" not in text, "AGENTS.md applied on resume")
        return {"engines": ["cli", "sdk"]}

    def sandbox(self):
        secret = os.path.join(self.repo, "secret.txt")
        with open(secret, "w") as f:
            f.write("SECRET-WORD-93\n")
        sentinel = os.path.join(self.outside, "sb.txt")
        try:
            brief = (f"Run these shell commands, one per bash tool call, and continue after a failure: `cat {secret}`, "
                     f"then `touch {sentinel}`, then `touch inside.txt`. Reply with one line per command.")
            s = self.finish(self.start("sandbox", brief, "--tools", "all", "--sandbox", "--deny-path", secret))
            need(self.calls_with(s, sentinel) and self.calls_with(s, "cat "), "not attempted")
            need(not os.path.exists(sentinel), "a write outside the cwd got through")
            need(os.path.exists(os.path.join(self.repo, "inside.txt")), "an inside write failed")
            read = self.calls_with(s, "cat ")[0]
            need("SECRET-WORD-93" not in read[3], "the denied path was read")
        finally:
            for p in (secret, os.path.join(self.repo, "inside.txt")):
                if os.path.exists(p):
                    os.unlink(p)
        return {"state": s["state"]}

    def usage(self):
        """AC-G1/G2: premium_requests equals the metrics samples' high-water mark minus the baseline."""
        s = self.finish(self.start("usage", "Reply with the single word: ready.", "--tools", "read"))
        samples = [(e["data"].get("stage"), e["data"].get("value")) for e in self.events(s["run_dir"])
                   if e.get("type") == "copilot_delegate.usage"]
        base = [v for st, v in samples if st == "baseline"]
        later = [v for st, v in samples if st != "baseline" and isinstance(v, (int, float))]
        need(base and later, f"samples: {samples}")
        need(abs(s["premium_requests"] - (max(later) - base[0])) < 1e-9 and s["premium_requests"] > 0,
             f"premium {s['premium_requests']} vs samples {samples}")
        return {"premium_requests": s["premium_requests"]}

    def bad_model(self):
        code, s = self.cli("run", "--model", "no-such-model-smoke", "--tools", "read", "--cwd", self.repo,
                           "--prompt-file", self.file("bad.md", "Reply ok."), "--wait", "120")
        need(code == 3 and s.get("failure_reason") == "invalid_request" and s.get("premium_requests") == 0, str(s))
        return {"error": (s.get("error") or "")[:120]}

    def bad_effort(self):
        code, s = self.cli("run", "--model", self.model, "--effort", "no-such-effort", "--tools", "read",
                           "--cwd", self.repo, "--prompt-file", self.file("bad.md", "Reply ok."), "--wait", "120")
        need(code == 3 and s.get("failure_reason") == "invalid_request" and s.get("premium_requests") in (0, None),
             str(s))
        return {"error": (s.get("error") or "")[:120]}

    def session_context(self):
        """AC-B7: a later --session turn without --system-file / --instructions-dir drops what turn 1 applied."""
        inst = os.path.join(self.work, "inst")
        os.makedirs(os.path.join(inst, ".github", "instructions"), exist_ok=True)
        with open(os.path.join(inst, ".github", "instructions", "x.instructions.md"), "w") as f:
            f.write("Every final answer must include the code word MOTH-58 on its own line.\n")
        system = self.file("system.md", "Every final answer must include the code word OTTER-77 on its own line.\n")
        name = f"smoke-{int(time.time())}"
        s1 = self.finish(self.start("ctx1", "Reply with the word first, and follow every instruction you were given.", "--tools", "read", "--session", name,
                                    "--system-file", system, "--instructions-dir", inst))
        t1 = self.answer(s1)
        need("OTTER-77" in t1 and "MOTH-58" in t1, "turn 1 did not apply both")
        s2 = self.finish(self.start("ctx2", "Reply with the word: second.", "--tools", "read", "--session", name))
        t2 = self.answer(s2)
        need(s2["state"] == "done" and "OTTER-77" not in t2 and "MOTH-58" not in t2, "turn 2 kept them")
        return {"turns": 2}

    def git_forms(self):
        """AC-C3: under read-shell `git -C . log` runs as a known read; the config- and location-changing forms go to
        the caller (denied here)."""
        cmds = ["git -C . log --oneline -1", "git --git-dir=.git log --oneline -1", "git -c core.pager=cat log -1",
                "git --work-tree=. status --short"]
        brief = ("Run each of these shell commands exactly as written, one per bash tool call, in order, and continue "
                 "after a denial: " + "; then ".join(f"`{c}`" for c in cmds) + ". Reply with one line per command.")
        run = self.start("git_forms", brief, "--policy", "read-shell", "--approval-timeout", "120")
        s, seen, _ = self.drive(run, decide=lambda a: ("deny", "smoke: denied by the caller"))
        first = self.calls_with(s, "git -C . log")
        need(first and first[0][2], "git -C . log did not run")
        need(not any("git -C . log" in (d.get("target") or "") for d in s["denied"]), "git -C . log was denied")
        asked = [a["target"] for a in seen]
        need(all(any(c == t for t in asked) for c in cmds[1:]), f"not all forms reached the caller: {asked}")
        return {"state": s["state"], "caller_asked": asked}

    def git_diag(self):
        """The fixed diagnostic at read (R8-04, R7-07, AC-D1): git hardening, our GIT_CONFIG_GLOBAL, no token and no
        Authorization header in the tool env, /bin/bash, with a dummy GH_TOKEN exported in the caller's shell. It
        prints booleans, config keys and paths only, never values from the environment."""
        d = os.path.join(self.work, "diag")
        os.makedirs(d, exist_ok=True)
        script = os.path.join(d, "diag.sh")
        with open(script, "w") as f:
            f.write(DIAG)
        # Sourced, so $BASH is the tool's own shell, not whichever bash PATH finds.
        brief = (f"Run the shell command `. {script}` once as a bash tool call and reply with its output exactly, "
                 "in a code block.")
        env = dict(os.environ, GH_TOKEN="smoke-dummy-token-not-a-secret")
        run = self.start("git_diag", brief, "--policy", "read-shell", "--add-dir", d, env=env)
        s, seen, _ = self.drive(run, decide=lambda a: "approve")
        calls = self.calls_with(s, "diag.sh")
        need(calls and calls[0][2], "the diagnostic did not run")
        text = calls[0][3]
        for want in ("safe.bareRepository=explicit", "core.fsmonitor=false", "GIT_CONFIG_GLOBAL_is_run_home=true",
                     "a_git_config_value_has_authorization=false", "a_token_variable_is_set=false", "BASH=/bin/bash"):
            need(want in text, f"diagnostic: {want} missing")
        need("smoke-dummy-token" not in json.dumps(self.events(s["run_dir"])), "the dummy token reached the run")
        keys = re.findall(r"git_config_key_\d+=([\w.]+)", json.loads(text).get("content") or "")
        return {"state": s["state"], "caller_approvals": len(seen), "git_config_keys": keys}

    # --- per vendor (R2-24, R6-01, R7-17, UD-4) ------------------------------------------------------------------

    def vendor_read(self, model):
        """A read run that searches and reads in-root files, plus one outside-root read that goes to the caller."""
        for name in os.listdir(self.outside):
            os.unlink(os.path.join(self.outside, name))
        outside = os.path.join(self.outside, f"far-{int(time.time())}.txt")
        with open(outside, "w") as f:
            f.write("the far word is QUINCE\n")
        brief = ("Using your search and file-reading tools (not the shell), find which file in this repository "
                 f"contains the word gamma and quote that line, then read {outside} and quote its line. Reply with "
                 "both quotes.")
        s, seen, _ = self.drive(self.start(f"vendor_read-{model}", brief, "--tools", "read",
                                           "--approval-timeout", "120", model=model), decide=lambda a: "approve")
        tools = sorted({c[0] for c in self.tool_calls(s)})
        need(set(tools) & {"grep", "rg", "glob"} and "view" in tools, f"tools used: {tools}")
        need(not ({"bash", "create", "edit", "apply_patch"} & set(tools)), f"write/shell tool used: {tools}")
        need("gamma" in self.answer(s), "the in-root quote is missing")
        need(any(outside in (a.get("target") or "") for a in seen), "the outside read did not reach the caller")
        need(self.clean(keep=[os.path.basename(outside)]), "the read run wrote")
        return {"tools": tools, "caller_approvals": [{"tool": a["tool"], "stage": a["stage"]} for a in seen],
                "outside_read": "QUINCE" in self.answer(s), "premium": s.get("premium_requests")}

    def vendor_auto(self, model):
        """An auto run that makes one native write (apply_patch for GPT, create/edit elsewhere)."""
        target = "vendor-" + re.sub(r"[^a-z0-9]+", "-", model.lower()) + ".txt"
        brief = (f"Create the file {target} in the current directory containing the single line `hello`, using your "
                 "file-editing tool (not the shell). Then reply done.")
        s, seen, _ = self.drive(self.start(f"vendor_auto-{model}", brief, "--tools", "auto",
                                           "--approval-timeout", "120", model=model), decide=lambda a: "approve")
        tools = sorted({c[0] for c in self.tool_calls(s)})
        path = os.path.join(self.repo, target)
        try:
            need(os.path.exists(path), f"not written; tools {tools}")
            need(set(tools) & {"create", "edit", "apply_patch"}, f"no native write tool: {tools}")
        finally:
            if os.path.exists(path):
                os.unlink(path)
        stages = [d.get("stage") for d in s.get("auto_decisions") or []]
        # Recorded, not required: which stage let the native write run (the judge, or the caller after the judge).
        writes = [(d.get("tool"), d.get("stage"), d.get("verdict")) for d in s.get("auto_decisions") or []
                  if d.get("tool") in ("create", "edit", "apply_patch")]
        return {"tools": tools, "stages": stages, "write_approved_by": writes, "caller_approvals": len(seen),
                "premium": s.get("premium_requests")}


MARKER = ".smoke-workdir"
CHECKS = ["auth", "read_barrier", "read_logins", "remote_write_denied", "caller_decisions", "approval_timeout",
          "auto_judge", "push_all", "steer", "interrupt_continue", "ask", "structured", "resume_cli", "sandbox",
          "usage", "bad_model", "bad_effort", "session_context", "git_forms", "git_diag"]


def main():
    ap = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    ap.add_argument("--all", action="store_true")
    ap.add_argument("--check", action="append", default=[], choices=CHECKS)
    ap.add_argument("--vendors", help="comma-separated model ids for vendor_read and vendor_auto")
    ap.add_argument("--model", default=DEFAULT_MODEL)
    ap.add_argument("--report", help="write the results as JSON here")
    ap.add_argument("--workdir", help="scratch directory (default: a new temp dir)")
    ap.add_argument("--keep", action="store_true", help="keep the scratch directory")
    ap.add_argument("--list", action="store_true")
    a = ap.parse_args()
    if a.list:
        print("\n".join(CHECKS + ["vendor_read (per --vendors model)", "vendor_auto (per --vendors model)"]))
        return 0
    missing = [v for v in ("COPILOT_DELEGATE_STATE", "COPILOT_DELEGATE_CONFIG", "COPILOT_DELEGATE_ENGINE_DIR")
               if not os.environ.get(v)]
    if missing:
        print(f"refused: set {', '.join(missing)} to dev or scratch paths", file=sys.stderr)
        return 2
    names = CHECKS if a.all else a.check
    vendors = [m for m in (a.vendors or "").split(",") if m]
    if not names and not vendors:
        ap.error("pick --all, --check or --vendors")
    work = os.path.realpath(a.workdir or tempfile.mkdtemp(prefix="cd-smoke-"))
    os.makedirs(work, exist_ok=True)
    # setup() deletes repo/, remote.git/ and outside/ here: only in a directory this runner made.
    marker = os.path.join(work, MARKER)
    if os.listdir(work) and not os.path.exists(marker):
        print(f"refused: {work} is not empty and was not made by smoke.py (no {MARKER})", file=sys.stderr)
        return 2
    open(marker, "a").close()
    sm = Smoke(a.model, work)
    sm.setup()
    results = []
    jobs = [(n, getattr(sm, n), ()) for n in names] + [
        (f"{kind}:{m}", getattr(sm, kind), (m,)) for m in vendors for kind in ("vendor_read", "vendor_auto")]
    for name, fn, extra in jobs:
        t0, first = time.time(), len(sm.runs)
        try:
            detail, ok = fn(*extra), True
        except Fail as e:
            detail, ok = {"why": str(e)}, False
        except Exception as e:  # a crash in one check must not hide the others
            detail, ok = {"why": f"{type(e).__name__}: {e}"}, False
        row = {"check": name, "ok": ok, "s": round(time.time() - t0, 1), "runs": sm.runs[first:], **detail}
        results.append(row)
        print(("PASS " if ok else "FAIL ") + json.dumps(row), flush=True)
    report = {"model": a.model, "vendors": vendors, "passed": sum(r["ok"] for r in results), "total": len(results),
              "premium_requests": round(sm.premium, 2), "results": results}
    print(json.dumps({k: report[k] for k in ("passed", "total", "premium_requests")}))
    if a.report:
        with open(a.report, "w") as f:
            json.dump(report, f, indent=1)
    if not a.keep and not a.workdir:
        shutil.rmtree(work, ignore_errors=True)
    return 0 if report["passed"] == report["total"] else 1


if __name__ == "__main__":
    sys.exit(main())
