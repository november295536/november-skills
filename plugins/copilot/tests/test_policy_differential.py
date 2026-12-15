"""Phase 3 differential test (plan §5 phase 3 exit, AC-C5, R4-01, R5-06): every command the parser calls decidable
runs in /bin/bash exactly as parsed.

Each command runs in a fresh copy of a small tree, under /bin/bash (3.2 on macOS, the shell build_env pins with
COPILOT_BASH_PATH). PATH holds only a directory of logging stubs, and absolute fixture paths are rewritten into it, so
no real program runs. The builtins echo, printf, test, [, pwd, type, command, true, false, exec and builtin are
shadowed by logging functions; cd stays the real builtin. Every stub and function logs its argv, its physical cwd
(`pwd -P`) and its stdin, then writes one marker line to stdout and one to stderr and exits with DIFF_EXIT. Each
command runs twice, with DIFF_EXIT 0 and 1, so `&&`/`||` short-circuiting is checked both ways.

A small model executes the parser's segments (separators, redirections in order, cd) and predicts which segments
run, with which argv, cwd and stdin, which files appear with which marker lines, and what reaches stdout and
stderr. The physical cwd of every segment for which the parser claims a tracked base must equal realpath(base).
Any difference is a mismatch; the test requires zero. Commands the harness cannot run safely are counted as
excluded (closed fds, pushd/popd, cd forms other than `cd P`, other bash builtins, targets outside the tree)."""
import collections
import concurrent.futures
import os
import random
import shutil
import subprocess
import tempfile
import threading
import unittest

import offline  # noqa: F401
import helpers  # noqa: F401

import policy as P

BASH = "/bin/bash"
FUNCS = ("echo", "printf", "test", "[", "pwd", "type", "command", "true", "false", "exec", "builtin")
# Bash builtins and keywords a stub cannot stand in for.
OTHER_BUILTINS = frozenset("""alias bg bind break caller cd compgen complete continue declare dirs disown enable eval
exit export fc fg getopts hash help history jobs kill let local logout popd pushd read readonly return set shift shopt
source suspend time times trap typeset ulimit umask unalias unset wait : .""".split()) - {"cd"}
CORPUS = int(os.environ.get("DIFF_CORPUS", "900"))
SEED = int(os.environ.get("DIFF_SEED", "20261209"))
# The two runs of a command (exit 0 and 1) run concurrently and share the stub directory: one must not run a stub the
# other has created but not yet written and made executable.
STUBS_LOCK = threading.Lock()

STUB = r"""#!/bin/bash
trap '' PIPE
__f=$(/usr/bin/mktemp "$DIFF_LOG/r.XXXXXX")
printf 'N\0%s\0' "$0" > "$__f"
if (( $# )); then printf 'A\0%s\0' "$@" >> "$__f"; fi
printf 'C\0%s\0' "$(/bin/pwd -P)" >> "$__f"
/bin/cat > "$__f.in" 2>/dev/null
/usr/bin/printf 'out:%s\n' "${__f##*/}" 2>/dev/null
/usr/bin/printf 'err:%s\n' "${__f##*/}" >&2
exit $DIFF_EXIT
"""
# SIGPIPE is ignored and the external printf's EPIPE message dropped, so a writer whose reader exits early still
# logs its stderr marker; a marker lost in an unread pipe is never compared.
PRELUDE = r"""trap '' PIPE
__log() {
  local __n="$1"; shift
  local __f; __f=$(/usr/bin/mktemp "$DIFF_LOG/r.XXXXXX")
  /usr/bin/printf 'N\0%s\0' "$__n" > "$__f"
  if (( $# )); then /usr/bin/printf 'A\0%s\0' "$@" >> "$__f"; fi
  /usr/bin/printf 'C\0%s\0' "$(/bin/pwd -P)" >> "$__f"
  /bin/cat > "$__f.in" 2>/dev/null
  /usr/bin/printf 'out:%s\n' "${__f##*/}" 2>/dev/null
  /usr/bin/printf 'err:%s\n' "${__f##*/}" >&2
  return $DIFF_EXIT
}
""" + "".join(f'{f}() {{ __log "{f}" "$@"; }}\n' for f in FUNCS)

IN_FILES = {"i1": "IN:i1\n", "i2": "IN:i2\n", "i3": "IN:i3\n", "i4": "IN:i4\n", "sub/i5": "IN:i5\n",
            "in_root_rel": "IN:rel\n", "a.txt": "IN:a\n", "x": "IN:x\n", "sub/x": "IN:subx\n", "real/x": "IN:realx\n",
            "README": "IN:readme\n"}
# Existing output targets, so truncation and appending are visible.
PRE_FILES = {"w1": "PRE:w1\n", "w2": "PRE:w2\n", "sub/w3": "PRE:w3\n"}
# A sibling of the work dir with its own in_root_rel, so a stdin resolved against `git -C` would read another marker.
OTHER_FILES = {"in_root_rel": "IN:other\n"}
HOME_FILES = {"i6": "IN:i6\n", ".aws/credentials": "IN:cred\n"}


