"""lib/policy.py: the permission lists (matching, precedence, validation), the hook and handler tables, the judge
mapping and pending approvals and questions."""
import asyncio
import glob
import json
import os
import re
import shutil
import tempfile
import unittest

import offline  # noqa: F401
import helpers  # noqa: F401  (puts lib/ on sys.path)

import policy as P


class Tree:
    def __init__(self):
        self.root = os.path.realpath(tempfile.mkdtemp(prefix="policy-"))
        self.cwd, self.outside, self.home = f"{self.root}/cwd", f"{self.root}/outside", f"{self.root}/home"
        for d in (self.cwd, self.outside, self.home):
            os.makedirs(d)


T = None


def setUpModule():
    global T
    T = Tree()


def tearDownModule():
    shutil.rmtree(T.root, ignore_errors=True)


def pol(level="read", permissions=None, **kw):
    return P.Policy(level, cwd=T.cwd, home=T.home, permissions=permissions, **kw)


LISTS = {"deny": ["rm -rf", "git push --force"], "ask": ["git push", "gh pr merge"],
         "allow": ["ls", "git status", "npm run test:*", "make *"]}


def shell(p, text):
    d = p.decide_shell(text)
    return d.verdict, d.list


class Matcher(unittest.TestCase):
    def test_leading_words(self):
        p = pol(permissions={"allow": ["git status"]})
        self.assertEqual(shell(p, "git status"), ("approve", "allow"))
        self.assertEqual(shell(p, "git status --short ."), ("approve", "allow"))
        self.assertEqual(shell(p, "git  status"), ("approve", "allow"))
        for text in ("git", "git statuses", "git log", "sudo git status", "/usr/bin/git status", "GIT status"):
            with self.subTest(text=text):
                self.assertEqual(shell(p, text), ("judge", None))

    def test_trailing_star(self):
        p = pol(permissions={"allow": ["npm run test:*", "make *"]})
        for text in ("npm run test:", "npm run test:unit", "npm run test:unit --watch", "make", "make lint"):
            with self.subTest(text=text):
                self.assertEqual(shell(p, text), ("approve", "allow"))
        for text in ("npm run test", "npm run build", "npm test:unit"):
            with self.subTest(text=text):
                self.assertEqual(shell(p, text), ("judge", None))

    def test_quoting(self):
        p = pol(permissions={"ask": ["git commit -m"], "allow": ["echo 'a b'", "grep"]})
        self.assertEqual(shell(p, 'echo "a b"'), ("approve", "allow"))
        self.assertEqual(shell(p, "echo a b"), ("judge", None))  # three words, not two
        self.assertEqual(shell(p, "echo 'a b c'"), ("judge", None))
        self.assertEqual(shell(p, "'git' \"commit\" -m x"), ("caller", "ask"))
        # operators inside quotes do not split
        self.assertEqual(shell(p, "grep 'a && git commit -m x' f"), ("approve", "allow"))
        self.assertEqual(shell(p, 'grep "a; git commit -m x" f'), ("approve", "allow"))
        self.assertEqual(shell(p, "grep a\\;git f"), ("approve", "allow"))

    def test_every_operator_and_newline_splits(self):
        p = pol(permissions={"ask": ["git push"], "allow": ["ls"]})
        for op in ("&&", "||", ";", "|", "&", "\n", " |& "):
            with self.subTest(op=op):
                self.assertEqual(P.split_line(f"ls{op}git push"), ([["ls"], ["git", "push"]], False))
                self.assertEqual(shell(p, f"ls{op}git push"), ("caller", "ask"))
                self.assertEqual(shell(p, f"ls{op}ls"), ("approve", "allow"))

    def test_redirections_do_not_split(self):
        self.assertEqual(P.split_line("ls 2>&1 >|f &>g | wc"), ([["ls", "2>&1", ">|f", "&>g"], ["wc"]], False))

    def test_line_continuation_joins(self):
        self.assertEqual(P.split_line("git \\\npush"), ([["git", "push"]], False))

    def test_unparseable_lines_match_nothing(self):
        p = pol(permissions=LISTS)
        for text in ("git push 'open", 'rm -rf "x', "ls \\"):
            with self.subTest(text=text):
                self.assertIsNone(P.split_line(text))
                d = p.decide_shell(text)
                self.assertEqual((d.verdict, d.stage), ("judge", "judge"))

    def test_no_expansion_and_no_looking_inside(self):
        p = pol(permissions=LISTS)
        for text in ("sh -c 'git push'", "eval git push", "$GIT push", "./push.sh", "env git push"):
            with self.subTest(text=text):
                self.assertEqual(shell(p, text), ("judge", None))

    def test_a_substitution_is_never_allowed(self):
        p = pol(permissions=LISTS)
        for text in ("ls $(rm -rf x)", "ls `id`", 'ls "$(id)"', "ls <(id)"):
            with self.subTest(text=text):
                self.assertEqual(shell(p, text), ("judge", None))
        self.assertEqual(shell(p, "git push origin $(git branch --show-current)"), ("caller", "ask"))
        self.assertEqual(shell(p, "ls '$(id)'"), ("approve", "allow"))

    def test_an_empty_line_goes_to_the_judge(self):
        self.assertEqual(shell(pol(permissions=LISTS), "  "), ("judge", None))


