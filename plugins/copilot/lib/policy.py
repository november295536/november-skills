"""Tool-call policy for the SDK engine (plan §4): shell parser, predicates, decision functions, the preToolUse hook,
the permission handler and pending caller approvals. Stdlib only: never imports the SDK, so it is testable on the
system Python and the engine's adapters translate SDK objects to and from the plain values used here."""
import ast
import asyncio
import json
import os
import re
import shutil
import sys
import threading
import time

LEVELS = ("read", "auto", "all")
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
CD_NAMES = frozenset(["cd", "pushd", "popd"])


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
    def outputs(self):
        return [r.target for r in self.redirs if r.kind in ("w", "a", "rw", "both")]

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
    "npm": _NPM_SKIP, "yarn": _NPM_SKIP, "pnpm": _NPM_SKIP,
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

F = Flags
BASE_FLAGS = {
    "pwd": F("-L -P"),
    "ls": F("-1 -A -a -B -b -C -c -d -e -F -f -G -g -h -i -k -l -m -n -o -p -q -R -r -S -s -T -t -u -U -v -w -x "
            "--all --almost-all --human-readable --si --color? --colour? --classify --directory --reverse --recursive "
            "--size --sort= --time= --format= --group-directories-first --full-time --inode --numeric-uid-gid "
            "--no-group --literal --quoting-style= --indicator-style= --width= --time-style= --hide= --ignore= "
            "--block-size= --escape --file-type --hide-control-chars --show-control-chars",
            "-L -H --dereference --dereference-command-line --dereference-command-line-symlink-to-dir"),
    "cat": F("-b -e -l -n -s -t -u -v -A -E -T --number --number-nonblank --squeeze-blank --show-all --show-ends "
             "--show-tabs --show-nonprinting"),
    "head": F("-n= -c= -q -v --lines= --bytes= --quiet --silent --verbose", numeric=True),
    "tail": F("-n= -c= -b= -r -q -v --lines= --bytes= --quiet --silent --verbose", "-f -F --follow --retry --pid",
              numeric=True),
    "wc": F("-c -l -m -w -L --bytes --chars --lines --words --max-line-length", "--files0-from"),
    "nl": F("-b= -d= -f= -h= -i= -l= -n= -s= -v= -w= -p --body-numbering= --section-delimiter= --footer-numbering= "
            "--header-numbering= --line-increment= --join-blank-lines= --number-format= --no-renumber "
            "--number-separator= --starting-line-number= --number-width="),
    "sort": F("-b -c -C -d -f -g -h -i -M -m -n -R -r -s -u -V -z -k= -t= -S= --ignore-leading-blanks --check? "
              "--dictionary-order --ignore-case --general-numeric-sort --human-numeric-sort --ignore-nonprinting "
              "--month-sort --numeric-sort --random-sort --reverse --version-sort --merge --key= --field-separator= "
              "--unique --stable --zero-terminated --buffer-size= --parallel= --debug --sort=",
              "-o -T --compress-program --files0-from --output --temporary-directory --random-source --batch-size"),
    "uniq": F("-c -d -D? -u -i -f= -s= --count --repeated --all-repeated? --unique --ignore-case --skip-fields= "
              "--skip-chars= --check-chars= --zero-terminated"),
    "grep": F("-a -b -c -E -F -G -H -h -I -i -L -l -n -o -p -P -q -r -s -U -u -v -w -x -y -z -A= -B= -C= -D= -d= -e= "
              "-f@ -m= --extended-regexp --fixed-strings --basic-regexp --perl-regexp --ignore-case --no-ignore-case "
              "--invert-match --word-regexp --line-regexp --count --color? --colour? --files-with-matches "
              "--files-without-match --max-count= --only-matching --quiet --silent --no-messages --byte-offset "
              "--with-filename --no-filename --label= --line-number --line-buffered --null --null-data --text "
              "--binary-files= --recursive --include= --exclude= --exclude-dir= --include-dir= --exclude-from@ "
              "--after-context= --before-context= --context? --regexp= --file@ --directories= --devices=",
              "-R -S -O -J -M -Z -X --dereference-recursive --decompress --bz2decompress --lzma --xz --mmap "
              "--initab", numeric=True),
    "rg": F("-A= -B= -C= -a -b -c -e= -E= -f@ -F -g= -H -i -I -j= -l -m= -M= -n -N -o -p -q -r= -s -S -t= -T= -u -U "
            "-v -w -x -0 -. -d= --after-context= --before-context= --context= --context-separator= --text --binary "
            "--byte-offset --case-sensitive --color= --colors= --column --count --count-matches --crlf --no-crlf "
            "--engine= --encoding= --field-context-separator= --field-match-separator= --file@ --files "
            "--files-with-matches --files-without-match --fixed-strings --glob= --glob-case-insensitive --heading "
            "--no-heading --hidden --no-hidden --iglob= --ignore-case --ignore-file@ --ignore-file-case-insensitive "
            "--include-zero --invert-match --json --no-json --line-buffered --block-buffered --line-number "
            "--no-line-number --line-regexp --max-columns= --max-columns-preview --max-count= --max-depth= "
            "--maxdepth= --max-filesize= --mmap --no-mmap --multiline --no-multiline --multiline-dotall --no-config "
            "--no-ignore --no-ignore-dot --no-ignore-exclude --no-ignore-files --no-ignore-global --no-ignore-parent "
            "--no-ignore-vcs --no-require-git --no-messages --no-unicode --null --null-data --one-file-system "
            "--only-matching --passthru --path-separator= --pcre2 --no-pcre2 --pretty --quiet --regex-size-limit= "
            "--dfa-size-limit= --regexp= --replace= --smart-case --sort= --sortr= --sort-files --stats --no-stats "
            "--threads= --trim --no-trim --type= --type-not= --type-add= --type-clear= --type-list --unrestricted "
            "--vimgrep --with-filename --no-filename --word-regexp --auto-hybrid-regex",
            "-L -z --follow --pre --pre-glob --hostname-bin --hyperlink-format --search-zip",
            abbrev=False, pflag=True),
    "file": F("-b -E -h -I -i -k -N -n -0 -r -e= --brief --mime --mime-type --mime-encoding --no-dereference "
              "--keep-going --raw --print0 --no-pad --no-buffer --exclude=",
              "-L -z -Z -m -f -C -P -s --dereference --uncompress --uncompress-noreport --magic-file --files-from "
              "--compile --parameter"),
    "stat": F("-F -f= -L -l -n -q -r -s -t= -x -c= --format= --printf= --terse --dereference"),
    "du": F("-A -a -B= -c -d= -g -H -h -I= -k -m -n -P -r -s -t= -x --all --apparent-size --block-size= --bytes "
            "--total --max-depth= --human-readable --si --summarize --threshold= --exclude= --exclude-from@ "
            "--one-file-system --inodes --null --count-links -l",
            "-L -X --dereference --files0-from --dereference-args -D"),
    "tree": F("-a -d -f -x -L= -P= -I= -q -N -Q -p -u -g -s -h -D -F -v -t -c -U -r -i -A -S -n -C -X -J --gitignore "
              "--gitfile@ --ignore-case --matchdirs --metafirst --prune --info --noreport --charset= --filelimit= "
              "--timefmt= --si --du --inodes --device --dirsfirst --filesfirst --sort=",
              "-l -o -R -H -T --fromfile --fromtabfile --hyperlink"),
    "diff": F("-a -b -B -c -C= -d -D= -e -f -H -i -I= -L= -n -N -P -p -q -s -S= -t -T -u -U= -w -W= -x= -X@ -y "
              "--brief --report-identical-files --context? --unified? --ed --normal --rcs --side-by-side --width= "
              "--left-column --suppress-common-lines --text --ignore-case --ignore-tab-expansion "
              "--ignore-trailing-space --ignore-space-change --ignore-all-space --ignore-blank-lines "
              "--ignore-matching-lines= --ignore-file-name-case --no-ignore-file-name-case --strip-trailing-cr "
              "--expand-tabs --initial-tab --label= --new-file --unidirectional-new-file --show-c-function "
              "--show-function-line= --minimal --speed-large-files --horizon-lines= --to-file@ --from-file@ "
              "--exclude= --exclude-from@ --color? --suppress-blank-empty --tabsize= --line-format= "
              "--old-line-format= --new-line-format= --unchanged-line-format= --old-group-format= "
              "--new-group-format= --changed-group-format= --unchanged-group-format= --ifdef= --no-dereference "
              "--palette=",
              "-r -l --recursive --paginate --starting-file"),
    "jq": F("-r -j -a -c -n -e -s -S -C -M -R --raw-output --raw-output0 --join-output --ascii-output "
            "--compact-output --null-input --exit-status --slurp --sort-keys --color-output --monochrome-output "
            "--raw-input --tab --indent= --unbuffered --stream --stream-errors --seq --arg== --argjson== "
            "--slurpfile=@ --rawfile=@ --args --jsonargs",
            "-f -L --from-file --library-path", abbrev=False),
    "date": F("-j -n -R -u -r@ -v= -f@ -d= -I? --utc --universal --rfc-email --rfc-3339= --iso-8601? --date= "
              "--reference@", "-s --set --file"),
    "basename": F("-a -s= -z --multiple --suffix= --zero"),
    "dirname": F("-z --zero"),
    "realpath": F("-e -m -L -P -q -s -z --canonicalize-existing --canonicalize-missing --logical --physical "
                  "--quiet --strip --no-symlinks --zero --relative-to@ --relative-base@"),
    "which": F("-a -s"),
    "cut": F("-b= -c= -d= -f= -n -s -w -z --complement --output-delimiter= --only-delimited --delimiter= --fields= "
             "--characters= --bytes= --zero-terminated"),
    "tr": F("-C -c -d -s -u --complement --delete --squeeze-repeats --truncate-set1"),
    "comm": F("-1 -2 -3 -i -z --check-order --nocheck-order --output-delimiter= --total --zero-terminated"),
    "column": F("-t -x -c= -s= -n -e -o= --table --fillrows --columns= --separator= --output-separator="),
    "uname": F("-a -m -n -p -r -s -v -o -i --all --kernel-name --nodename --kernel-release --kernel-version "
               "--machine --processor --hardware-platform --operating-system"),
    "type": F("-a -f -p -P -t"),
    "cd": F(""),
}
PRINTF_ASSIGN = re.compile(r"%[^A-Za-z%]*[hlLqjzt]*n")
TEXT_ALL = frozenset(["echo", "printf", "true", "test", "[", "tr"])
FIND_GLOBAL = frozenset(["-H", "-P", "-E", "-X", "-d", "-s", "-x"])
FIND_NOARG = frozenset(["-print", "-print0", "-prune", "-empty", "-depth", "-xdev", "-mount", "-true", "-false",
                        "-not", "!", "-o", "-or", "-a", "-and", "-nouser", "-nogroup", "-ls", "-quit", "-readable",
                        "-writable", "-executable", "(", ")", ","])