def build_template(root):
    work, home = os.path.join(root, "work"), os.path.join(root, "home")
    for d in ("sub/deeper", "real/dir", "a/b", "~", "d1", "d2"):
        os.makedirs(os.path.join(work, d))
    os.makedirs(os.path.join(home, ".aws"))
    for rel, text in {**IN_FILES, **PRE_FILES}.items():
        with open(os.path.join(work, rel), "w") as f:
            f.write(text)
    for rel, text in HOME_FILES.items():
        with open(os.path.join(home, rel), "w") as f:
            f.write(text)
    os.makedirs(os.path.join(root, "other"))
    for rel, text in OTHER_FILES.items():
        with open(os.path.join(root, "other", rel), "w") as f:
            f.write(text)
    os.symlink("real/dir", os.path.join(work, "link"))
    for rel in ("cat", "sub/cat"):
        write_stub(os.path.join(work, rel))


def write_stub(path):
    with open(path, "w") as f:
        f.write(STUB)
    os.chmod(path, 0o755)


def snapshot(*dirs):
    out = {}
    for top in dirs:
        for d, subdirs, files in os.walk(top):
            for name in files + [s for s in subdirs if os.path.islink(os.path.join(d, s))]:
                p = os.path.join(d, name)
                if os.path.islink(p):
                    out[p] = ("link", os.readlink(p))
                else:
                    with open(p, "rb") as f:
                        out[p] = ("file", f.read().decode("utf-8", "replace"))
    return out


def read_records(logdir):
    recs = {}
    for name in sorted(os.listdir(logdir)):
        if name.endswith(".in"):
            continue
        with open(os.path.join(logdir, name), "rb") as f:
            fields = f.read().split(b"\0")
        n, args, cwd = None, [], None
        for k in range(0, len(fields) - 1, 2):
            tag, val = fields[k].decode(), fields[k + 1].decode("utf-8", "surrogateescape")
            if tag == "N":
                n = val
            elif tag == "A":
                args.append(val)
            elif tag == "C":
                cwd = val
        with open(os.path.join(logdir, name + ".in"), "rb") as f:
            stdin = f.read().decode("utf-8", "replace")
        recs[name] = {"n": n, "args": args, "cwd": cwd, "stdin": stdin}
    return recs


class Exec:
    def __init__(self, seg, name, args, cwd, fds):
        self.seg, self.name, self.args, self.cwd, self.fds = seg, name, args, cwd, fds