class Precedence(unittest.TestCase):
    def test_deny_then_ask_then_allow(self):
        p = pol(permissions=LISTS)
        cases = {"git push --force origin x": ("deny", "deny"), "git push origin x": ("caller", "ask"),
                 "ls && git push --force": ("deny", "deny"), "git push; rm -rf /": ("deny", "deny"),
                 "ls | gh pr merge 1": ("caller", "ask"), "ls; git status": ("approve", "allow"),
                 "ls; cat x": ("judge", None), "cat x": ("judge", None)}
        for text, want in cases.items():
            with self.subTest(text=text):
                self.assertEqual(shell(p, text), want)

    def test_an_entry_in_two_lists(self):
        p = pol(permissions={"deny": ["ls"], "ask": ["ls"], "allow": ["ls"]})
        self.assertEqual(shell(p, "ls"), ("deny", "deny"))
        p = pol(permissions={"ask": ["ls"], "allow": ["ls"]})
        self.assertEqual(shell(p, "ls"), ("caller", "ask"))

    def test_reasons_name_the_entry(self):
        p = pol(permissions=LISTS)
        self.assertEqual(p.decide_shell("git push").reason, "matches the ask entry 'git push'")
        self.assertEqual(p.decide_shell("ls; git status").reason, "matches the allow entries 'ls', 'git status'")
        self.assertEqual(p.decide_shell("ls").stage, "list")

    def test_empty_lists_send_everything_to_the_judge(self):
        p = pol("auto")
        for text in ("ls", "git push", "rm -rf /", "cat a.txt"):
            with self.subTest(text=text):
                self.assertEqual(shell(p, text), ("judge", None))

    def test_the_runs_own_control_commands_are_refused(self):
        p = pol("auto", permissions={"allow": ["copilot-delegate"]})
        for text in ("copilot-delegate decide r a1 approve", "/x/bin/copilot-delegate send r go",
                     "ls && /x/copilot_delegate.py decide r q1 answer y", "COPILOT-DELEGATE stop r"):
            with self.subTest(text=text):
                d = p.decide_shell(text)
                self.assertEqual((d.verdict, d.stage), ("deny", "fixed"))
        self.assertEqual(shell(p, "copilot-delegate status r"), ("approve", "allow"))
        # no wrapper scanning: what an interpreter or a shell runs is the judge's
        self.assertEqual(shell(pol("auto"), "python3 /x/copilot_delegate.py decide r a1 approve"), ("judge", None))


class Validation(unittest.TestCase):
    def test_valid(self):
        self.assertEqual(P.check_permissions({}), {"deny": [], "ask": [], "allow": []})
        self.assertEqual(P.check_permissions({"deny": ["grep ';'", "ls 2>&1"]})["deny"], ["grep ';'", "ls 2>&1"])
        self.assertEqual(pol(permissions=None).lists, {"deny": [], "ask": [], "allow": []})
        self.assertEqual(P.check_permissions({"ask": ["git push"]}), {"deny": [], "ask": ["git push"], "allow": []})
        self.assertEqual(P.check_permissions(LISTS), LISTS)

    def test_invalid(self):
        for value, text in ((None, "must be an object"), ([], "must be an object"), ("x", "must be an object"),
                            ({"allows": []}, "unknown key 'allows'"), ({"deny": "rm"}, "`permissions.deny` must be"),
                            ({"ask": [1]}, "not a non-empty string: 1"), ({"allow": [""]}, "non-empty string"),
                            ({"allow": ["  "]}, "non-empty string"), ({"allow": [None]}, "non-empty string"),
                            ({"deny": ["git 'push"]}, "does not split"),
                            ({"ask": ["git push && gh pr merge"]}, "must be one command"),
                            ({"deny": ["rm -rf /;"]}, "must be one command"), ({"deny": ["a | b"]}, "one command"),
                            ({"deny": ["a & b"]}, "one command"), ({"deny": ["sleep 1 &"]}, "one command"),
                            ({"deny": ["a || b"]}, "one command"), ({"deny": ["a\nb"]}, "one command"),
                            ({"allow": ["git \\\nstatus"]}, "one command"),
                            ({"allow": ["git status\n"]}, "one command"), ({"allow": ["\ngit status"]}, "one command")):
            with self.subTest(value=value):
                with self.assertRaises(ValueError) as e:
                    P.check_permissions(value)
                self.assertIn(text, str(e.exception))
        with self.assertRaises(ValueError):
            pol(permissions={"allow": "ls"})


def hook(p, tool, args=None, **extra):
    return p.pre_tool_use({"toolName": tool, "toolArgs": args or {}, **extra})


def verdict_of(out):
    return None if out is None else out["permissionDecision"]


