"""Tool-call policy for the SDK engine (plan §4): shell parser, predicates, decision functions, the preToolUse hook,
the permission handler and pending caller approvals. Stdlib only: never imports the SDK, so it is testable on the
system Python and the engine's adapters translate SDK objects to and from the plain values used here."""
import asyncio
import json
import os
import re
import shutil
import threading
import time

LEVELS = ("read", "auto")
READ_TOOLS = ("view", "grep", "rg", "glob", "web_fetch", "web_search")
PATH_TOOLS = ("view", "grep", "rg", "glob")
WEB_TOOLS = ("web_fetch", "web_search")
WRITE_TOOLS = ("create", "edit", "apply_patch")
SHELL_TOOLS = ("bash", "write_bash", "read_bash", "stop_bash", "list_bash")
SHELL_SIDE_TOOLS = ("read_bash", "stop_bash", "list_bash")
AGENT_TOOLS = ("task", "read_agent", "write_agent", "list_agents")
PERMISSION_KINDS = ("shell", "write", "read", "url", "mcp", "memory", "custom-tool", "hook", "extension-management",
                    "extension-launch", "extension-env-access", "workflow")

SELF_HEADS = ("copilot-delegate", "copilot_delegate.py", "copilot_delegate")
SELF_VERBS = ("approve", "deny", "answer", "send", "interrupt", "stop")
SELF_RULES = tuple(f"{h} {v}" for h in SELF_HEADS for v in SELF_VERBS)

DENY_FEEDBACK = "the command text matches deny rule {rule}; use the grep or view tools to search text"
TIMEOUT_FEEDBACK = ("No approval from the caller within {n} s, so this call was denied. Do not retry it; continue "
                    "without it or explain in your final answer.")
APPROVAL_MARGIN = 60  # an approval or a question never waits past the run deadline minus this
FALLBACK_ANSWER = ("No answer from the caller. Decide yourself, state the assumption in your final answer, and do not "
                   "ask again.")
MAX_QUESTIONS = 5  # after this many questions (or one timeout) later ones get FALLBACK_ANSWER at once

# --- parser ---------------------------------------------------------------------------------------------------------

PLAIN_CHARS = frozenset("ABCDEFGHIJKLMNOPQRSTUVWXYZabcdefghijklmnopqrstuvwxyz0123456789_./:=,@%+^-")
ALNUM = frozenset("ABCDEFGHIJKLMNOPQRSTUVWXYZabcdefghijklmnopqrstuvwxyz0123456789")
SEPARATORS = (";", "&&", "||", "|", "&", "\n")
REDIRECTIONS = ("<", ">", ">>", ">|", "<>", ">&", "<&", "&>", "<<<")
META = frozenset("|&;<>()\n")
KEYWORDS = frozenset(["if", "then", "else", "elif", "fi", "case", "esac", "for", "select", "while", "until", "do",
                      "done", "in", "function", "coproc", "{", "}", "!", "[[", "]]", "eval", "source", "."])
OPAQUE = frozenset(["time", "sh", "bash", "zsh", "dash", "env", "sudo", "nohup", "timeout", "nice", "command",
                    "builtin", "exec", "stdbuf", "caffeinate", "arch", "xargs"])
FIND_EXEC = frozenset(["-exec", "-execdir", "-ok", "-okdir"])


class Undecidable(Exception):
    pass


class Word:
    """One shell word: `text` after quote removal and tilde expansion; `plain` per plan §4 item 5."""
    __slots__ = ("text", "plain", "digits", "bare", "raw")

    def __init__(self, text, plain, digits, bare, raw):
        self.text, self.plain, self.digits, self.bare, self.raw = text, plain, digits, bare, raw

    def __repr__(self):
        return f"Word({self.text!r}{'' if self.plain else ', not plain'})"


class Redir:
    """`fd` is the explicit or default descriptor; `kind`: r, w, a, rw, both (&> and >&file), dup, close, here."""
    __slots__ = ("fd", "op", "kind", "target", "word")

    def __init__(self, fd, op, kind, target, word):
        self.fd, self.op, self.kind, self.target, self.word = fd, op, kind, target, word

    def __repr__(self):
        return f"Redir({self.fd}{self.op}{self.target!r}, {self.kind})"


class Segment:
    def __init__(self, index):
        self.index = index
        self.words = []
        self.redirs = []
        self.sep = None        # separator after this segment
        self.prev_sep = None   # separator before it (None for the first)
        self.argv = []
        self.name = ""
        self.qualified = False
        self.opaque = False
        self.plain = True
        self.sub = []          # subcommand words of a multi-word tool
        self.args = []         # arguments after them (all of argv[1:] for other commands)
        self.dirs = []         # git -C / terraform -chdir values, in order
        self.base = None       # the shell's cwd for this segment, None when not known (after a break)
        self.after_break = False
        self.tracked_cd = False

    @property
    def inputs(self):
        return [r.target for r in self.redirs if r.kind in ("r", "rw")]

    @property
    def norm(self):
        """argv with skip-listed tool options removed: name, subcommand words, arguments."""
        return [self.name, *self.sub, *self.args]

    def __repr__(self):
        return f"Segment({self.argv!r}, sep={self.sep!r}, redirs={self.redirs!r})"


class Parse:
    def __init__(self, text):
        self.text = text
        self.segments = []
        self.undecidable = None
        self.tracked = False   # a tracked `cd P &&` prefix exists

    @property
    def decidable(self):
        return self.undecidable is None


# Multi-word tools: options allowed before or between the subcommand words (plan §4 item 7).
_NPM_SKIP = {"--registry": "arg", "--cwd": "arg", "-w": "arg", "--workspace": "arg"}
SKIP = {
    "git": {"-C": "arg", "--no-pager": "flag", "-P": "flag"},
    "gh": {"-R": "arg", "--repo": "arg"},
    "aws": {"--profile": "arg", "--region": "arg", "--output": "arg", "--no-cli-pager": "flag", "--color": "arg",
            "--query": "arg"},
    "terraform": {"-chdir": "eq"},
    "npm": _NPM_SKIP, "yarn": _NPM_SKIP, "pnpm": {**_NPM_SKIP, "-r": "flag", "--recursive": "flag"},
    "kubectl": {"-n": "arg", "--namespace": "arg", "--context": "arg"},
}
GH_TWO_WORDS = frozenset(["pr", "issue", "run", "release", "repo", "secret", "variable", "workflow", "auth", "gist",
                          "label", "cache", "codespace", "extension", "gpg-key", "ssh-key", "org", "project",
                          "ruleset", "attestation", "alias", "config", "search"])


def _arity(name, sub):
    first = sub[0] if sub else None
    if name == "aws":
        return 2
    if name == "gh":
        return 2 if first is None or first in GH_TWO_WORDS else 1
    if name == "terraform":
        return 2 if first in ("state", "workspace") else 1
    if name == "yarn":
        return 2 if first == "npm" else 1
    if name == "kubectl":
        return 2 if first in ("rollout", "config", "auth", "certificate") else 1
    return 1


def _skip_match(arg, skip):
    """(option, value or None, takes the next word) for a skip-listed option, else None."""
    for opt, kind in skip.items():
        if kind == "flag" and arg == opt:
            return opt, None, False
        if kind == "arg":
            if arg == opt:
                return opt, None, True
            if opt.startswith("--") and arg.startswith(opt + "="):
                return opt, arg[len(opt) + 1:], False
            if not opt.startswith("--") and len(opt) == 2 and arg.startswith(opt) and len(arg) > 2:
                return opt, arg[2:], False
        if kind == "eq" and arg.startswith(opt + "="):
            return opt, arg[len(opt) + 1:], False
    return None


def _tool_head(seg):
    """Splits a multi-word tool's argv into subcommand words and arguments; returns an undecidable reason or None."""
    skip = SKIP[seg.name]
    args, sub, i = seg.argv[1:], [], 0
    while len(sub) < _arity(seg.name, sub) and i < len(args):
        a = args[i]
        if a.startswith("-") and a != "-":
            m = _skip_match(a, skip)
            if m is None:
                return f"{seg.name} option {a} before its subcommand is not on the skip list"
            opt, value, takes_next = m
            if takes_next:
                if i + 1 >= len(args):
                    return f"{seg.name} option {a} without a value"
                value = args[i + 1]
            if opt in ("-C", "-chdir"):
                seg.dirs.append(value)
            i += 2 if takes_next else 1
            continue
        sub.append(a)
        i += 1
    seg.sub, seg.args = sub, args[i:]
    return None


def _redirection(op, fd, word, seg):
    """Adds one redirection to `seg`; returns an undecidable reason or None."""
    target = word.text
    if op == "&>":
        seg.redirs.append(Redir(1, op, "both", target, word))
        return None
    if op in (">&", "<&"):
        n = (1 if op == ">&" else 0) if fd is None else fd
        if target == "-" or target.isdigit():
            seg.redirs.append(Redir(n, op, "close" if target == "-" else "dup", target, word))
            return None
        if re.fullmatch(r"[0-9]+-", target):
            return "fd move"
        if op == "<&":
            return "ambiguous redirect (<& with a file)"
        if fd not in (None, 1):
            return "ambiguous redirect (N>& with a file)"
        seg.redirs.append(Redir(1, op, "both", target, word))
        return None
    if op == "<<<":
        seg.redirs.append(Redir(0 if fd is None else fd, op, "here", target, word))
        return None
    kind = {"<": "r", ">": "w", ">|": "w", ">>": "a", "<>": "rw"}[op]
    default = 0 if op in ("<", "<>") else 1
    seg.redirs.append(Redir(default if fd is None else fd, op, kind, target, word))
    return None


def _segments(toks):
    """Groups tokens into segments; returns (segments, undecidable reason or None)."""
    segs, cur, prev, i = [], Segment(0), None, 0
    tail_word = False  # the last token appended to cur.words (not a redirection target)
    target_digits = False  # the last token was an all-digit redirection target

    def close(sep):
        nonlocal cur, prev
        cur.sep, cur.prev_sep = sep, prev
        segs.append(cur)
        prev = sep
        cur = Segment(len(segs))

    while i < len(toks):
        t = toks[i]
        if t[0] == "w":
            cur.words.append(t[1])
            tail_word, target_digits = True, False
            i += 1
            continue
        op, adj = t[1], t[2]
        if op in SEPARATORS:
            close(op)
            tail_word = target_digits = False
            i += 1
            continue
        if op not in REDIRECTIONS:
            return segs, f"operator {op!r}"
        if adj and target_digits:
            return segs, "a numeric redirection target next to another redirection"
        fd = None
        if adj and op[0] in "<>" and tail_word and cur.words[-1].digits:
            fd = int(cur.words.pop().text)
        if i + 1 >= len(toks) or toks[i + 1][0] != "w":
            return segs, "redirection without a target"
        word = toks[i + 1][1]
        why = _redirection(op, fd, word, cur)
        if why:
            return segs, why
        tail_word, target_digits = False, word.digits
        i += 2
    if cur.words or cur.redirs:
        close(None)
    else:
        cur.prev_sep = prev
        segs.append(cur)  # trailing empty segment, checked below
    out = []
    for s in segs:
        if s.words or s.redirs:
            out.append(s)
            continue
        if s.prev_sep in (None, ";", "&", "\n") and s.sep in (None, "\n"):
            continue  # a trailing `;`/`&`/newline, or a blank line
        return out, "empty command"
    for k, s in enumerate(out):
        s.index = k
        s.prev_sep = out[k - 1].sep if k else None
    return out, None


def parse_shell(command, home):
    """Plan §4 shell parser. Anything not explicitly recognised makes the command undecidable."""
    p = Parse(command)
    try:
        lx = _Lexer(command, home)
        raw = lx.tokens(0, False)[0]
    except Undecidable as e:
        p.undecidable = str(e)
        return p
    if lx.odd:
        p.undecidable = lx.odd
        return p
    toks = [("w", x[3]) if x[0] == "w" else ("op", "<<", x[2]) if x[0] == "here" else x for x in raw]
    p.segments, why = _segments(toks)
    if why:
        p.undecidable = why
        return p
    if not p.segments:
        p.undecidable = "empty command"
        return p
    for seg in p.segments:
        why = _check_segment(seg)
        if why and not p.undecidable:
            p.undecidable = why
    return p


def _check_segment(seg):
    if not seg.words:
        return "redirection without a command"
    seg.argv = [w.text for w in seg.words]
    first = seg.words[0]
    for k, w in enumerate(seg.words):
        if not w.plain and not (w.bare and ((k == 0 and w.raw == "[") or
                                            (k == len(seg.words) - 1 and w.raw == "]" and first.bare
                                             and first.raw == "["))):
            seg.plain = False
    for r in seg.redirs:
        if not r.word.plain or r.target.startswith(("/dev/tcp/", "/dev/udp/")):
            seg.plain = False
    a0 = seg.argv[0]
    seg.name = a0.rsplit("/", 1)[-1]
    seg.qualified = "/" in a0
    seg.args = seg.argv[1:]
    if not seg.plain:
        return "a word that is not plain"
    if "=" in a0:
        return "an assignment before the command"
    if a0 in KEYWORDS:
        return f"shell keyword {a0!r}"
    if a0.startswith("%"):
        return "a job spec as the command (bash runs fg)"
    if seg.name in SKIP:
        why = _tool_head(seg)
        if why:
            return why
    if seg.name in OPAQUE and not (seg.name == "command" and seg.argv[1:2] == ["-v"]):
        seg.opaque = True
    if seg.name == "find" and any(a in FIND_EXEC for a in seg.argv[1:]):
        seg.opaque = True
    return None


# --- option scanning ------------------------------------------------------------------------------------------------

# strconv.ParseBool literals (pflag booleans)
PARSE_BOOL = frozenset("1 0 t f T F true false TRUE FALSE True False".split())
FLAG, VALUE, FILE, OPTIONAL, TWO, TWO_FILE, STUCK = "flag", "value", "file", "optional", "two", "two-file", "stuck"
_KINDS = {"": FLAG, "=": VALUE, "@": FILE, "?": OPTIONAL, "==": TWO, "=@": TWO_FILE, "=!": STUCK}


class Flags:
    """A flag allowlist: `-x` flag, `-x=` value, `-x@` file-valued, `-x?` optional attached value; the same suffixes
    on `--long`, plus `--long==` (two values), `--long=@` (a value, then a file) and `--long=!` (a value only
    as `--long=v`). `blocked` names are never
    accepted, and an abbreviation is accepted only when it names one allowlisted option and no blocked one.
    `pflag`: the tool reads `-x=v` as `-x v` (gh's pflag, rg's parser); getopt tools keep the `=`. `pbool`: a
    boolean also takes `=<ParseBool literal>` (gh)."""

    def __init__(self, spec, blocked="", abbrev=True, numeric=False, pflag=False, pbool=False):
        self.short, self.long = {}, {}
        for tok in spec.split():
            m = re.fullmatch(r"(--?)([^=@?!]+)(==|=@|=!|=|@|\?)?", tok)
            dash, name, suffix = m.group(1), m.group(2), m.group(3) or ""
            table = self.long if dash == "--" else self.short
            if table.get(name, _KINDS[suffix]) != _KINDS[suffix]:
                raise ValueError(f"flag {dash}{name} defined twice with different kinds")
            table[name] = _KINDS[suffix]
        self.blocked_short = {t[1:] for t in blocked.split() if not t.startswith("--")}
        self.blocked_long = {t[2:] for t in blocked.split() if t.startswith("--")}
        self.abbrev, self.numeric, self.pflag, self.pbool = abbrev, numeric, pflag, pbool

    def resolve_long(self, name):
        if not name or name in self.blocked_long:
            return None
        if name in self.long:
            return name
        if not self.abbrev:
            return None
        cands = [n for n in self.long if n.startswith(name)]
        if len(cands) != 1 or any(b.startswith(name) for b in self.blocked_long):
            return None
        return cands[0]

    def scan(self, args):
        return Scan(self, args)


class Scan:
    """Result of scanning arguments against a Flags allowlist."""

    def __init__(self, flags, args):
        self.ok, self.why = True, ""
        self.operands, self.files, self.values, self.seen = [], [], [], []
        self.pairs = []  # (flag as seen, value or None) in order
        self._run(flags, list(args))

    def fail(self, why):
        if self.ok:
            self.ok, self.why = False, why

    def _run(self, flags, args):
        i, n = 0, len(args)
        while i < n:
            a = args[i]
            if a == "--":
                self.operands += args[i + 1:]
                return
            if a == "-" or not a.startswith("-"):
                self.operands.append(a)
                i += 1
                continue
            if a.startswith("--"):
                name, eq, val = a[2:].partition("=")
                canon = flags.resolve_long(name)
                if canon is None:
                    return self.fail(f"flag --{name} is not on the allowlist")
                kind = flags.long[canon]
                self.seen.append("--" + canon)
                if kind == FLAG:
                    if eq and not (flags.pbool and val in PARSE_BOOL):
                        return self.fail(f"flag --{canon} takes no value")
                    self.pairs.append(("--" + canon, None))
                elif kind == OPTIONAL:
                    if eq:
                        self.values.append(val)
                    self.pairs.append(("--" + canon, val if eq else None))
                elif kind == STUCK:
                    if not eq:
                        return self.fail(f"flag --{canon} takes its value only as --{canon}=…")
                    self.values.append(val)
                    self.pairs.append(("--" + canon, val))
                elif kind in (VALUE, FILE):
                    if not eq:
                        if i + 1 >= n:
                            return self.fail(f"flag --{canon} without a value")
                        i += 1
                        val = args[i]
                        if val.startswith("-") and val != "-":
                            # every allowlisted parser reads only a word starting with - as an option, so a value
                            # never starting with - cannot be an option the table missed (wrong arity)
                            return self.fail(f"flag --{canon} with a separate value that starts with -")
                    (self.files if kind == FILE else self.values).append(val)
                    self.pairs.append(("--" + canon, val))
                else:
                    if eq or i + 2 >= n:
                        return self.fail(f"flag --{canon} needs two values")
                    self.values.append(args[i + 1])
                    (self.files if kind == TWO_FILE else self.values).append(args[i + 2])
                    self.pairs.append(("--" + canon, (args[i + 1], args[i + 2])))
                    i += 2
                i += 1
                continue
            body = a[1:]
            if flags.numeric and body.isdigit():
                self.seen.append("-NUM")
                i += 1
                continue
            j = 0
            while j < len(body):
                c = body[j]
                if c in flags.blocked_short or c not in flags.short:
                    return self.fail(f"flag -{c} is not on the allowlist")
                kind = flags.short[c]
                self.seen.append("-" + c)
                rest = body[j + 1:]
                if kind == FLAG:
                    self.pairs.append(("-" + c, None))
                    if flags.pbool and rest.startswith("=") and rest[1:] in PARSE_BOOL:
                        break  # pflag: -i=false sets the boolean
                    j += 1
                    continue
                if kind == OPTIONAL:
                    if rest:
                        self.values.append(rest)
                    self.pairs.append(("-" + c, rest or None))
                    break
                if flags.pflag and rest.startswith("="):
                    rest = rest[1:]  # pflag reads -X=GET as -X GET
                elif not rest:
                    if i + 1 >= n:
                        return self.fail(f"flag -{c} without a value")
                    i += 1
                    rest = args[i]
                    if rest.startswith("-") and rest != "-":
                        return self.fail(f"flag -{c} with a separate value that starts with -")
                (self.files if kind == FILE else self.values).append(rest)
                self.pairs.append(("-" + c, rest))
                break
            i += 1


# --- built-in rule tables -------------------------------------------------------------------------------------------

PRINTF_ASSIGN = re.compile(r"%[^A-Za-z%]*[hlLqjzt]*n")

_GH_COMMON = "-R= --repo= --json= -q= --jq= -t= --template="


def GHF(spec, blocked=""):
    """gh parses with pflag: `-x=v` is `-x v`, booleans take `=<bool>`, no abbreviations."""
    return Flags(spec, blocked, abbrev=False, pflag=True, pbool=True)