class Model:
    """Executes the parser's view of a command the way bash 3.2 would."""

    def __init__(self, parse, exit_code, work, home, stubs):
        self.p, self.exit, self.work, self.home, self.stubs = parse, exit_code, work, home, stubs
        self.execs, self.created = [], set()
        self.events = collections.defaultdict(list)  # file -> "T" (truncate) or (exec, "out"|"err") in run order
        self.concurrent = any(s.sep in ("|", "&") for s in parse.segments)
        self.overlap = False  # one file opened twice in a segment: writes may overwrite each other
        self.pipes = 0

    def exists(self, path):
        return os.path.exists(path) or os.path.realpath(path) in self.created

    def run(self):
        state = {"pwd": self.work}
        item = []
        for seg in self.p.segments:
            item.append(seg)
            if seg.sep in (";", "&", "\n", None):
                self.andor(item, dict(state) if seg.sep == "&" else state, seg.sep == "&")
                item = []

    def andor(self, segs, state, background):
        status, pipeline, op = 0, [], None
        groups = []
        for seg in segs:
            pipeline.append(seg)
            if seg.sep != "|":
                groups.append((op, pipeline))
                op, pipeline = seg.sep, []
        for op, pl in groups:
            if (op == "&&" and status != 0) or (op == "||" and status == 0):
                continue
            status = self.pipeline(pl, state, background)

    def pipeline(self, segs, state, background):
        if len(segs) == 1:
            return self.segment(segs[0], state, False, ("NULL",) if background else ("ORIG",), ("OUT",))
        status = 0
        for k, seg in enumerate(segs):
            fd0 = ("PIPE", self.pipes + k - 1) if k else (("NULL",) if background else ("ORIG",))
            fd1 = ("PIPE", self.pipes + k) if k < len(segs) - 1 else ("OUT",)
            status = self.segment(seg, dict(state), True, fd0, fd1)
        self.pipes += len(segs)
        return status

    def resolve(self, path, cwd):
        return path if os.path.isabs(path) else os.path.join(cwd, path)

    def segment(self, seg, state, subshell, fd0, fd1):
        cwd = os.path.realpath(state["pwd"])
        # redirection targets resolve against the policy's base, so a wrong base shows as a wrong file
        # (with an untracked cd the policy uses no base: the command goes to the caller or the judge)
        rbase = seg.base if seg.base is not None and not cd_untracked(self.p) else cwd
        fds = {0: fd0, 1: fd1, 2: ("ERR",)}
        opened = set()
        for r in seg.redirs:
            if r.kind in ("r", "rw"):
                path = self.resolve(r.target, rbase)
                if path == "/dev/null":
                    fds[r.fd] = ("NULL",)
                    continue
                if r.kind == "r" and not (os.path.isfile(path) or self.exists(path)):
                    return 1
                if r.kind == "rw" and not self.exists(path):
                    if not os.path.isdir(os.path.dirname(path)):
                        return 1
                    self.created.add(os.path.realpath(path))
                    fds[r.fd] = ("FILE", os.path.realpath(path))
                    continue
                real = os.path.realpath(path)
                fds[r.fd] = ("IN", real, len(self.events[real])) if real in self.events else ("IN", real)
            elif r.kind in ("w", "a", "both"):
                path = self.resolve(r.target, rbase)
                if path == "/dev/null":
                    target = ("NULL",)
                else:
                    if not os.path.isdir(os.path.dirname(path)) or os.path.isdir(path):
                        return 1
                    real = os.path.realpath(path)
                    if not self.exists(real):
                        self.created.add(real)
                    if real in opened:
                        self.overlap = True
                    opened.add(real)
                    self.events[real].append("T" if r.kind != "a" else "A")
                    target = ("FILE", real)
                if r.kind == "both":
                    fds[1] = fds[2] = target
                else:
                    fds[r.fd] = target
            elif r.kind == "dup":
                src = int(r.target)
                if src not in fds:
                    return 1
                fds[r.fd] = fds[src]
            elif r.kind == "here":
                fds[r.fd] = ("HERE", r.target + "\n")
        a0 = seg.argv[0]
        if a0 == "cd":
            target = seg.argv[1] if len(seg.argv) > 1 else self.home
            logical = os.path.normpath(self.resolve(target, state["pwd"]))
            if not os.path.isdir(logical):
                return 1
            if not subshell:
                state["pwd"] = logical
            return 0
        if "/" in a0:
            path = self.resolve(a0, cwd)
            if not (os.path.isfile(path) and os.access(path, os.X_OK)):
                return 127
            name = a0
        elif a0 in FUNCS:
            name = a0
        elif os.path.exists(os.path.join(self.stubs, a0)):
            name = os.path.join(self.stubs, a0)
        else:
            return 127
        # stdin is read when the program runs, after every redirection of its segment
        for fd, t in fds.items():
            if t[0] == "IN" and t[1] in self.events:
                fds[fd] = ("IN", t[1], len(self.events[t[1]]))
        e = Exec(seg, name, seg.argv[1:], cwd, dict(fds))
        self.execs.append(e)
        for fd, tag in ((1, "out"), (2, "err")):
            if fds[fd][0] == "FILE":
                self.events[fds[fd][1]].append((e, tag))
        return self.exit


CD_NAMES = frozenset(["cd", "pushd", "popd"])


def cd_untracked(p):
    return any(s.name in CD_NAMES and not s.tracked_cd for s in p.segments)


def excluded(p, tree, stubs, work, home):
    """Why the harness cannot run this decidable command safely, or None. Every path the shell may touch must stay in
    the temp tree, against every cwd a cd may have left (and the parser's base), logically and physically."""
    def inside(path, roots=(tree,)):
        return all(any(q == r or q.startswith(r + "/") for r in roots)
                   for q in (os.path.normpath(path), os.path.realpath(path)))

    cwds = {work}
    for seg in p.segments:
        a0 = seg.argv[0]
        if a0 == "cd":
            target = seg.argv[1] if len(seg.argv) > 1 else home
            cwds |= {os.path.normpath(os.path.join(c, target)) for c in cwds}
            if not all(inside(c) for c in cwds):
                return "cd outside the tree"
        if not a0 or a0 in ("..", ".") or a0 in OTHER_BUILTINS - {"pushd", "popd"}:
            return "other bash builtin"
        if a0 in ("pushd", "popd"):
            return "pushd/popd"
        if a0 == "cd" and (len(seg.argv) > 2 or (len(seg.argv) == 2 and (seg.argv[1].startswith("-")
                                                                          or not seg.argv[1]))):
            return "cd form other than cd P"
        if seg.name == "cd" and a0 != "cd":
            return "qualified cd"
        bases = cwds | ({seg.base} if seg.base else set())
        if "/" in a0 and not all(inside(os.path.join(b, a0), (tree, stubs)) for b in bases):
            return "argv[0] outside the tree"
        for r in seg.redirs:
            if r.kind == "close" or (r.kind == "dup" and int(r.target) > 2):
                return "fd close or dup of an fd above 2"
            if r.kind not in ("dup", "here") and r.target != "/dev/null" and \
                    not all(inside(os.path.join(b, r.target)) for b in bases):
                return "redirection outside the tree"
            if r.fd > 9:
                return "fd above 9"
            if r.kind == "rw" and r.fd != 0:
                return "<> on an fd other than 0"
    return None