FIND_TEXT = frozenset(["-name", "-iname", "-path", "-ipath", "-wholename", "-iwholename", "-lname", "-ilname",
                       "-regex", "-iregex", "-type", "-xtype", "-maxdepth", "-mindepth", "-size", "-mtime", "-mmin",
                       "-atime", "-amin", "-ctime", "-cmin", "-Btime", "-Bmin", "-perm", "-user", "-group", "-uid",
                       "-gid", "-links", "-inum", "-fstype", "-flags", "-printf", "-newermt"])
FIND_FILE = frozenset(["-newer", "-anewer", "-cnewer", "-samefile"])

G = Flags
_DIFF = ("-p -u -s --patch --no-patch -U? --unified? --raw --patch-with-raw --patch-with-stat --stat? "
         "--compact-summary --numstat --shortstat --dirstat? --cumulative --summary --name-only --name-status "
         "--submodule? --color? --no-color --color-moved? --no-color-moved --color-moved-ws= --no-color-moved-ws "
         "--word-diff? --word-diff-regex= --color-words? --no-renames --rename-empty --no-rename-empty --check "
         "--ws-error-highlight= --full-index --binary --abbrev? --no-abbrev -B? --break-rewrites? -M? --find-renames? "
         "-C? --find-copies? --find-copies-harder -D --irreversible-delete -l= -S= -G= --find-object= --pickaxe-all "
         "--pickaxe-regex -R --relative? --no-relative -a --text --ignore-cr-at-eol --ignore-space-at-eol -b "
         "--ignore-space-change -w --ignore-all-space --ignore-blank-lines -I= --ignore-matching-lines= "
         "--inter-hunk-context= -W --function-context --exit-code --quiet --no-ext-diff --no-textconv "
         "--ignore-submodules? --src-prefix= --dst-prefix= --no-prefix --default-prefix --line-prefix= "
         "--ita-invisible-in-index --ita-visible-in-index --diff-filter= --diff-algorithm= --minimal --patience "
         "--histogram --anchored= --indent-heuristic --no-indent-heuristic --output-indicator-new= "
         "--output-indicator-old= --output-indicator-context= -z")
_GIT_BLOCKED = ("-O --ext-diff --textconv --output --no-index --show-signature --open-files-in-pager --paginate "
                "--filters --exec --upload-pack --receive-pack")
_REVS = ("--all --branches? --tags? --remotes? --glob= --exclude= --exclude-hidden= --not --since= --after= "
         "--until= --before= --author= --committer= --grep= --grep-reflog= --all-match --invert-grep -i "
         "--regexp-ignore-case --basic-regexp -E --extended-regexp -F --fixed-strings -P --perl-regexp -n= "
         "--max-count= --skip= --merges --no-merges --min-parents= --max-parents= --no-min-parents --no-max-parents "
         "--first-parent --exclude-first-parent-only --reflog --alternate-refs --single-worktree --ignore-missing "
         "--bisect --cherry-mark --cherry-pick --left-only --right-only --cherry --walk-reflogs -g --merge --boundary "
         "--simplify-by-decoration --show-pulls --full-history --dense --sparse --simplify-merges --ancestry-path? "
         "--date-order --author-date-order --topo-order --reverse --no-walk? --do-walk --remove-empty "
         "--since-as-filter= --parents --children --left-right")
_LOG = ("--pretty? --format= --abbrev-commit --no-abbrev-commit --oneline --encoding= --expand-tabs? "
        "--no-expand-tabs --notes? --no-notes --show-notes? --show-notes-by-default --standard-notes "
        "--no-standard-notes --relative-date --date= --graph --show-linear-break? --decorate? --no-decorate "
        "--decorate-refs= --decorate-refs-exclude= --clear-decorations --source --mailmap --no-mailmap --use-mailmap "
        "--no-use-mailmap --full-diff --log-size -L= --follow --no-follow -m -c --cc --combined-all-paths "
        "--diff-merges= --no-diff-merges --remerge-diff -t")


def _respec(spec, drop=(), stuck=()):
    """`spec` without the options named in `drop`, and with those in `stuck` taking their value only attached."""
    out = []
    for tok in spec.split():
        name = re.sub(r"[=@?!]+$", "", tok)
        if name in drop:
            continue
        out.append(name + "=!" if name in stuck else tok)
    return " ".join(out)


# git takes these only as --x=v; a separate word would be parsed as the next option
_LOG_STUCK = ("--format", "--min-parents", "--max-parents")
_LOG_ALL = _respec(_DIFF + " " + _REVS + " " + _LOG, stuck=_LOG_STUCK)
# rev-list rejects these log options (git 2.50)
_REV_LIST_DROP = ("--notes", "--show-notes", "--show-notes-by-default", "--decorate", "--no-decorate",
                  "--decorate-refs", "--decorate-refs-exclude", "--clear-decorations", "--source", "--mailmap",
                  "--no-mailmap", "--use-mailmap", "--no-use-mailmap", "--full-diff", "--cc", "--remerge-diff", "-c",
                  "-t", "-L")