class HookTable(unittest.TestCase):
    """Never `allow`: a call the lists approve runs through the handler too."""

    def test_unavailable_tools_are_denied(self):
        for level in P.LEVELS:
            with self.subTest(level=level):
                self.assertEqual(verdict_of(hook(pol(level), "skill")), "deny")
                self.assertEqual(verdict_of(hook(pol(level, subagents=False), "task")), "deny")
                self.assertEqual(verdict_of(hook(pol(level, subagents=False), "read_agent")), "deny")
                self.assertEqual(verdict_of(hook(pol(level, ask=False), "ask_user")), "deny")
                self.assertIsNone(hook(pol(level, ask=True), "ask_user"))

    def test_outside_the_read_set(self):
        self.assertEqual(verdict_of(hook(pol("read"), "create", {"path": "x"})), "deny")
        self.assertEqual(verdict_of(hook(pol("read"), "apply_patch", {"input": ""})), "deny")
        self.assertEqual(verdict_of(hook(pol("read"), "mcp_server_tool", {})), "deny")
        self.assertEqual(verdict_of(hook(pol("read"), "fetch_copilot_cli_documentation")), "deny")
        self.assertIsNone(hook(pol("read"), "read_bash", {}))

    def test_path_and_web_tools_go_to_the_judge(self):
        for level in P.LEVELS:
            for tool in (*P.PATH_TOOLS, "web_fetch", "web_search"):
                with self.subTest(level=level, tool=tool):
                    self.assertEqual(verdict_of(hook(pol(level), tool, {"path": "a.txt", "url": "https://e"})), "ask")

    def test_write_tools(self):
        for tool in P.WRITE_TOOLS:
            with self.subTest(tool=tool):
                self.assertEqual(verdict_of(hook(pol("read"), tool, {"path": "x"})), "deny")
                self.assertEqual(verdict_of(hook(pol("auto"), tool, {"path": "x"})), "ask")

    def test_bash_follows_the_lists(self):
        for level in P.LEVELS:
            p = pol(level, permissions=LISTS)
            with self.subTest(level=level):
                self.assertIsNone(hook(p, "bash", {"command": "ls"}))
                self.assertEqual(verdict_of(hook(p, "bash", {"command": "git push"})), "ask")
                self.assertEqual(verdict_of(hook(p, "bash", {"command": "rm -rf x"})), "deny")
                self.assertEqual(verdict_of(hook(p, "bash", {"command": "cat a.txt"})), "ask")

    def test_write_bash(self):
        p = pol("auto", permissions=LISTS)
        self.assertIsNone(hook(p, "write_bash", {"input": "ls"}))
        self.assertEqual(verdict_of(hook(p, "write_bash", {"input": "git push"})), "ask")
        self.assertEqual(verdict_of(hook(p, "write_bash", {"input": "y"})), "ask")
        self.assertEqual(verdict_of(hook(p, "write_bash", {"input": "copilot-delegate decide r a1 approve"})), "deny")
        # no single input: the lists can refuse or ask, never allow
        self.assertEqual(verdict_of(hook(p, "write_bash", {"input": "ls", "text": "ls -l"})), "ask")
        self.assertEqual(verdict_of(hook(p, "write_bash", {"input": "ls", "text": "rm -rf x"})), "deny")

    def test_pass_through(self):
        for level in P.LEVELS:
            p = pol(level, ask=True)
            for tool in ("read_bash", "stop_bash", "list_bash", "task", "read_agent", "write_agent", "list_agents",
                         "ask_user"):
                with self.subTest(level=level, tool=tool):
                    self.assertIsNone(hook(p, tool, {}))

    def test_anything_else_at_auto_asks(self):
        self.assertEqual(verdict_of(hook(pol("auto"), "fetch_copilot_cli_documentation")), "ask")

    def test_never_allow_and_exceptions_deny(self):
        p = pol("read", permissions=LISTS)
        outs = [hook(p, t, {"command": c, "path": "a.txt"}) for t in ("bash", "view", "skill", "x", "create")
                for c in ("ls", "git push", "python3")]
        self.assertFalse([o for o in outs if o and o["permissionDecision"] == "allow"])
        self.assertEqual(verdict_of(p.pre_tool_use(None)), "deny")
        self.assertEqual(verdict_of(p.pre_tool_use({"toolName": "bash", "toolArgs": "{not json"})), "deny")

        class Boom(P.Policy):
            def decide_shell(self, *a, **k):
                raise RuntimeError("boom")
        b = Boom("read", cwd=T.cwd, home=T.home)
        self.assertEqual(verdict_of(b.pre_tool_use({"toolName": "bash", "toolArgs": {"command": "ls"}})), "deny")
        self.assertEqual(asyncio.run(b.on_permission({"kind": "shell", "full_command_text": "ls"}))["kind"], "reject")
        self.assertEqual(asyncio.run(b.on_permission({"kind": "shell", "full_command_text": "ls",
                                                      "toolCallId": "t9"}))["kind"], "reject")
        self.assertEqual([d["tool_call_id"] for d in b.decisions], [None, "t9"])  # counted against its call

        class Broken:  # a request whose fields raise: still refused, with no id
            def __getattr__(self, name):
                raise RuntimeError(name)
        self.assertEqual(asyncio.run(b.on_permission(Broken()))["kind"], "reject")
        self.assertEqual(b.decisions[-1]["tool_call_id"], None)
        with open(P.__file__) as f:
            self.assertIsNone(re.search(r'permissionDecision"?\s*[:=]\s*"allow"', f.read()))

    def test_subagent_calls_use_the_same_lists(self):
        p = pol("read", permissions=LISTS)
        self.assertEqual(verdict_of(hook(p, "bash", {"command": "git push"}, agentId="sub1")), "ask")


def perm(p, req, inv=None):
    return asyncio.run(p.on_permission(req, inv))["kind"]


JUDGE_OK = {"assisted_approval_assessment": {"status": "completed", "recommendation": "approve", "rationale": "ok"}}