def run_one(command, exit_code, template, stubs, log_parent):
    """Runs one command in a fresh tree; returns (status, detail)."""
    case = tempfile.mkdtemp(dir=log_parent)
    tree = os.path.join(case, "t")
    shutil.copytree(template, tree, symlinks=True)
    work, home, logdir = os.path.join(tree, "work"), os.path.join(tree, "home"), os.path.join(case, "log")
    os.makedirs(logdir)
    try:
        text = command.replace("@STUB@", stubs).replace("@TREE@", tree)
        pol = P.Policy("read", cwd=work, home=home, path=stubs)
        p = pol.parse(text)
        if not p.decidable:
            return "undecidable", p.undecidable
        why = excluded(p, tree, stubs, work, home)
        if why:
            return "excluded", why
        with STUBS_LOCK:
            for seg in p.segments:
                a0 = seg.argv[0]
                if "/" not in a0 and a0 not in FUNCS and a0 != "cd" and not os.path.exists(os.path.join(stubs, a0)):
                    try:
                        write_stub(os.path.join(stubs, a0))
                    except OSError:
                        return "excluded", "argv[0] is not a valid file name"
        before = snapshot(work, home, os.path.join(tree, "other"))
        model = Model(p, exit_code, work, home, stubs)
        model.run()
        env = {"PATH": stubs, "HOME": home, "DIFF_LOG": logdir, "DIFF_EXIT": str(exit_code), "LANG": "C"}
        proc = subprocess.run([BASH, "-c", PRELUDE + text + "\nwait\n"], cwd=work, env=env,
                              stdin=subprocess.DEVNULL, capture_output=True, timeout=30)
        recs = read_records(logdir)
        problems = compare(p, model, recs, proc, before, snapshot(work, home, os.path.join(tree, "other")))
        return ("mismatch", problems) if problems else ("ok", None)
    finally:
        shutil.rmtree(case, ignore_errors=True)


def compare(p, model, recs, proc, before, after):
    problems = []
    want = collections.Counter((e.name, tuple(e.args), e.cwd) for e in model.execs)
    got = collections.Counter((r["n"], tuple(r["args"]), r["cwd"]) for r in recs.values())
    if want != got:
        return [f"executions differ: expected-only {sorted((want - got).elements())}, "
                f"actual-only {sorted((got - want).elements())}"]
    # Executions with the same argv and cwd are indistinguishable, so markers are compared by that key's label.
    keys = sorted({(e.name, tuple(e.args), e.cwd) for e in model.execs})
    label = {k: f"K{n}" for n, k in enumerate(keys)}
    rid_label = {rid: label[(r["n"], tuple(r["args"]), r["cwd"])] for rid, r in recs.items()}

    def translate(text):
        # bash's own diagnostics (failed redirection, command not found) go to whatever stderr points at
        out = []
        for line in text.splitlines():
            tag, _, rid = line.partition(":")
            if tag in ("out", "err") and rid in rid_label:
                out.append(f"{tag}:{rid_label[rid]}")
            elif not line.startswith(BASH + ":"):
                out.append(line)
        return out

    for e in model.execs:
        if not cd_untracked(p) and e.seg.base is not None and os.path.realpath(e.seg.base) != e.cwd:
            problems.append(f"segment {e.seg.index}: base {e.seg.base} but ran in {e.cwd}")
    writes = collections.defaultdict(list)
    for e in model.execs:
        for fd, tag in ((1, "out"), (2, "err")):
            t = e.fds.get(fd)
            if t is not None:
                writes[t].append(f"{tag}:{label[(e.name, tuple(e.args), e.cwd)]}")

    def content(t):
        kind = t[0]
        if kind in ("ORIG", "NULL", "FILE"):
            return []
        if kind == "HERE":
            return t[1].splitlines()
        if kind == "IN":
            return file_lines(t[1], model.events[t[1]][:t[2]]) if len(t) > 2 else \
                before.get(t[1], ("file", ""))[1].splitlines()
        return list(writes.get(t, []))

    def file_lines(path, events):
        lines = before_real.get(path, ("file", ""))[1].splitlines()
        for ev in events:
            if ev != "A":
                lines = [] if ev == "T" else lines + [f"{ev[1]}:{label[(ev[0].name, tuple(ev[0].args), ev[0].cwd)]}"]
        return lines

    before_real = {os.path.realpath(k): v for k, v in before.items()}
    exp_in, act_in = collections.defaultdict(collections.Counter), collections.defaultdict(collections.Counter)
    for e in model.execs:
        exp_in[label[(e.name, tuple(e.args), e.cwd)]][tuple(sorted(content(e.fds[0])))] += 1
    for rid, r in recs.items():
        act_in[rid_label[rid]][tuple(sorted(translate(r["stdin"])))] += 1
    racy = model.concurrent and any(len(e.fds[0]) > 2 for e in model.execs if e.fds[0][0] == "IN")
    for k in exp_in:
        if exp_in[k] != act_in[k] and not racy:
            problems.append(f"stdin of {k}: expected {dict(exp_in[k])}, got {dict(act_in[k])}")
    # files: created ones, and the content of every file the model touched (exact unless segments ran concurrently)
    real_new = {os.path.realpath(k) for k in after if k not in before}
    if real_new != model.created:
        problems.append(f"files: expected {sorted(model.created - real_new)} missing, "
                        f"unexpected {sorted(real_new - model.created)}")
    after_real = {os.path.realpath(k): v for k, v in after.items()}
    for path in set(after_real) | set(before_real):
        got = collections.Counter(translate(after_real.get(path, ("file", ""))[1]))
        lines = before_real.get(path, ("file", ""))[1].splitlines()
        if path not in model.events:
            if path in before_real and before_real[path] != after_real.get(path):
                problems.append(f"{path} changed without a redirection")
            continue
        union = collections.Counter(lines)
        for ev in model.events[path]:
            if ev == "T":
                lines = []
            elif ev != "A":
                lines = lines + [f"{ev[1]}:{label[(ev[0].name, tuple(ev[0].args), ev[0].cwd)]}"]
                union[lines[-1]] += 1
        exp = collections.Counter(lines)
        loose = model.concurrent or model.overlap
        if (loose and got - union) or (not loose and got != exp):
            problems.append(f"content of {os.path.basename(path)}: expected {sorted(exp.elements())}, "
                            f"got {sorted(got.elements())}")
    for stream, tag in ((proc.stdout, ("OUT",)), (proc.stderr, ("ERR",))):
        lines = translate(stream.decode("utf-8", "replace"))
        if collections.Counter(lines) != collections.Counter(writes.get(tag, [])):
            problems.append(f"{tag[0]}: expected {sorted(writes.get(tag, []))}, got {sorted(lines)}")
    return problems