GIT_FLAGS = {
    "log": G(_LOG_ALL, _GIT_BLOCKED, numeric=True),
    "show": G(_LOG_ALL, _GIT_BLOCKED, numeric=True),
    "diff": G(_DIFF + " --cached --staged --merge-base", _GIT_BLOCKED),
    "grep": G("-i --ignore-case -I -w --word-regexp -v --invert-match -h -H --full-name -E --extended-regexp -G "
              "--basic-regexp -F --fixed-strings -P --perl-regexp -n --line-number --column -l --files-with-matches "
              "--name-only -L --files-without-match -z --null -o --only-matching -c --count --color? --no-color "
              "--break --heading -p --show-function -A= --after-context= -B= --before-context= -C= --context= -W "
              "--function-context -m= --max-count= --threads= -f@ -e= --and --or --not --all-match -q --quiet "
              "--cached --untracked --exclude-standard --no-exclude-standard --recurse-submodules --max-depth= -r "
              "--recursive --no-recursive -a --text --no-textconv", _GIT_BLOCKED, numeric=True),
    "blame": G("-b --root --show-stats --score-debug -f --show-name -n --show-number -p --porcelain "
               "--line-porcelain -c -t -l -s -e --show-email -w --ignore-rev= --ignore-revs-file@ --color-lines "
               "--color-by-age --minimal --progress --no-progress -L= -S@ --contents@ --reverse --first-parent "
               "--encoding= --date= -M? -C? --abbrev? --since= --incremental", _GIT_BLOCKED),
    "ls-tree": G("-d -r -t -l --long -z --name-only --name-status --object-only --full-name --full-tree --abbrev? "
                 "--format=", _GIT_BLOCKED),
    "ls-files": G("-c --cached -d --deleted -m --modified -o --others -i --ignored -s --stage -u --unmerged -k "
                  "--killed -t -v -f -z --directory --no-empty-directory --eol --deduplicate -x= --exclude= -X@ "
                  "--exclude-from@ --exclude-per-directory= --exclude-standard --error-unmatch --with-tree= "
                  "--full-name --recurse-submodules --abbrev? --format= --debug --sparse --resolve-undo",
                  _GIT_BLOCKED),
    # rev-parse takes these values only attached (`--since=x`); a bare one is passed through as a revision flag
    "rev-parse": G("--verify -q --quiet --sq --short? --abbrev-ref? --symbolic --symbolic-full-name --all "
                   "--branches? --tags? --remotes? --glob=! --exclude=! --exclude-hidden=! --disambiguate=! "
                   "--local-env-vars --path-format= --git-dir --git-common-dir --absolute-git-dir "
                   "--is-inside-git-dir --is-inside-work-tree --is-bare-repository --is-shallow-repository "
                   "--resolve-git-dir@ --git-path= --show-toplevel --show-superproject-working-tree "
                   "--shared-index-path --show-object-format? --show-ref-format --show-cdup --show-prefix --since=! "
                   "--after=! --until=! --before=! --revs-only --no-revs --flags --no-flags --default= --prefix= --not "
                   "--end-of-options", _GIT_BLOCKED),
    "cat-file": G("-t -s -e -p --batch? --batch-check? --batch-command? --batch-all-objects --buffer --unordered "
                  "--follow-symlinks -Z --allow-unknown-type --use-mailmap --no-use-mailmap --mailmap --no-mailmap "
                  "--path=", _GIT_BLOCKED),
    "status": G("-s --short -b --branch --show-stash --porcelain? --long -v --verbose -u? --untracked-files? "
                "--ignore-submodules? --ignored? -z --column? --no-column --ahead-behind --no-ahead-behind --renames "
                "--no-renames --find-renames?", _GIT_BLOCKED),
    # shortlog's -n and --committer differ from the revision options of the same name
    "shortlog": G("-n --numbered -s --summary -e --email -c --committer? --format= --group= -w? " +
                  " ".join(t for t in _REVS.split() if t not in ("-n=", "--committer=")),
                  _GIT_BLOCKED),
    "describe": G("--dirty? --broken? --all --tags --contains --abbrev? --candidates= --exact-match --debug --long "
                  "--match= --exclude= --always --first-parent", _GIT_BLOCKED),
    "merge-base": G("-a --all --octopus --independent --is-ancestor --fork-point", _GIT_BLOCKED),
    "show-ref": G("--head --branches --tags -d --dereference -s --hash? --verify --abbrev? -q --quiet --exists",
                  _GIT_BLOCKED),
    "for-each-ref": G("--count= --sort= --format= --color? -s --shell -p --perl --python --tcl --points-at= "
                      "--merged? --no-merged? --contains? --no-contains? --ignore-case --omit-empty --exclude= "
                      "--include-root-refs --start-after=", _GIT_BLOCKED),
    "name-rev": G("--tags --refs= --exclude= --all --no-undefined --always --name-only", _GIT_BLOCKED),
    "rev-list": G(_respec(_REVS + " " + _LOG + " --count --objects --objects-edge --objects-edge-aggressive "
                          "--unpacked --object-names --no-object-names --filter= --no-filter --filter-print-omitted "
                          "--missing= --exclude-promisor-objects --header --timestamp --disk-usage? --quiet "
                          "--bisect-vars --bisect-all --use-bitmap-index", drop=_REV_LIST_DROP,
                          stuck=_LOG_STUCK + ("--filter", "--missing")), _GIT_BLOCKED, numeric=True),
}
# Placeholders that verify signatures run gpg.program (V4). git's pretty parser allows only non-letters (magic
# byte, <(..), C(..)) between % and the letter, so %[^A-Za-z]*G is every %G placeholder named in argv; atoms may be
# any case.
SIGNATURE_FORMAT = re.compile(r"%[^A-Za-z]*G|(?i:signature)")
# Named formats git builds in; any other name may be a pretty.<name> alias from config, a format never checked here.
GIT_PRETTY_NAMES = frozenset("oneline short medium full fuller reference email mboxrd raw".split())
GIT_GROUP_NAMES = frozenset(("author", "committer"))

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
_S3_TRANSFER = {"--quiet": FLAG, "--only-show-errors": FLAG, "--no-progress": FLAG, "--recursive": FLAG,
                "--dryrun": FLAG, "--include": VALUE, "--exclude": VALUE, "--acl": VALUE, "--follow-symlinks": FLAG,
                "--no-follow-symlinks": FLAG, "--no-guess-mime-type": FLAG, "--sse": "opt", "--sse-c": "opt",
                "--sse-c-key": VALUE, "--sse-kms-key-id": VALUE, "--sse-c-copy-source": "opt",
                "--sse-c-copy-source-key": VALUE, "--storage-class": VALUE, "--grants": "multi",
                "--website-redirect": VALUE, "--content-type": VALUE, "--cache-control": VALUE,
                "--content-disposition": VALUE, "--content-encoding": VALUE, "--content-language": VALUE,
                "--expires": VALUE, "--source-region": VALUE, "--metadata": VALUE, "--metadata-directive": VALUE,
                "--expected-size": VALUE, "--request-payer": "opt", "--checksum-mode": VALUE,
                "--checksum-algorithm": VALUE, "--delete": FLAG, "--exact-timestamps": FLAG, "--size-only": FLAG,
                "--force-glacier-transfer": FLAG, "--ignore-glacier-warnings": FLAG, "--copy-props": VALUE,
                "--no-overwrite": FLAG}
AWS_TABLES = {
    ("s3", "ls"): {"--recursive": FLAG, "--human-readable": FLAG, "--summarize": FLAG, "--request-payer": "opt",
                   "--bucket-name-prefix": VALUE, "--bucket-region": VALUE},
    ("s3", "cp"): _S3_TRANSFER, ("s3", "mv"): _S3_TRANSFER, ("s3", "sync"): _S3_TRANSFER,
    ("sts", "get-caller-identity"): {},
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
AWS_S3_CP_READ = frozenset(["--quiet", "--only-show-errors", "--no-progress", "--request-payer", "--expected-size",
                            "--sse-c", "--sse-c-key", "--checksum-mode", "--source-region"])


# Operands each named operation takes (pattern operations take none).
AWS_ARITY = {("s3", "ls"): 1, ("s3", "cp"): 2}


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


AWS_WRITE_PREFIXES = ("create-", "delete-", "put-", "update-", "modify-", "terminate-", "stop-", "reboot-", "run-",
                      "invoke-", "send-", "publish-", "attach-", "detach-", "associate-", "disassociate-", "enable-",
                      "disable-", "tag-", "untag-", "register-", "deregister-", "restore-", "copy-", "import-",
                      "set-", "add-", "remove-", "reset-", "cancel-", "rotate-", "revoke-", "authorize-")
AWS_SECRET_WORDS = ("secret", "password", "token", "credential", "access-details")
TF_READS = {
    ("show",): {"-no-color": FLAG, "-json": FLAG},
    ("validate",): {"-no-color": FLAG, "-json": FLAG},
    ("version",): {"-json": FLAG},
    ("state", "list"): {"-state": FILE, "-id": VALUE},
    ("state", "show"): {"-state": FILE, "-no-color": FLAG},
}
GH_WRITES = {
    "pr": {"create", "new", "comment", "merge", "edit", "close", "reopen", "review", "ready"},
    "issue": {"create", "new", "comment", "edit", "close", "reopen", "delete"},
    "run": {"rerun", "cancel", "delete"},
    "release": {"create", "new", "delete", "edit", "upload"},
    "repo": {"create", "new", "delete", "edit", "fork", "rename", "archive"},
    "secret": {"set", "delete", "remove"},
    "variable": {"set", "delete", "remove"},
    "workflow": {"run", "enable", "disable"},
}
TF_WRITES = {("apply",), ("destroy",), ("import",), ("taint",), ("untaint",), ("state", "rm"), ("state", "mv"),
             ("state", "push"), ("force-unlock",)}
KUBECTL_WRITES = {"apply", "create", "delete", "patch", "replace", "edit", "scale", "set", "label", "annotate",
                  "expose", "run", "exec", "cp", "drain", "cordon", "uncordon", "taint", "autoscale", "attach",
                  "port-forward"}
KUBECTL_ROLLOUT_WRITES = {"restart", "undo", "pause", "resume"}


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
    a substitution or a glob); `targets` its redirection targets; `stdin` its heredocs and here-strings; `assigns`
    the assignments before it (a command of assignments only has an empty argv)."""
    __slots__ = ("argv", "dyn", "targets", "stdin", "assigns")

    def __init__(self, argv, dyn, targets=(), stdin=(), assigns=()):
        self.argv, self.dyn, self.targets, self.stdin = list(argv), list(dyn), list(targets), list(stdin)
        self.assigns = list(assigns)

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
            elif c == "`":
                i, dyn, plain = self._backtick(i + 1), True, False
            elif c == "$":
                i, d, s = self._dollar(i)
                out.append(s)
                dyn, plain = dyn or d, False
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
        return i, text, dyn or glob, quoted, Word(text, plain, bare and text.isdigit(), not quoted,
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
    cmds, words, dyns, targets, stdin, assigns = [], [], [], [], [], []
    mode, cases, k = None, 0, 0

    def flush():
        if words or assigns:
            cmds.append(Cmd(words, dyns, targets, stdin, assigns))
        for x in (words, dyns, targets, stdin, assigns):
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
    shift shopt shuf sleep sort split stat strings sum sw_vers tac tail tee test tf-readonly times touch tr tree
    true truncate tsort tty type typeset ulimit umask uname unexpand uniq unset unxz unzip uptime wait wc whence
    which whoami xxd xz xzcat yes yq zcat""".split())