GH_READS = {
    ("pr", "view"): GHF(_GH_COMMON + " -c --comments", "-w --web"),
    ("pr", "list"): GHF(_GH_COMMON + " -A= --author= -a= --assignee= -B= --base= -H= --head= -l= --label= -L= "
                        "--limit= -s= --state= -S= --search= -d --draft --app=", "-w --web"),
    ("pr", "diff"): GHF("-R= --repo= --color= --name-only --patch", "-w --web"),
    ("pr", "checks"): GHF(_GH_COMMON + " --required", "-w --web --watch --fail-fast"),
    ("pr", "status"): GHF(_GH_COMMON + " -c --conflict-status"),
    ("issue", "view"): GHF(_GH_COMMON + " -c --comments", "-w --web"),
    ("issue", "list"): GHF(_GH_COMMON + " -A= --author= -a= --assignee= -l= --label= -L= --limit= -s= --state= -S= "
                           "--search= --mention= -m= --milestone= --app=", "-w --web"),
    ("run", "view"): GHF(_GH_COMMON + " -j= --job= --log --log-failed --exit-status -v --verbose -a= --attempt=",
                         "-w --web"),
    ("run", "list"): GHF(_GH_COMMON + " -b= --branch= -c= --commit= --created= -e= --event= -L= --limit= -s= "
                         "--status= -u= --user= -w= --workflow= -a --all"),
    ("repo", "view"): GHF(_GH_COMMON + " -b= --branch=", "-w --web"),
    ("auth", "status"): GHF("-h= --hostname= -a --active", "-t --show-token"),
}
GH_READS.update({
    ("release", "list"): GHF("-R= --repo= --json= -q= --jq= -t= --template= -L= --limit= --exclude-drafts "
                             "--exclude-pre-releases -O= --order="),
    ("release", "view"): GHF(_GH_COMMON, "-w --web"),
    ("run", "watch"): GHF("-R= --repo= -i= --interval= --exit-status --compact"),
    ("status",): GHF("-o= --org= -e= --exclude="),
    **{("search", kind): GHF(_GH_COMMON + " -L= --limit= --owner= --state= --label= --author= --sort= --order= "
                             "--language=", "-w --web") for kind in ("issues", "prs", "repos", "code", "commits")},
})
GH_READS[("pr", "ls")] = GH_READS[("pr", "list")]
GH_API = GHF("-X= --method= -f= --raw-field= -F= --field= -H= --header= --input@ --paginate --slurp -q= --jq= -t= "
             "--template= -i --include --silent --verbose --cache= -p= --preview= --hostname=")
# aws (plan §4, amended): allowlisted global options; parameters of describe-/get-/list- operations
# accepted by name shape; positive tables for the operations the plan lists by name. "multi" takes every following
# word up to the next option; "opt" takes the next word when it is not an option (argparse nargs="?").
AWS_GLOBALS = {"--profile": VALUE, "--region": VALUE, "--output": VALUE, "--query": VALUE, "--no-cli-pager": FLAG,
               "--color": VALUE, "--no-paginate": FLAG, "--page-size": VALUE, "--max-items": VALUE,
               "--starting-token": VALUE, "--cli-read-timeout": VALUE, "--cli-connect-timeout": VALUE,
               "--cli-binary-format": VALUE}
AWS_BLOCKED = ("--endpoint-url", "--no-verify-ssl", "--ca-bundle", "--debug", "--no-sign-request", "--cli-auto-prompt",
               "--cli-input-json", "--cli-input-yaml", "--generate-cli-skeleton", "--version")
AWS_PARAM = re.compile(r"--[a-z0-9]+(-[a-z0-9]+)*")
# s3 cp is a read only as a download to stdout: these options keep it one
_S3_CP_READ = {"--quiet": FLAG, "--only-show-errors": FLAG, "--no-progress": FLAG, "--request-payer": "opt",
               "--expected-size": VALUE, "--sse-c": "opt", "--sse-c-key": VALUE, "--checksum-mode": VALUE,
               "--source-region": VALUE}
AWS_TABLES = {
    ("s3", "ls"): {"--recursive": FLAG, "--human-readable": FLAG, "--summarize": FLAG, "--request-payer": "opt",
                   "--bucket-name-prefix": VALUE, "--bucket-region": VALUE},
    ("s3", "cp"): _S3_CP_READ,
    ("sts", "get-caller-identity"): {},
    ("configure", "list"): {},
    ("logs", "tail"): {"--since": VALUE, "--follow": FLAG, "--format": VALUE, "--filter-pattern": VALUE,
                       "--log-stream-names": "multi", "--log-stream-name-prefix": VALUE},
    ("logs", "filter-log-events"): {"--log-group-name": VALUE, "--log-group-identifier": VALUE,
                                    "--log-stream-names": "multi", "--log-stream-name-prefix": VALUE,
                                    "--start-time": VALUE, "--end-time": VALUE, "--filter-pattern": VALUE,
                                    "--interleaved": FLAG, "--no-interleaved": FLAG, "--limit": VALUE},
    ("logs", "get-log-events"): {"--log-group-name": VALUE, "--log-group-identifier": VALUE,
                                 "--log-stream-name": VALUE, "--start-time": VALUE, "--end-time": VALUE,
                                 "--next-token": VALUE, "--limit": VALUE, "--start-from-head": FLAG,
                                 "--no-start-from-head": FLAG},
}
# The s3 cp options a read to stdout may carry.

# Operands each named operation takes (pattern operations take none).
AWS_ARITY = {("s3", "ls"): 1, ("s3", "cp"): 2, ("logs", "tail"): 1}


def _aws_param_file(args):
    """aws loads a file for file://, fileb:// (after expanding ~ and $VAR) and shorthand key@=file://."""
    return any("file://" in a.casefold() or "fileb://" in a.casefold() or "@=" in a for a in args)


def aws_scan(sub, args):
    """(ok, why, positionals, option names) for aws arguments after the operation."""
    table = AWS_TABLES.get(tuple(sub[:2]))
    pos, names, i, n = [], [], 0, len(args)
    while i < n:
        a = args[i]
        if a == "--":
            if table is None:
                return False, "aws -- in a pattern operation", pos, names
            return True, "", pos + list(args[i + 1:]), names
        if not a.startswith("-") or a == "-":
            if table is None:
                return False, f"aws positional argument {a}", pos, names
            pos.append(a)
            i += 1
            continue
        name, eq, _ = a.partition("=")
        if not name.startswith("--"):
            return False, f"aws flag {a}", pos, names
        if "with-decryption".startswith(name[2:]):
            return False, "--with-decryption", pos, names
        if name in AWS_GLOBALS:
            kind = AWS_GLOBALS[name]
        elif any(b.startswith(name) for b in AWS_BLOCKED) or name == "--":
            return False, f"aws flag {name} is not on the allowlist", pos, names
        elif table is not None:
            kind = table.get(name)
            if kind is None:
                return False, f"aws flag {name} is not on the allowlist", pos, names
        elif AWS_PARAM.fullmatch(name):
            kind = "multi"
        else:
            return False, f"aws flag {name} is not a parameter name", pos, names
        names.append(name)
        i += 1
        if kind == FLAG:
            if eq:
                return False, f"aws flag {name} takes no value", pos, names
        elif eq:
            pass
        elif kind == VALUE:
            if i >= n:
                return False, f"aws flag {name} without a value", pos, names
            i += 1
        elif kind == "opt":
            if i < n and not args[i].startswith("-"):
                i += 1
        else:
            while i < n and not args[i].startswith("--"):
                if args[i].startswith("-") and args[i] != "-" and table is None:
                    return False, f"aws value {args[i]}", pos, names
                i += 1
    return True, "", pos, names


AWS_SECRET_WORDS = ("secret", "password", "token", "credential", "access-details")
TF_READS = {
    ("show",): {"-no-color": FLAG, "-json": FLAG},
    ("validate",): {"-no-color": FLAG, "-json": FLAG},
    ("version",): {"-json": FLAG},
    ("state", "list"): {"-state": FILE, "-id": VALUE},
    ("state", "show"): {"-state": FILE, "-no-color": FLAG},
}


# --- raw-text matching ----------------------------------------------------------------------------------------------

def _raw_words(text, newline_boundary):
    t = text.replace("\\\n", " " if newline_boundary else "")
    t = t.replace("'", "").replace('"', "").replace("\\", "").casefold()
    return [w for w in re.split(r"[^a-z0-9_.-]+", t) if w]


def rule_tokens(rule):
    """`git push`, `gh:*`, `rm` → normalised tokens (the `:*` suffix dropped)."""
    rule = rule.strip()
    if rule.endswith(":*"):
        rule = rule[:-2]
    return _raw_words(rule, False)


def _subsequence(words, tokens):
    it = iter(words)
    return bool(tokens) and all(any(w == t for w in it) for t in tokens)


def raw_hit(command, tokens):
    """Plan §4 `raw_hit`: the tokens appear in order in the normalised raw text, under either normalisation."""
    return _subsequence(_raw_words(command, False), tokens) or _subsequence(_raw_words(command, True), tokens)


# --- the read level: a permissive extractor and which commands can reach a remote service ---------------------------

class Cmd:
    """One simple command: `argv` with quoting removed; `dyn[k]` when word k is assembled at run time (an expansion,
    a substitution or a glob; "q" when every expansion in it is double-quoted, so it stays one word; "g" for a glob
    without expansions); `targets` its redirection targets; `stdin` its heredocs and here-strings; `assigns`
    the assignments before it (a command of assignments only has an empty argv); `tdyn[k]` when target k is
    assembled at run time."""
    __slots__ = ("argv", "dyn", "targets", "stdin", "assigns", "tdyn")

    def __init__(self, argv, dyn, targets=(), stdin=(), assigns=(), tdyn=()):
        self.argv, self.dyn, self.targets, self.stdin = list(argv), list(dyn), list(targets), list(stdin)
        self.assigns, self.tdyn = list(assigns), list(tdyn)

    def __repr__(self):
        return f"Cmd({self.argv!r})"


X_OPS = sorted(["&&", "||", ";;&", ";;", ";&", "|&", "&>>", "&>", ">>", ">|", ">&", "<<<", "<<-", "<<", "<>", "<&",
                "|", "&", ";", "<", ">", "(", ")", "\n"], key=len, reverse=True)
X_REDIRS = frozenset(["&>>", "&>", ">>", ">|", ">&", "<<<", "<>", "<&", "<", ">"])
X_RESERVED = frozenset(["if", "then", "else", "elif", "fi", "do", "done", "while", "until", "{", "}", "!", "coproc"])
X_CASE_ENDS = frozenset([";;", ";&", ";;&"])
X_CMD_START = frozenset(["then", "do", "else", "elif", "if", "while", "until", "{", "!", "time"])
ASSIGNMENT = re.compile(r"[A-Za-z_][A-Za-z0-9_]*(\[[^]]*\])?\+?=")


class _Lexer:
    """Shell tokens: ("w", text, dyn, Word), ("op", op, adjacent to the previous word), ("here", holder). Every
    command substitution body (also inside heredocs) is lexed too and kept in `subs`. `odd` names text the closed
    grammar refuses although the shell reads it (a comment, a line continuation). A leading `~` expands to `home`."""

    def __init__(self, text, home=None):
        self.t, self.n, self.subs, self.home, self.odd = text, len(text), [], home, None

    def tokens(self, i, stop):
        t, n, toks, depth, pending, last = self.t, self.n, [], 0, [], -1
        case = []  # per open case: subject, in, pattern or body; a pattern's ")" closes nothing
        while i < n:
            c = t[i]
            if c in " \t":
                i += 1
            elif t.startswith("\\\n", i):
                self.odd, i = self.odd or "a line continuation", i + 2
            elif c == "#":
                self.odd = self.odd or "a comment"
                j = t.find("\n", i)
                i = n if j < 0 else j
            elif case and case[-1] == "pattern" and c in "()":
                if c == ")":
                    case[-1] = "body"
                toks.append(("op", c, False))
                i += 1
            elif c == ")" and stop and depth == 0:
                return toks, i + 1
            elif t.startswith("((", i) and self._arith(i + 2) is not None:
                i = self._arith(i + 2, True)
                toks.append(("w", "((", False, Word("((", False, False, False, None)))
            elif c in "<>" and t.startswith("(", i + 1):
                i = self._subst(i + 2)
                toks.append(("w", c + "()", True, Word(c + "()", False, False, False, None)))
            elif c in META:
                op = next(o for o in X_OPS if t.startswith(o, i))
                adj, i = last == i, i + len(op)
                depth += {"(": 1, ")": -1}.get(op, 0)
                if op in X_CASE_ENDS and case and case[-1] == "body":
                    case[-1] = "pattern"
                if op in ("<<", "<<-"):
                    while i < n and t[i] in " \t":
                        i += 1
                    i, delim, _, quoted, _ = self._word(i)
                    holder = {"body": "", "expand": not quoted, "dyn": False}
                    pending.append((delim, op == "<<-", holder))
                    toks.append(("here", holder, adj))
                    continue
                if op == "\n" and pending:
                    i = self._bodies(i, pending)
                    pending = []
                toks.append(("op", op, adj))
            else:
                prev = toks[-1] if toks else None
                at_cmd = prev is None or (prev[0] == "op" and prev[1] not in X_REDIRS) or \
                    (prev[0] == "w" and prev[1] in X_CMD_START)
                i, word, dyn, quoted, w = self._word(i)
                if case and case[-1] == "subject":
                    case[-1] = "in"
                elif case and case[-1] == "in":
                    case[-1] = "pattern" if word == "in" else "in"
                elif case and case[-1] == "pattern":
                    if word == "esac":
                        case.pop()
                elif word == "case" and at_cmd and not quoted:
                    case.append("subject")
                elif word == "esac" and at_cmd and case:
                    case.pop()
                toks.append(("w", word, dyn, w))
                last = i
        if stop:
            raise Undecidable("unbalanced $(")
        if depth > 0:
            raise Undecidable("unbalanced (")
        return toks, n

    def _bodies(self, i, pending):
        t, n = self.t, self.n
        for delim, strip, holder in pending:
            lines = []
            while i < n:
                j = t.find("\n", i)
                j = n if j < 0 else j
                line, i = t[i:j], j + 1
                if (line.lstrip("\t") if strip else line) == delim:
                    break
                lines.append(line)
            holder["body"] = "\n".join(lines)
            if holder["expand"]:
                sub = _Lexer(holder["body"])
                holder["dyn"] = sub._dquote(0, False)[2]
                self.subs += sub.subs
        return min(i, n)

    def _word(self, i):
        """(end, text, dynamic, quoted, Word). The Word's `plain` is the closed grammar's: only PLAIN_CHARS unquoted,
        no expansion, escape or non-ASCII character anywhere."""
        t, n, out, unq, dyn, quoted, plain, start = self.t, self.n, [], [], False, False, True, i
        split = False
        while i < n:
            c = t[i]
            if c in " \t" or c in META:
                break
            if c == "\\":
                plain = False
                if t.startswith("\\\n", i):
                    i += 2
                    continue
                out.append(t[i + 1:i + 2])
                quoted, i = True, i + 2
            elif c == "'":
                j = t.find("'", i + 1)
                if j < 0:
                    raise Undecidable("unbalanced quote")
                out.append(t[i + 1:j])
                quoted, i = True, j + 1
            elif c == '"':
                j, s, d = self._dquote(i + 1, True)
                raw = t[i + 1:j - 1]
                if re.search(r'[$`!]|\\([$`"\\\n]|$)', raw):
                    plain = False
                out.append(s)
                quoted, dyn, i = True, dyn or d, j
                # "$@", "${a[@]}", "${a[@]:1}" split even in double quotes
                split = split or d and bool(re.search(r"(?<!\\)\$(\{!?)?[@*]|\[[@*]\][^}]*\}", raw))
            elif c == "`":
                i, dyn, plain, split = self._backtick(i + 1), True, False, True
            elif c == "$":
                i, d, s = self._dollar(i)
                out.append(s)
                dyn, plain, split = dyn or d, False, split or d
            elif c == "~" and i == start and (i + 1 >= n or t[i + 1] in "/ \t" or t[i + 1] in META):
                out.append(self.home or "~")
                i += 1
            else:
                if c not in PLAIN_CHARS and not (c == "~" and "".join(out)[-1:] in ALNUM):
                    plain = False
                out.append(c)
                unq.append(c)
                i += 1
        text = "".join(out)
        if any(ord(ch) > 127 for ch in t[start:i]):
            plain = False
        glob = bool(re.search(r"[*?]|\[.*\]|\{.*(,|\.\.).*\}", "".join(unq)))
        bare = not quoted and plain
        # "q": every expansion double-quoted, one field; "g": a glob alone, which expands to existing paths
        dyn = True if split or glob and dyn else "q" if dyn else "g" if glob else False
        return i, text, dyn, quoted, Word(text, plain, bare and text.isdigit(), not quoted,
                                                 t[start:i] if not quoted else None)

    def _dquote(self, i, closing):
        t, n, out, dyn = self.t, self.n, [], False
        while i < n:
            c = t[i]
            if c == '"' and closing:
                return i + 1, "".join(out), dyn
            if c == "\\" and i + 1 < n and t[i + 1] in '$`"\\\n':
                out.append("" if t[i + 1] == "\n" else t[i + 1])
                i += 2
            elif c == "`":
                i, dyn = self._backtick(i + 1), True
            elif c == "$" and t[i + 1:i + 2] not in ("'", '"'):
                i, d, s = self._dollar(i)
                out.append(s)
                dyn = dyn or d
            else:
                out.append(c)
                i += 1
        if closing:
            raise Undecidable("unbalanced quote")
        return i, "".join(out), dyn

    def _dollar(self, i):
        """(end, dynamic, literal text) of a word part that starts with `$`."""
        t, n = self.t, self.n
        nxt = t[i + 1:i + 2]
        if t.startswith("$((", i) and self._arith(i + 3) is not None:
            return self._arith(i + 3, True), True, ""
        if nxt == "(":
            return self._subst(i + 2), True, ""
        if nxt == "{":
            return self._brace(i + 2), True, ""
        if nxt == "'":
            j = i + 2
            while j < n and t[j] != "'":
                j += 2 if t[j] == "\\" else 1
            if j >= n:
                raise Undecidable("unbalanced quote")
            return j + 1, True, ""
        if nxt == '"':
            j, s, d = self._dquote(i + 2, True)
            return j, d, s
        if nxt and (nxt.isalnum() or nxt in "_@*#?$!-"):
            j = i + 2
            if nxt.isalpha() or nxt == "_":
                while j < n and (t[j].isalnum() or t[j] == "_"):
                    j += 1
            return j, True, ""
        return i + 1, False, "$"

    def _brace(self, i):
        t, n, depth = self.t, self.n, 1
        while i < n:
            c = t[i]
            if c == "\\":
                i += 2
            elif c == "'":
                j = t.find("'", i + 1)
                if j < 0:
                    raise Undecidable("unbalanced quote")
                i = j + 1
            elif c == '"':
                i = self._dquote(i + 1, True)[0]
            elif c == "`":
                i = self._backtick(i + 1)
            elif c == "$":
                i = self._dollar(i)[0]
            elif c == "}":
                depth -= 1
                if not depth:
                    return i + 1
                i += 1
            else:
                i += 1
        raise Undecidable("unbalanced ${")

    def _arith(self, i, keep=False):
        """The end of `((…))` from after its `((`, or None when the first `(` closes alone: then, as in bash, it is
        a subshell. `keep` records the substitutions inside."""
        lx = self if keep else _Lexer(self.t)
        t, n, depth = self.t, self.n, 2
        while i < n:
            if t[i] == "$":
                i = lx._dollar(i)[0]
                continue
            if t[i] == "`":
                i = lx._backtick(i + 1)
                continue
            depth += {"(": 1, ")": -1}.get(t[i], 0)
            i += 1
            if depth == 1:
                return i + 1 if t.startswith(")", i) else None
        raise Undecidable("unbalanced (( ))")

    def _subst(self, i):
        toks, end = self.tokens(i, True)
        self.subs.append(toks)
        return end

    def _backtick(self, i):
        t, n, buf = self.t, self.n, []
        while i < n:
            c = t[i]
            if c == "\\" and t[i + 1:i + 2] in ("`", "$", "\\"):
                buf.append(t[i + 1])
                i += 2
            elif c == "`":
                sub = _Lexer("".join(buf))
                self.subs.append(sub.tokens(0, False)[0])
                self.subs += sub.subs
                return i + 1
            else:
                buf.append(c)
                i += 1
        raise Undecidable("unbalanced backquote")