class HandlerTable(unittest.TestCase):
    """Caller rows resolve through a zero timeout, so they reject."""

    def p(self, level, **kw):
        return pol(level, approval_timeout=0, permissions=LISTS, **kw)

    def test_shell(self):
        for level in P.LEVELS:
            with self.subTest(level=level):
                self.assertEqual(perm(self.p(level), {"kind": "shell", "full_command_text": "ls"}), "approve-once")
                self.assertEqual(perm(self.p(level), {"kind": "shell", "full_command_text": "git push"}, JUDGE_OK),
                                 "reject")  # an ask entry: the caller, whatever the judge says
                self.assertEqual(perm(self.p(level), {"kind": "shell", "full_command_text": "rm -rf x"}, JUDGE_OK),
                                 "reject")
                self.assertEqual(perm(self.p(level), {"kind": "shell", "full_command_text": "python3 x"}, JUDGE_OK),
                                 "approve-once")
                self.assertEqual(perm(self.p(level), {"kind": "shell", "full_command_text": "python3 x"}), "reject")

    def test_hook_bash_and_write_bash(self):
        req = {"kind": "hook", "tool_name": "bash", "tool_args": {"command": "make lint"}}
        self.assertEqual(perm(self.p("auto"), req), "approve-once")
        req = {"kind": "hook", "tool_name": "bash", "tool_args": {"command": "cargo test"}}
        self.assertEqual(perm(self.p("auto"), req, JUDGE_OK), "approve-once")
        self.assertEqual(perm(self.p("auto"), req), "reject")
        wb = {"kind": "hook", "tool_name": "write_bash", "tool_args": {"input": "git push"}}
        self.assertEqual(perm(self.p("auto"), wb, JUDGE_OK), "reject")

    def test_hook_path_tools_and_others(self):
        view_in = {"kind": "hook", "tool_name": "view", "tool_args": {"path": "a.txt"}}
        other = {"kind": "hook", "tool_name": "fetch_copilot_cli_documentation", "tool_args": {}}
        for level in P.LEVELS:
            with self.subTest(level=level):
                self.assertEqual(perm(self.p(level), view_in, JUDGE_OK), "approve-once")
                self.assertEqual(perm(self.p(level), view_in), "reject")
        self.assertEqual(perm(self.p("read"), other, JUDGE_OK), "reject")
        self.assertEqual(perm(self.p("auto"), other, JUDGE_OK), "approve-once")

    def test_typed_kinds_go_to_the_judge(self):
        write = {"kind": "write", "file_name": "x.py", "diff": "+x", "intention": "edit"}
        read = {"kind": "read", "path": "a.txt"}
        url = {"kind": "url", "url": "https://example.com"}
        self.assertEqual(perm(self.p("read"), write, JUDGE_OK), "reject")
        self.assertEqual(perm(self.p("auto"), write, JUDGE_OK), "approve-once")
        for level in P.LEVELS:
            for req in (read, url):
                with self.subTest(level=level, kind=req["kind"]):
                    self.assertEqual(perm(self.p(level), req, JUDGE_OK), "approve-once")
                    self.assertEqual(perm(self.p(level), req), "reject")
        for kind in ("mcp", "memory", "custom-tool", "extension-management", "extension-launch",
                     "extension-env-access", "workflow"):
            with self.subTest(kind=kind):
                self.assertEqual(perm(self.p("read"), {"kind": kind}, JUDGE_OK), "reject")
                self.assertEqual(perm(self.p("auto"), {"kind": kind}, JUDGE_OK), "approve-once")

    def test_the_judge_off_sends_to_the_caller(self):
        p = self.p("auto")
        p.judge = False
        d = p.decide_permission({"kind": "shell", "full_command_text": "python3 x"}, JUDGE_OK)
        self.assertEqual((d.verdict, d.stage), ("caller", "judge"))
        self.assertEqual(p.decide_permission({"kind": "shell", "full_command_text": "ls"}).verdict, "approve")

    def test_write_targets(self):
        p = self.p("read")
        req = {"kind": "write", "file_name": "x.py",
               "file_edits": [{"before": {"path": "a.txt"}, "after": {"path": "../outside/y"}}]}
        cls, target, _ = p._classify(req)
        self.assertEqual(cls, "write-path")
        self.assertEqual(target.split("\n"), sorted([f"{T.cwd}/x.py", f"{T.cwd}/a.txt", f"{T.outside}/y"]))

    def test_unknown_kind_rejected(self):
        self.assertEqual(perm(self.p("auto"), {"kind": "brand-new"}, JUDGE_OK), "reject")


class JudgeMapping(unittest.TestCase):
    def test_statuses(self):
        cases = [({"status": "completed", "recommendation": "approve", "rationale": "r"}, "approve"),
                 ({"status": "completed", "recommendation": {"value": "approve"}}, "approve"),
                 ({"status": "completed", "recommendation": "requireApproval", "rationale": "r"}, "caller"),
                 ({"status": "excluded", "reason": "gate"}, "caller"),
                 ({"status": "not-run", "reason": "x"}, "caller"),
                 ({"status": "failed", "reason": "timeout", "message": "m"}, "caller"),
                 ({"status": "unavailable"}, "caller")]
        for a, want in cases:
            with self.subTest(a=a):
                v, judge = P.judge_verdict({"assisted_approval_assessment": a})
                self.assertEqual(v, want)
                self.assertEqual(judge["status"], a["status"])
        self.assertEqual(P.judge_verdict({}), ("caller", None))

    def test_enum_objects(self):
        class Enum:
            def __init__(self, v):
                self.value = v

        class A:
            status = Enum("completed")
            recommendation = Enum("approve")
            rationale = "fine"
        self.assertEqual(P.judge_verdict({"assisted_approval_assessment": A()})[0], "approve")

    def test_explanations_in_the_pending_record(self):
        p = pol("auto", approval_timeout=600)
        for a, text in (({"status": "completed", "recommendation": "requireApproval", "rationale": "risky"}, "risky"),
                        ({"status": "excluded", "reason": "policy gate"}, "policy gate"),
                        ({"status": "failed", "reason": "judge timeout", "message": "m"}, "judge timeout")):
            d = p.decide_permission({"kind": "shell", "full_command_text": "python3 x"},
                                    {"assisted_approval_assessment": a})
            self.assertEqual((d.verdict, d.reason), ("caller", text))
            self.assertEqual(d.judge["status"], a["status"])


class Clock:
    def __init__(self, t=1000.0):
        self.t = t

    def __call__(self):
        return self.t