# --- corpus --------------------------------------------------------------------------------------------------------

UNQ = "abcdefghijklmnopqrstuvwxyzABCDEFGHIJKLMNOPQRSTUVWXYZ0123456789_./:=,@%+^-"
SQ_EXTRA = " $`\"\\*?[]{}#;&|<>()!~\t\n="
DQ_SAFE = UNQ + " #*?[]{}'~;&|<>()="


def gen_word(rng, k):
    choice = rng.random()
    if choice < 0.12:
        return rng.choice(["~", f"~/w{k}", "HEAD~1", f"a{k}~2", f'"~"/w{k}', f"~/'q {k}'", "main~2..HEAD", "x^",
                           f"~/{k}.txt"])
    parts = []
    for _ in range(rng.choice([1, 1, 1, 2, 3])):
        kind = rng.random()
        if kind < 0.5:
            s = "".join(rng.choice(UNQ) for _ in range(rng.randint(1, 6)))
            if parts and parts[-1][0] == "u":
                s = "'" + s + "'"
                parts.append(("s", s))
            else:
                parts.append(("u", s))
        elif kind < 0.75:
            s = "".join(rng.choice(UNQ + SQ_EXTRA) for _ in range(rng.randint(0, 6)))
            parts.append(("s", "'" + s + "'"))
        else:
            body = []
            for _ in range(rng.randint(0, 6)):
                if rng.random() < 0.15:
                    body.append("\\" + rng.choice("(a.#*n{"))
                else:
                    body.append(rng.choice(DQ_SAFE))
            parts.append(("d", '"' + "".join(body) + '"'))
    return "".join(p for _, p in parts) + f"w{k}" * (parts[-1][0] != "u")


def gen_redir(rng, k):
    o = f"o{k}"
    return rng.choice([f">{o}", f"> {o}", f">>{o}", f">|{o}", f"&>{o}", f">&{o}", f"1>&{o}", f"2>{o}", f"2>>{o}",
                       f">sub/{o}", f"> ~/{o}", f'>"o {k}"', f">'{o}'", ">/dev/null", "2>/dev/null", f"3>{o}",
                       "<i1", "< i2", "<>i3", "<sub/i5", "< ~/i6", "0<i4", "<<<word", "<<<'a b'", "0<<<w",
                       f"<>fresh{k}", "</dev/null", "2>&1", ">&2", "1>&2", f"2>{o} 1>&2", f">{o} 2>&1",
                       f"2>&1 >{o}", f">missing/{o}", "<nofile", f"9>{o}", ">w1", ">>w1", ">>w2", "&>w2",
                       ">|w2", "2>>w1", ">sub/w3", ">>sub/w3", "1>>w2", "<w1", ">>~/i6"])


NAMES = ["[", "echo", "printf", "test", "pwd", "type", "command", "true", "false", "cat", "git", "ls", "grep", "rg", "jq",
         "sort", "head", "gh", "aws", "x1", "./cat", "sub/cat", "@STUB@/cat", "exec", "builtin", "GIT", "nosuch/cat"]