def _group(toks, funcs=None):
    """Simple commands of a token list: reserved words, for/select word lists, case subjects and patterns,
    assignments before the command and function definitions are left out (the names defined go to `funcs`)."""
    cmds, words, dyns, targets, stdin, assigns, tdyns = [], [], [], [], [], [], []
    mode, cases, k = None, 0, 0

    def flush():
        if words or assigns or targets:  # a compound command's or a lone redirection's targets count too
            cmds.append(Cmd(words, dyns, targets, stdin, assigns, tdyns))
        for x in (words, dyns, targets, stdin, assigns, tdyns):
            x.clear()

    while k < len(toks):
        tok = toks[k]
        kind, k = tok[0], k + 1
        if mode == "pattern":
            if kind == "w" and tok[1] == "esac":
                mode, cases = None, cases - 1
            elif kind == "op" and tok[1] == ")":
                mode = None
            continue
        if kind == "here":
            stdin.append(tok[1])
            continue
        if kind == "w":
            text = tok[1]
            if mode == "for":
                mode = None if text == "do" else mode
                continue
            if mode == "case":
                if text == "in":
                    mode = "pattern"
                continue
            if not words:
                if text in ("for", "select"):
                    mode = "for"
                    continue
                if text == "case":
                    mode, cases = "case", cases + 1
                    continue
                if text == "esac":
                    cases -= 1
                    continue
                if text == "function":
                    if funcs is not None and k < len(toks) and toks[k][0] == "w":
                        funcs.add(toks[k][1])
                    k += 1
                    continue
                if text in X_RESERVED:
                    continue
                if ASSIGNMENT.match(text):
                    dyn = tok[2]
                    if text.endswith("=") and k < len(toks) and toks[k][:2] == ("op", "("):
                        while k < len(toks) and toks[k][:2] != ("op", ")"):  # an array's elements
                            dyn = dyn or (toks[k][0] == "w" and toks[k][2])
                            k += 1
                        k += 1
                        text += "(…)"
                    assigns.append((text, dyn))
                    continue
                if text == "[[":
                    while k < len(toks) and not (toks[k][0] == "w" and toks[k][1] == "]]"):
                        k += 1
                    cmds.append(Cmd(["[["], [False]))
                    k += 1
                    continue
            words.append(text)
            dyns.append(tok[2])
            continue
        op, adj = tok[1], tok[2]
        if op in X_REDIRS:
            if adj and words and words[-1].isdigit() and not dyns[-1]:
                words.pop()
                dyns.pop()
            if k >= len(toks) or toks[k][0] != "w":
                raise Undecidable("redirection without a target")
            targets.append(toks[k][1])
            tdyns.append(bool(toks[k][2]) and op != "<<<")
            if op == "<<<":
                stdin.append({"body": toks[k][1], "expand": False, "dyn": toks[k][2]})
            k += 1
            continue
        if op == "(" and len(words) == 1 and k < len(toks) and toks[k][:2] == ("op", ")"):
            if funcs is not None:
                funcs.add(words[0])
            words.clear()
            dyns.clear()
            k += 1
            continue
        flush()
        if op in X_CASE_ENDS and cases:
            mode = "pattern"
    flush()
    return cmds


def extract(text, home=None, funcs=None):
    """Every simple command `text` runs as written: also inside substitutions and heredocs; the functions it
    defines go to `funcs`. Raises Undecidable on text that is not shell (unbalanced quotes or substitutions)."""
    lx = _Lexer(text, home)
    toks = lx.tokens(0, False)[0]
    cmds = _group(toks, funcs)
    for sub in lx.subs:
        cmds += _group(sub, funcs)
    return cmds


# Local commands read approves by name: none runs another program or reaches a remote service, and local writes are
# the sandbox's. A name that is neither here nor decided by a table below goes to the caller.
LOCAL_TOOLS = frozenset("""
    (( : [ [[ awk base64 basename break bunzip2 bzcat bzip2 cat cd chmod cksum cmp column comm continue cp csplit
    cut date declare df diff diff3 dirname dirs du echo egrep exit expand export expr false fd fgrep file fmt fold
    gawk getconf getopts grep groups gunzip gzip head hexdump iconv id jobs join jq let ln local locale ls mapfile
    mawk md5 md5sum mkdir mktemp mv nawk nl nproc numfmt od paste popd pr print printenv printf ps pushd pwd read
    readarray readlink readonly realpath return rev rg rm rmdir sed seq set sha1sum sha256sum sha512sum shasum
    shift shopt shuf sleep sort split stat strings sum sw_vers tac tail tee test times touch tr tree
    true truncate tsort tty type typeset ulimit umask uname unexpand uniq unset unxz unzip uptime wait wc whence
    which whoami xxd xz xzcat yes yq zcat""".split())
# Tools that cannot write, run a program or reach the network whatever their options (bar the ones _auto_read
# refuses); at auto the rules approve a single plain command of one of these alone.
AUTO_READ = frozenset("""basename cat df diff dirname du file grep head ls pwd realpath stat tail wc which""".split())
# Variables that make a command load code or run another program, or point git, a pager or a loader elsewhere.
RISKY_ENV = re.compile(r"GIT_\w*|\w*PAGER|EDITOR|VISUAL|\w*BROWSER|PATH|LD_\w+|DYLD_\w+|BASH_ENV|ENV|PROMPT_COMMAND"
                       r"|PS4|SHELLOPTS|BASHOPTS|ZDOTDIR|HOME|XDG_CONFIG_HOME|NODE_OPTIONS|PYTHON\w*|RUBYOPT|RUBYLIB"
                       r"|PERL5OPT|PERL5LIB|PERLLIB|LESSOPEN|LESSCLOSE|KUBECONFIG|AWS_CONFIG_FILE|\w*_EXTERNAL_DIFF"
                       r"|RIPGREP_CONFIG_PATH")
SAFE_PAGERS = frozenset(["", "cat"])
ASSIGNING = frozenset(["export", "declare", "typeset", "readonly", "local", "read", "printf", "mapfile", "readarray",
                       "unset", "let", "getopts"])
PACKAGE_LOCAL = {
    "npm": {"ls", "list", "ll", "la", "why", "explain", "root", "prefix", "help", "--version", "-v"},
    "pnpm": {"ls", "list", "why", "root", "help", "--version", "-v"},
    "yarn": {"list", "why", "help", "--version", "-v"},
    "pip": {"list", "show", "freeze", "check", "help", "--version", "-V"},
    "uv": {"help", "--version", "-V"},
    "cargo": {"help", "--version", "-V", "locate-project"},
    "gem": {"list", "contents", "env", "help", "which", "--version", "-v"},
    "brew": {"list", "ls", "config", "leaves", "--prefix", "--cellar", "--repository", "--version", "-v"},
    "go": {"version", "env", "help", "fmt"},
}
PACKAGE_LOCAL["pip3"] = PACKAGE_LOCAL["pip"]
# Tools the tables below decide: an argument assembled at run time may be a subcommand or an option, so it asks.
TABLE_TOOLS = frozenset(["git", "gh", "aws", "terraform", "tofu", "kubectl", "helm", *PACKAGE_LOCAL])
GIT_GLOBAL_VALUES = frozenset(["-C", "-c", "--git-dir", "--work-tree", "--namespace", "--config-env",
                               "--super-prefix", "--attr-source"])
# Local reads whose positional words may be built at run time: none takes a word that changes what it does.
GIT_READS = frozenset("""blame cat-file describe diff diff-files diff-index diff-tree for-each-ref log ls-files ls-tree
    merge-base name-rev rev-list rev-parse shortlog show show-branch show-ref status""".split())
GIT_NETWORK = frozenset(["fetch", "pull", "clone", "ls-remote", "fetch-pack", "request-pull", "svn", "p4", "lfs",
                         "credential", "daemon", "instaweb"])
GIT_NETWORK_SUB = {"remote": {"update", "show", "prune"}, "submodule": {"update", "foreach", "sync"}}
# Subcommands that run neither hooks, an editor, a merge tool nor a command of their own; anything else (aliases
# and git-* programs included) asks.
GIT_LOCAL = frozenset("""add annotate apply archive blame branch bundle cat-file check-attr check-ignore check-mailmap
    check-ref-format cherry clean config count-objects describe diff diff-files diff-index diff-tree fast-export
    for-each-ref fsck
    get-tar-commit-id grep hash-object init log ls-files ls-tree merge-base merge-file merge-tree mailinfo mailsplit
    mktag mktree mv name-rev pack-refs prune range-diff read-tree reflog remote rerere reset restore rev-list
    rev-parse rm shortlog show show-branch show-ref sparse-checkout stash status stripspace submodule symbolic-ref tag
    unpack-file update-index update-ref var verify-commit verify-pack verify-tag version whatchanged write-tree
    format-patch""".split())
KUBECTL_GLOBALS = ("-n= --namespace= --context= --cluster= --user= --request-timeout= -v= --v= --match-server-version "
                   "--warnings-as-errors --disable-compression")
# Global options that change which server is reached, with which credentials, or that run a kubeconfig's plugins.
KUBECTL_GLOBALS_CALLER = ("--kubeconfig= -s= --server= --token= --as= --as-group= --as-uid= --certificate-authority= "
                          "--client-certificate= --client-key= --insecure-skip-tls-verify --tls-server-name= "
                          "--username= --password= --cache-dir= --profile= --profile-output=")
KUBECTL_GLOBAL_VALUES = frozenset(t[:-1] for t in (KUBECTL_GLOBALS + " " + KUBECTL_GLOBALS_CALLER).split()
                                  if t.endswith("="))
_KGET = "-o= --output= -A --all-namespaces -l= --selector= --field-selector= --chunk-size="
KUBECTL_READS = {
    "get": _KGET + " --show-labels --sort-by= --no-headers -L= --label-columns= --ignore-not-found --show-kind -w "
                   "--watch --watch-only --output-watch-events --server-print --subresource=",
    "describe": "-A --all-namespaces -l= --selector= --show-events --chunk-size=",
    "logs": "-c= --container= -f --follow --tail= --since= --since-time= --timestamps -p --previous --all-containers "
            "--prefix -l= --selector= --limit-bytes= --ignore-errors --pod-running-timeout= --max-log-requests=",
    "top": "-A --all-namespaces -l= --selector= --containers --sort-by= --no-headers --use-protocol-buffers --sum",
    "version": "-o= --output= --client",
    "api-resources": "-o= --output= --namespaced --api-group= --verbs= --sort-by= --no-headers --cached",
    "api-versions": "",
    "explain": "-o= --output= --recursive --api-version=",
}
HELM_GLOBALS = ("-n= --namespace= --kube-context= --debug --burst-limit= --qps= --registry-config= "
                "--repository-config= --repository-cache= --content-cache= --color= --colour=")
HELM_GLOBALS_CALLER = ("--kubeconfig= --kube-apiserver= --kube-token= --kube-as-user= --kube-as-group= --kube-ca-file= "
                       "--kube-insecure-skip-tls-verify --kube-tls-server-name=")
HELM_GLOBAL_VALUES = frozenset(t[:-1] for t in (HELM_GLOBALS + " " + HELM_GLOBALS_CALLER).split() if t.endswith("="))
HELM_READS = frozenset(["list", "ls", "status", "history", "version"])
HELM_READ_FLAGS = "-a --all -A --all-namespaces -o= --output= --revision= -m= --max= -q --short"


# Names of tools that can act outside the machine, their other binary names, and the words of registry and release
# actions. A command line holding one goes to the caller as an outward action, unless it is one plain known read.
OUTWARD_TOOLS = frozenset("""gh aws gcloud az terraform tofu kubectl helm docker podman npm pnpm yarn bun npx pnpx bunx
    vercel netlify fly flyctl firebase wrangler curl wget http https xh xhs scp rsync sftp ssh nc ncat
    telnet""".split())
OUTWARD_NAMES = OUTWARD_TOOLS | frozenset("""vc ntl docker-compose podman-compose git-lfs gsutil terragrunt oc eksctl
    pulumi cdk sls serverless sam rclone twine gh-pages semantic-release lerna changeset publish unpublish deploy
    dist-tag deprecate owner token release push""".split())
GIT_REMOTE_WORDS = frozenset("push send-email send-pack http-push imap-send request-pull dcommit submit".split())
DATA_FILE = re.compile(r"\.(ya?ml|jsonc?|mdx?|txt|toml|lock|tf|tfvars|hcl|ini|cfg|conf|xml|csv|tsv|log|env|properties|"
                       r"gradle|html|css|svg|png|jpg|gif|pdf)$")
NAME_SPLIT = re.compile(r"[\s;&|()<>{}`$\"'\\=,!#*?\[\]~]+")
TOKEN_SPLIT = re.compile(r"[/:@\-_.+]+")
ABOUT = (["--version"], ["-V"], ["--help"])
LOCAL_VERSION = frozenset("kubectl helm terraform tofu docker podman gh".split())  # their version/help stay local
PKG_NOT_SCRIPTS = frozenset("""dlx exec x create access team token star unstar hook profile login logout adduser org
    tag dist-tag owner deprecate publish unpublish version""".split())
GCLOUD_GLOBALS = {"--project": VALUE, "--account": VALUE, "--configuration": VALUE, "--format": VALUE,
                  "--verbosity": VALUE, "--quiet": FLAG, "-q": FLAG}
AZ_GLOBALS = {"--subscription": VALUE, "--output": VALUE, "-o": VALUE, "--only-show-errors": FLAG}
# depth-1 commands of groups whose reads sit at depth 2: there the fixed place holds a resource name
GCLOUD_DIRECT = {"compute": {"ssh", "scp", "copy-files", "connect-to-serial-port", "config-ssh", "start-iap-tunnel",
                             "reset-windows-password", "sign-url"},
                 "run": {"deploy"}, "sql": {"connect"}, "container": set(), "pubsub": set(), "iam": set(),
                 "artifacts": set(), "dns": set()}
AZ_DIRECT = {"storage": {"copy", "remove"}, "network": set(), "sql": set(), "monitor": set()}
RG_VALUE_SHORT = frozenset("efgtTABCmMjrEd")  # rg short options that take a value
SORT_VALUE_SHORT = frozenset("tkST")
TOOL_VALUE_LONG = {"rg": frozenset("""--regexp --file --glob --iglob --type --type-not --replace --max-count --context
                                      --after-context --before-context --max-depth --encoding --threads
                                      --context-separator --field-context-separator --field-match-separator
                                      --ignore-file --path-separator --pre-glob --sort --sortr --type-add --engine
                                      --color --colors --max-filesize --max-columns --dfa-size-limit
                                      --regex-size-limit""".split()),
                   "sort": frozenset("--field-separator --key --buffer-size --temporary-directory".split()),
                   "fd": frozenset("--extension --type --exclude --max-depth --size --owner --threads".split())}
AWS_NAMED_READS = {("s3", "ls"), ("s3", "cp"), ("logs", "tail"), ("logs", "filter-log-events"),
                   ("sts", "get-caller-identity"), ("configure", "list")}
TF_PLAIN_READS = frozenset("plan show validate fmt output version providers".split())
KUBECTL_EXTRA_READS = frozenset("top version explain api-resources config".split())
KUBECTL_CONFIG_READS = frozenset(["current-context", "get-contexts", "view"])
KUBECTL_REMOTE = frozenset("""-s --server --kubeconfig --token --username --password --client-certificate --client-key
    --certificate-authority --insecure-skip-tls-verify --cluster --user --tls-server-name""".split())
HELM_EXTRA_READS = frozenset("list ls status history version show get template".split())
HELM_REMOTE = frozenset("--kubeconfig --kube-apiserver --kube-token --kube-ca-file --repo --post-renderer".split())
DOCKER_READS = frozenset("ps images logs inspect version info".split())
PKG_READS = frozenset("ls list view outdated test t run run-script ci install i".split())
NPX_FLAGS = frozenset(["-y", "--yes", "-q", "--quiet", "--no-install"])
NPX_LOCAL = {"tsc": None, "jest": None, "vitest": None, "eslint": None, "prettier": None, "tsx": None, "ts-node": None,
             "biome": None, "playwright": {"test"}, "prisma": {"generate", "validate", "format"}, "turbo": {"run"}}
GCLOUD_DEPTH = {"config": 1, "storage": 1, "projects": 1, "functions": 1, "secrets": 1, "auth": 1, "services": 1,
                "compute": 2, "run": 2, "pubsub": 2, "container": 2, "sql": 2, "iam": 2, "artifacts": 2, "dns": 2}
AZ_DEPTH = {"group": 1, "vm": 1, "account": 1, "webapp": 1, "aks": 1, "keyvault": 1, "acr": 1, "storage": 2,
            "network": 2, "sql": 2, "monitor": 2}
CURL_FLAGS = frozenset("""-s --silent -S --show-error -L --location -f --fail --fail-with-body -i --include -I --head
    -v --verbose -k --insecure -# --progress-bar --no-progress-meter -g --globoff -O --remote-name -J
    --remote-header-name --compressed --http1.1 --http2 -4 --ipv4 -6 --ipv6 --create-dirs -N --no-buffer
    --location-trusted""".split())
CURL_VALUES = frozenset("""-H --header -o --output -A --user-agent -e --referer -u --user -m --max-time -w --write-out
    -x --proxy -b --cookie -c --cookie-jar -r --range -C --continue-at -E --cert --connect-timeout --retry --retry-delay
    --retry-max-time --limit-rate --resolve --cacert --capath --key --oauth2-bearer -D --dump-header --output-dir
    --url""".split())
WGET_FLAGS = frozenset("""-q --quiet -S --server-response --spider -nv --no-verbose -c --continue -N --timestamping
    --no-check-certificate -v --verbose""".split())
WGET_VALUES = frozenset("""-O --output-document --header -U --user-agent -T --timeout -t --tries -P
    --directory-prefix""".split())
HTTPIE_FLAGS = frozenset("""-v --verbose -h --headers -b --body -j --json --check-status -F --follow -I --ignore-stdin
    -q --quiet -S --stream -d --download --all""".split())
HTTPIE_VALUES = frozenset("""-a --auth -A --auth-type --timeout -o --output --verify --cert --cert-key -p --print
    --pretty -s --style --proxy""".split())

HTTP_READ_METHODS = frozenset(["GET", "HEAD"])
PYTHON = re.compile(r"python(\d+(\.\d+)*)?|pypy\d*")
PYTHON_LOCAL_MODULES = frozenset(["json.tool", "tokenize", "ast", "dis", "py_compile", "tabnanny"])
CODE_FLAGS = {"python": ("-c",), "node": ("-e", "--eval", "-p", "--print"), "ruby": ("-e",), "perl": ("-e", "-E"),
              "php": ("-r",)}
VERSION_FLAGS = {"python": ("--version", "-V", "-VV", "--help", "-h"), "node": ("--version", "-v", "--help", "-h"),
                 "ruby": ("--version", "-v", "--help", "-h"), "perl": ("--version", "-v", "-V", "-h"),
                 "php": ("--version", "-v", "--help", "-h")}