class PendingQuestions(unittest.TestCase):
    def test_answer_by_text_choice_and_errors(self):
        c, events = Clock(), []
        qs = P.Questions(timeout=300, clock=c, on_event=lambda k, q: events.append((k, q.id)))
        with self.assertRaises(P.QuestionError) as e:
            qs.answer(text="x")
        self.assertEqual(e.exception.payload, {"error": "no question pending"})
        q1 = qs.add("Which?", ["red", "blue"])
        self.assertEqual(qs.pending(), {"id": "q1", "text": "Which?", "choices": ["red", "blue"],
                                        "allow_freeform": True, "deadline": 1300.0})
        for kw, error in (({"choice": 3}, "invalid choice"), ({"choice": 0}, "invalid choice"),
                          ({"choice": True}, "invalid choice"), ({"qid": "q9", "text": "x"}, "unknown question id")):
            with self.assertRaises(P.QuestionError) as e:
                qs.answer(**kw)
            self.assertEqual(e.exception.payload["error"], error)
        self.assertEqual(qs.answer(choice=2).answer, "blue")
        self.assertEqual((q1.was_freeform, q1.answered_by), (False, "caller"))
        with self.assertRaises(P.QuestionError) as e:
            qs.answer("q1", text="late")
        self.assertEqual(e.exception.payload["resolution"], "caller")
        q2 = qs.add("Free?", ["a"])
        self.assertEqual((qs.answer(text="green").answer, q2.was_freeform), ("green", True))  # V12: freeform accepted
        self.assertEqual(events, [("add", "q1"), ("resolve", "q1"), ("add", "q2"), ("resolve", "q2")])

    def test_timeout_then_later_questions_at_once(self):
        c = Clock()
        qs = P.Questions(timeout=10, clock=c)
        q1 = qs.add("A?")
        c.t += 11
        with self.assertRaises(P.QuestionError) as e:  # a late answer resolves it as a timeout and is refused
            qs.answer(text="late")
        self.assertEqual(e.exception.payload["resolution"], "timeout")
        self.assertEqual((q1.answer, q1.was_freeform, q1.answered_by), (P.FALLBACK_ANSWER, True, "timeout"))
        q2 = qs.add("B?")
        self.assertEqual((q2.answer, q2.answered_by), (P.FALLBACK_ANSWER, "auto"))
        self.assertEqual(len(qs.warnings), 1)

    def test_expire_and_the_question_limit(self):
        c = Clock()
        qs = P.Questions(timeout=10, clock=c)
        for i in range(P.MAX_QUESTIONS):
            qs.answer(qs.add(f"Q{i}").id, text="a")
        self.assertEqual(qs.add("Q6").answered_by, "auto")
        qs2 = P.Questions(timeout=10, clock=c)
        qs2.add("A?")
        c.t += 11
        self.assertEqual([q.answered_by for q in qs2.expire()], ["timeout"])

    def test_run_deadline_clamps_and_end(self):  # R3-16
        c = Clock(1000.0)
        qs = P.Questions(timeout=300, run_deadline=1300.0, clock=c)
        self.assertEqual(qs.add("A?").deadline, 1240.0)
        self.assertEqual(qs.generation, 0)
        self.assertEqual([(q.answered_by, q.resolution) for q in qs.end("stop")], [("timeout", "stop")])
        self.assertEqual(qs.generation, 1)  # a handler queued before the stop is answered at once
        self.assertIsNone(qs.pending())
        self.assertEqual(qs.warnings, [])

    def test_no_time_left_before_the_first_question(self):  # AC-B4
        qs = P.Questions(timeout=300, run_deadline=1050.0, clock=Clock(1000.0))
        q = qs.add("A?")
        self.assertEqual((q.answer, q.answered_by, q.resolution), (P.FALLBACK_ANSWER, "timeout", "clamped"))
        self.assertEqual(qs.warnings, ["question q1 was answered by the fallback with no caller answer (less than 60 s "
                                       "of the run were left); the model was told to decide itself"])


class PendingApprovals(unittest.TestCase):
    def test_answer_racing_timeout_and_stop_resolves_once(self):  # AC-C11
        import threading
        for _ in range(50):
            c, events = Clock(), []
            ap = P.Approvals(timeout=10, clock=c, on_event=lambda k, a: events.append(k))
            a = ap.add({})
            c.t += 10  # at the deadline: the answer, the expiry and the stop all try to resolve it
            gate = threading.Barrier(3)

            def go(f):
                gate.wait()
                try:
                    f()
                except P.ApprovalError:
                    pass
            threads = [threading.Thread(target=go, args=(f,)) for f in (
                lambda: ap.resolve("a1", "approve"), ap.expire, lambda: ap.end("stop", "run stopped"))]
            for t in threads:
                t.start()
            for t in threads:
                t.join()
            self.assertEqual(events.count("resolve"), 1)
            self.assertEqual(a.verdict, "deny")
            self.assertIn(a.resolution, ("timeout", "stop"))

    def test_events(self):
        events = []
        ap = P.Approvals(clock=Clock(), on_event=lambda k, a: events.append((k, a.id, a.resolution)))
        ap.add({})
        ap.resolve("a1", "deny")
        self.assertEqual(events, [("add", "a1", None), ("resolve", "a1", "caller")])

    def test_ids_resolution_and_late_answer(self):
        c, seen = Clock(), []
        ap = P.Approvals(timeout=600, run_deadline=None, clock=c, on_change=seen.append)
        a1, a2 = ap.add({"tool": "bash"}), ap.add({"tool": "bash"})
        self.assertEqual((a1.id, a2.id), ("a1", "a2"))
        self.assertEqual([x["id"] for x in ap.pending()], ["a1", "a2"])
        self.assertEqual(seen[-1][0]["deadline"], 1600.0)
        ap.resolve("a1", "approve")
        with self.assertRaises(P.ApprovalError) as e:
            ap.resolve("a1", "deny")
        self.assertEqual(e.exception.payload["resolution"], "caller")
        with self.assertRaises(P.ApprovalError):
            ap.resolve("a9", "approve")
        c.t = 1700.0  # past a2's wall-clock deadline: the answer resolves it as a timeout and is refused
        with self.assertRaises(P.ApprovalError) as e:
            ap.resolve("a2", "approve")
        self.assertEqual(e.exception.payload, {"error": "approval already resolved", "resolution": "timeout",
                                               "id": "a2"})
        self.assertEqual(a2.verdict, "deny")
        self.assertEqual(ap.pending(), [])

    def test_deadline_clamp_and_immediate_deny(self):  # R3-16
        c = Clock(1000.0)
        ap = P.Approvals(timeout=600, run_deadline=1300.0, clock=c)
        self.assertEqual(ap.add({}).deadline, 1240.0)
        c.t = 1250.0
        a = ap.add({})
        self.assertEqual((a.verdict, a.resolution), ("deny", "deadline"))

    def test_stop_denies_pending(self):
        ap = P.Approvals(clock=Clock())
        ap.add({})
        ap.add({})
        self.assertEqual(len(ap.end("stop", "run stopped")), 2)
        self.assertEqual(ap.pending(), [])

    def test_every_call_waits_its_own_timeout(self):  # UD-2
        c = Clock()
        ap = P.Approvals(timeout=10, clock=c)
        ap.add({})
        ap.add({})
        c.t += 11
        self.assertEqual(len(ap.expire()), 2)
        a3 = ap.add({})
        self.assertEqual(a3.deadline, c.t + 10)
        self.assertIsNone(a3.resolution)

    def test_handler_waits_for_the_caller(self):
        async def run():
            p = pol("read", approval_timeout=30)
            task = asyncio.create_task(p.on_permission({"kind": "shell", "full_command_text": "python3 x",
                                                        "tool_call_id": "t1"}))
            for _ in range(100):
                await asyncio.sleep(0.01)
                if p.approvals.pending():
                    break
            pend = p.approvals.pending()
            self.assertEqual(pend[0]["tool_call_id"], "t1")
            self.assertEqual(pend[0]["command"], "python3 x")
            self.assertEqual(pend[0]["stage"], "judge")
            p.approvals.resolve(pend[0]["id"], "approve")
            out = await task
            self.assertEqual(out, {"kind": "approve-once"})
            self.assertEqual(p.decisions[-1]["stage"], "caller")
            # the typed request that follows for the same call reuses the verdict (asked once)
            again = await p.on_permission({"kind": "shell", "full_command_text": "python3 x ", "tool_call_id": "t1"})
            self.assertEqual(again, {"kind": "approve-once"})
            self.assertEqual(len(p.decisions), 1)
        asyncio.run(run())

    def test_timeout_feedback(self):
        async def run():
            c = Clock()
            p = pol("read", approval_timeout=5, clock=c)
            task = asyncio.create_task(p.on_permission({"kind": "shell", "full_command_text": "python3 x"}))
            await asyncio.sleep(0.05)
            c.t += 6
            p.approvals.expire()
            out = await task
            self.assertEqual(out["kind"], "reject")
            self.assertIn("No approval from the caller within 5 s", out["feedback"])
            self.assertEqual(p.decisions[-1]["stage"], "timeout")
            self.assertEqual(len(p.denied), 1)
        asyncio.run(run())