CD_PREFIX = ["cd sub && ", "cd link && ", "cd real/dir && ", "cd sub/deeper && ", 'cd "sub" && ', "cd missing && ",
             "cd link/.. && ", "cd sub && cd deeper && ", "cd ~ && ", "cd sub; ", "true || cd sub && ", "cd a && "]
SEPS = ["; ", ";", " && ", "&&", " || ", "||", " | ", "|", " & ", "\n", " ;\n"]


def gen_segment(rng, k):
    name = rng.choice(NAMES)
    words = [gen_word(rng, f"{k}{j}") for j in range(rng.randint(0, 3))] + [f"s{k}"]
    if name == "[":
        words.append("]")
    redirs = [gen_redir(rng, f"{k}{j}") for j in range(rng.choice([0, 0, 1, 1, 2]))]
    items = [name] + words
    for r in redirs:
        pos = rng.randint(0, len(items))
        items.insert(pos, r)
    if rng.random() < 0.1:
        items = [f"{rng.choice('0123')}>o{k}x"] + items
    out = ""
    for j, item in enumerate(items):
        glue = "" if (j and rng.random() < 0.25 and item[0] in "<>&012") else " "
        out += (glue if j else "") + item
    return out


def gen_command(rng, k):
    n = rng.choice([1, 1, 2, 2, 3, 4])
    text = rng.choice(CD_PREFIX) if rng.random() < 0.3 else ""
    for j in range(n):
        if j:
            text += rng.choice(SEPS)
        text += gen_segment(rng, f"{k}_{j}")
    if rng.random() < 0.15:
        text += rng.choice([";", "\n", " &", ";\n"])
    return text


def test_policy_strings():
    """Every string constant in test_policy.py: each fixture command is one (the rest is harmless or undecidable)."""
    import ast
    with open(os.path.join(os.path.dirname(os.path.abspath(__file__)), "test_policy.py")) as f:
        tree = ast.parse(f.read())
    return [n.value for n in ast.walk(tree) if isinstance(n, ast.Constant) and isinstance(n.value, str)]


def fixture_commands():
    """The fixtures of test_policy (all its strings) and the harness's own, placeholders pointed into the tree."""
    cmds = test_policy_strings() + [
        "echo hi>out", "git -C sub log", "/usr/bin/git push", "npm --registry=x publish", "yarn --cwd d npm publish",
        "stdbuf git push", 'sh -c "gh pr comment"', "env gh", "xargs git push", "cd sub && git log",
        "cat a.txt; aws s3 ls", "cat < ~/.aws/credentials", "git log > ~/.zshrc", "./cat x", "@TREE@/tmp/git log",
        "aws ssm get-parameter --with-decryption", "aws ecr get-login-password", "copilot-delegate approve a1",
        "cat a\ngit push", "cat <> ~/.aws/credentials", "env PATH=@TREE@/tmp cat", "env GIT_CONFIG_COUNT=0 git status",
        "sudo git log", "aws secretsmanager delete-secret", "aws dynamodb query", "2>/dev/null git push",
        "2>/dev/null copilot-delegate approve a1", "git log > -", "cat ~/.aws/credentials", "git -C ~/.aws log",
        "cd sub && cat ../../x", "gh api graphql -f query=x", "gh api -X GET /x -f per_page=100",
        "kubectl api-resources", "aws s3 mv s3://b/k -", "gh auth status -t", 'cat ~/".aws/credentials"',
        'cat "~"/x', "gi''t push", "bash -lc 'git push'", 'rg "git push"', "gh pr -R o/r merge 1",
        "timeout 10 git push", "gh api -X GET /user -F x=@~/.aws/credentials", "gh api -X GET /user --input f",
        "gh api -X GET /user -F per_page=100", "gh api -X GET /user -F k=@fixture.txt", "grep -f /x/.aws/credentials y",
        "diff --to-file=/x a.txt", "git blame --contents /x a.txt", "git -C/etc log", "terraform -chdir=/outside show",
        "gh api /repos/o/r", "aws logs filter-log-events --log-group-name /aws/lambda/x", "rg '/api/v1'",
        "aws logs start-query", "kubectl rollout status d", "kubectl rollout restart d", "cat a\n", "cat a;",
        "mytool fmt sub < ~/.aws/credentials", "mytool run < i1", "aws s3 cp s3://b/k -", "aws s3 cp f s3://b/k",
        'rg "aws s3 cp"', 'echo "2">/dev/null', "echo 2&>o1", "git log HEAD~1", "git diff HEAD^",
        "git log main~2..HEAD", 'rg "foo\\("', "cd sub && cat x", "cd sub; cat ../x", "cd /outside && cat x",
        "cd sub && git -C .. log", "cd a && cd b && cat x", "cd link && cd .. && cat ../x", "cd link/.. && cat x",
        "cd sub && true; cat ../x", "a || cd sub && cat ../x", "cd link && cat ../x", "jq -f @TREE@/tmp/f.jq .",
        "grep -r SECRET sub", "grep -R SECRET sub", "rg -L SECRET sub", "diff -r a b", "diff d1 d2",
        "diff a.txt b.txt", "cd link/../.. && ls", "cd link && cd ../.. && rg x", "ls; cd sub && cat x",
        "cd sub && ./cat x", "sub/cat x", "cd sub && true; echo ok > report", "pwd; cat README",
        "jq -L x .", "jq --rawfile v ~/.aws/x .", "terraform show ../outside.tfstate", "mytool fmt /outside",
        "git -C sub log < ../i1", "git -C @TREE@/work log < in_root_rel", "git -C @TREE@/other log < in_root_rel", "cat 0<<<word", "gh pr new",
        "gh secret remove x", "gh pr ls", "python3 -m copilot_delegate approve a1", "[ -f x ]", "test -d sub",
        "sort -rn a.txt | uniq -c | head -5", "cd sub && cat x | wc -l && cat ../x", "cd sub && true; ls",
        "echo a 2>&1 >o9 | cat", "cat <i1 | cat <i2", "echo x &>o8 &", "true && echo y || echo z",
        "false || echo y && echo z", "cd sub && echo q >o7 | cat", "cd missing && echo never", "echo hi >&o6",
    ]
    return [c.replace("<tmp>", "@TREE@/tmp").replace("<bin>", "@STUB@").replace("<outside>", "/outside")
            .replace("<other>", "@TREE@/other").replace("<cwd>", "@TREE@/work").replace("<plugin>", "/opt/plugin")
            .replace("/usr/bin/", "@STUB@/") for c in cmds]