SHELLS = frozenset(["sh", "bash", "zsh", "dash", "ksh"])
WRAPPERS = {  # options that take a value, then the command (timeout: also its duration)
    "env": {"-u", "--unset", "-C", "--chdir", "-P"},
    "sudo": {"-u", "-g", "-h", "-p", "-C", "-D", "-r", "-t", "-U", "-T"},
    "timeout": {"-s", "--signal", "-k", "--kill-after"},
    "nice": {"-n", "--adjustment"},
    "nohup": set(), "time": set(), "builtin": set(), "command": set(), "setsid": set(),
    "exec": {"-a"},
    "stdbuf": {"-i", "-o", "-e"},
    "arch": {"-arch", "-e", "-d"},
    "xargs": {"-I", "-J", "-L", "-n", "-P", "-s", "-d", "-E", "-a", "-R", "-S", "--max-args", "--max-procs",
              "--max-lines", "--delimiter", "--arg-file", "--eof", "--replace", "--max-chars"},
}
XARGS_REPLACE = frozenset(["-I", "-J", "--replace", "-i"])
FD_EXEC = frozenset(["-x", "--exec", "-X", "--exec-batch"])
FD_VALUE_SHORT = frozenset("tedESjoc")  # short options that take a value: the rest of a cluster is that value
# Options of local tools that run a program of the caller's choosing.
PROGRAM_OPTIONS = {"rg": ("--pre", "--hostname-bin"), "split": ("--filter",), "sort": ("--compress-program",),
                   "diff3": ("--diff-program",)}


def _worst(decisions, reason):
    for test in (lambda d: d.verdict == "deny", lambda d: d.outward, lambda d: d.verdict == "caller"):
        for d in decisions:
            if test(d):
                return d
    return Decision("approve", reason)


SED_UNPARSED = "a sed script that does not parse here"  # as the other -i reading, sed would reject it


def _sed_scripts(args, dyn):
    """sed's scripts as (text, built at run time, maybe): every -e, else the first operand; `maybe` marks the word
    BSD would run after taking the first as -i's suffix. None when one comes from a file or the options leave it
    unclear which word is the script."""
    scripts, k, given, suffix, ended = [], 0, False, None, False
    while k < len(args):
        a = args[k]
        nxt = (args[k + 1], dyn[k + 1]) if k + 1 < len(args) else ("", False)
        if dyn[k] and re.fullmatch(r"--?(=.*)?", a):
            return None  # `--"$x"`, `-"$o"`: the option itself is built at run time
        if a == "--":
            k, ended = k + 1, True
            break
        if not a.startswith("-") or a == "-":
            break
        if a.startswith("--"):
            flag, eq, val = a.partition("=")
            if len(flag) > 2 and "--file".startswith(flag):
                return None
            if len(flag) > 2 and "--expression".startswith(flag):
                scripts.append((val, dyn[k], False) if eq else (*nxt, False))
                given, k = True, k + (1 if eq else 2)
            elif len(flag) > 2 and "--line-length".startswith(flag):
                k += 1 if eq else 2
            else:
                k += 1
            continue
        body, k = a[1:], k + 1
        for j, ch in enumerate(body):
            rest = body[j + 1:]
            if ch == "f":
                return None
            attached = rest or dyn[k - 1]  # `-e"$x"`: the value is in this word
            if ch == "e":
                scripts.append((rest, dyn[k - 1], False) if attached else (*nxt, False))
                given, k = True, k + (0 if attached else 1)
                break
            if ch == "l":
                k += 0 if attached else 1
                break
            if ch in "iI":
                # BSD takes the next word as the backup suffix, GNU does not: both readings are checked below
                if not attached and k < len(args) and not args[k].startswith("-"):
                    suffix = k
                break
        else:
            if dyn[k - 1]:
                return None  # `-n"$o"`: the expansion may add options
    ends = [j for j in range(k + 1, len(args)) if args[j] == "--" and not dyn[j]]
    if not ended and any(a.startswith("-") and a != "-" for a in args[k + 1:ends[0] if ends else len(args)]):
        return None  # GNU reads options after the operands too, up to a --
    if not given and k < len(args):
        scripts.append((args[k], dyn[k], False))
        m = k + 1 + (k + 1 in ends)  # BSD: -i SUFFIX -- SCRIPT
        if suffix == k and m < len(args):
            scripts.append((args[m], dyn[m], True))
    return scripts


def _sed_why(script, loose=False):
    """Why a sed script runs a command or writes a file, or None; a script that does not parse asks. `loose`: the
    script had expansions, which the text leaves out, so an address part may be missing."""
    s, i, n = script, 0, len(script)

    def regex_end(i, d, brackets=True):
        while i < n and s[i] != d:
            if brackets and s[i] == "[":  # a delimiter inside a bracket expression does not end the regex
                j = i + 1 + (s[i + 1:i + 2] == "^")
                j += s[j:j + 1] == "]"
                while j < n and s[j] != "]":
                    j = s.find(s[j + 1] + "]", j + 2) + 2 if s[j] == "[" and s[j + 1:j + 2] in (":", ".", "=") \
                        else j + 1
                    if j < 2:
                        raise ValueError
                i = j + 1
                continue
            i += 2 if s[i] == "\\" else 1
        if i >= n:
            raise ValueError
        return i + 1

    def skip(i, stop):
        while i < n and s[i] not in stop:
            i += 2 if s[i] == "\\" else 1
        return i

    try:
        while i < n:
            if s[i] in " \t\n;{}":
                i += 1
                continue
            if s[i] == "#":
                i = skip(i, "\n")
                continue
            for part in (0, 1):
                if s[i].isdigit():
                    while i < n and (s[i].isdigit() or s[i] == "~"):
                        i += 1
                elif s[i] == "$":
                    i += 1
                elif s[i] == "/" or (s[i] == "\\" and i + 1 < n):
                    i = regex_end(i + 1, "/") if s[i] == "/" else regex_end(i + 2, s[i + 1])
                    while i < n and s[i] in "IM":
                        i += 1
                elif part and s[i] in "+~":
                    i += 1
                    while i < n and s[i].isdigit():
                        i += 1
                elif part and not loose:
                    raise ValueError
                while i < n and s[i] in " \t":
                    i += 1
                if part or i >= n or s[i] != ",":
                    break
                i += 1
                while i < n and s[i] in " \t":
                    i += 1
                if i >= n:
                    raise ValueError
            while i < n and s[i] in " \t!":
                i += 1
            if i >= n:
                raise ValueError
            c, i = s[i], i + 1
            if c == "e":
                return "runs a command"
            if c in "wW":
                return "writes a file"
            if c in "{}" or c in "=dDgGhHnNpPxzF":
                continue
            if c in "rRaic":
                i = skip(i, "\n")
            elif c in ":btTv":
                i = skip(i, "\n;")
            elif c in "qQlL":
                while i < n and (s[i].isdigit() or s[i] in " \t"):
                    i += 1
            elif c in "sy":
                if i >= n or s[i] in "\\\n":
                    raise ValueError
                d = s[i]
                i = regex_end(regex_end(i + 1, d, c == "s"), d, False)  # a replacement or y string has none
                while c == "s" and i < n and s[i] not in ";\n}":
                    if s[i] == "e":
                        return "runs a command"
                    if s[i] == "w":
                        return "writes a file"
                    if not (s[i].isalnum() or s[i] in " \t"):
                        raise ValueError
                    i += 1
            else:
                raise ValueError
    except ValueError:
        return SED_UNPARSED
    return None


AWK_LONG_VALUE = ("--field-separator", "--assign")


def _awk_programs(args, dyn):
    """awk's programs as (text, built at run time): every -e/--source, else the first operand. None when one comes
    from a file or an option that might supply one is not fully recognised."""
    if any(re.match(r"-f|--fi(le?)?(=|$)", a) for a in args):
        return None  # a program file, wherever it stands
    progs, k, given = [], 0, False
    while k < len(args):
        a = args[k]
        nxt = (args[k + 1], dyn[k + 1]) if k + 1 < len(args) else ("", False)
        if a == "--":
            k += 1
            break
        if not a.startswith("-") or a == "-":
            break
        if a.startswith("--"):
            flag, eq, val = a.partition("=")
            if flag == "--source":
                progs.append((val, dyn[k]) if eq else nxt)
                given = True
            elif flag not in AWK_LONG_VALUE and (eq or any(o.startswith(flag) for o in (
                    "--file", "--source", "--exec", "--include", "--load", *AWK_LONG_VALUE))):
                return None  # gawk accepts abbreviations
            k += 1 if eq or flag not in ("--source", *AWK_LONG_VALUE) else 2
            continue
        body, k = a[1:], k + 1
        for j, ch in enumerate(body):
            rest = body[j + 1:]
            if ch in "fEilW":
                return None
            if ch in "eFv":
                attached = rest or dyn[k - 1]  # `-F"$s"`: the value is in this word
                if ch == "e":
                    progs.append((rest, dyn[k - 1]) if attached else nxt)
                    given = True
                k += 0 if attached else 1
                break
    if not given and k < len(args):
        progs.append((args[k], dyn[k]))
    return progs


FIND_VALUE = frozenset("""-name -iname -path -ipath -wholename -iwholename -regex -iregex -lname -ilname -type -xtype
    -user -group -uid -gid -perm -size -mtime -atime -ctime -mmin -amin -cmin -Btime -Bmin -newer -anewer -cnewer
    -samefile -links -inum -maxdepth -mindepth -fstype -flags""".split())


def _find_dynamic_predicate(args, dyn):
    """A word built at run time where find expects a predicate: it may be -delete or -exec."""
    k = 0
    while k < len(args) and args[k] in ("-H", "-L", "-P", "-E", "-X", "-s", "-x", "-d", "-f"):
        if args[k] == "-f" and k + 1 < len(dyn) and dyn[k + 1] is True:
            return "find -f with a path that splits at run time"
        k += 2 if args[k] == "-f" else 1
    while k < len(args) and not args[k].startswith("-") and args[k] not in ("(", "!", ")", ","):
        if dyn[k] is True or dyn[k] and not args[k]:  # split, or no literal start: it may expand to a predicate
            return "find with a path built at run time"
        k += 1
    while k < len(args):
        if dyn[k]:
            return "find with a predicate built at run time"
        if args[k] in FIND_EXEC:
            while k < len(args) and args[k] not in (";", "+"):
                if dyn[k] is True:  # it may split into `;` and another -exec
                    return "find -exec with a word that splits at run time"
                k += 1
        if args[k:k + 1] and args[k] in FIND_VALUE and k + 1 < len(dyn) and dyn[k + 1] is True:
            return "find with a predicate value that splits at run time"
        k += 2 if args[k:k + 1] and args[k] in FIND_VALUE else 1
    return None


def _ansi_c(text):
    """`$'…'` strings with their escapes decoded, so `$'\\x67h'` shows as `gh`."""
    def dec(m):
        return re.sub(r"\\(x[0-9A-Fa-f]{1,2}|u[0-9A-Fa-f]{1,4}|U[0-9A-Fa-f]{1,8}|[0-7]{1,3})",
                      lambda e: chr(int(e.group(1)[1:], 16) if e.group(1)[0] in "xuU" else int(e.group(1), 8)),
                      m.group(1))
    return re.sub(r"\$'((?:[^'\\]|\\.)*)'", dec, text)


def outward_name(text, tokens=True):
    """The first outward name the text holds, in the text as written, with line continuations joined, with quotes
    and backslashes removed, and with `$'…'` decoded; else None. A word matches whole and by its path's parts and
    name tokens, except a data or document file, which matches only whole (and every word when not `tokens`)."""
    words = set()
    for variant in _variants(text):
        for w in NAME_SPLIT.split(variant):
            if w:
                words.update((w, w.lstrip("-")))  # `--deploy` names deploy
                if tokens and not DATA_FILE.search(w):
                    words.update(TOKEN_SPLIT.split(w))
    hit = words & OUTWARD_NAMES
    if hit:
        return min(hit)
    if "git" in words and words & GIT_REMOTE_WORDS:
        return "git " + min(words & GIT_REMOTE_WORDS)
    if "git" in words and "lfs" in words and words & {"lock", "unlock"}:
        return "git lfs"
    return None


def _variants(text, fold=True):
    """The text as written, with line continuations joined, with quotes and backslashes removed, and with `$'…'`
    decoded; casefolded unless not `fold`, and a URL's scheme blanked (it is no command)."""
    for variant in (text, text.replace("\\\n", ""), re.sub(r"[\"'\\]", "", text), _ansi_c(text)):
        yield re.sub(r"https?://", " ", variant.casefold() if fold else variant)


def git_verb_built(text):
    """A git word whose subcommand is built at run time or comes from xargs, in any text variant: so a shell body,
    eval or env -S string counts however it is quoted."""
    for variant in _variants(text, fold=False):  # option letters keep their case: xargs -I is not -i
        for seg in re.split(r"[;&|(){}<>\n]", variant):
            words = seg.split()
            for i, w in enumerate(words):
                if w.lstrip("!").rsplit("/", 1)[-1].casefold() != "git":
                    continue
                sub = _git_head(words[i + 1:])[0]
                before = words[:i]
                reps = _xargs_replace(before) if "xargs" in [b.rsplit("/", 1)[-1] for b in before] else None
                if sub is not None and re.search(r"[$`]", sub) or \
                        reps is not None and (not sub or any(r in sub for r in reps)):
                    return True
    return False


def _xargs_replace(words):
    """The replace strings of the xargs among `words` ({} for -i/--replace)."""
    reps, k = set(), 0
    while k < len(words):
        a = words[k]
        if a in ("-I", "-J") and k + 1 < len(words):
            reps.add(words[k + 1])
            k += 1
        elif a[:2] in ("-I", "-J") and len(a) > 2:
            reps.add(a[2:])
        elif a in ("-i", "--replace"):
            reps.add("{}")
        elif a.startswith("--replace="):
            reps.add(a.partition("=")[2])
        elif a.startswith("-i") and len(a) > 2:
            reps.add(a[2:])
        k += 1
    return {r for r in reps if r}


def _plain_argv(text):
    """The words of one plain simple command as [(word, dynamic)], or None: no operator, newline, redirection,
    substitution, glob, comment or assignment, a literal unqualified name, and expansions only inside double quotes,
    each staying one word."""
    words, cur, dyn, have, quote, i, n = [], [], False, False, None, 0, len(text.rstrip(" \t\n"))
    while i < n and text[i] in " \t":
        i += 1
    while i < n:
        ch = text[i]
        if quote == "'":
            if ch == "'":
                quote = None
            else:
                cur.append(ch)
        elif ch == "\\" and i + 1 < n and text[i + 1] == "\n":
            i += 1  # a line continuation, as the shell reads it
        elif quote == '"':
            if ch == '"':
                quote = None
            elif ch == "\\" and i + 1 < n and text[i + 1] in '$`"\\':
                i += 1
                cur.append(text[i])
            elif ch == "`" or (ch == "$" and re.match(r"\$(\(|@|\{[!#@]|\{[^}]*\[[@*]\]|$)", text[i:n])):
                return None
            else:
                dyn = dyn or ch == "$"
                cur.append(ch)
        elif ch in "'\"":
            quote, have = ch, True
        elif ch == "\\" and i + 1 < n:
            i += 1
            cur.append(text[i])
        elif ch in " \t":
            if cur or have:
                words.append(("".join(cur), dyn))
            cur, dyn, have = [], False, False
        elif ch in ";&|()<>{}`$*?[]\n\\" or (ch in "#~" and not cur and not have):
            return None
        else:
            cur.append(ch)
        i += 1
    if quote:
        return None
    if cur or have:
        words.append(("".join(cur), dyn))
    if not words or words[0][1] or "/" in words[0][0] or re.match(r"[A-Za-z_]\w*\+?=", words[0][0]):
        return None
    return words


def _dynamic_allowed(name, words, k):
    """A double-quoted expansion only in a header value or in a URL after a literal `scheme://host/`."""
    w = words[k][0]
    head = w[:w.index("$")] if "$" in w else w
    if re.match(r"https?://[^/$]+/", head):
        return True
    prev = words[k - 1][0] if k else ""
    if name in ("curl", "wget"):
        return ":" in head and (prev in ("-H", "--header") or head.startswith(("-H", "--header=")))
    return name in ("http", "https", "xh", "xhs") and bool(re.match(r"[A-Za-z0-9-]+:[^=@]", head + " "))


def _docker_read(args):
    k = 0
    while k < len(args) and args[k].startswith("-"):
        flag, eq, val = args[k].partition("=")
        if flag not in ("--context", "-c") or (val if eq else args[k + 1:k + 2] and args[k + 1]) != "default":
            return False
        k += 1 if eq else 2
    if k >= len(args):
        return False
    verb, rest = args[k], args[k + 1:]
    if verb == "compose":
        j = 0
        while j < len(rest) and rest[j] in ("-f", "--file", "-p", "--project-name"):
            j += 2
        verb, rest = (rest[j], rest[j + 1:]) if j < len(rest) else ("", [])
        if verb not in ("ps", "logs", "config"):
            return False
    elif verb not in DOCKER_READS:
        return False
    return not any(a.partition("=")[0] in ("-H", "--host", "--context") for a in rest)


def _npx_read(args):
    k = 0
    while k < len(args) and args[k] in NPX_FLAGS:
        k += 1
    if k >= len(args):
        return False
    pkg = args[k]
    pkg = "@" + pkg[1:].partition("@")[0] if pkg.startswith("@") else pkg.partition("@")[0]
    if pkg not in NPX_LOCAL:
        return False
    rest = args[k + 1:]
    need = NPX_LOCAL[pkg]
    return (need is None or bool(rest) and rest[0] in need) and outward_name(" ".join(rest)) is None


def _cloud_read(args, depths, verbs, globals_, direct):
    """The verb at a fixed place: after a known group's fixed number of words, before any option but known global
    ones; not when the group has a direct command there."""
    k = 0
    while k < len(args) and args[k].partition("=")[0] in globals_:
        k += 1 if globals_[args[k].partition("=")[0]] == FLAG or "=" in args[k] else 2
    args = args[k:]
    if not args or args[0] not in depths:
        return False
    depth = depths[args[0]]
    head = args[:depth + 1]
    if len(head) <= depth or any(a.startswith("-") for a in head) or head[depth] not in verbs:
        return False
    if depth > 1 and head[1] in direct.get(args[0], ()):
        return False
    if head[depth] in ("get-value", "ls") and args[0] not in ("config", "storage"):
        return False
    return not any(a.partition("=")[0] == "--flags-file" for a in args)


def _options_read(args, flags, values, short_flags, short_values, positional):
    """Every option known and harmless (a short cluster read letter by letter), and every operand accepted."""
    k = 0
    while k < len(args):
        a = args[k]
        if a == "-" or not a.startswith("-"):
            if not positional(a):
                return False
        elif a.startswith("--"):
            flag, eq, _ = a.partition("=")
            if flag in values:
                if flag == "--url" and not positional(a.partition("=")[2] if eq else args[k + 1:k + 2] and args[k + 1]):
                    return False
                k += 0 if eq else 1
            elif flag not in flags or eq:
                return False
        elif a in flags:
            pass
        else:
            for j, c in enumerate(a[1:]):
                if c in short_values:
                    k += 0 if a[j + 2:] else 1
                    break
                if c not in short_flags:
                    return False
        k += 1
    return k == len(args)


def _url(word):
    return bool(word) and (word.startswith(("http://", "https://")) or
                           bool(re.match(r"(localhost|127\.0\.0\.1)(:\d+)?(/|$)", word)))


def _curl_read(args):
    if any(a.startswith("@") or re.match(r"-[A-Za-z#]*[HoAeumwxbcrCED]@|--[\w-]+=@", a) for a in args):
        return False  # a value read from a file is sent
    args = list(args)
    for k in range(len(args) - 1, -1, -1):  # an explicit GET or HEAD is still a read
        if args[k] in ("-X", "--request") and args[k + 1:k + 2] in (["GET"], ["HEAD"]):
            del args[k:k + 2]
        elif args[k] in ("-XGET", "-XHEAD", "--request=GET", "--request=HEAD"):
            del args[k]
    return _options_read(args, CURL_FLAGS, CURL_VALUES, set("sSLfiIvk#OJg46N"), set("HoAeumwxbcrCED"), _url)


def _wget_read(args):
    return _options_read(args, WGET_FLAGS, WGET_VALUES, set("qScNv"), set("OUTtP"), _url)