class VerdictReuse(unittest.TestCase):
    def test_a_sandbox_bypass_is_rejected_at_read(self):
        pr = pol("read", permissions=LISTS)
        self.assertEqual(perm(pr, {"kind": "shell", "full_command_text": "ls", "tool_call_id": "t3"}),
                         "approve-once")
        self.assertEqual(perm(pr, {"kind": "shell", "full_command_text": "ls", "tool_call_id": "t3",
                                   "request_sandbox_bypass": True}), "reject")
        d = pr.decide_permission({"kind": "shell", "full_command_text": "ls", "request_sandbox_permissive": True})
        self.assertEqual((d.verdict, d.stage), ("deny", "fixed"))
        auto = pol("auto", permissions=LISTS)
        self.assertEqual(perm(auto, {"kind": "shell", "full_command_text": "ls", "request_sandbox_bypass": True}),
                         "approve-once")  # no sandbox at auto

    def test_same_id_class_and_target_only(self):
        p = pol("auto", approval_timeout=0)
        req = {"kind": "hook", "tool_name": "bash", "tool_args": {"command": "python3 x"}, "tool_call_id": "t1"}
        self.assertEqual(perm(p, req, JUDGE_OK), "approve-once")
        typed = {"kind": "shell", "full_command_text": "python3 x", "tool_call_id": "t1"}
        self.assertEqual(perm(p, typed), "approve-once")  # reused, no assessment needed
        other = {"kind": "shell", "full_command_text": "python3 y", "tool_call_id": "t1"}
        self.assertEqual(perm(p, other), "reject")  # another target: decided afresh, no assessment → caller
        write = {"kind": "write", "file_name": "x", "tool_call_id": "t1"}
        self.assertEqual(perm(p, write), "reject")
        no_id = {"kind": "shell", "full_command_text": "python3 x"}
        self.assertEqual(perm(p, no_id), "reject")

    def test_a_write_request_naming_its_file_twice_is_one_target(self):
        p = pol("auto", approval_timeout=0)
        req = {"kind": "hook", "tool_name": "create", "tool_args": {"path": "n.txt"}, "tool_call_id": "t1"}
        self.assertEqual(perm(p, req, JUDGE_OK), "approve-once")
        typed = {"kind": "write", "file_name": "n.txt", "tool_call_id": "t1",
                 "file_edits": [{"before": {"path": "n.txt"}, "after": {"path": "n.txt"}}]}
        self.assertEqual(perm(p, typed), "approve-once")  # reused: the same class and target, no assessment

    def test_reuse_keeps_the_list(self):
        p = pol("auto", permissions=LISTS)
        perm(p, {"kind": "hook", "tool_name": "bash", "tool_args": {"command": "ls"}, "tool_call_id": "t1"})
        d = p.decide_permission({"kind": "shell", "full_command_text": "ls", "tool_call_id": "t1"})
        self.assertEqual((d.verdict, d.stage, d.list, d.reused), ("approve", "list", "allow", True))

    def test_matching_requests_outstanding_together_ask_once(self):
        p = pol("read", approval_timeout=60)
        shell = {"kind": "shell", "full_command_text": "python3 x", "tool_call_id": "t1"}

        async def both():
            first = asyncio.ensure_future(p.on_permission(dict(shell)))
            second = asyncio.ensure_future(p.on_permission(dict(shell)))
            while not p.approvals.pending():
                await asyncio.sleep(0.01)
            await asyncio.sleep(0.05)  # the second request is waiting too
            self.assertEqual([a["id"] for a in p.approvals.pending()], ["a1"])
            p.approvals.resolve("a1", "approve")
            return await first, await second
        r1, r2 = asyncio.run(both())
        self.assertEqual((r1["kind"], r2["kind"]), ("approve-once", "approve-once"))
        self.assertEqual(len(p.approvals.items), 1)
        self.assertEqual([d["stage"] for d in p.decisions], ["caller"])

    def test_id_less_denials_stay_distinct(self):
        p = pol("read", approval_timeout=0)
        perm(p, {"kind": "shell", "full_command_text": "python3 x"})
        perm(p, {"kind": "shell", "full_command_text": "python3 x"})
        self.assertEqual(len(p.denied), 2)