# Variables that make a command load code or run another program, or point git, a pager or a loader elsewhere.
RISKY_ENV = re.compile(r"GIT_\w*|\w*PAGER|EDITOR|VISUAL|\w*BROWSER|PATH|LD_\w+|DYLD_\w+|BASH_ENV|ENV|PROMPT_COMMAND"
                       r"|PS4|SHELLOPTS|BASHOPTS|ZDOTDIR|HOME|XDG_CONFIG_HOME|NODE_OPTIONS|PYTHON\w*|RUBYOPT|RUBYLIB"
                       r"|PERL5OPT|PERL5LIB|PERLLIB|LESSOPEN|LESSCLOSE|KUBECONFIG|AWS_CONFIG_FILE|\w*_EXTERNAL_DIFF")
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
# Local subcommands whose arguments can still reach a remote or change config: an argument built at run time asks.
GIT_DYNAMIC_ASK = frozenset(["remote", "submodule", "archive", "config"])
GIT_REMOTE_WRITES = frozenset(["push", "send-email", "send-pack", "http-push", "imap-send"])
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
# `git -c` keys that change only output or identity.
GIT_SAFE_CONFIG = re.compile(r"(?i)(color|advice|log|status|column|i18n|grep|blame|user)\.[\w.-]+|core\.(quotepath"
                             r"|abbrev|autocrlf|safecrlf|filemode|ignorecase|precomposeunicode)|safe\.directory"
                             r"|init\.defaultbranch|diff\.(renames|algorithm|noprefix|mnemonicprefix|relative|context"
                             r"|interhunkcontext|indentheuristic|colormoved\w*)|merge\.conflictstyle|pull\.rebase"
                             r"|protocol\.version|gc\.auto|maintenance\.auto")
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
HELM_READS = frozenset(["list", "ls", "status", "history", "version", "show", "inspect", "search", "template", "lint",
                        "env"])
# The read subcommands' options that neither run a program (--post-renderer), fetch a chart (--repo) nor carry
# credentials.
HELM_READ_FLAGS = ("-a --all -A --all-namespaces -d --date -r --reverse -m= --max= --offset= -f= --filter= -q --short "
                   "--deployed --failed --pending --superseded --uninstalled --uninstalling --time-format= "
                   "--no-headers -o= --output= --revision= --show-desc --show-resources --version= --devel --regexp "
                   "--max-col-width= --fail-on-no-result --list-repo-url -s= --set= --set-string= --set-file= "
                   "--set-json= --set-literal= --values= --include-crds --skip-crds --skip-tests --kube-version= "
                   "--api-versions= --release-name --name-template= --show-only= --is-upgrade --no-hooks --strict "
                   "--with-subcharts --quiet --client --skip-schema-validation --disable-openapi-validation "
                   "--generate-name -g --description= --output-dir= --template=")
HELM_WRITES = frozenset(["install", "upgrade", "uninstall", "delete", "del", "un", "rollback", "push"])
HTTP_READ_METHODS = frozenset(["GET", "HEAD"])
CURL_VALUE_SHORT = frozenset("AbcCDeEHKmoPQrtuUwxyYz")
HTTPIE_DATA = re.compile(r"[^=:@]*(:=@|:=|=@|@|=(?!=))")
PYTHON = re.compile(r"python(\d+(\.\d+)*)?|pypy\d*")
PYTHON_LOCAL_MODULES = frozenset(["json.tool", "tokenize", "ast", "dis", "py_compile", "tabnanny"])
# Standard modules inline Python may not import: they reach the network, run programs or code, or load native code.
PYTHON_DENIED = frozenset("""socket ssl http urllib ftplib smtplib imaplib poplib xmlrpc asyncio subprocess
    multiprocessing ctypes pty telnetlib nntplib socketserver wsgiref smtpd webbrowser antigravity runpy code codeop
    pdb pydoc timeit cProfile profile trace doctest unittest importlib pkgutil zipimport builtins posix nt pickle
    marshal shelve ensurepip venv""".split()) | {"logging.handlers", "logging.config"}
PYTHON_DENIED_CALLS = frozenset(["__import__", "exec", "eval", "compile", "globals", "breakpoint", "__builtins__",
                                 "attrgetter", "methodcaller"])
# Attributes that reach other modules' code or the builtins from any object.
PYTHON_DUNDERS = frozenset("""__subclasses__ __globals__ __builtins__ __code__ __bases__ __mro__ __loader__ __spec__
    __import__""".split())
PYTHON_OS_RUN = re.compile(r"system|popen|exec\w*|spawn\w*|posix_spawn\w*|fork\w*|startfile")
NODE_BUILTINS = frozenset("""assert assert/strict buffer console constants crypto diagnostics_channel events fs
    fs/promises os path path/posix path/win32 perf_hooks process punycode querystring readline readline/promises
    stream stream/promises string_decoder timers timers/promises tty url util util/types zlib""".split())
NODE_CODE_RISK = re.compile(r"\bfetch\s*\(|\beval\s*\(|\bFunction\s*\(|\bnew\s+Function\b"
                            r"|\bconstructor\s*(\(|\[|\.\s*constructor)|\bWebSocket\b|\bXMLHttpRequest\b"
                            r"|\bEventSource\b|process\s*\.\s*(binding|_linkedBinding|dlopen|mainModule)"
                            r"|\brequire\b(?!\s*\(\s*['\"])|\bimport\s*\((?!\s*['\"])"
                            r"|\bgetBuiltinModule\b(?!\s*\(\s*['\"])")
NODE_MODULES = re.compile(r"\brequire\s*\(\s*['\"]([^'\"]*)['\"]|\bimport\s*\(\s*['\"]([^'\"]*)['\"]"
                          r"|\bgetBuiltinModule\s*\(\s*['\"]([^'\"]*)['\"]"
                          r"|(?:^|[;{}\n])\s*import\s+(?:[\w$*{}\s,]+?\s+from\s*)?['\"]([^'\"]*)['\"]"
                          r"|(?:^|[;{}\n])\s*export\s+[^;'\"]*?\bfrom\s*['\"]([^'\"]*)['\"]")
NODE_SAFE_FLAGS = frozenset(["--no-warnings", "--no-deprecation", "--trace-warnings", "--enable-source-maps",
                             "--input-type=module", "--input-type=commonjs"])
# A Ruby, Perl or PHP program that only prints a literal (or each input line).
PRINT_ONLY = re.compile(r"\s*(print|puts|say|echo|printf|p)\s*\(?\s*(\$_|\"([^\"$@`\\{}#]|\\[nt])*\"|'[^'\\]*'|\d+)?"
                        r"\s*\)?\s*;?\s*")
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
# Options of local tools that run a program of the caller's choosing.
PROGRAM_OPTIONS = {"rg": ("--pre",), "split": ("--filter",), "sort": ("--compress-program",)}


def _worst(decisions, reason):
    for verdict in ("deny", "caller"):
        for d in decisions:
            if d.verdict == verdict:
                return d
    return Decision("approve", reason)


def _curl_write(args):
    """The first transfer (curl separates them with --next) that sends a body or a method other than GET/HEAD."""
    group = []
    for a in args + ["--next"]:
        if a not in ("--next", "-:"):
            group.append(a)
            continue
        why = _curl_transfer(group)
        if why:
            return why
        group = []
    return None


def _curl_transfer(args):
    get, why = False, None
    for k, a in enumerate(args):
        nxt = args[k + 1] if k + 1 < len(args) else ""
        flag, eq, val = a.partition("=")
        if a in ("-G", "--get"):
            get = True
        elif flag == "--request" or flag == "-X":
            method = val if eq and flag == "--request" else nxt
            if method.upper() not in HTTP_READ_METHODS:
                return f"curl --request {method}"
        elif flag in ("--form", "--form-string", "--json"):
            return f"curl {flag}"  # -G turns only --data into a query
        elif flag.startswith("--data"):
            why = why or f"curl {flag}"
        elif flag == "--upload-file":
            return "curl --upload-file"
        elif a.startswith("-") and not a.startswith("--"):
            for j, ch in enumerate(a[1:], 1):
                if ch == "G":
                    get = True
                    continue
                if ch == "X":
                    method = a[j + 1:] or nxt
                    if method.upper() not in HTTP_READ_METHODS:
                        return f"curl -X {method}"
                    break
                if ch == "T":
                    return "curl -T"
                if ch == "F":
                    return "curl -F"
                if ch == "d":
                    why = why or "curl -d"
                    break
                if ch in CURL_VALUE_SHORT:
                    break
    return None if get else why


def _http_write(name, args):
    """A curl, wget or HTTPie call that sends a body or a method other than GET/HEAD, else None."""
    if name == "curl":
        return _curl_write(args)
    if name == "wget":
        for k, a in enumerate(args):
            flag, eq, val = a.partition("=")
            if flag in ("--post-data", "--post-file", "--body-data", "--body-file"):
                return f"wget {flag}"
            if flag == "--method":
                method = val if eq else (args[k + 1] if k + 1 < len(args) else "")
                if method.upper() not in HTTP_READ_METHODS:
                    return f"wget --method {method}"
        return None
    pos = [a for a in args if not a.startswith("-")]
    if any(a in ("-f", "--form", "--multipart") for a in args):
        return f"{name} --form"
    if pos and pos[0].isalpha() and pos[0].isupper():
        if pos[0] not in HTTP_READ_METHODS:
            return f"{name} {pos[0]}"
        pos = pos[1:]
    if any(HTTPIE_DATA.match(a) for a in pos[1:]):
        return f"{name} with request data"
    return None