def _httpie_read(args):
    pos = []
    if not _options_read(args, HTTPIE_FLAGS, HTTPIE_VALUES, set("vhbjFIqSd"), set("aAops"),
                         lambda a: pos.append(a) or True):
        return False
    if pos and re.fullmatch(r"[A-Za-z]+", pos[0]) and len(pos) > 1:
        if pos[0].upper() not in HTTP_READ_METHODS:
            return False
        pos = pos[1:]
    # after the URL only query items (`a==b`) and headers (`H:v`), never data, a file or a raw body
    return bool(pos) and _url(pos[0]) and all(re.match(r"[^:=@]+(==|:(?!=))", a) and not re.search(r"[@\\]", a)
                                              for a in pos[1:])


# Tools with options that run a program: a word built at run time must not be able to become an option.
LITERAL_OPTIONS = frozenset(["fd", "rg", "diff", "diff3", "split", "sort"])


def _options_end(name, args, dyn=()):
    """Where a tool's options end: the first `--` that is not the value of an option before it."""
    shorts = {"rg": RG_VALUE_SHORT, "fd": FD_VALUE_SHORT, "sort": SORT_VALUE_SHORT}.get(name, frozenset())
    longs = TOOL_VALUE_LONG.get(name, frozenset())
    k = 0
    while k < len(args):
        a = args[k]
        if a == "--" and not (dyn[k:k + 1] and dyn[k]):
            return k
        if a in longs or (a[:1] == "-" and a[1:2] not in ("-", "") and a[-1] in shorts and
                          all(c not in shorts for c in a[1:-1])):
            k += 1  # the next word is this option's value, `--` included
        k += 1
    return len(args)


def _option_built(name, args, dyn):
    """A word built at run time before the end of options that may become an option: it splits into words
    (unquoted, or `"$@"`), or it has no literal start, or starts with `-`."""
    end = _options_end(name, args, dyn)
    for a, d in zip(args[:end], dyn):
        if d and not a.startswith(("<(", ">(")) and (d is True or not a or a.startswith("-")):
            return True
    return False


def _diff_paginates(args):
    """Apple's diff -l / --paginate pipes its output through pr."""
    for a in args:
        if a == "--":
            return False
        if a.startswith("--") and len(a.partition("=")[0]) > 2 and "--paginate".startswith(a.partition("=")[0]) or \
                a[:1] == "-" and a[1:2] != "-" and "l" in a:
            return True
    return False


def _risky_assignment(name, value):
    if not RISKY_ENV.fullmatch(name):
        return None
    if name.endswith("PAGER") and value in SAFE_PAGERS:
        return None
    return f"sets {name}"


def _after_options(args, values):
    """The index after a wrapper's own options; `values` are the options that take an argument."""
    k = 0
    while k < len(args):
        a = args[k]
        if a == "--":
            return k + 1
        if not a.startswith("-") or a == "-":
            break
        k += 2 if a in values else 1
    return k


def _git_head(args):
    """(subcommand, its arguments, the -c / --config-env values, an option that asks) of git's argv after the
    name."""
    k, configs, why = 0, [], None
    while k < len(args) and args[k].startswith("-"):
        a = args[k]
        if a in ("-c", "--config-env"):
            configs.append(args[k + 1] if k + 1 < len(args) else "")
        elif a.startswith("--config-env="):
            configs.append(a.partition("=")[2])
        elif a.startswith("-c"):
            configs.append(a[2:])
        elif a.startswith("--exec-path="):
            why = "git --exec-path runs git programs from another directory"
        k += 2 if a in GIT_GLOBAL_VALUES else 1
    return (args[k] if k < len(args) else None), args[k + 1:], configs, why


def _tool_verb(args, values):
    """(verb, its arguments, the options before it) for a tool whose global options precede the verb."""
    k = 0
    while k < len(args) and args[k].startswith("-") and args[k] != "-":
        a = args[k]
        k += 2 if a in values else 1
    return (args[k] if k < len(args) else None), args[k + 1:], args[:k]


def _pflag(spec):
    return Flags(spec, abbrev=False, pflag=True, pbool=True)


KUBECTL_FLAGS = {v: _pflag(f"{spec} {KUBECTL_GLOBALS}") for v, spec in KUBECTL_READS.items()}
KUBECTL_CALLER = _pflag(KUBECTL_GLOBALS_CALLER)
HELM_FLAGS = _pflag(f"{HELM_READ_FLAGS} {HELM_GLOBALS}")
HELM_CALLER = _pflag(HELM_GLOBALS_CALLER)


def _submitted(seg):
    """A segment's normalised words under the name it was run by (`tofu`, not the table it is decided by)."""
    return [seg.argv[0].rsplit("/", 1)[-1].casefold(), *seg.norm[1:]]


def _caller_option(args, caller):
    """The first option `caller` lists (an option anywhere, as cobra reads them), or None."""
    for a in args:
        if a == "--":
            return None
        if a.startswith("--") and a[2:].partition("=")[0] in caller.long:
            return a.partition("=")[0]
        if a.startswith("-") and not a.startswith("--") and a[1:2] in caller.short:
            return a[:2]
    return None


# --- decisions ------------------------------------------------------------------------------------------------------

# Appended to the judge's system prompt (the runtime drops it on resume): the rules catch only the known outward
# actions.
JUDGE_INSTRUCTIONS = ("Never approve an action that reaches outside this machine and changes something there: "
                      "pushing, publishing, deploying, writing to pull requests or issues, changing cloud or cluster "
                      "resources, or HTTP requests that write. That includes such actions inside scripts or tools "
                      "you can see into. Require approval for them, so the user decides.")


class Decision:
    """`verdict`: deny, approve, judge or caller. `stage`: rule, judge, caller, timeout or stop. `outward`: a known
    outward action, which goes to the caller whatever the judge says."""
    __slots__ = ("verdict", "reason", "stage", "judge", "reused", "outward")

    def __init__(self, verdict, reason="", stage="rule", judge=None, outward=False):
        self.verdict, self.reason, self.stage, self.judge = verdict, reason, stage, judge
        self.reused, self.outward = False, outward

    def __repr__(self):
        return f"Decision({self.verdict}, {self.reason!r}, {self.stage})"


def _get(obj, *names, default=None):
    """Field access over dicts and objects, snake_case or camelCase."""
    for name in names:
        if isinstance(obj, dict):
            if name in obj:
                return obj[name]
        elif obj is not None and hasattr(obj, name):
            return getattr(obj, name)
    return default


def _value(x):
    return getattr(x, "value", x)


def judge_verdict(invocation):
    """Plan §4 `judge_verdict`: (approve|caller, judge record or None). Only completed + approve approves."""
    a = _get(invocation, "assisted_approval_assessment", "assistedApprovalAssessment")
    if a is None:
        return "caller", None
    status = _value(_get(a, "status"))
    judge = {"status": status, "recommendation": None, "rationale": None}
    if status == "completed":
        rec = _value(_get(a, "recommendation"))
        rec = _value(_get(rec, "value", default=rec)) if isinstance(rec, dict) else rec
        judge.update(recommendation=rec, rationale=_get(a, "rationale"))
        return ("approve" if rec == "approve" else "caller"), judge
    if status in ("excluded", "not-run"):
        judge["reason"] = _get(a, "reason")
    elif status == "failed":
        judge.update(reason=_get(a, "reason"), message=_get(a, "message"))
    return "caller", judge


class ApprovalError(Exception):
    def __init__(self, error, **fields):
        super().__init__(error)
        self.payload = {"error": error, **fields}


class Approval:
    def __init__(self, aid, record, deadline):
        self.id, self.record, self.deadline = aid, record, deadline
        self.resolution = None   # caller, timeout, stop, interrupt, deadline
        self.verdict = None      # approve or deny
        self.reason = ""
        self.future = None
        self.loop = None


class Approvals:
    """Pending caller approvals (plan §1 Caller decisions): ids a1, a2, …; the first resolution wins under one lock;
    a caller answer after the approval's wall-clock deadline resolves it as a timeout and is refused. `on_change`
    gets the pending list after every add or resolution; `on_event(kind, approval)` ("add" or "resolve") is called
    after it, outside the lock, so the resolution is recorded before the caller's answer returns."""

    def __init__(self, timeout=600, run_deadline=None, clock=time.time, on_change=None, on_event=None):
        self.timeout, self.run_deadline, self.clock, self.on_change = timeout, run_deadline, clock, on_change
        self.on_event = on_event
        self.lock = threading.Lock()
        self.items = {}
        self.seq = 0

    def _publish(self, events=()):
        if self.on_change:
            self.on_change(self.pending())
        if self.on_event:
            for kind, a in events:
                self.on_event(kind, a)

    def pending(self):
        with self.lock:
            items = list(self.items.values())
        return [dict(a.record, id=a.id, deadline=a.deadline) for a in items if a.resolution is None]

    def add(self, record):
        """A new pending approval, or one already denied when under APPROVAL_MARGIN seconds of the run are left."""
        with self.lock:
            now = self.clock()
            self.seq += 1
            deadline = now + self.timeout
            if self.run_deadline is not None:
                deadline = min(deadline, self.run_deadline - APPROVAL_MARGIN)
            a = Approval(f"a{self.seq}", dict(record), deadline)
            self.items[a.id] = a
            events = [("add", a)]
            if deadline <= now:
                self._settle(a, "deny", "deadline", "Less than 60 s of the run are left, so this call was denied.")
                events.append(("resolve", a))
        self._publish(events)
        return a

    def _settle(self, a, verdict, resolution, reason):
        a.verdict, a.resolution, a.reason = verdict, resolution, reason
        if a.future is not None and not a.future.done():
            a.loop.call_soon_threadsafe(lambda f=a.future: f.done() or f.set_result(None))

    def resolve(self, aid, verdict, reason=None):
        """A caller answer. Raises ApprovalError for an unknown id or an approval already resolved."""
        with self.lock:
            a = self.items.get(aid)
            if a is None:
                raise ApprovalError("unknown approval id", id=aid)
            if a.resolution is None and self.clock() >= a.deadline:
                self._settle(a, "deny", "timeout", TIMEOUT_FEEDBACK.format(n=self._waited(a)))
                changed = True
            else:
                changed = False
            if a.resolution is not None:
                err = ApprovalError("approval already resolved", resolution=a.resolution, id=aid)
            else:
                text = reason or ("Approved by the caller." if verdict == "approve" else "Denied by the caller.")
                self._settle(a, verdict, "caller", text)
                err = None
        if err is not None:
            if changed:
                self._publish([("resolve", a)])
            raise err
        self._publish([("resolve", a)])
        return a

    def deny_only(self, reason=None):
        """`deny` without --id: the only pending approval."""
        with self.lock:
            open_ = [a for a in self.items.values() if a.resolution is None]
        if len(open_) != 1:
            raise ApprovalError("no pending approval" if not open_ else "several approvals are pending; pass --id",
                                pending=[a.id for a in open_])
        return self.resolve(open_[0].id, "deny", reason)

    def expire(self):
        """Resolves every approval whose deadline has passed as a timeout; returns them."""
        out = []
        with self.lock:
            now = self.clock()
            for a in self.items.values():
                if a.resolution is None and now >= a.deadline:
                    self._settle(a, "deny", "timeout", TIMEOUT_FEEDBACK.format(n=self._waited(a)))
                    out.append(a)
        if out:
            self._publish([("resolve", a) for a in out])
        return out

    def end(self, resolution, reason):
        """stop, interrupt or the run deadline: denies every pending approval."""
        out = []
        with self.lock:
            for a in self.items.values():
                if a.resolution is None:
                    self._settle(a, "deny", resolution, reason)
                    out.append(a)
        if out:
            self._publish([("resolve", a) for a in out])
        return out

    def _waited(self, a):
        return int(round(a.deadline - a.record.get("created", a.deadline - self.timeout)))

    async def wait(self, a):
        """Waits for the first resolution of `a`; a timeout resolves it."""
        loop = asyncio.get_running_loop()
        with self.lock:
            if a.resolution is None:
                a.loop, a.future = loop, loop.create_future()
        while a.resolution is None:
            left = a.deadline - self.clock()
            if left <= 0:
                self.expire()
                break
            try:
                await asyncio.wait_for(asyncio.shield(a.future), timeout=min(left, 5.0))
            except asyncio.TimeoutError:
                pass
        return a


class QuestionError(Exception):
    def __init__(self, error, **fields):
        super().__init__(error)
        self.payload = {"error": error, **fields}


class Question:
    def __init__(self, qid, text, choices, allow_freeform, deadline):
        self.id, self.text, self.choices, self.allow_freeform = qid, text, list(choices), allow_freeform
        self.deadline = deadline
        self.resolution = None   # caller, timeout, stop, interrupt, deadline, clamped, auto
        self.answer, self.was_freeform = None, None
        self.future = None
        self.loop = None

    def record(self):
        return {"id": self.id, "text": self.text, "choices": self.choices, "allow_freeform": self.allow_freeform,
                "deadline": self.deadline}

    @property
    def answered_by(self):
        """The summary's caller|timeout|auto: stop, interrupt and the run deadline give the timeout answer."""
        return {None: None, "caller": "caller", "auto": "auto"}.get(self.resolution, "timeout")


class Questions:
    """ask_user questions waiting for the caller (plan §1 Caller decisions): ids q1, q2, …; the engine asks one at a
    time. No answer by the question's deadline (the ask timeout, never past the run deadline minus 60 s) gives
    FALLBACK_ANSWER and a warning; after one timeout or MAX_QUESTIONS questions later ones get it at once. Callbacks
    as in Approvals."""

    def __init__(self, timeout=300, run_deadline=None, clock=time.time, on_change=None, on_event=None):
        self.timeout, self.run_deadline, self.clock = timeout, run_deadline, clock
        self.on_change, self.on_event = on_change, on_event
        self.lock = threading.Lock()
        self.items = {}
        self.seq = 0
        self.timed_out = False
        self.warnings = []
        self.generation = 0  # bumped by end(): a handler that arrived before a stop or interrupt is answered at once

    def _publish(self, events=()):
        if self.on_change:
            self.on_change(self.pending())
        if self.on_event:
            for kind, q in events:
                self.on_event(kind, q)

    def pending(self):
        """The question waiting for the caller, as its record, or None."""
        with self.lock:
            open_ = [q for q in self.items.values() if q.resolution is None]
        return open_[0].record() if open_ else None

    def add(self, text, choices=(), allow_freeform=True):
        with self.lock:
            now = self.clock()
            self.seq += 1
            deadline = now + self.timeout
            if self.run_deadline is not None:
                deadline = min(deadline, self.run_deadline - APPROVAL_MARGIN)
            q = Question(f"q{self.seq}", text if isinstance(text, str) else str(text),
                         [str(c) for c in choices or []], allow_freeform is not False, deadline)
            self.items[q.id] = q
            events = [("add", q)]
            if self.timed_out or self.seq > MAX_QUESTIONS:
                self._settle(q, "auto", FALLBACK_ANSWER, True)
                events.append(("resolve", q))
            elif deadline <= now:  # the run deadline clamp left no time to ask
                self._settle(q, "clamped", FALLBACK_ANSWER, True)
                events.append(("resolve", q))
        self._publish(events)
        return q

    def _settle(self, q, resolution, answer, was_freeform):
        q.resolution, q.answer, q.was_freeform = resolution, answer, was_freeform
        if resolution in ("timeout", "deadline", "clamped"):
            self.timed_out = True
            why = {"timeout": "no answer in time", "deadline": "the run reached its deadline",
                   "clamped": "less than 60 s of the run were left"}[resolution]
            self.warnings.append(f"question {q.id} was answered by the fallback with no caller answer ({why}); the "
                                 "model was told to decide itself")
        if q.future is not None and not q.future.done():
            q.loop.call_soon_threadsafe(lambda f=q.future: f.done() or f.set_result(None))

    def answer(self, qid=None, text=None, choice=None):
        """A caller answer: `text` (freeform) or `choice` (counted from 1). Raises QuestionError when no question is
        pending, the id differs, the choice is invalid, or the question was already resolved (also when its deadline
        has passed: it then resolves as a timeout)."""
        changed = False
        with self.lock:
            if qid is not None and qid not in self.items:
                raise QuestionError("unknown question id", id=qid)
            open_ = [q for q in self.items.values() if q.resolution is None]
            q = self.items[qid] if qid is not None else (open_[0] if open_ else None)
            if q is None:
                raise QuestionError("no question pending")
            if q.resolution is None and self.clock() >= q.deadline:
                self._settle(q, "timeout", FALLBACK_ANSWER, True)
                changed = True
            if q.resolution is not None:
                err = QuestionError("question already resolved", resolution=q.answered_by, id=q.id)
            elif choice is not None and not (isinstance(choice, int) and not isinstance(choice, bool)
                                             and 1 <= choice <= len(q.choices)):
                err = QuestionError("invalid choice", id=q.id, choices=q.choices)
            else:
                if choice is not None:
                    self._settle(q, "caller", q.choices[choice - 1], False)
                else:
                    self._settle(q, "caller", text, True)
                err = None
        if err is not None:
            if changed:
                self._publish([("resolve", q)])
            raise err
        self._publish([("resolve", q)])
        return q

    def expire(self):
        out = []
        with self.lock:
            now = self.clock()
            for q in self.items.values():
                if q.resolution is None and now >= q.deadline:
                    self._settle(q, "timeout", FALLBACK_ANSWER, True)
                    out.append(q)
        if out:
            self._publish([("resolve", q) for q in out])
        return out

    def end(self, resolution):
        """stop, interrupt or the run deadline: the pending question gets the timeout answer."""
        out = []
        with self.lock:
            self.generation += 1
            for q in self.items.values():
                if q.resolution is None:
                    self._settle(q, resolution, FALLBACK_ANSWER, True)
                    out.append(q)
        if out:
            self._publish([("resolve", q) for q in out])
        return out

    async def wait(self, q):
        loop = asyncio.get_running_loop()
        with self.lock:
            if q.resolution is None:
                q.loop, q.future = loop, loop.create_future()
        while q.resolution is None:
            left = q.deadline - self.clock()
            if left <= 0:
                self.expire()
                break
            try:
                await asyncio.wait_for(asyncio.shield(q.future), timeout=min(left, 5.0))
            except asyncio.TimeoutError:
                pass
        return q


REUSE_CLASSES = ("shell", "read-path", "write-path")


# --- the level's tool options (plan §1 Policy mapping) ---

def tools_option(level, subagents, ask=False):
    """`tools` for create/resume: `read` lists what is offered; `auto` only excludes."""
    if level == "read":
        tools = [*READ_TOOLS, *SHELL_TOOLS]
        if subagents:
            tools += AGENT_TOOLS
        if ask:
            tools.append("ask_user")
        return {"available_tools": tools}
    excluded = ["skill", *([] if subagents else AGENT_TOOLS), *([] if ask else ["ask_user"])]
    return {"excluded_tools": excluded}


def removed_tools(level, subagents, ask=False):
    """What the level removes, for `disabled_tools` when the runtime does not list them."""
    if level == "read":
        return [*WRITE_TOOLS, *([] if subagents else AGENT_TOOLS), "skill", *([] if ask else ["ask_user"])]
    return tools_option(level, subagents, ask)["excluded_tools"]