class Mismatch(unittest.TestCase):
    def test_policy_mismatch_warning(self):
        p = pol("read", permissions=LISTS)
        hook(p, "bash", {"command": "ls"}, toolCallId="t1")
        p.decide_permission({"kind": "shell", "full_command_text": "rm -rf x", "tool_call_id": "t1"})
        self.assertTrue(any("policy_mismatch" in w for w in p.warnings))

    def test_caller_approved_shell_then_a_read(self):
        # One bash call, two requests: the caller approves the shell, the judge the read of its script.
        holder = []
        p = pol("read", on_approval=lambda k, a: k == "add" and holder[0].approvals.resolve(a.id, "approve"))
        holder.append(p)
        self.assertEqual(verdict_of(hook(p, "bash", {"command": "python3 s.py"}, toolCallId="t1")), "ask")
        shell = {"kind": "hook", "tool_name": "bash", "tool_args": {"command": "python3 s.py"}, "tool_call_id": "t1"}
        self.assertEqual(perm(p, shell), "approve-once")
        read = {"kind": "read", "path": os.path.join(T.cwd, "s.py"), "tool_call_id": "t1"}
        self.assertEqual(perm(p, read, JUDGE_OK), "approve-once")
        self.assertFalse([w for w in p.warnings if "policy_mismatch" in w], p.warnings)
        # The read's verdict did not replace the shell's: a later shell request for the call reuses it.
        holder[0] = None
        self.assertEqual(perm(p, dict(shell, kind="shell", full_command_text="python3 s.py")), "approve-once")
        self.assertEqual(len(p.approvals.items), 1)


class DecisionLog(unittest.TestCase):
    def test_records(self):
        recs = []
        p = pol("read", approval_timeout=0, on_decision=recs.append, permissions=LISTS)
        hook(p, "bash", {"command": "git push"}, toolCallId="t1")
        hook(p, "bash", {"command": "ls"}, toolCallId="t2")
        hook(p, "bash", {"command": "rm -rf x"}, toolCallId="t3")
        perm(p, {"kind": "shell", "full_command_text": "python3 x", "tool_call_id": "t4"})
        perm(p, {"kind": "shell", "full_command_text": "cat x", "tool_call_id": "t5"}, JUDGE_OK)
        self.assertEqual([(r["tool_call_id"], r["stage"], r["list"], r["verdict"]) for r in recs],
                         [("t2", "list", "allow", "approve"), ("t3", "list", "deny", "deny"),
                          ("t4", "timeout", None, "deny"), ("t5", "judge", None, "approve")])
        self.assertEqual([d["tool_call_id"] for d in p.denied], ["t3", "t4"])
        self.assertEqual(set(recs[0]), {"tool_call_id", "tool", "target", "stage", "list", "verdict", "reason",
                                        "judge", "agent_id"})

    def test_an_ask_entry_is_pending_with_its_list(self):
        p = pol("auto", approval_timeout=30, permissions=LISTS)

        async def run():
            task = asyncio.create_task(p.on_permission({"kind": "shell", "full_command_text": "git push",
                                                        "tool_call_id": "t1"}, JUDGE_OK))
            while not p.approvals.pending():
                await asyncio.sleep(0.01)
            pend = p.approvals.pending()[0]
            self.assertEqual((pend["stage"], pend["list"], pend["judge"]), ("list", "ask", None))
            p.approvals.resolve(pend["id"], "deny")
            return await task
        self.assertEqual(asyncio.run(run())["kind"], "reject")
        self.assertEqual((p.decisions[-1]["stage"], p.decisions[-1]["list"]), ("caller", "ask"))

    def test_a_refusal_is_final_for_its_call(self):
        # two requests of one call: the shell waits for the caller while a write is refused at read
        recs = []
        p = pol("read", approval_timeout=30, on_decision=recs.append)

        async def run():
            shell = asyncio.create_task(p.on_permission({"kind": "shell", "full_command_text": "python3 s.py",
                                                         "tool_call_id": "t1"}))
            while not p.approvals.pending():
                await asyncio.sleep(0.01)
            write = await p.on_permission({"kind": "write", "file_name": "out.txt", "tool_call_id": "t1"})
            p.approvals.resolve("a1", "approve")
            return write, await shell
        write, shell = asyncio.run(run())
        self.assertEqual((write["kind"], shell["kind"]), ("reject", "approve-once"))
        self.assertEqual([(r["stage"], r["verdict"]) for r in p.decisions], [("fixed", "deny")])
        self.assertEqual([(r["stage"], r["verdict"]) for r in recs], [("fixed", "deny")])
        self.assertEqual(len(p.denied), 1)

    def test_one_record_per_call(self):
        recs = []
        p = pol("read", permissions=LISTS, on_decision=recs.append)
        self.assertIsNone(hook(p, "bash", {"command": "ls"}, toolCallId="t1"))
        bypass = {"kind": "shell", "full_command_text": "ls", "tool_call_id": "t1", "request_sandbox_bypass": True}
        self.assertEqual(perm(p, bypass), "reject")
        self.assertEqual([(r["stage"], r["verdict"]) for r in p.decisions], [("fixed", "deny")])
        # a second approval of the same call (its shell, then a read) adds nothing
        self.assertIsNone(hook(p, "bash", {"command": "git status"}, toolCallId="t2"))
        perm(p, {"kind": "read", "path": "a.txt", "tool_call_id": "t2"}, JUDGE_OK)
        self.assertEqual([(r["tool_call_id"], r["stage"]) for r in p.decisions], [("t1", "fixed"), ("t2", "list")])