def _python_code(code):
    """Why inline Python goes to the caller, or None: every import a standard module that neither reaches the
    network nor runs programs or code, and no call that runs a program or code."""
    try:
        tree = ast.parse(code)
    except (SyntaxError, ValueError):
        return "Python code that does not parse here"
    modules, os_names = {"__builtins__", "builtins"}, set()
    for node in ast.walk(tree):
        if isinstance(node, (ast.Import, ast.ImportFrom)):
            if isinstance(node, ast.ImportFrom):
                if node.level or not node.module:
                    return "a relative import"
                if node.module in ("os", "posix") and any(PYTHON_OS_RUN.fullmatch(a.name) or a.name == "*"
                                                         for a in node.names):
                    return f"from {node.module} import a function that runs programs"
                mods = [node.module] + [f"{node.module}.{a.name}" for a in node.names]  # a member may be a module
            else:
                mods = [a.name for a in node.names]
                modules |= {a.asname or a.name.partition(".")[0] for a in node.names}
                os_names |= {a.asname or a.name for a in node.names if a.name in ("os", "posix")}
            for mod in mods:
                top = mod.partition(".")[0]
                if mod == "__future__" or top == "__future__":
                    continue
                if top not in sys.stdlib_module_names or top.startswith("_") or top in PYTHON_DENIED or \
                        any(mod == d or mod.startswith(d + ".") for d in PYTHON_DENIED):
                    return f"imports {mod}"
        elif isinstance(node, ast.Name) and node.id in PYTHON_DENIED_CALLS:
            return f"uses {node.id}"
        elif isinstance(node, ast.Attribute) and (node.attr in PYTHON_DUNDERS or node.attr in PYTHON_DENIED_CALLS):
            return f"uses .{node.attr}"
    for node in ast.walk(tree):
        if isinstance(node, ast.Attribute) and isinstance(node.value, ast.Name) and node.value.id in modules and \
                (PYTHON_OS_RUN.fullmatch(node.attr) and node.value.id in os_names or
                 node.attr == "modules" or node.value.id in ("__builtins__", "builtins")):
            return f"uses {node.value.id}.{node.attr}"
        # getattr reaches any member of a module by a name the code builds
        if isinstance(node, ast.Call) and isinstance(node.func, ast.Name) and node.func.id == "getattr" and \
                node.args and isinstance(node.args[0], ast.Name) and node.args[0].id in modules:
            return f"uses getattr on {node.args[0].id}"
    return None


def _node_code(code):
    if NODE_CODE_RISK.search(code):
        return f"uses {NODE_CODE_RISK.search(code).group(0)}"
    for m in NODE_MODULES.finditer(code):
        mod = next(g for g in m.groups() if g is not None)
        mod = mod[5:] if mod.startswith("node:") else mod
        if mod not in NODE_BUILTINS and not re.fullmatch(r"\.\.?/[^'\"]*\.json", mod):  # JSON data runs no code
            return f"loads {mod}"
    return None


def _sed_scripts(args):
    """sed's scripts (every -e, else the first operand), or None when a script comes from a file."""
    scripts, k, given = [], 0, False
    while k < len(args):
        a = args[k]
        nxt = args[k + 1] if k + 1 < len(args) else ""
        if a == "--":
            k += 1
            break
        if not a.startswith("-") or a == "-":
            break
        if a.startswith("--"):
            flag, eq, val = a.partition("=")
            if len(flag) > 3 and "--file".startswith(flag):
                return None
            if len(flag) > 3 and "--expression".startswith(flag):
                scripts.append(val if eq else nxt)
                given, k = True, k + (1 if eq else 2)
            elif len(flag) > 3 and "--line-length".startswith(flag):
                k += 1 if eq else 2
            else:
                k += 1
            continue
        body, k = a[1:], k + 1
        for j, ch in enumerate(body):
            rest = body[j + 1:]
            if ch == "f":
                return None
            if ch == "e":
                scripts.append(rest or nxt)
                given, k = True, k + (0 if rest else 1)
                break
            if ch == "l":
                k += 0 if rest else 1
                break
            if ch == "i":
                # BSD -i takes its suffix as the next word ('' or .bak); GNU -i only attached
                if not rest and (nxt == "" or nxt.startswith(".")) and k < len(args):
                    k += 1
                break
    if not given and k < len(args):
        scripts.append(args[k])
    return scripts


def _sed_why(script):
    """Why a sed script runs a command or writes a file, or None; a script that does not parse asks."""
    s, i, n = script, 0, len(script)

    def regex_end(i, d):
        while i < n and s[i] != d:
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
                elif part:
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
                i = regex_end(regex_end(i + 1, d), d)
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
        return "a sed script that does not parse here"
    return None


def _awk_programs(args):
    """awk's programs (every -e/--source, else the first operand), or None when one comes from a file."""
    progs, k, given = [], 0, False
    while k < len(args):
        a = args[k]
        nxt = args[k + 1] if k + 1 < len(args) else ""
        if a == "--":
            k += 1
            break
        if not a.startswith("-") or a == "-":
            break
        if a.startswith("--"):
            flag, eq, val = a.partition("=")
            if flag in ("--file", "--exec", "--include", "--load"):
                return None
            if flag == "--source":
                progs.append(val if eq else nxt)
                given = True
            k += 1 if eq or flag not in ("--source", "--field-separator", "--assign") else 2
            continue
        ch, rest = a[1], a[2:]
        if ch in "fEil":
            return None
        if ch == "e":
            progs.append(rest or nxt)
            given = True
        k += 1 if rest or ch not in "eFvW" else 2
    if not given and k < len(args):
        progs.append(args[k])
    return progs


def _awk_why(prog):
    """Why an awk program runs a command or writes a file, or None."""
    out, i, n = [], 0, len(prog)
    while i < n:
        c = prog[i]
        if c == '"':
            j = i + 1
            while j < n and prog[j] != '"':
                j += 2 if prog[j] == "\\" else 1
            out.append('"' + re.sub(r"[|>;{}()#\n]", "_", prog[i + 1:j]) + '"')
            i = j + 1
            continue
        if c == "#":
            while i < n and prog[i] != "\n":
                i += 1
            continue
        last = "".join(out).rstrip()[-1:]
        if c == "/" and (not last or last in "(,;{}!~&|=<>?:+-*%^\n"):
            j, cls = i + 1, False
            while j < n and (prog[j] != "/" or cls):
                if prog[j] == "\\":
                    j += 1
                elif prog[j] == "[":
                    cls = True
                elif prog[j] == "]":
                    cls = False
                j += 1
            out.append("R")
            i = j + 1
            continue
        out.append(c)
        i += 1
    t = "".join(out)
    if re.search(r"@\s*load\b", t):
        return "loads an extension"
    if re.search(r"\bsystem\s*\(", t):
        return "runs a command"
    if re.search(r"(?<!\|)\|(?!\|)", t):
        return "pipes to or from a command"
    for m in re.finditer(r"\bprintf?\b", t):
        depth, j = 0, m.end()
        while j < len(t) and (depth or t[j] not in ";}\n"):
            depth += t[j] in "([" or -(t[j] in ")]")
            if t[j] == ">" and not depth and not re.match(r">>?\s*\"/dev/(stdout|stderr)\"", t[j:]):
                return "writes a file"
            j += 1
    return None


def _code_check(kind, code):
    """Why inline code goes to the caller, or None."""
    if kind == "python":
        why = _python_code(code)
    elif kind == "node":
        why = _node_code(code)
    else:
        why = None if PRINT_ONLY.fullmatch(code) else "code other than a print"
    return why and f"{kind} inline code: {why}"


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

class Decision:
    """`verdict`: deny, approve, judge or caller. `stage`: rule, judge, caller, timeout or stop."""
    __slots__ = ("verdict", "reason", "stage", "judge", "reused")

    def __init__(self, verdict, reason="", stage="rule", judge=None):
        self.verdict, self.reason, self.stage, self.judge = verdict, reason, stage, judge
        self.reused = False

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

def tools_option(level, subagents, allow_shell, ask=False):
    """`tools` for create/resume: `read` lists what is offered; `auto`/`all` only exclude (plan §1 Policy mapping)."""
    if level == "read":
        tools = list(READ_TOOLS)
        if allow_shell:
            tools += SHELL_TOOLS
        if subagents:
            tools += AGENT_TOOLS
        if ask:
            tools.append("ask_user")
        return {"available_tools": tools}
    excluded = ["skill", *([] if subagents else AGENT_TOOLS), *([] if ask else ["ask_user"])]
    return {"excluded_tools": excluded}


def removed_tools(level, subagents, allow_shell, ask=False):
    """What the level removes, for `disabled_tools` when the runtime does not list them."""
    if level == "read":
        return [*WRITE_TOOLS, *([] if allow_shell else SHELL_TOOLS),
                *([] if subagents else AGENT_TOOLS), "skill", *([] if ask else ["ask_user"])]
    return tools_option(level, subagents, allow_shell, ask)["excluded_tools"]