class Policy:
    """One run's policy. `cwd` is the session's working_directory; `roots` are the other read roots (add_dirs, the
    run's inputs/ and tmp/, the session's state directory); `path` is build_env's PATH; `home` its HOME."""

    def __init__(self, level, *, cwd, home, path, roots=(), subagents=True, ask=True, approval_timeout=600,
                 ask_timeout=600, run_deadline=None, clock=time.time, on_decision=None, on_waiting=None,
                 on_approval=None, on_question=None):
        if level not in LEVELS:
            raise ValueError(f"unknown tool level {level!r}")
        self.level, self.home, self.path = level, home, path
        self.cwd = os.path.realpath(cwd)
        self.roots = [self.cwd] + [os.path.realpath(r) for r in roots]
        self.subagents, self.ask = subagents, ask
        self.sandbox = level == "read"
        # Off when the runtime refused permission mode assisted: what the rules leave then goes to the caller.
        self.judge = True
        self.on_decision = on_decision
        self.approvals = Approvals(approval_timeout, run_deadline, clock, on_waiting, on_approval)
        self.questions = Questions(ask_timeout, run_deadline, clock, on_event=on_question)
        self.clock = clock
        self.lock = threading.Lock()
        self.decisions, self.denied, self.warnings = [], [], []
        self.verdicts = {}   # (tool_call_id, class, target) → Decision
        self.asking = {}     # (tool_call_id, class, target) → future of the caller's Decision, while it is pending
        self.hook_verdicts = {}
        self._which = {}

    # -- tool sets

    def level_tools(self):
        tools = [*READ_TOOLS, *SHELL_TOOLS]
        if self.subagents:
            tools += AGENT_TOOLS
        if self.ask:
            tools.append("ask_user")
        return tools

    # -- paths

    def path_in_roots(self, path, base):
        """Plan §4 `path_in_roots`: the literal, already expanded path, joined to `base` when relative."""
        if not isinstance(path, str) or not path:
            return False
        if not os.path.isabs(path):
            if base is None:
                return False
            path = os.path.join(base, path)
        real = os.path.realpath(path)
        return any(real == r or real.startswith(r.rstrip("/") + "/") for r in self.roots)

    def in_roots(self, word, base):
        """Plan §4 `in_roots`: a plain shell word (tilde already expanded by the lexer)."""
        return self.path_in_roots(word, base)

    def native_in_roots(self, path):
        """A native tool's JSON path: a leading `~` or `~/` expands to HOME once; `~user` is outside."""
        if not isinstance(path, str):
            return False
        if path == "~" or path.startswith("~/"):
            path = self.home + path[1:]
        elif path.startswith("~"):
            return False
        return self.path_in_roots(path, self.cwd)

    def _which_real(self, name):
        if name not in self._which:
            w = shutil.which(name, path=self.path)
            self._which[name] = os.path.realpath(w) if w else None
        return self._which[name]

    # -- parsing with base tracking

    def parse(self, text):
        p = parse_shell(text, self.home)
        if p.decidable:
            self._bases(p)
        return p

    def _bases(self, p):
        base, k, segs = self.cwd, 0, p.segments
        while k < len(segs):
            s = segs[k]
            if not (s.name == "cd" and not s.qualified and len(s.argv) == 2 and not s.redirs and s.sep == "&&"):
                break
            target = s.argv[1]
            if not target or target.startswith("-") or ".." in target.split("/") or not self.in_roots(target, base):
                break
            s.base, s.tracked_cd = base, True
            base = os.path.realpath(os.path.join(base, target))
            k += 1
        p.tracked = k > 0
        broken = False
        for s in segs[k:]:
            if p.tracked and s.prev_sep in (";", "||", "&", "\n") and s.index > 0:
                broken = True
            s.after_break = broken
            s.base = None if broken else base

    # -- per-segment analysis

    def builtin(self, seg):
        """The built-in read rule for a gh, aws or terraform segment, or None: {rule, flags_ok, form_ok, why}."""
        name = seg.name
        if name == "gh":
            return self._gh(seg)
        if name == "aws":
            return self._aws(seg)
        if name == "terraform":
            return self._terraform(seg)
        return None

    @staticmethod
    def _check(rule, flags_ok=True, form_ok=True, why=""):
        return {"rule": rule, "flags_ok": flags_ok, "form_ok": form_ok, "why": why}

    @staticmethod
    def _gh_api(args):
        """One scan of `gh api` arguments as gh parses them: (scan, endpoint, method or None, [(flag, value)])."""
        scan = GH_API.scan(args)
        method, fields = None, []
        for flag, val in scan.pairs:
            if flag in ("-X", "--method"):
                method = val.upper()
            elif flag in ("-f", "--raw-field", "-F", "--field", "--input"):
                fields.append(("-F" if flag == "--field" else "-f" if flag == "--raw-field" else flag, val))
        endpoint = scan.operands[0] if scan.operands else None
        return scan, endpoint, method, fields

    def _gh(self, seg):
        sub = tuple(seg.sub)
        if sub[:1] == ("api",):
            scan, endpoint, method, fields = self._gh_api(seg.args)
            chk = self._check("gh api", flags_ok=scan.ok, why=scan.why)
            at_files = [v.partition("=")[2][1:] for f, v in fields
                        if f == "-F" and v.partition("=")[2].startswith("@")]
            if any("=@" in a for a in seg.args):
                # a @file value in any spelling the scan did not prove in-root
                chk.update(form_ok=False, why="gh api with a =@ argument")
            elif scan.ok:
                if endpoint == "graphql":
                    chk.update(form_ok=False, why="gh api graphql")
                elif method is None and fields:
                    chk.update(form_ok=False, why="gh api with fields and no GET method")
                elif method is not None and method != "GET":
                    chk.update(form_ok=False, why=f"gh api with method {method}")
                elif any(f == "--input" for f, _ in fields) or at_files:
                    chk.update(form_ok=False, why="gh api reading a file (--input or a @file field)")
            return chk
        flags = GH_READS.get(sub)
        if flags is None:
            return None
        scan = flags.scan(seg.args)
        return self._check("gh " + " ".join(sub), flags_ok=scan.ok, why=scan.why)

    def _aws(self, seg):
        if len(seg.sub) < 2:
            return None
        service, op = seg.sub[0], seg.sub[1]
        named = (service, op) in (("s3", "ls"), ("s3", "cp"), ("sts", "get-caller-identity"), ("logs", "tail"),
                                  ("logs", "filter-log-events"), ("logs", "get-log-events"), ("configure", "list"))
        if not (named or op.startswith(("describe-", "get-", "list-"))):
            return None
        ok, why, pos, names = aws_scan(seg.sub, seg.args)
        chk = self._check(f"aws {service} {op}", flags_ok=ok, why=why)
        if ok and (service, op) == ("s3", "cp"):
            if not (len(pos) == 2 and pos[0].startswith("s3://") and pos[1] == "-"):
                chk.update(form_ok=False, why="aws s3 cp other than s3://… -")
        elif ok and len(pos) > AWS_ARITY.get((service, op), 0):
            chk.update(form_ok=False, why=f"aws {service} {op} with too many operands")
        if (service, op) in (("s3api", "get-object"), ("s3api", "get-object-torrent")):
            chk.update(form_ok=False, why="aws s3api get-object writes an outfile")
        if _aws_param_file(seg.args):
            chk.update(form_ok=False, why="aws parameter file")
        return chk

    def _terraform(self, seg):
        sub = tuple(seg.sub)
        if sub[:1] == ("state",):
            sub = sub[:2]
        else:
            sub = sub[:1]
        allowed = TF_READS.get(sub)
        if allowed is None:
            return None
        chk = self._check("terraform " + " ".join(sub))
        ops, k, args = [], 0, seg.args
        while k < len(args):
            a = args[k]
            if a.startswith("-"):
                name, eq, val = a.lstrip("-").partition("=")
                kind = allowed.get("-" + name)
                if kind is None:
                    chk.update(flags_ok=False, why=f"terraform flag {a} is not on the allowlist")
                    break
                if kind == FLAG and eq:
                    chk.update(flags_ok=False, why=f"terraform flag {a} takes no value")
                if kind != FLAG and not eq:
                    if k + 1 >= len(args):
                        chk.update(flags_ok=False, why=f"terraform flag {a} without a value")
                        break
                    k += 1
            else:
                ops.append(a)
            k += 1
        if sub == ("show",):
            if len(ops) > 1:
                chk.update(form_ok=False, why="terraform show with more than one operand")
        elif sub in (("validate",), ("version",)) and ops:
            chk.update(form_ok=False, why=f"terraform {sub[0]} with operands")
        return chk

    # -- predicates (plan §4)

    @staticmethod
    def _secret_op(seg):
        """Name-based secret reads (plan §4 `sensitive`, first bullet); best effort over large APIs."""
        name, sub, args = seg.name, seg.sub, seg.args
        # aws takes unique prefixes, so --with-d is --with-decryption
        if name == "aws" and any(a.startswith("--") and len(a) > 2 and
                                 "with-decryption".startswith(a[2:].partition("=")[0]) for a in seg.argv):
            return "--with-decryption"
        if name == "aws" and _aws_param_file(seg.argv):
            return "aws parameter file"
        if name == "aws" and len(sub) >= 2 and (sub[0] == "secretsmanager" or
                                                any(w in sub[1].casefold() for w in AWS_SECRET_WORDS)):
            return f"aws {sub[0]} {sub[1]} returns secrets"
        if name == "terraform":
            if sub[:1] == ["output"] or sub[:2] == ["state", "pull"]:
                return f"terraform {' '.join(sub[:2] if sub[:1] == ['state'] else sub[:1])} returns secrets"
            if sub[:1] == ["show"] and any(a.lstrip("-").split("=")[0] == "json" for a in args):
                return "terraform show -json returns secrets"
        if name == "kubectl" and sub[:1] in (["get"], ["describe"]) and any(
                item.casefold().startswith("secret") or item.casefold() == "all"
                for a in args for item in re.split(r"[,/=]", a)):
            return "kubectl secret read"
        # the other way to select a Secret: a manifest names its kind (pflag: no abbreviations, so letters suffice)
        if name == "kubectl" and sub[:1] in (["get"], ["describe"]) and any(
                a.partition("=")[0] in ("--filename", "--kustomize", "--recursive") or
                set(_kubectl_cluster(a)) & set("fkR") for a in args):
            return "kubectl manifest selector"
        if name == "kubectl":
            why = _kubectl_raw_or_printer(args)
            if why:
                return why
        if name == "gh" and sub[:2] == ["auth", "status"] and any(
                a in ("-t", "--show-token") or a.startswith("--show-token=") or
                (re.fullmatch(r"-[at]+", a) and "t" in a) for a in args):
            return "gh auth status --show-token"
        return None

    def deny_hit(self, text, rules):
        """The matching rule (a command's leading words, or the raw text), or None."""
        try:
            cmds = [self._read_seg(c.argv) or self._plain_seg(c.argv) for c in extract(text, self.home) if c.argv]
        except Undecidable:
            cmds = []
        for rule in rules:
            tokens = rule_tokens(rule)
            if tokens and (any([w.casefold() for w in _submitted(s)[:len(tokens)]] == tokens for s in cmds) or
                           raw_hit(text, tokens)):
                return rule
        return None

    def self_control(self, text):
        return self.deny_hit(text, SELF_RULES)

    # -- decision functions (plan §4)

    def _deny_checks(self, text):
        rule = self.self_control(text)
        if rule is not None:
            return Decision("deny", DENY_FEEDBACK.format(rule=rule))
        return None

    def decide_shell_read(self, text):
        """Known local commands and shell grammar run: the sandbox blocks local writes. A line naming an outward
        action goes to the caller with the outward mark unless it is one known read; anything unknown asks too."""
        return self._deny_checks(text) or self._outward(text) or self._read_text(text, 0)

    def _read_text(self, text, depth):
        funcs = set()
        try:
            cmds = extract(text, self.home, funcs)
        except Undecidable as e:
            return Decision("caller", f"unparseable: {e}")
        # a call of a function the text defines runs that body, which is checked on its own
        return _worst([Decision("approve", "a function of this command") if c.argv and not c.dyn[0] and
                       c.argv[0] in funcs and not c.assigns and not c.targets else self._read_cmd(c, depth)
                       for c in cmds],
                      "local commands only")

    @staticmethod
    def _plain_seg(argv):
        seg = Segment(0)
        seg.argv, seg.args = list(argv), list(argv[1:])
        seg.name = argv[0].rsplit("/", 1)[-1].casefold()
        return seg

    @classmethod
    def _read_seg(cls, argv):
        """A Segment for the remote tables, or None when a tool option before the subcommand is not known."""
        seg = cls._plain_seg(argv)
        seg.name = "terraform" if seg.name == "tofu" else seg.name  # a case-insensitive volume runs GIT as git
        seg.qualified = "/" in argv[0]
        if seg.name in SKIP and _tool_head(seg):
            if seg.name != "git":
                return None
            seg.sub, seg.args = [], list(argv[1:])  # git's own parse decides; rules match the argv as written
        return seg

    def _read_cmd(self, cmd, depth):
        argv, dyn = cmd.argv, cmd.dyn
        if depth > 8:
            return Decision("caller", "commands nested too deeply")
        # a reason to ask does not end the check: an outward action further on must still carry its mark
        soft = []
        for text, d in cmd.assigns:
            name, _, value = text.partition("=")
            why = "an assignment assembled at run time to " + name if d and RISKY_ENV.fullmatch(name.rstrip("+")) \
                else _risky_assignment(name.rstrip("+"), value)
            if why:
                soft.append(Decision("caller", why))
                break
        if any(w.startswith(("/dev/tcp/", "/dev/udp/")) for w in argv + cmd.targets):
            soft.append(Decision("caller", "a /dev/tcp or /dev/udp path reaches the network"))
        if any(cmd.tdyn):  # it may name /dev/tcp
            soft.append(Decision("caller", "a redirection target assembled at run time"))
        if not argv:
            return _worst(soft, "assignments")
        if dyn[0]:
            return Decision("caller", "the command name is assembled at run time")
        name, args, seg = argv[0].rsplit("/", 1)[-1].casefold(), argv[1:], self._read_seg(argv)
        if name == "git":
            sub, rest, _, _ = _git_head(args)
            k = len(args) - len(rest) - 1
            if sub is not None and 0 <= k < len(args) and dyn[k + 1]:
                return Decision("caller", "a git subcommand built at run time may be a remote verb", outward=True)
        why = self._dynamic_why(name, args, dyn[1:])
        if why:
            soft.append(Decision("caller", why))
        why = self._secret_op(self._kubectl_seg(args) if name == "kubectl" else seg) if seg or name == "kubectl" \
            else None
        if why:
            soft.append(Decision("caller", why))
        if "/" in argv[0] and not (argv[0].startswith("/") and self._which_real(name) == os.path.realpath(argv[0])):
            soft.append(Decision("caller", f"{argv[0]} runs a script"))
        if name in ("mapfile", "readarray") and (any(a[:1] == "-" and a[1:2] != "-" and "C" in a for a in args) or
                                                 any(d is True or d and not a for a, d in zip(args, dyn[1:]))):
            soft.append(Decision("caller", f"{name} -C runs a callback, and a word built at run time may be -C"))
        if name in ASSIGNING:
            if name == "printf" and any(a.startswith("-v") or PRINTF_ASSIGN.search(a) for a in args):
                soft.append(Decision("caller", "printf that may assign a variable"))
            names = [a for a in args if not a.startswith("-")] if name != "printf" else []
            for a in names:
                why = _risky_assignment(*a.partition("=")[::2])
                if why:
                    soft.append(Decision("caller", why))
                    break
        if name in LITERAL_OPTIONS and _option_built(name, args, dyn[1:]):
            soft.append(Decision("caller", f"{name} with a word built at run time that may be an option"))
        # what a wrapper runs is decided on its own: `time git push` is not a read because `time` is
        d = self._read_wrapped(name, args, dyn[1:], cmd, depth) or self._read_tool(name, seg, args, cmd, depth)
        return _worst(soft + [d], d.reason) if soft else d

    @staticmethod
    def _dynamic_why(name, args, dyn):
        """Why a word built at run time asks: anywhere in a table tool, except the positional words of a git local
        read and its directory options' values (the sandbox bounds what those read)."""
        if name not in TABLE_TOOLS or not any(dyn):
            return None
        if name == "git":
            sub, rest, configs, _ = _git_head(args)
            head = len(args) - len(rest) - 1
            dirs = {j + 1 for j in range(head) if args[j] in ("-C", "--git-dir", "--work-tree")} | \
                {j for j in range(head) if args[j].startswith(("--git-dir=", "--work-tree="))}
            if sub in GIT_READS and not configs and \
                    all(not d or (j > head and not args[j].startswith("-"))
                        or (d == "q" and j in dirs) for j, d in enumerate(dyn)):
                return None
        return f"{name} with a word built at run time"

    def _env_split(self, value, depth):
        """env -S: the string it splits is read as text, so an outward action in it keeps its mark."""
        inner = self._read_text(value if isinstance(value, str) else " ".join(value), depth + 1)
        return inner if inner.outward else Decision("caller", "env -S splits a string into a command")

    def _read_wrapped(self, name, args, dyn, cmd, depth):
        """The verdict for a command that runs other commands (wrappers, find -exec, shells, eval, watch), else
        None."""
        if name == "command" and args[:1] in (["-v"], ["-V"]):
            return Decision("approve", "command -v")
        if name == "env":
            k = 0
            while k < len(args) and args[k].startswith("-") and args[k] != "--":
                a = args[k]
                if a == "-":  # POSIX for -i
                    k += 1
                    continue
                if a.startswith("--"):
                    if "--split-string".startswith(a.partition("=")[0]) and len(a.partition("=")[0]) > 3:
                        return self._env_split(a.partition("=")[2] if "=" in a else args[k + 1:k + 2], depth)
                    k += 2 if a in WRAPPERS["env"] else 1
                    continue
                for j, ch in enumerate(a[1:], 1):
                    if ch == "S":
                        return self._env_split(a[j + 1:] or args[k + 1:k + 2], depth)
                    if ch in "uCP":
                        k += 0 if a[j + 1:] else 1
                        break
                k += 1
            k += args[k:k + 1] == ["--"]
            soft = []
            while k < len(args) and ASSIGNMENT.match(args[k]):
                why = _risky_assignment(args[k].partition("=")[0].rstrip("+"), args[k].partition("=")[2])
                if (why or dyn[k]) and not soft:
                    soft.append(Decision("caller", why or "env with an assignment assembled at run time"))
                k += 1
            if k >= len(args):
                return _worst(soft, "env without a command")
            inner = self._read_cmd(Cmd(args[k:], dyn[k:], (), cmd.stdin), depth + 1)
            return _worst(soft + [inner], inner.reason) if soft else inner
        if name in WRAPPERS:
            k = _after_options(args, WRAPPERS[name])
            k += name == "timeout"
            soft = []
            while name in ("sudo", "time") and k < len(args) and ASSIGNMENT.match(args[k]):
                why = _risky_assignment(args[k].partition("=")[0].rstrip("+"), args[k].partition("=")[2])
                if (why or dyn[k]) and not soft:
                    soft.append(Decision("caller", why or f"{name} with an assignment assembled at run time"))
                k += 1
            if k >= len(args):
                return _worst(soft, f"{name} without a command")
            if soft:
                inner = self._read_cmd(Cmd(args[k:], dyn[k:], (), cmd.stdin), depth + 1)
                return _worst(soft + [inner], inner.reason)
            inner, idyn = args[k:], dyn[k:]
            if name == "xargs":
                # stdin supplies arguments: replaced where the replace string stands, else appended
                reps = [args[j + 1] for j in range(k) if args[j] in XARGS_REPLACE and j + 1 < k] + \
                       [a[2:] for a in args[:k] if a[:2] in ("-I", "-J") and len(a) > 2] + \
                       ["{}" for a in args[:k] if a == "-i" or a.startswith(("-i", "--replace"))]
                if reps:
                    idyn = [d or any(r and r in w for r in reps) and "q" for w, d in zip(inner, idyn)]
                else:
                    inner, idyn = inner + ["…"], idyn + ["q"]
            return self._read_cmd(Cmd(inner, idyn, (), cmd.stdin), depth + 1)
        if name == "find":
            why = _find_dynamic_predicate(args, dyn)
            if why:
                return Decision("caller", why)
            out, k = [], 0
            while k < len(args):
                if args[k] in FIND_EXEC:
                    j = k + 1
                    while j < len(args) and args[j] not in (";", "+"):
                        j += 1
                    if j > k + 1:
                        words = args[k + 1:j]
                        wdyn = [d or "{}" in w and "q" for w, d in zip(words, dyn[k + 1:j])]
                        out.append(self._read_cmd(Cmd(words, wdyn), depth + 1))
                    k = j
                k += 1
            return _worst(out, "find")
        if name == "fd":
            out, k = [], 0
            while k < len(args):
                a, first = args[k], []
                if a.startswith(("--exec=", "--exec-batch=")):
                    first = [a.partition("=")[2]]
                elif not (a in FD_EXEC or a[:1] == "-" and a[1:2] not in ("-", "") and
                          next((ch in "xX" for ch in a[1:] if ch in "xX" or ch in FD_VALUE_SHORT), False)):
                    k += 1
                    continue
                if a[:2] != "--" and a[-1] not in "xX":  # the worst clause wins, so keep scanning
                    out.append(Decision("caller", f"fd {a}: a command attached to an exec option"))
                j = k + 1
                while j < len(args) and args[j] != ";":
                    j += 1
                words, wdyn = first + args[k + 1:j], [dyn[k]] * len(first) + dyn[k + 1:j]
                if words:
                    wdyn = [d or ("{" in w and "}" in w and "q") for w, d in zip(words, wdyn)]
                    if not any("{" in w and "}" in w for w in words):  # fd appends the path, as xargs does
                        words, wdyn = words + ["…"], wdyn + ["q"]
                    out.append(self._read_cmd(Cmd(words, wdyn), depth + 1))
                k = j + 1
            return _worst(out, "fd") if out else None
        if name in ("eval", "watch"):
            k = _after_options(args, {"-n", "--interval"}) if name == "watch" else 0
            if any(dyn[k:]):
                return Decision("caller", f"{name} of text assembled at run time")
            return self._read_text(" ".join(args[k:]), depth + 1)
        if name == "trap":
            k = _after_options([a for a in args if a not in ("-p", "-l", "-P")], set())
            k += sum(a in ("-p", "-l", "-P") for a in args)
            if k < len(args) and dyn[k]:
                return Decision("caller", "trap of text assembled at run time")
            if len(args) - k < 2 or args[k] in ("-", ""):
                return Decision("approve", "trap without an action")
            return self._read_text(args[k], depth + 1)
        if name in SHELLS:
            k, script, stdin = 0, False, False
            while k < len(args):
                a = args[k]
                if a == "--":
                    k += 1
                    break
                if a in ("--rcfile", "--init-file"):
                    k += 2
                elif a.startswith("--"):
                    k += 1
                elif a.startswith(("-", "+")) and len(a) > 1:
                    script = script or (a[0] == "-" and "c" in a[1:])
                    stdin = stdin or (a[0] == "-" and "s" in a[1:])
                    k += 2 if a[-1] in "oO" else 1
                else:
                    break
            if script:
                if k >= len(args):
                    return Decision("approve", f"{name} -c without a script")
                if dyn[k]:
                    return Decision("caller", f"{name} -c with a script assembled at run time")
                return self._read_text(args[k], depth + 1)
            if k < len(args) and not stdin:  # after -s, the words are the script's arguments
                return Decision("caller", f"{name} runs the script {args[k]}")
            return self._read_stdin(name, cmd, depth)
        return None

    def _read_stdin(self, name, cmd, depth):
        bodies = cmd.stdin
        if not bodies:
            return Decision("caller", f"{name} reads its program from standard input")
        if any(h.get("dyn") for h in bodies):
            return Decision("caller", f"{name} reads a program assembled at run time")
        return _worst([self._read_text(h["body"], depth + 1) for h in bodies], f"{name} script without remote commands")

    @staticmethod
    def _read_interpreter(name, kind, args, cmd):
        """Only a version or help query and `python -m` of a local tool approve; inline code, a program on
        standard input and a script ask."""
        if any(cmd.dyn[1:]):
            return Decision("caller", f"{name} with a word built at run time")
        if args and all(a in VERSION_FLAGS[kind] for a in args):
            return Decision("approve", f"{name} version or help")
        if kind == "python" and args[:1] == ["-m"] and args[1:2] and args[1] in PYTHON_LOCAL_MODULES:
            return Decision("approve", f"python -m {args[1]}")
        if cmd.stdin or any(a.partition("=")[0] in CODE_FLAGS[kind] or
                            (a[:1] == "-" and a[1:2] != "-" and set(a[1:]) & {f[1] for f in CODE_FLAGS[kind]})
                            for a in args):
            return Decision("caller", f"{name} inline code")
        script = next((a for a in args if not a.startswith("-")), None)
        return Decision("caller", f"{name} runs the script {script}" if script else f"{name} with these options")

    def _read_tool(self, name, seg, args, cmd, depth):
        kind = "python" if PYTHON.fullmatch(name) else "node" if name in ("node", "nodejs") else \
            name if name in CODE_FLAGS else None
        if kind:
            return self._read_interpreter(name, kind, args, cmd)
        if name == "git":
            return self._read_git(args)
        if name in PACKAGE_LOCAL:
            if name in SKIP and seg is None:
                return Decision("caller", f"{name}: an option before its subcommand is not known")
            sub = (seg.sub if name in SKIP else args)[:1]
            if sub and sub[0] in PACKAGE_LOCAL[name]:
                return Decision("approve", f"{name} {sub[0]}")
            return Decision("caller", f"{' '.join([name] + sub)} may use the network or run scripts")
        if name == "helm":
            return self._read_helm(args)
        if name == "kubectl":
            return self._read_kubectl(args)
        if name in ("gh", "aws", "terraform", "tofu"):
            if seg is None:
                return Decision("caller", f"{name}: an option before its subcommand is not known")
            chk = self.builtin(seg)
            if chk is not None and chk["flags_ok"] and chk["form_ok"]:
                return Decision("approve", "known remote read")
            return Decision("caller", (chk or {}).get("why") or f"{' '.join(seg.norm[:3])} is not a known read")
        if name in ("awk", "gawk", "mawk", "nawk"):
            progs = _awk_programs(args, cmd.dyn[1:])
            if progs is None or any(d or re.search(r"system|getline|\|", p) or
                                    any(re.search(r"\bprintf?\b[^;{}]*>", t)  # stripping only adds hits
                                        for t in (p, re.sub(r'"(\\.|[^"\\])*"', '""', p)))
                                    for p, d in progs):
                return Decision("caller", f"{name} program that may run a command or write a file")
        if name == "sed":
            scripts, loose = _sed_scripts(args, cmd.dyn[1:]), any(cmd.dyn[1:])
            why = "a script from a file or an unclear operand" if scripts is None else \
                "a script built at run time" if any(d and not x.strip() for x, d, _ in scripts) else \
                next((w for w, maybe in ((_sed_why(x, loose), m) for x, _, m in scripts)
                      if w and not (maybe and w == SED_UNPARSED)), None)
            if why:
                return Decision("caller", f"sed: {why}")
        if name == "diff" and _diff_paginates(args):
            return Decision("caller", "diff -l runs pr")
        for a in args[:_options_end(name, args)] if name in PROGRAM_OPTIONS else ():
            flag = a.partition("=")[0]
            if any(o == flag or (name != "rg" and len(flag) > 2 and o.startswith(flag)) for o in PROGRAM_OPTIONS[name]):
                return Decision("caller", f"{name} {flag} runs a program")
        if name in LOCAL_TOOLS:
            return Decision("approve", "local command")
        return Decision("caller", f"{name} is not on the local command list")

    @staticmethod
    def _read_git(args):
        sub, rest, configs, why = _git_head(args)
        if why:
            return Decision("caller", why)
        if configs:
            return Decision("caller", "git -c can run commands or reach a remote")
        ops = [a for a in rest if not a.startswith("-")]
        flags = [a.partition("=")[0] for a in rest if a.startswith("-")]
        if sub == "grep" and any("O" in f if f[1:2] != "-" else len(f) > 2 and "--open-files-in-pager".startswith(f)
                                 for f in flags):
            return Decision("caller", "git grep -O runs a pager")
        if sub in GIT_NETWORK or (sub in GIT_NETWORK_SUB and ops[:1] and ops[0] in GIT_NETWORK_SUB[sub]) or \
                (sub == "archive" and any(a.startswith("--remote") for a in rest)):
            return Decision("caller", f"git {sub} can reach a remote")
        if sub is None or sub in GIT_LOCAL or (sub == "worktree" and ops[:1] == ["list"]):
            return Decision("approve", "git")
        return Decision("caller", f"git {sub} is not a known local subcommand")

    @staticmethod
    def _kubectl_seg(args):
        verb, rest, _ = _tool_verb(args, KUBECTL_GLOBAL_VALUES)
        seg = Segment(0)
        seg.argv, seg.name, seg.sub, seg.args = ["kubectl", *args], "kubectl", [verb] if verb else [], rest
        return seg

    @staticmethod
    def _read_kubectl(args):
        verb, rest, before = _tool_verb(args, KUBECTL_GLOBAL_VALUES)
        why = _caller_option(args, KUBECTL_CALLER)
        if why:
            return Decision("caller", f"kubectl {why} changes the cluster or the credentials")
        if verb not in KUBECTL_READS:
            return Decision("caller", f"kubectl {verb} is not a known read")
        scan = KUBECTL_FLAGS[verb].scan(before + rest)
        if not scan.ok:
            return Decision("caller", f"kubectl {verb}: {scan.why}")
        return Decision("approve", "kubectl read")

    @staticmethod
    def _read_helm(args):
        verb, rest, before = _tool_verb(args, HELM_GLOBAL_VALUES)
        why = _caller_option(args, HELM_CALLER)
        if why:
            return Decision("caller", f"helm {why} changes the cluster or the credentials")
        if verb not in HELM_READS:
            return Decision("caller", f"helm {verb} is not a known read")
        scan = HELM_FLAGS.scan(before + rest)
        if not scan.ok:
            return Decision("caller", f"helm {verb}: {scan.why}")
        return Decision("approve", f"helm {verb}")

    def decide_shell_auto(self, text):
        """At auto the rules deny self-control, send lines naming an outward action to the caller and approve
        commands that are read-only by themselves; the judge decides the rest."""
        d = self._deny_checks(text) or self._outward(text)
        if d:
            return d
        if self._auto_read(text) and self._read_text(text, 0).verdict == "approve":
            return Decision("approve", "a read-only command")
        return Decision("judge", "not decided by the rules")

    def _auto_read(self, text):
        """One plain command from AUTO_READ: no shell grammar, redirection, assignment or expansion at all."""
        if re.search(r"[;&|()<>{}`$*?\[\]~!\n\\]", text):
            return False
        try:
            cmds = extract(text, self.home)
        except Undecidable:
            return False
        if len(cmds) != 1 or cmds[0].assigns or cmds[0].targets or any(cmds[0].dyn) or not cmds[0].argv:
            return False
        name, args = cmds[0].argv[0], cmds[0].argv[1:]
        if name not in AUTO_READ:
            return False
        longs = [a.partition("=")[0] for a in args if a.startswith("--") and len(a) > 2]
        if name == "diff":
            return not _diff_paginates(args) and not any(a.startswith("-o") or "--output".startswith(a)
                                                         for a in args + longs if a.startswith("-"))
        if name == "grep":
            return not any(not a.startswith("--") and a.startswith("-") and set(a) & set("rRd") for a in args) \
                and not any(o.startswith(a) for a in longs for o in ("--recursive", "--dereference-recursive",
                                                                      "--include", "--directories"))
        if name == "file":
            return not any(a == "-C" or "--compile".startswith(a) or a.startswith("-") and not a.startswith("--")
                           and "C" in a for a in args + longs if a.startswith("-"))
        return True

    def _outward(self, text):
        """An outward action for any command line naming an outward-capable tool or action, unless the line is one
        plain simple command that is a known read."""
        name = outward_name(text)
        if name is None:  # a git subcommand built at run time, in the text or as the read rules find it
            if git_verb_built(text):
                return Decision("caller", "a git subcommand built at run time may be a remote verb", outward=True)
            d = self._read_text(text, 0)
            return d if d.outward else None
        words = _plain_argv(text)
        tool = words[0][0].casefold() if words else ""
        if words and all(not d or _dynamic_allowed(tool, words, k) for k, (_, d) in enumerate(words)) and \
                self._known_read(tool, [w for w, _ in words]):
            return None
        return Decision("caller", f"names {name}: an outward action unless it is a known read", outward=True)

    def _known_read(self, name, argv):
        """Whether one plain command is on the read allowlist: a literal verb path with options known for it."""
        args = argv[1:]
        if args in ABOUT or (args == ["-v"] and name in ("npm", "pnpm", "yarn", "bun")) or \
                (args in (["version"], ["help"]) and name in LOCAL_VERSION):
            return True
        if name in ("gh", "aws"):
            return self._table_read(name, argv)
        if name in ("terraform", "tofu"):
            seg = self._read_seg(["terraform", *args])
            if seg is None or seg.name != "terraform" or not seg.sub:
                return False
            if seg.sub[0] == "state":
                chk = self.builtin(seg)
                return bool(chk and chk["flags_ok"] and chk["form_ok"])
            if seg.sub[0] == "workspace":
                return [*seg.sub[1:], *(a for a in seg.args if not a.startswith("-"))] in (["list"], ["show"])
            if seg.sub[0] not in TF_PLAIN_READS:
                return False
            ops = [a for a in seg.args if not a.startswith("-")]
            return (seg.sub[0] != "fmt" or "-check" in seg.args) and \
                (seg.sub[0] != "providers" or ops in ([], ["schema"]))
        if name == "kubectl":
            return self._read_kubectl(args).verdict == "approve" or self._cluster_read(
                args, ("-n", "--namespace", "--context"), KUBECTL_EXTRA_READS, KUBECTL_REMOTE,
                lambda verb, ops: verb != "config" or ops[:1] and ops[0] in KUBECTL_CONFIG_READS)
        if name == "helm":
            return self._read_helm(args).verdict == "approve" or self._cluster_read(
                args, ("-n", "--namespace", "--kube-context"), HELM_EXTRA_READS, HELM_REMOTE, lambda verb, ops: True)
        if name in ("docker", "podman"):
            return _docker_read(args)
        if name in ("npm", "pnpm", "yarn", "bun"):
            return self._package_read(name, argv)
        if name in ("npx", "pnpx", "bunx"):
            return _npx_read(args)
        if name in ("gcloud", "az"):
            if name == "gcloud":
                return _cloud_read(args, GCLOUD_DEPTH, {"list", "describe", "get-value", "ls"}, GCLOUD_GLOBALS,
                                   GCLOUD_DIRECT)
            return _cloud_read(args, AZ_DEPTH, {"list", "show"}, AZ_GLOBALS, AZ_DIRECT)
        if name == "curl":
            return _curl_read(args)
        if name == "wget":
            return _wget_read(args)
        if name in ("http", "https", "xh", "xhs"):
            return _httpie_read(args)
        return False

    def _table_read(self, name, argv):
        seg = self._read_seg(argv)
        if seg is None or seg.name != name:
            return False
        if name == "aws" and not ((tuple(seg.sub[:2]) in AWS_NAMED_READS) or
                                  (len(seg.sub) > 1 and seg.sub[1].startswith(("describe-", "list-", "get-")))):
            return False
        if name == "gh" and seg.sub[:1] == ["api"]:
            scan, endpoint, method, fields = self._gh_api(seg.args)
            if not scan.ok or method not in (None, "GET") or any(f == "--input" for f, _ in fields) or \
                    any(v.partition("=")[2].startswith("@") for _, v in fields):
                return False
            if endpoint != "graphql":  # with -X GET, fields are query parameters
                return not fields or method == "GET"
            queries = [v.partition("=")[2] for _, v in fields if v.partition("=")[0] == "query"]
            return bool(queries) and all(q.lstrip().startswith(("query", "{")) for q in queries) and \
                not any("mutation" in v.casefold() for _, v in fields)
        chk = self.builtin(seg)
        return bool(chk and chk["flags_ok"] and chk["form_ok"])

    @staticmethod
    def _cluster_read(args, globals_, verbs, remote, more):
        k = 0
        while k < len(args) and args[k].startswith("-"):
            if args[k].partition("=")[0] not in globals_:
                return False
            k += 1 if "=" in args[k] else 2
        if k >= len(args) or args[k] not in verbs:
            return False
        rest = args[k + 1:]
        if any(a.partition("=")[0] in remote or a.startswith("--as") for a in rest):
            return False
        ops, j = [], 0
        while j < len(rest):
            if rest[j].startswith("-"):
                j += 2 if rest[j] in globals_ else 1
                continue
            ops.append(rest[j])
            j += 1
        return bool(more(args[k], ops))

    def _package_read(self, name, argv):
        if name == "bun":
            if argv[1:2] and argv[1].startswith("-"):
                return False
            words = argv[1:]
        else:
            seg = self._read_seg(argv)
            if seg is None:
                return False
            words = [*seg.sub, *seg.args]
        ops = [a for a in words if not a.startswith("-")]
        if not ops:
            return True
        verb = ops[0]
        script = verb in ("run", "run-script", "test", "t") or (verb not in PKG_READS and name in ("yarn", "pnpm"))
        if not script:
            return verb in PKG_READS
        if set(ops) & PKG_NOT_SCRIPTS or (verb in ("run", "run-script") and len(ops) < 2):
            return False
        # a script, and every word it is given, flags included, must not name an outward action; a test runner's
        # arguments are test files, matched whole
        start = words.index(verb) + (verb in ("run", "run-script", "test", "t"))
        return outward_name(" ".join(words[start:]), tokens=verb not in ("test", "t")) is None

    def decide_shell(self, text, level=None):
        level = level or self.level
        return {"read": self.decide_shell_read, "auto": self.decide_shell_auto}[level](text)

    def decide_bash_input(self, level, text, every=None):
        """`text` is the input, or None when the arguments carry no single input; `every` is all their string
        values, which the deny checks also cover."""
        for extra in ([every] if every and every != text else []):
            d = self._deny_checks(extra) or self._outward(extra)
            if d:
                return d
        if text is None:
            return {"read": Decision("caller", "write_bash without a single input"),
                    "auto": Decision("judge", "write_bash without a single input")}[level]
        if level == "read":
            return self.decide_shell_read(text)
        return self._deny_checks(text) or self._outward(text) or Decision("judge", "input to a running shell")

    def _write_bash(self, level, args):
        return self.decide_bash_input(level, *_bash_inputs(args))

    def decide_path_read(self, args, tool=None):
        """In-root check of a path tool's arguments (plan §4, amended): `view` and typed reads need a string path;
        a glob pattern must fit the glob grammar, and its static prefixes are checked under every search directory."""
        paths = []
        for key in ("path", "paths"):
            v = _get(args, key)
            if v is None:
                continue
            if isinstance(v, str):
                paths.append(v)
            elif isinstance(v, (list, tuple)) and all(isinstance(x, str) for x in v):
                paths += list(v)
            else:
                return Decision("caller", f"unreadable {key} argument")
        if tool in ("view", "read") and not isinstance(_get(args, "path"), str):
            return Decision("caller", f"{tool} without a path")
        for path in paths:
            if not self.native_in_roots(path):
                return Decision("caller", f"path {path} outside the read roots")
        if tool == "glob":
            why, statics = _glob_statics(_get(args, "pattern"))
            if why:
                return Decision("caller", why)
            for static in statics:
                for base in paths or ["."]:
                    target = static if static.startswith("/") else base.rstrip("/") + "/" + static
                    if not self.native_in_roots(target):
                        return Decision("caller", f"glob pattern reaches {target} outside the read roots")
        return Decision("approve", "in-root read")

    # -- the preToolUse hook

    def pre_tool_use(self, hook_input):
        """Returns None (the call may run), or {"permissionDecision": "deny"|"ask", "permissionDecisionReason"}.
        It never allows (that would bypass the handler); any exception denies."""
        try:
            return self._pre_tool_use(hook_input)
        except Exception as e:  # noqa: BLE001 - a hook failure must refuse, never fail open
            return {"permissionDecision": "deny", "permissionDecisionReason": f"policy error: {e.__class__.__name__}"}

    def _hook_out(self, d, tool, args, inp):
        tcid = _get(inp, "toolCallId", "tool_call_id")
        if tcid:
            cls, target, _ = self._classify({"kind": "hook", "tool_name": tool, "tool_args": args})
            self.hook_verdicts[tcid] = (d.verdict, cls, target)
        if d.verdict in ("deny", "approve"):
            self._record(d, tool=tool, target=_target_text(tool, args), tool_call_id=tcid,
                         agent_id=_get(inp, "agentId", "agent_id"))
        if d.verdict == "deny":
            return {"permissionDecision": "deny", "permissionDecisionReason": d.reason}
        if d.verdict == "approve":
            return None
        return {"permissionDecision": "ask", "permissionDecisionReason": d.reason}

    def _pre_tool_use(self, inp):
        tool = _get(inp, "toolName", "tool_name")
        args = _tool_args(tool, _get(inp, "toolArgs", "tool_args", default={}))
        lvl = self.level
        if tool == "skill" or (tool in AGENT_TOOLS and not self.subagents) or (tool == "ask_user" and not self.ask):
            return self._hook_out(Decision("deny", f"{tool} is not available in this run"), tool, args, inp)
        if lvl == "read" and tool not in self.level_tools():
            return self._hook_out(Decision("deny", f"{tool} is not offered at the read level"), tool, args, inp)
        if tool in PATH_TOOLS:
            return self._hook_out(self.decide_path_read(args, tool), tool, args, inp) if lvl == "read" else None
        if tool in WRITE_TOOLS:
            return None
        if tool == "bash":
            return self._hook_out(self.decide_shell(_get(args, "command", default="")), tool, args, inp)
        if tool == "write_bash":
            return self._hook_out(self._write_bash(lvl, args), tool, args, inp)
        if tool in SHELL_SIDE_TOOLS or tool in WEB_TOOLS or tool in AGENT_TOOLS or tool == "ask_user":
            return None
        if lvl == "read":
            return self._hook_out(Decision("deny", f"{tool} is not offered at the read level"), tool, args, inp)
        return {"permissionDecision": "ask", "permissionDecisionReason": f"{tool} needs a decision"}

    # -- the permission handler

    def _classify(self, request):
        """(operation class, normalised target, tool) of a permission request (plan §4 verdict reuse)."""
        kind = _get(request, "kind")
        kind = _value(kind)
        if kind == "shell":
            return "shell", (_get(request, "full_command_text", "fullCommandText") or "").strip(), "bash"
        if kind == "hook":
            tool = _get(request, "tool_name", "toolName")
            args = _hook_args(request)
            if tool == "bash":
                return "shell", (_get(args, "command") or "").strip(), tool
            if tool == "write_bash":
                return "shell", _bash_input(args).strip(), tool
            if tool in PATH_TOOLS:
                return "read-path", self._real_paths(_paths_of(args)), tool
            if tool in WRITE_TOOLS:
                return "write-path", self._real_paths(_write_paths(tool, args)), tool
            return f"tool:{tool}", json.dumps(args, sort_keys=True, default=str), tool
        if kind == "write":
            names = [_get(request, "file_name", "fileName")]
            for e in _get(request, "file_edits", "fileEdits") or []:
                for side in ("before", "after"):
                    names.append(_get(_get(e, side) or {}, "path"))
            return "write-path", self._real_paths([n for n in names if n]), "write"
        if kind == "read":
            return "read-path", self._real_paths([_get(request, "path")]), "read"
        if kind == "url":
            return "url", _get(request, "url") or "", "url"
        return str(kind), json.dumps(_get(request, "tool_name", "toolName", "server_name", "serverName"),
                                     default=str), str(kind)

    def _real_paths(self, paths):
        out = []
        for p in paths:
            if not isinstance(p, str):
                continue
            if p == "~" or p.startswith("~/"):
                p = self.home + p[1:]
            out.append(os.path.realpath(os.path.join(self.cwd, p)))
        return "\n".join(sorted(set(out)))  # a live write request names its file in fileName and fileEdits

    def _bypass(self, request):
        return self.sandbox and bool(_get(request, "request_sandbox_bypass", "requestSandboxBypass") or
                                     _get(request, "request_sandbox_permissive", "requestSandboxPermissive"))

    def _shell_text(self, request):
        kind = _value(_get(request, "kind"))
        if kind == "shell":
            return _get(request, "full_command_text", "fullCommandText") or ""
        if kind == "hook" and _get(request, "tool_name", "toolName") in ("bash", "write_bash"):
            args = _hook_args(request)
            return _get(args, "command") or "" if _get(request, "tool_name", "toolName") == "bash" else \
                _bash_input(args)
        return None

    def decide_permission(self, request, invocation=None):
        """The handler's verdict before any caller wait: deny, approve or caller (a judge result already mapped by
        judge_verdict). A verdict reused for the same tool call has `reused` set."""
        invocation = invocation or {}
        cls, target, tool = self._classify(request)
        text = self._shell_text(request)
        tcid = _get(request, "tool_call_id", "toolCallId")
        if self._bypass(request):
            d = Decision("deny", "a sandbox-bypass request is refused while the sandbox is on")
            self._check_mismatch(tcid, cls, target, d)
            return d
        prev = self.verdicts.get((tcid, cls, target)) if tcid and cls in REUSE_CLASSES and target else None
        if prev is not None:
            again = self._deny_checks(text) if text is not None else None
            if again:
                return again
            d = Decision(prev.verdict, prev.reason, prev.stage, prev.judge, prev.outward)
            d.reused = True
            return d
        d = self._decide_kind(request)
        if d.verdict in ("caller", "judge") and not d.outward:
            d = Decision("judge" if self.judge else "caller", d.reason)
        self._check_mismatch(tcid, cls, target, d)
        if d.verdict == "judge":
            v, judge = judge_verdict(invocation)
            explanation = judge and (judge.get("rationale") or judge.get("reason") or judge.get("message"))
            if v == "approve":
                d = Decision("approve", explanation or "approved by the judge", "judge", judge)
            else:
                d = Decision("caller", explanation or d.reason, "judge", judge)
        return d

    def _check_mismatch(self, tcid, cls, target, d):
        """The hook and the handler disagree on the same call and operation class (another class is another
        question: one bash call can bring a shell and a read request; another target of the same class is a real
        mismatch, M7)."""
        if tcid and self.hook_verdicts.get(tcid, (None, None))[1] == cls:
            hook = self.hook_verdicts[tcid][0]
            if (hook == "deny") != (d.verdict == "deny") or (hook == "approve") != (d.verdict == "approve"):
                self.warnings.append(f"policy_mismatch: tool call {tcid}: hook {hook}, handler {d.verdict}")

    def _decide_kind(self, request):
        kind = _value(_get(request, "kind"))
        lvl = self.level
        if kind == "shell":
            return self.decide_shell(_get(request, "full_command_text", "fullCommandText") or "")
        if kind == "hook":
            tool = _get(request, "tool_name", "toolName")
            args = _hook_args(request)
            if tool == "bash":
                return self.decide_shell(_get(args, "command") or "")
            if tool == "write_bash":
                return self._write_bash(lvl, args)
            if tool in PATH_TOOLS:
                return self._path_read(lvl, args, tool, "path tool")
            if lvl == "read":
                return Decision("deny", f"{tool} is not offered at the read level")
            return Decision("judge", f"{tool}")
        if kind == "read":
            return self._path_read(lvl, {"path": _get(request, "path")}, "read", "read request")
        if kind == "url":
            return Decision("approve", "web access (documented caveat at read)") if lvl == "read" else \
                Decision("judge", "url request")
        if kind in PERMISSION_KINDS:
            if lvl == "read":
                return Decision("deny", f"{kind} requests are refused at the read level")
            return Decision("judge", f"{kind} request")
        return Decision("deny", f"unknown permission kind {kind!r}")

    def _path_read(self, lvl, args, tool, what):
        """At `auto` a read inside the run's roots (its cwd, an --isolate clone included) needs no judge: the judge
        does not know that a clone under the state directory is the workspace."""
        d = self.decide_path_read(args, tool)
        return d if lvl == "read" or d.verdict == "approve" else Decision("judge", what)

    async def on_permission(self, request, invocation=None):
        """Plan §4 permission handler: {"kind": "approve-once"} or {"kind": "reject", "feedback"}; any exception
        rejects. A caller decision waits for approve/deny or the approval timeout."""
        try:
            d = self.decide_permission(request, invocation)
            cls, target, tool = self._classify(request)
            tcid = _get(request, "tool_call_id", "toolCallId")
            agent = _get(request, "agent_id", "agentId")
            if d.verdict == "caller":
                d = await self._caller_once(request, d, cls, tool, target, tcid, agent)
            if tcid:
                self.verdicts[(tcid, cls, target)] = d
            hook = self.hook_verdicts.get(tcid) if tcid else None
            # the hook already logged this verdict for the same call and target
            logged = hook is not None and hook == (d.verdict, cls, target) and d.verdict in ("approve", "deny")
            if not d.reused and not logged:
                self._record(d, tool=tool, target=target, tool_call_id=tcid, agent_id=agent)
        except Exception as e:  # noqa: BLE001 - a handler failure must refuse
            d = Decision("deny", f"policy error: {e.__class__.__name__}")
            self._record(d, tool=str(_value(_get(request, "kind"))), target="", tool_call_id=None, agent_id=None)
        if d.verdict == "approve":
            return {"kind": "approve-once"}
        return {"kind": "reject", "feedback": d.reason}

    async def _caller_once(self, request, d, cls, tool, target, tcid, agent):
        """One approval per call, class and target: a matching request that comes while the first waits gets its
        verdict (AC-C11)."""
        key = (tcid, cls, target) if tcid and cls in REUSE_CLASSES and target else None
        if key in self.asking:
            prev = await asyncio.shield(self.asking[key])
            again = Decision(prev.verdict, prev.reason, prev.stage, prev.judge)
            again.reused = True
            return again
        fut = asyncio.get_running_loop().create_future() if key else None
        if key:
            self.asking[key] = fut
        try:
            out = await self._ask_caller(request, d, tool, target, tcid, agent)
        except BaseException:
            out = Decision("deny", "policy error: caller wait failed")
            raise
        finally:
            if key:
                del self.asking[key]
                fut.set_result(out)
        return out

    async def _ask_caller(self, request, d, tool, target, tcid, agent):
        record = {"tool_call_id": tcid, "tool": tool, "target": target, "command": self._shell_text(request),
                  "detail": _detail(request), "agent_id": agent, "stage": d.stage,
                  "rule_reason": d.reason, "judge": d.judge, "created": self.clock()}
        a = self.approvals.add(record)
        await self.approvals.wait(a)
        stage = "caller" if a.resolution == "caller" else ("stop" if a.resolution in ("stop", "interrupt")
                                                           else "timeout")
        return Decision(a.verdict, a.reason, stage, d.judge)

    def _record(self, d, *, tool, target, tool_call_id, agent_id):
        rec = {"tool_call_id": tool_call_id, "tool": tool, "target": target, "stage": d.stage,
               "verdict": "deny" if d.verdict == "deny" else "approve", "reason": d.reason, "judge": d.judge,
               "agent_id": agent_id}
        with self.lock:
            self.decisions.append(rec)
            if d.verdict == "deny":
                self.denied.append({"tool_call_id": tool_call_id, "tool": tool, "target": target,
                                    "reason": d.reason})
        if self.on_decision:
            self.on_decision(rec)