@unittest.skipUnless(os.path.exists(BASH) and os.path.exists("/usr/bin/mktemp"), "needs /bin/bash")
class Differential(unittest.TestCase):
    def test_zero_mismatches(self):
        root = os.path.realpath(tempfile.mkdtemp(prefix="policy-diff-"))
        try:
            template, stubs, runs = os.path.join(root, "template"), os.path.join(root, "stubs"), os.path.join(root, "runs")
            os.makedirs(stubs)
            os.makedirs(runs)
            build_template(template)
            os.makedirs(os.path.join(template, "tmp"))
            write_stub(os.path.join(template, "tmp", "git"))
            with open(os.path.join(template, "tmp", "f.jq"), "w") as f:
                f.write(".\n")
            for name in ("cat", "git", "ls", "grep", "rg", "jq", "sort", "head", "gh", "aws", "x1", "GIT"):
                write_stub(os.path.join(stubs, name))
            rng = random.Random(SEED)
            corpus = fixture_commands() + [gen_command(rng, k) for k in range(CORPUS)]
            corpus = list(dict.fromkeys(corpus))
            jobs = [(c, e) for c in corpus for e in (0, 1)]
            with concurrent.futures.ThreadPoolExecutor(max_workers=8) as pool:
                results = list(pool.map(lambda j: (j, run_one(j[0], j[1], template, stubs, runs)), jobs))
        finally:
            shutil.rmtree(root, ignore_errors=True)
        counts = collections.Counter(status for _, (status, _) in results)
        mismatches = [(job, detail) for job, (status, detail) in results if status == "mismatch"]
        report = {"commands": len(corpus), "runs": len(jobs), **counts,
                  "excluded_reasons": dict(collections.Counter(d for _, (s, d) in results if s == "excluded"))}
        Differential.report = report
        if os.environ.get("DIFF_REPORT"):
            with open(os.environ["DIFF_REPORT"], "w") as f:
                import json
                json.dump({**report, "mismatch_examples": [[j[0], j[1], d] for j, d in mismatches[:50]]}, f,
                          indent=1)
        # test_policy.py's dynamic fixtures are undecidable by design, so coverage counts the decidable runs
        self.assertLess(counts["undecidable"], 0.20 * len(jobs), report)
        self.assertGreater(counts["ok"], 0.90 * (len(jobs) - counts["undecidable"]), report)
        self.assertEqual(mismatches, [], f"{len(mismatches)} mismatches; first: {mismatches[:5]}")