class Policy:
    """One run's policy. `cwd` is the session's working_directory; `roots` are the other read roots (add_dirs, the
    run's inputs/ and tmp/, the session's state directory); `path` is build_env's PATH; `home` its HOME."""

    def __init__(self, level, *, cwd, home, path, roots=(), allow_shell=(), deny_shell=(), subagents=True, ask=False,
                 sandbox=False, approval_timeout=600, ask_timeout=300, run_deadline=None, clock=time.time,
                 on_decision=None, on_waiting=None, on_approval=None, on_question=None):
        if level not in LEVELS:
            raise ValueError(f"unknown tool level {level!r}")
        self.level, self.home, self.path = level, home, path
        self.cwd = os.path.realpath(cwd)
        self.roots = [self.cwd] + [os.path.realpath(r) for r in roots]
        self.allow_shell = list(allow_shell)
        self.allow_rules = [t for t in (r.split() for r in self.allow_shell) if t]
        self.deny_shell = list(deny_shell)
        self.subagents, self.ask = subagents, ask
        self.sandbox = sandbox or level == "read"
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
        tools = list(READ_TOOLS)
        if self.allow_shell:
            tools += SHELL_TOOLS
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

    def _qualified_ok(self, seg):
        if not seg.qualified:
            return True
        a0 = seg.argv[0]
        w = self._which_real(seg.name)
        return a0.startswith("/") and w is not None and os.path.realpath(a0) == w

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
        """The built-in rule that governs this segment, or None: {rule, flags_ok, form_ok, why}."""
        name = seg.name
        if name == "git":
            return self._git(seg)
        if name == "gh":
            return self._gh(seg)
        if name == "aws":
            return self._aws(seg)
        if name == "terraform":
            return self._terraform(seg)
        if name == "tf-readonly":
            return self._check("tf-readonly")
        if name == "find":
            return self._find(seg)
        if name == "printf" and seg.args[:1] and seg.args[0].startswith("-") and seg.args[0] not in ("-", "--"):
            # printf -v assigns any variable, including the GIT_CONFIG_* hardening and PATH
            return self._check(name, flags_ok=False, why=f"printf option {seg.args[0]}")
        if name == "printf" and any(PRINTF_ASSIGN.search(a.replace("%%", "")) for a in seg.args):
            # %n assigns the argument variable; bash reuses the format, so every argument is checked
            return self._check(name, flags_ok=False, why="printf %n assigns a variable")
        if name == "tr":
            scan = BASE_FLAGS["tr"].scan(seg.args)
            return self._check(name, flags_ok=scan.ok, why=scan.why)
        if name in TEXT_ALL:
            return self._check(name)
        if name == "command" and seg.argv[1:2] == ["-v"]:
            return self._check("command -v")
        if name == "cd":
            return self._check("cd")
        if name not in BASE_FLAGS:
            return None
        scan = BASE_FLAGS[name].scan(seg.args)
        return self._check(name, flags_ok=scan.ok, why=scan.why)

    @staticmethod
    def _check(rule, flags_ok=True, form_ok=True, why=""):
        return {"rule": rule, "flags_ok": flags_ok, "form_ok": form_ok, "why": why}

    def _find(self, seg):
        args, i, chk = seg.args, 0, self._check("find")
        while i < len(args) and args[i] in FIND_GLOBAL:
            i += 1
        while i < len(args) and not (args[i].startswith("-") or args[i] in ("(", ")", "!", ",")):
            i += 1
        while i < len(args):
            a = args[i]
            if a in FIND_NOARG:
                i += 1
            elif a in FIND_TEXT and i + 1 < len(args):
                i += 2
            elif a in FIND_FILE and i + 1 < len(args):
                i += 2
            else:
                chk.update(flags_ok=False, why=f"find primary {a} is not on the allowlist")
                break
        return chk

    def _git(self, seg):
        if not seg.sub or seg.sub[0] not in GIT_FLAGS:
            return None
        sub = seg.sub[0]
        scan = GIT_FLAGS[sub].scan(seg.args)
        chk = self._check(f"git {sub}", flags_ok=scan.ok, why=scan.why)
        # every option value: any option that carries a format is covered without listing it
        if scan.ok and any(SIGNATURE_FORMAT.search(v) for v in scan.values + scan.files):
            chk.update(flags_ok=False, why="a format that verifies signatures (runs gpg)")
        if scan.ok and sub != "for-each-ref" and any(_git_named_format(f, v) for f, v in scan.pairs):
            chk.update(flags_ok=False, why="a named format that is not built in (a config alias)")
        return chk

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

    @staticmethod
    def _gh_api_raw_write(args):
        """The broad side for a `gh api` the scan cannot read: any method other than GET or any field flag."""
        for k, a in enumerate(args):
            nxt = args[k + 1] if k + 1 < len(args) else ""
            if a.startswith("--"):
                name, eq, val = a[2:].partition("=")
                if name in ("field", "raw-field", "input"):
                    return True
                if name == "method" and (val if eq else nxt).upper() != "GET":
                    return True
            elif a.startswith("-") and len(a) > 1:
                body = a[1:]
                head = body.partition("=")[0]  # after `=` comes a value (pflag), not more flags
                if "f" in head or "F" in head:
                    return True
                x = head.find("X")
                rest = body[x + 1:]
                rest = rest[1:] if rest.startswith("=") else rest
                if x >= 0 and (rest or nxt).upper() != "GET":
                    return True
        return False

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
        named = (service, op) in (("s3", "ls"), ("s3", "cp"), ("sts", "get-caller-identity"),
                                  ("logs", "filter-log-events"), ("logs", "get-log-events"))
        if not (named or op.startswith(("describe-", "get-", "list-"))):
            return None
        ok, why, pos, names = aws_scan(seg.sub, seg.args)
        chk = self._check(f"aws {service} {op}", flags_ok=ok, why=why)
        if ok and (service, op) == ("s3", "cp"):
            if not (len(pos) == 2 and pos[0].startswith("s3://") and pos[1] == "-") or \
                    any(n not in AWS_S3_CP_READ and n not in AWS_GLOBALS for n in names):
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

    def _allow_match(self, seg):
        norm = _submitted(seg)
        return any(norm[:len(r)] == r for r in self.allow_rules)

    # -- predicates (plan §4)

    def allow_hit(self, seg):
        if not seg.plain or seg.opaque or not self._qualified_ok(seg) or not self._allow_match(seg):
            return False
        chk = self.builtin(seg)
        return chk is None or chk["flags_ok"]

    @staticmethod
    def plain_outputs(seg):
        return all(t == "/dev/null" for t in seg.outputs)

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

    def remote_write(self, seg):
        """A known mutation (plan §4 `remote_write`), or None."""
        name, sub, args = seg.name, seg.sub, seg.args
        if name == "git" and sub[:1] == ["push"]:
            return "git push"
        if name == "gh" and len(sub) >= 2 and sub[1] in GH_WRITES.get(sub[0], ()):
            return f"gh {sub[0]} {sub[1]}"
        if name == "gh" and sub[:1] == ["api"]:
            scan, endpoint, method, fields = self._gh_api(args)
            if not scan.ok:
                if self._gh_api_raw_write(args):
                    return "gh api with a write method or fields"
            elif endpoint != "graphql" and ((method is not None and method != "GET") or (fields and method is None)):
                return "gh api with a write method or fields"
        if name == "aws" and len(sub) >= 2:
            service, op = sub[0], sub[1]
            if op.casefold().startswith(AWS_WRITE_PREFIXES):
                return f"aws {service} {op}"
            if service == "s3":
                if op in ("rm", "rb", "mb"):
                    return f"aws s3 {op}"
                if op in ("cp", "sync", "mv"):
                    ok, _, pos, _ = aws_scan(sub, args)
                    if not ok:
                        # broad side: any s3:// word after another operand, or two of them (mv: any)
                        pos = [a for a in args if not a.startswith("-") or a == "-"]
                        s3 = [k for k, a in enumerate(pos) if a.startswith("s3://")]
                        if s3 and (op == "mv" or len(s3) > 1 or s3[-1] > 0):
                            return f"aws s3 {op}"
                    elif op == "mv" and any(p.startswith("s3://") for p in pos):
                        return "aws s3 mv"
                    elif op in ("cp", "sync") and any(p.startswith("s3://") for p in pos[1:]):
                        return f"aws s3 {op} to s3"
        if name == "terraform":
            key = tuple(sub[:2]) if sub[:1] == ["state"] else tuple(sub[:1])
            if key in TF_WRITES:
                return "terraform " + " ".join(key)
        if name in ("npm", "pnpm") and sub[:1] == ["publish"]:
            return f"{name} publish"
        if name == "yarn" and (sub[:1] == ["publish"] or sub[:2] == ["npm", "publish"]):
            return "yarn publish"
        if name == "gh" and sub[:1] == ["api"]:
            scan, endpoint, method, _ = self._gh_api(args)
            if scan.ok and endpoint == "graphql" and method is not None and method != "GET":
                return f"gh api graphql with method {method}"
        return None

    def deny_hit(self, text, rules=None):
        """The matching `--deny-shell` rule (a command's leading words, or the raw text), or None."""
        try:
            cmds = [self._read_seg(c.argv) or self._plain_seg(c.argv) for c in extract(text, self.home) if c.argv]
        except Undecidable:
            cmds = []
        for rule in (self.deny_shell if rules is None else rules):
            tokens = rule_tokens(rule)
            if tokens and (any([w.casefold() for w in _submitted(s)[:len(tokens)]] == tokens for s in cmds) or
                           raw_hit(text, tokens)):
                return rule
        return None

    def self_control(self, text):
        return self.deny_hit(text, SELF_RULES)

    # -- decision functions (plan §4)

    def _deny_checks(self, text, self_check):
        rule = self.deny_hit(text)
        if rule is None and self_check:
            rule = self.self_control(text)
        if rule is not None:
            return Decision("deny", DENY_FEEDBACK.format(rule=rule))
        return None

    def decide_shell_read(self, text):
        """Known local commands and shell grammar run: the sandbox blocks local writes. A known remote mutation is
        denied, a known read of a remote tool approved, anything else goes to the caller."""
        if not self.allow_shell:
            return Decision("deny", "shell is not offered at this level")
        return self._deny_checks(text, True) or self._read_text(text, 0)

    def _read_text(self, text, depth):
        funcs = set()
        try:
            cmds = extract(text, self.home, funcs)
        except Undecidable as e:
            return Decision("caller", f"unparseable: {e}")
        # a call of a function the text defines runs that body, which is checked on its own
        return _worst([Decision("approve", "a function of this command") if c.argv and not c.dyn[0] and
                       c.argv[0] in funcs and not c.assigns else self._read_cmd(c, depth) for c in cmds],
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
        for text, d in cmd.assigns:
            name, _, value = text.partition("=")
            why = "an assignment assembled at run time to " + name if d and RISKY_ENV.fullmatch(name.rstrip("+")) \
                else _risky_assignment(name.rstrip("+"), value)
            if why:
                return Decision("caller", why)
        if not argv:
            return Decision("approve", "assignments")
        if dyn[0]:
            return Decision("caller", "the command name is assembled at run time")
        if any(w.startswith(("/dev/tcp/", "/dev/udp/")) for w in argv + cmd.targets):
            return Decision("caller", "a /dev/tcp or /dev/udp path reaches the network")
        name, args, seg = argv[0].rsplit("/", 1)[-1].casefold(), argv[1:], self._read_seg(argv)
        # an expanded word counts as GET: a write that holds whatever it expands to is denied, one that depends
        # on it asks below
        known = [argv[0], *("GET" if d else w for w, d in zip(args, dyn[1:]))] if any(dyn[1:]) else argv
        why = self._read_remote_write(name, self._read_seg(known) if known is not argv else seg, known[1:])
        if why:
            return Decision("deny", f"{why} is a remote write; leave it to the caller")
        why = self._dynamic_why(name, seg, args, dyn[1:])
        if why:
            return Decision("caller", why)
        why = self._secret_op(self._kubectl_seg(args) if name == "kubectl" else seg) if seg or name == "kubectl" \
            else None
        if why:
            return Decision("caller", why)
        if "/" in argv[0] and not (argv[0].startswith("/") and self._which_real(name) == os.path.realpath(argv[0])):
            return Decision("caller", f"{argv[0]} runs a script")
        if name in ASSIGNING:
            # printf assigns its -v name, and with a %n conversion (zsh) the words after the format; else they
            # are text
            words = [a for a in args if not a.startswith("-")]
            names = words if name != "printf" or re.search(r"(?<!%)(%%)*%[^%a-zA-Z]*[hlLqjzt]*n", " ".join(words)) \
                else [args[j + 1] for j in range(len(args) - 1) if args[j] == "-v"] + \
                [a[2:] for a in args if a.startswith("-v") and len(a) > 2]
            for a in names:
                why = _risky_assignment(*a.partition("=")[::2])
                if why:
                    return Decision("caller", why)
        # what a wrapper runs is decided on its own: an allow rule for `time` is not one for `time git push`
        d = self._read_wrapped(name, args, dyn[1:], cmd, depth)
        if d:
            return d
        if seg is not None and self._allow_match(seg):
            return Decision("approve", "matches --allow-shell")
        return self._read_tool(name, seg, args, cmd, depth)

    @staticmethod
    def _dynamic_why(name, seg, args, dyn):
        """Why a word assembled at run time asks: it stands at or before the subcommand, may be a config value or
        a write option, or follows a subcommand that is not a known local read. None otherwise."""
        if name not in TABLE_TOOLS or not any(dyn):
            return None
        first = dyn.index(True)
        why = f"{name} with an argument assembled at run time"
        if name == "git":
            sub, rest, _, _ = _git_head(args)
            head = len(args) - len(rest) - 1
            # a directory option's value cannot become the subcommand; the sandbox bounds what it reads
            dirs = {j + 1 for j in range(head) if args[j] in ("-C", "--git-dir", "--work-tree")} | \
                {j for j in range(head) if args[j].startswith(("--git-dir=", "--work-tree="))}
            if sub is None or sub not in GIT_LOCAL or sub in GIT_DYNAMIC_ASK or \
                    any(d and (j == head or (j < head and j not in dirs)) for j, d in enumerate(dyn)):
                return why
            return None
        if name == "aws" or (name == "gh" and args[:1] == ["api"]) or seg is None and name not in ("kubectl", "helm"):
            return why
        if name in ("kubectl", "helm"):
            verb, rest, _ = _tool_verb(args, KUBECTL_GLOBAL_VALUES if name == "kubectl" else HELM_GLOBAL_VALUES)
            used = len(args) - len(rest)
        else:
            used = len(args) - len(seg.args) if name in SKIP else 1
        return why if first < used else None

    def _read_remote_write(self, name, seg, args):
        if name == "git":
            sub, rest, _, _ = _git_head(args)
            if sub in GIT_REMOTE_WRITES or (sub == "lfs" and rest[:1] == ["push"]):
                return f"git {sub}"
            return None
        if name in ("curl", "wget", "http", "https", "xh", "xhs"):
            return _http_write(name, args)
        if name == "helm":
            sub = _tool_verb(args, HELM_GLOBAL_VALUES)[0]
            return f"helm {sub}" if sub in HELM_WRITES else None
        if name == "kubectl":
            verb, rest, _ = _tool_verb(args, KUBECTL_GLOBAL_VALUES)
            if verb in KUBECTL_WRITES:
                return f"kubectl {verb}"
            ops, j = [], 0
            while j < len(rest):  # flags may stand between rollout and its action
                if rest[j].startswith("-"):
                    j += 2 if rest[j] in KUBECTL_GLOBAL_VALUES else 1
                    continue
                ops.append(rest[j])
                j += 1
            if verb == "rollout" and ops[:1] and ops[0] in KUBECTL_ROLLOUT_WRITES:
                return f"kubectl rollout {ops[0]}"
            return None
        return self.remote_write(seg) if seg is not None else None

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
                        return Decision("caller", "env -S splits a string into a command")
                    k += 2 if a in WRAPPERS["env"] else 1
                    continue
                for j, ch in enumerate(a[1:], 1):
                    if ch == "S":
                        return Decision("caller", "env -S splits a string into a command")
                    if ch in "uCP":
                        k += 0 if a[j + 1:] else 1
                        break
                k += 1
            k += args[k:k + 1] == ["--"]
            while k < len(args) and ASSIGNMENT.match(args[k]):
                why = _risky_assignment(args[k].partition("=")[0].rstrip("+"), args[k].partition("=")[2])
                if why or dyn[k]:
                    return Decision("caller", why or "env with an assignment assembled at run time")
                k += 1
            if k >= len(args):
                return Decision("approve", "env without a command")
            return self._read_cmd(Cmd(args[k:], dyn[k:], (), cmd.stdin), depth + 1)
        if name in WRAPPERS:
            k = _after_options(args, WRAPPERS[name])
            k += name == "timeout"
            if k >= len(args):
                return Decision("approve", f"{name} without a command")
            inner, idyn = args[k:], dyn[k:]
            if name == "xargs":
                # stdin supplies arguments: replaced where the replace string stands, else appended
                reps = [args[j + 1] for j in range(k) if args[j] in XARGS_REPLACE and j + 1 < k] + \
                       [a[2:] for a in args[:k] if a[:2] in ("-I", "-J") and len(a) > 2] + \
                       ["{}" for a in args[:k] if a == "-i" or a.startswith(("-i", "--replace"))]
                if reps:
                    idyn = [d or any(r and r in w for r in reps) for w, d in zip(inner, idyn)]
                else:
                    inner, idyn = inner + ["…"], idyn + [True]
            return self._read_cmd(Cmd(inner, idyn, (), cmd.stdin), depth + 1)
        if name == "find":
            out, k = [], 0
            while k < len(args):
                if args[k] in FIND_EXEC:
                    j = k + 1
                    while j < len(args) and args[j] not in (";", "+"):
                        j += 1
                    if j > k + 1:
                        words = args[k + 1:j]
                        out.append(self._read_cmd(Cmd(words, [d or "{}" in w for w, d in zip(words, dyn[k + 1:j])]),
                                                  depth + 1))
                    k = j
                k += 1
            return _worst(out, "find")
        if name == "fd":
            out, k = [], 0
            while k < len(args):
                if args[k] in FD_EXEC:
                    j = k + 1
                    while j < len(args) and args[j] != ";":
                        j += 1
                    words = args[k + 1:j]
                    if words:
                        out.append(self._read_cmd(Cmd(words, [d or ("{" in w and "}" in w)
                                                              for w, d in zip(words, dyn[k + 1:j])]), depth + 1))
                    k = j
                k += 1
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
            return self._read_stdin(name, "shell", cmd, depth)
        return None

    def _read_stdin(self, name, kind, cmd, depth):
        bodies = cmd.stdin
        if not bodies:
            return Decision("caller", f"{name} reads its program from standard input")
        if any(h.get("dyn") for h in bodies):
            return Decision("caller", f"{name} reads a program assembled at run time")
        if kind == "shell":
            return _worst([self._read_text(h["body"], depth + 1) for h in bodies],
                          f"{name} script without remote commands")
        whys = [w for w in (_code_check(kind, h["body"]) for h in bodies) if w]
        return Decision("caller", whys[0]) if whys else Decision("approve", f"{kind} code that stays local")

    def _read_interpreter(self, name, kind, args, dyn, cmd, depth):
        """Inline code is checked (every -e, -c or --eval); a script, a module or a program from stdin asks."""
        codes, k, flags, version = [], 0, CODE_FLAGS[kind], False
        letters = {f[1] for f in flags if len(f) == 2}
        while k < len(args):
            a = args[k]
            nxt = (args[k + 1], dyn[k + 1]) if k + 1 < len(args) else ("", False)
            if a == "--":
                k += 1
                break
            if a == "-" or not a.startswith("-"):
                break
            if a in VERSION_FLAGS[kind]:
                version, k = True, k + 1
                continue
            if a.startswith("--"):
                flag, eq, val = a.partition("=")
                if flag in flags:
                    codes.append((val, dyn[k]) if eq else nxt)
                    k += 1 if eq else 2
                elif kind == "node" and a in NODE_SAFE_FLAGS:
                    k += 1
                else:
                    return Decision("caller", f"{name} option {flag}")
                continue
            body, j = a[1:], 0
            if kind == "node":  # node takes no attached code: -pe, -ep, -e and -p all read the next word
                if set(body) <= {"p", "e"}:
                    codes.append(nxt)
                    k += 2
                    continue
                return Decision("caller", f"{name} option {a}")
            while j < len(body):
                ch, rest = body[j], body[j + 1:]
                if ch in letters:
                    codes.append((rest, dyn[k]) if rest else nxt)
                    k += 0 if rest else 1
                    break
                if kind == "python" and ch == "m":
                    mod = rest or nxt[0]
                    if mod in PYTHON_LOCAL_MODULES and not (nxt[1] and not rest):
                        return Decision("approve", f"python -m {mod}")
                    return Decision("caller", f"{name} -m {mod} runs a module")
                if kind == "python" and ch in "WX":
                    k += 0 if rest else 1
                    break
                if (kind == "python" and ch not in "bBdEiIOPqsSuvx") or (kind == "node" and ch not in "p") or \
                        (kind in ("perl", "ruby") and ch not in "nplaw") or kind == "php":
                    return Decision("caller", f"{name} option -{ch}")
                j += 1
            k += 1
            if kind == "python" and codes:
                break  # the rest are the program's arguments
        if codes:
            if any(d for _, d in codes):
                return Decision("caller", f"{name} inline code assembled at run time")
            whys = [w for w in (_code_check(kind, c) for c, _ in codes) if w]
            return Decision("caller", whys[0]) if whys else Decision("approve", f"{kind} code that stays local")
        if k < len(args) and args[k] != "-":
            return Decision("caller", f"{name} runs the script {args[k]}")
        if version:
            return Decision("approve", f"{name} version or help")
        return self._read_stdin(name, kind, cmd, depth)

    def _read_tool(self, name, seg, args, cmd, depth):
        kind = "python" if PYTHON.fullmatch(name) else "node" if name in ("node", "nodejs") else \
            name if name in CODE_FLAGS else None
        if kind:
            return self._read_interpreter(name, kind, args, cmd.dyn[1:], cmd, depth)
        if name == "git":
            return self._read_git(args)
        if name in PACKAGE_LOCAL:
            if args[:1] and args[0].startswith("-") and args[0] in PACKAGE_LOCAL[name]:
                return Decision("approve", f"{name} {args[0]}")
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
            progs = _awk_programs(args)
            why = "reads its program from a file" if progs is None else \
                next((w for w in map(_awk_why, progs) if w), None)
            if why:
                return Decision("caller", f"{name} program that {why}")
        if name == "sed":
            scripts = _sed_scripts(args)
            why = "a script from a file" if scripts is None else next((w for w in map(_sed_why, scripts) if w), None)
            if why:
                return Decision("caller", f"sed: {why}")
        for a in args if name in PROGRAM_OPTIONS else ():
            if a == "--":
                break
            flag = a.partition("=")[0]
            if any(o == flag or (name != "rg" and len(flag) > 3 and o.startswith(flag)) for o in PROGRAM_OPTIONS[name]):
                return Decision("caller", f"{name} {flag} runs a program")
        if name in LOCAL_TOOLS:
            return Decision("approve", "local command")
        return Decision("caller", f"{name} is not on the local command list")

    @staticmethod
    def _read_git(args):
        sub, rest, configs, why = _git_head(args)
        if why:
            return Decision("caller", why)
        if any(not GIT_SAFE_CONFIG.fullmatch(c.partition("=")[0]) for c in configs):
            return Decision("caller", "git -c with a key outside the output and identity settings")
        ops = [a for a in rest if not a.startswith("-")]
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
        p = self.parse(text)
        d = self._deny_checks(text, True)
        if d:
            return d
        try:
            cds = sum(c.argv[0].rsplit("/", 1)[-1] in CD_NAMES for c in extract(text, self.home) if c.argv)
        except Undecidable:
            cds = 0
        if cds > sum(s.tracked_cd for s in p.segments):
            return Decision("judge", "a cd, pushd or popd outside the tracked cd prefix")
        if p.decidable and all(self.allow_hit(s) and self.plain_outputs(s) for s in p.segments):
            return Decision("approve", "matches --allow-shell")
        return Decision("judge", f"undecidable: {p.undecidable}" if not p.decidable else "not decided by the rules")

    def decide_shell_all(self, text):
        return self._deny_checks(text, False) or Decision("approve", "all")

    def decide_shell(self, text, level=None):
        level = level or self.level
        return {"read": self.decide_shell_read, "auto": self.decide_shell_auto, "all": self.decide_shell_all}[level](
            text)

    def decide_bash_input(self, level, text, every=None):
        """`text` is the input, or None when the arguments carry no single input; `every` is all their string
        values, which the deny checks also cover."""
        for extra in ([every] if every and every != text else []):
            d = self._deny_checks(extra, level != "all")
            if d:
                return d
        if text is None:
            return {"read": Decision("caller", "write_bash without a single input"),
                    "auto": Decision("judge", "write_bash without a single input"),
                    "all": Decision("deny", "policy error: write_bash without a single input")}[level]
        if level == "read":
            return self.decide_shell_read(text)
        d = self._deny_checks(text, level == "auto")
        if d:
            return d
        return Decision("judge", "input to a running shell") if level == "auto" else Decision("approve", "all")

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
        if lvl == "auto":
            return {"permissionDecision": "ask", "permissionDecisionReason": f"{tool} needs a decision"}
        return None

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
            again = self._deny_checks(text, self.level != "all") if text is not None else None
            if again:
                return again
            d = Decision(prev.verdict, prev.reason, prev.stage, prev.judge)
            d.reused = True
            return d
        d = self._decide_kind(request)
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
            return Decision("judge" if lvl == "auto" else "approve", f"{tool}")
        if kind == "read":
            return self._path_read(lvl, {"path": _get(request, "path")}, "read", "read request")
        if kind == "url":
            return Decision("approve", "web access (documented caveat at read)") if lvl != "auto" else \
                Decision("judge", "url request")
        if kind in PERMISSION_KINDS:
            if lvl == "read":
                return Decision("deny", f"{kind} requests are refused at the read level")
            return Decision("judge" if lvl == "auto" else "approve", f"{kind} request")
        return Decision("deny", f"unknown permission kind {kind!r}")

    def _path_read(self, lvl, args, tool, what):
        """At `auto` a read inside the run's roots (its cwd, an --isolate clone included) needs no judge: the judge
        does not know that a clone under the state directory is the workspace."""
        if lvl == "all":
            return Decision("approve", what)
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
        if self.level == "all" and d.verdict != "deny":
            return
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


def _git_named_format(flag, value):
    """A --pretty/--format/--group value that names a format other than a builtin."""
    if flag not in ("--pretty", "--format", "--group") or value is None:
        return False
    if flag != "--group":
        # empty and format:/tformat: values are user formats, never a name lookup
        return bool(value) and not re.match(r"t?format:", value) and "%" not in value and \
            value not in GIT_PRETTY_NAMES
    if value in GIT_GROUP_NAMES or value.startswith("trailer:"):
        return False
    rest = value[len("format:"):] if value.startswith("format:") else value
    return "%" not in rest and rest not in GIT_PRETTY_NAMES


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