def _tool_args(tool, raw):
    """A tool call's arguments as a dict. GPT's apply_patch sends the patch as raw text, not JSON (live, 1.0.122);
    a non-JSON string from any other tool raises."""
    if isinstance(raw, str):
        if not raw.strip():
            return {}
        try:
            raw = json.loads(raw)
        except ValueError:
            if tool == "apply_patch":
                return {"input": raw}
            raise
    return {} if raw is None else raw


def _hook_args(request):
    raw = _get(request, "tool_args", "toolArgs") or {}
    try:
        return _tool_args(_get(request, "tool_name", "toolName"), raw)
    except ValueError:
        return {"command": raw}


BASH_INPUT_KEYS = ("input", "text", "command", "keys")


def _bash_inputs(args):
    """(the input, or None when no known key or several different non-empty ones are present; every string value)."""
    known = [v for v in (_get(args, k) for k in BASH_INPUT_KEYS) if isinstance(v, str)]
    distinct = {v for v in known if v}
    every = "\n".join(v for v in _strings(args))
    if not known or len(distinct) > 1:
        return None, every
    return (distinct.pop() if distinct else ""), every


def _strings(x):
    if isinstance(x, str):
        yield x
    elif isinstance(x, dict):
        for v in x.values():
            yield from _strings(v)
    elif isinstance(x, (list, tuple)):
        for v in x:
            yield from _strings(v)