class WebFetchReuse(unittest.TestCase):
    def test_the_typed_url_request_reuses_the_hooks_verdict(self):
        holder = []
        p = pol("read", approval_timeout=30,
                on_approval=lambda k, a: k == "add" and holder[0].approvals.resolve(a.id, "approve"))
        holder.append(p)
        args = {"url": "https://example.com"}
        self.assertEqual(verdict_of(hook(p, "web_fetch", args, toolCallId="t1")), "ask")
        self.assertEqual(perm(p, {"kind": "hook", "tool_name": "web_fetch", "tool_args": args, "tool_call_id": "t1"}),
                         "approve-once")
        self.assertEqual(perm(p, {"kind": "url", "url": "https://example.com", "tool_call_id": "t1"}), "approve-once")
        self.assertEqual(list(p.approvals.items), ["a1"])  # no second prompt
        self.assertEqual(perm(p, {"kind": "url", "url": "https://other.example", "tool_call_id": "t1"}),
                         "approve-once")  # another url is asked afresh
        self.assertEqual(list(p.approvals.items), ["a1", "a2"])


class CallerDetail(unittest.TestCase):
    def test_long_tool_arguments_are_capped(self):
        text = "x" * 20000
        d = P._detail({"kind": "hook", "tool_name": "create", "tool_args": {"path": "n.py", "file_text": text,
                                                                            "list": [text]}})
        shown = d["tool_args"]
        self.assertEqual(shown["path"], "n.py")
        self.assertEqual(shown["file_text"], "x" * P.DETAIL_CAP + "… [truncated: 20000 characters]")
        self.assertEqual(shown["list"], [shown["file_text"]])
        self.assertEqual(P._detail({"tool_args": "*** Begin Patch"})["tool_args"], "*** Begin Patch")


class LevelTools(unittest.TestCase):
    def test_read_sets(self):
        self.assertEqual(P.READ_TOOLS, ("view", "grep", "rg", "glob", "web_fetch", "web_search"))
        self.assertEqual(pol("read", subagents=False, ask=False).level_tools(), [*P.READ_TOOLS, *P.SHELL_TOOLS])
        tools = pol("read", subagents=True, ask=True).level_tools()
        self.assertTrue(set(P.SHELL_TOOLS) <= set(tools) and set(P.AGENT_TOOLS) <= set(tools))
        self.assertIn("ask_user", tools)
        self.assertFalse(set(P.WRITE_TOOLS) & set(tools))
        with self.assertRaises(ValueError):
            pol("edit")


FIXTURES = os.path.join(os.path.dirname(__file__), "fixtures", "sdk")


class VendorToolShapes(unittest.TestCase):
    """Argument shapes from the SDK fixtures, plus GPT's apply_patch, rg and a create call."""

    def events(self):
        for path in sorted(glob.glob(os.path.join(FIXTURES, "*.jsonl"))):
            with open(path) as f:
                for line in f:
                    try:
                        e = json.loads(line)
                    except ValueError:
                        continue
                    if e.get("type") == "tool.execution_start":
                        yield e["data"]

    def test_every_recorded_call_is_decided(self):
        seen = set()
        for d in self.events():
            tool, args = d["toolName"], d.get("arguments") or {}
            seen.add(tool)
            for level in P.LEVELS:
                out = pol(level, ask=True).pre_tool_use({"toolName": tool, "toolArgs": args})
                self.assertIn(verdict_of(out), (None, "deny", "ask"))
            if tool in P.PATH_TOOLS:
                self.assertTrue(P._target_text(tool, args) or not (args.get("path") or args.get("paths")))
        self.assertTrue({"view", "grep", "bash"} <= seen)

    def test_write_shapes(self):
        p = pol("auto")
        patch = "*** Begin Patch\n*** Update File: src.py\n@@\n-a\n+b\n*** Add File: new.py\n+x\n*** End Patch\n"
        cls, target, _ = p._classify({"kind": "hook", "tool_name": "apply_patch", "tool_args": {"input": patch}})
        self.assertEqual((cls, target), ("write-path", "\n".join(sorted([f"{T.cwd}/new.py", f"{T.cwd}/src.py"]))))
        cls, target, _ = p._classify({"kind": "hook", "tool_name": "create",
                                      "tool_args": {"path": "n.py", "file_text": "x"}})
        self.assertEqual((cls, target), ("write-path", f"{T.cwd}/n.py"))
        cls, target, _ = p._classify({"kind": "hook", "tool_name": "rg", "tool_args": {"pattern": "x",
                                                                                       "paths": ["sub", "a"]}})
        self.assertEqual((cls, target), ("read-path", f"{T.cwd}/a\n{T.cwd}/sub"))

    def test_apply_patch_with_raw_patch_text(self):
        # GPT's apply_patch sends the patch as raw text, not JSON. It must not trip the hook's fail-closed path; its
        # files are the target.
        patch = "*** Begin Patch\n*** Add File: new.py\n+x\n*** End Patch\n"
        self.assertEqual(verdict_of(hook(pol("auto"), "apply_patch", patch)), "ask")
        self.assertEqual(hook(pol("read"), "apply_patch", patch)["permissionDecisionReason"],
                         "apply_patch is not offered at the read level")
        cls, target, _ = pol("auto")._classify({"kind": "hook", "tool_name": "apply_patch", "tool_args": patch})
        self.assertEqual((cls, target), ("write-path", f"{T.cwd}/new.py"))
        self.assertEqual(P._target_text("apply_patch", P._tool_args("apply_patch", patch)), "new.py")
        # Any other tool's non-JSON text still fails closed in the hook.
        self.assertEqual(hook(pol("auto"), "bash", "not json")["permissionDecisionReason"],
                         "policy error: JSONDecodeError")


if __name__ == "__main__":
    unittest.main()