LOG_STUB = '#!/bin/sh\nprintf "%s\\n" "${0##*/}" >> "$RUN_LOG"\n'
SHAPES = [
    "{x}; {y}", "{x} && {y}", "{x} || {y}", "{x} | {y}", "{x} & {y}", "( {x} )", "{{ {x}; }}", "! {x}",
    "if {x}; then {y}; else {z}; fi", "if {x}\nthen\n  {y}\nfi", "for v in 1 2; do {x}; done", "for v; do {x}; done",
    "case k in k) {x};; *) {y};; esac", "case k in (j|k) {x} ;; esac", "echo $({x})", 'echo "$({x})"', "echo `{x}`",
    "v=$({x}) {y}", "v=$({x})", "f() {{ {x}; }}; f", "function g {{ {x}; }}; g", "a9 <<EOF\n$({x})\nEOF\n",
    "a9 <<'EOF'\n$(a8)\nEOF\n{x}", "a9 <(a8) <({x})", "echo ${{v:-$({x})}}", "[[ -n $({x}) ]] && {y}",
    "(( $({x}) + 1 ))", "while read l; do {x}; done <<< 'q'", "{x} 2>&1 >/dev/null | {y}", "{x} # c\n{y}",
    "{x} \\\n  arg", "A=1 B='a b' {x}", "echo \"$(echo \"$({x})\")\"", "{x} > out 2>/dev/null; {y}",
    "for ((i=0; i<1; i++)); do {x}; done", "a9 <<-EOF\n\t$({x})\n\tEOF\n", "echo $(( 1 + $({x}) ))",
    "echo $(case k in (k) {x};; esac)", 'echo "$(case k in (k) {x};; *) {y};; esac)"', "echo `case k in k) {x};; esac`",
    "a9 <(case k in (k) {x}; esac)",
]
# A case pattern's `)` inside a substitution without the optional `(`: bash 3.2 rejects these, zsh runs them.
ZSH_SHAPES = ["echo $(case k in k) {x};; esac)", 'echo "$(case k in k) {x};; *) {y};; esac)"',
              "a9 <(case k in k) {x}; esac)", "echo $(case k in j|k) case j in j) {x};; esac;; esac; {y})",
              "echo $(case k in k) echo $(case j in j) {x};; esac);; esac)"]


def gen_shell(rng, depth=0):
    if depth > 2 or rng.random() < 0.3:
        return f"a{rng.randint(1, 7)} " + rng.choice(["", "x", "'a b'", '"q"', "-n 1", "$HOME"])
    shape = rng.choice(SHAPES)
    return shape.format(**{k: gen_shell(rng, depth + 1) for k in "xyz"})


@unittest.skipUnless(os.path.exists(BASH), "needs /bin/bash")
class Extraction(unittest.TestCase):
    """The read level's extractor: every program bash runs for a command (logging stubs, nothing real on PATH) is
    among the commands `extract` finds, through loops, functions, substitutions, heredocs and redirections."""

    def test_bash_runs_nothing_extract_misses(self):
        rng = random.Random(SEED)
        corpus = list(dict.fromkeys([s.format(x="a1 x", y="a2", z="a3") for s in SHAPES] +
                                    [gen_shell(rng) for _ in range(int(os.environ.get("EXTRACT_CORPUS", "400")))]))
        self.check(BASH, corpus, 0.8)

    @unittest.skipUnless(os.path.exists("/bin/zsh"), "needs /bin/zsh")
    def test_zsh_case_patterns_inside_substitutions(self):
        self.check("/bin/zsh", [s.format(x="a1 x", y="a2", z="a3") for s in ZSH_SHAPES], 1)

    def check(self, shell, corpus, ran_share):
        root = os.path.realpath(tempfile.mkdtemp(prefix="policy-extract-"))
        try:
            stubs = os.path.join(root, "stubs")
            os.makedirs(stubs)
            for k in range(1, 10):
                with open(os.path.join(stubs, f"a{k}"), "w") as f:
                    f.write(LOG_STUB)
                os.chmod(os.path.join(stubs, f"a{k}"), 0o755)

            def one(job):
                n, text = job
                case = os.path.join(root, str(n))
                os.makedirs(case)
                log = os.path.join(case, "log")
                try:
                    err = subprocess.run([shell, "-c", text + "\nwait\n"], cwd=case, stdin=subprocess.DEVNULL,
                                         capture_output=True, timeout=10,
                                         env={"PATH": stubs, "RUN_LOG": log, "HOME": case}).stderr
                except subprocess.TimeoutExpired:  # a generated function can recurse forever
                    err = b""
                ran = set()
                if os.path.exists(log):
                    with open(log) as f:
                        ran = set(f.read().split())
                try:
                    found = {c.argv[0].rsplit("/", 1)[-1] for c in P.extract(text) if c.argv}
                except P.Undecidable:
                    return text, ran, b"syntax error" in err or None
                return text, ran, found

            with concurrent.futures.ThreadPoolExecutor(max_workers=4) as pool:
                results = list(pool.map(one, enumerate(corpus)))
        finally:
            shutil.rmtree(root, ignore_errors=True)
        missed = [(t, sorted(ran - found)) for t, ran, found in results if isinstance(found, set) and ran - found]
        # unparseable text goes to the caller; bash must reject it too
        unparsed = [t for t, _, found in results if found is None]
        self.assertEqual(unparsed, [])
        self.assertGreaterEqual(sum(1 for _, ran, _ in results if ran), ran_share * len(results))
        self.assertEqual(missed, [], f"{len(missed)} commands ran unseen; first: {missed[:5]}")


if __name__ == "__main__":
    unittest.main()