def _bash_input(args):
    text = _bash_inputs(args)[0]
    return "" if text is None else text


GLOB_META = re.compile(r"[*?\[{]")


# Printer formats that read no file; *-file formats and --template may name one.
KUBECTL_OUTPUTS = frozenset(("json", "yaml", "wide", "name"))
KUBECTL_INLINE_OUTPUTS = ("custom-columns=", "jsonpath=", "jsonpath-as-json=", "go-template=", "template=")
# Short flags that take a value: the rest of a cluster after one is its value, not more flags.
KUBECTL_SHORT_VALUES = frozenset("nlLsfkc")


def _kubectl_cluster(a):
    """The flag letters of a short cluster: up to `=` or through the first flag that takes a value (its value is the
    rest). An unknown value flag only adds letters, which can only ask the caller."""
    if not a.startswith("-") or a.startswith("--"):
        return ""
    out = ""
    for c in a[1:]:
        if c == "=":
            break
        out += c
        if c == "o" or c in KUBECTL_SHORT_VALUES:
            break
    return out


def _kubectl_raw_or_printer(args):
    """--raw (the apiserver decodes the URI, so its spelling proves nothing), --template, or an -o/--output value
    outside the allowlist. pflag has no abbreviations; in a short cluster, -o takes the rest or the next word."""
    for k, a in enumerate(args):
        nxt = args[k + 1] if k + 1 < len(args) else None
        name, eq, val = a.partition("=")
        if name in ("--raw", "--flatten"):
            return f"kubectl {name}"  # --flatten prints the kubeconfig's credentials, like config view --raw
        if name == "--template":
            return "kubectl --template"
        if a.startswith("--"):
            if name != "--output":
                continue
            out = val if eq else nxt
        elif _kubectl_cluster(a).endswith("o"):
            rest = a[len(_kubectl_cluster(a)) + 1:]
            out = rest[1:] if rest.startswith("=") else (rest or nxt)
        else:
            continue
        if out is None or not (out in KUBECTL_OUTPUTS or out.startswith(KUBECTL_INLINE_OUTPUTS)):
            return f"kubectl output format {out}"
    return None


# The glob grammar (plan §4, amended). Model: the glob engine never yields `.` or `..` from a wildcard or class
# (it walks entries, or protects a leading dot), so after the first wildcard only an explicit dot can traverse.
_GLOB_SAFE = r"\w@+,%=-"
_GLOB_ALPHABET = re.compile(r"[\w@+,%=. /*?\[\]{}-]+")
# a class is non-negated; `-` only first, last or between two alphanumerics, so no range reaches `.` or `/`
_GLOB_CLASS = r"\[(?![!^\]])-?(?:[^\W_]-[^\W_]|[\w@+,%=])+-?\]"
_GLOB_TOKEN = re.compile(rf"\*|\?|{_GLOB_CLASS}|[{_GLOB_SAFE}]|\.")
_GLOB_LITERAL = re.compile(rf"[{_GLOB_SAFE}]")
GLOB_MAX_EXPANSIONS = 64
GLOB_MAX_LENGTH, GLOB_MAX_DEPTH = 4096, 16  # bounds the recursion of _glob_expand


def _brace_depth(p):
    depth = deepest = 0
    for c in p:
        depth += (c == "{") - (c == "}")
        deepest = max(deepest, depth)
    return deepest


def _glob_expand(p):
    """Brace expansion with nesting; None when braces are unbalanced, hold a range (`..`), have fewer than two
    alternatives, or expand past GLOB_MAX_EXPANSIONS."""
    out, i = [""], 0
    while i < len(p):
        c = p[i]
        if c == "}":
            return None
        if c != "{":
            out = [o + c for o in out]
            i += 1
            continue
        depth, j = 0, i
        while j < len(p):
            depth += (p[j] == "{") - (p[j] == "}")
            if depth == 0:
                break
            j += 1
        if j == len(p):
            return None
        if p.find("..", i + 1, j) >= 0:
            return None
        alts, d, start = [], 0, i + 1
        for k in range(i + 1, j):
            ch = p[k]
            if ch == "," and d == 0:
                if len(alts) + 1 >= GLOB_MAX_EXPANSIONS:
                    return None  # a 65th alternative: stop before collecting the rest
                alts.append(p[start:k])
                start = k + 1
                continue
            d += (ch == "{") - (ch == "}")
        alts.append(p[start:j])
        if len(alts) < 2:
            return None
        exp = []
        for a in alts:
            e = _glob_expand(a)
            if e is None or len(exp) + len(e) > GLOB_MAX_EXPANSIONS:
                return None
            exp += e
        if len(out) * len(exp) > GLOB_MAX_EXPANSIONS:
            return None
        out = [o + e for o in out for e in exp]
        i = j + 1
    return out


def _glob_component_ok(c):
    """A component after the first wildcard: `**`, or safe literals, `*`, `?`, dot-free non-negated classes and `.`,
    where a leading `.` must be followed by a safe literal (`.github`, `.e*`; not `.`, `..`, `.*`, `.?`)."""
    if c == "**":
        return True
    k, toks = 0, []
    while k < len(c):
        m = _GLOB_TOKEN.match(c, k)
        if not m:
            return False
        toks.append(m.group())
        k = m.end()
    if not toks:
        return False
    if toks[0] == ".":
        return len(toks) > 1 and _GLOB_LITERAL.fullmatch(toks[1]) is not None
    return True


def _glob_statics(pattern):
    """(a reason to ask the caller, or None; the static prefixes of every brace expansion)."""
    if not isinstance(pattern, str) or not pattern or not _GLOB_ALPHABET.fullmatch(pattern):
        return "glob pattern outside the safe grammar", []
    if len(pattern) > GLOB_MAX_LENGTH or _brace_depth(pattern) > GLOB_MAX_DEPTH:
        return "glob pattern too long or too deeply nested", []
    pats = _glob_expand(pattern)
    if pats is None:
        return "glob brace group outside the safe grammar", []
    statics = []
    for p in pats:
        comps = p.split("/")
        first = next((k for k, c in enumerate(comps) if GLOB_META.search(c)), len(comps))
        for c in comps[first:]:
            if not _glob_component_ok(c):
                return f"glob component {c!r} outside the safe grammar", []
        statics.append("/".join(comps[:first]) or ("/" if p.startswith("/") else "."))
    return None, statics


def _paths_of(args):
    out = []
    for key in ("path", "paths"):
        v = _get(args, key)
        if isinstance(v, str):
            out.append(v)
        elif isinstance(v, (list, tuple)):
            out += [x for x in v if isinstance(x, str)]
    return out


PATCH_FILE = re.compile(r"^\*\*\* (?:Add|Update|Delete) File: (.+)$|^\*\*\* Move to: (.+)$", re.M)


def _write_paths(tool, args):
    if tool == "apply_patch":
        text = _get(args, "input") or _get(args, "patch") or ""
        return [m.group(1) or m.group(2) for m in PATCH_FILE.finditer(text if isinstance(text, str) else "")]
    return _paths_of(args)


def _target_text(tool, args):
    if tool in ("bash",):
        return (_get(args, "command") or "").strip()
    if tool == "write_bash":
        return _bash_input(args).strip()
    if tool in PATH_TOOLS:
        return "\n".join(_paths_of(args))
    if tool in WRITE_TOOLS:
        return "\n".join(_write_paths(tool, args))
    return json.dumps(args, sort_keys=True, default=str)


def _detail(request):
    diff = _get(request, "diff")
    return {"intention": _get(request, "intention"), "diff": diff[:4096] if isinstance(diff, str) else None,
            "url": _get(request, "url"), "tool_args": _get(request, "tool_args", "toolArgs")}
