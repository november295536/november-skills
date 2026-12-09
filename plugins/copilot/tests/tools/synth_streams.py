#!/usr/bin/env python3
"""Make CLI stream fixtures synthetic while keeping the real event shape: every id, timestamp and free text is
replaced by a deterministic value; event types, field structure, tool names, models and the CLI messages the
analyser matches are kept. Running it on its own output changes nothing, which the tests check.

Usage: synth_streams.py FILE.jsonl...   (rewrites each file in place)

The committed fixtures were made once from captures of real runs (not in the repository), so the input is gone;
the output is what is reviewed."""
import datetime
import hashlib
import json
import os
import re
import sys

EPOCH = datetime.datetime(2026, 1, 1, tzinfo=datetime.timezone.utc)
UUID = re.compile(r"[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}")
# Tool-call ids inside other strings; not event types (call_finished).
CALL = re.compile(r"\b(?:call|toolu)_(?:synth[0-9a-f]{8}[0-9]{8}|[A-Za-z0-9]{20,})\b")
CALL_KEYS = ("toolCallId", "parentToolCallId")  # synthesized whatever their prefix
TIME = re.compile(r"\b(\d{4}-\d\d-\d\dT\d\d:\d\d:\d\d)(\.\d{1,6})?Z")
OPAQUE_KEYS = ("apiCallId", "reasoningId", "previousResponseId", "responseId")
# Copilot CLI built-in tools and MCP servers keep their names; any other tool (an MCP `server/tool`, a custom one)
# becomes mcpsynth/tool<n> and any other server mcpsynth.
BUILTIN_TOOLS = {"apply_patch", "bash", "create", "edit", "fetch_copilot_cli_documentation", "glob", "grep",
                 "list_agents", "list_bash", "lsp", "powershell", "read_agent", "read_bash", "read_powershell", "rg",
                 "session_store_sql", "skill", "sql", "stop_bash", "stop_powershell", "task", "view", "web_fetch",
                 "write_agent", "write_bash"}
BUILTIN_SERVERS = {"github-mcp-server", "computer-use"}
SYNTH_TOOL = re.compile(r"mcpsynth/tool[0-9]+")
# Session-config events whose lists name the user's skills, agents, extensions or MCP servers (with paths and
# descriptions). The synthesizer cannot make those generic, so it refuses them: empty the lists first.
CONFIG_EVENTS = ("session.skills_loaded", "session.extensions_loaded", "session.custom_agents_updated",
                 "session.mcp_servers_loaded")


class Refused(ValueError):
    pass


# Free text: replaced. Every other string keeps its value (CLI vocabulary: types, tool names, models, enums).
TEXT_KEYS = {"content", "transformedContent", "message", "partialOutput", "detailedContent", "description", "glob",
             "path", "paths", "pattern", "prompt", "intentionSummary", "old_str", "new_str", "file_text",
             "agentDescription", "agentDisplayName", "possiblePaths"}
ARGUMENT_TEXT = {"command", "name"}  # free text only inside tool arguments
KEEP_SAMPLE = "The model returned no content because the response was blocked by content filtering"
# CLI messages the analyser matches (copilot_delegate.CONTENT_FILTER, INVALID_REQUEST, raw output), kept verbatim.
KEEP = re.compile("|".join([
    re.escape(KEEP_SAMPLE),
    r"Model \"[^\"]*\" from --model flag is not available",
    r"Reasoning effort \S+ is not supported for model \S+",
    re.escape("Error executing prompt"),
    r"shell\([a-z-]+:\*\)",
]))
KEEP_WORDS = {"bash"}
WORDS = ["lorem", "ipsum", "dolor", "sit", "amet", "consectetur", "adipiscing", "elit", "sed", "do", "eiusmod",
         "tempor", "incididunt", "ut", "labore", "et", "dolore", "magna", "aliqua"]
TOKEN = re.compile(r"[^\W\d_]+|\d+")


def filler(word, i):
    if word in KEEP_WORDS:
        return word
    if word.isdigit():
        return word if len(word) <= 3 else "0" * len(word)  # list numbers stay; long numbers could be ids
    base = WORDS[i % len(WORDS)]
    out = (base * (len(word) // len(base) + 1))[:len(word)]
    return out.capitalize() if word[0].isupper() else out


def synth_text(s):
    parts, pos, n = [], 0, 0
    for m in list(KEEP.finditer(s)) + [None]:
        end = m.start() if m else len(s)
        chunk = s[pos:end]

        def word(w):
            nonlocal n
            n += 1
            return filler(w.group(0), n)
        parts.append(TOKEN.sub(word, chunk))
        if m:
            parts.append(m.group(0))
            pos = m.end()
    return "".join(parts)


class File:
    def __init__(self, name, lines):
        self.tag = hashlib.sha256(name.encode()).hexdigest()[:8]
        self.ids, self.calls, self.opaque, self.tools = {}, {}, {}, {}
        times = [self.parse_time(m) for line in lines for m in TIME.finditer(line)]
        self.t0 = min(times) if times else EPOCH

    @staticmethod
    def parse_time(m):
        return datetime.datetime.fromisoformat(m.group(1) + (m.group(2) or "") + "+00:00")

    def uuid(self, m):
        n = self.ids.setdefault(m.group(0), len(self.ids) + 1)
        return f"{self.tag}-0000-4000-8000-{n:012x}"

    def tool(self, v):
        if v in BUILTIN_TOOLS:
            return v
        n = self.tools.setdefault(v, len(self.tools) + 1)
        return f"mcpsynth/tool{n}"

    def call(self, m):
        return self.call_id(m.group(0))

    def call_id(self, v):
        prefix = re.match(r"[A-Za-z]+_", v)
        n = self.calls.setdefault(v, len(self.calls) + 1)
        return f"{prefix.group(0) if prefix else ''}synth{self.tag}{n:08d}"

    def time(self, m):
        t = EPOCH + (self.parse_time(m) - self.t0)
        return t.strftime("%Y-%m-%dT%H:%M:%S.") + f"{t.microsecond // 1000:03d}Z"

    def ids_in(self, s):
        return TIME.sub(self.time, CALL.sub(self.call, UUID.sub(self.uuid, s)))

    def value(self, v, key, parent):
        if isinstance(v, dict):
            return {k: self.value(x, k, key) for k, x in v.items()}
        if isinstance(v, list):
            return [self.value(x, key, parent) for x in v]
        if not isinstance(v, str):
            return v
        if key in CALL_KEYS:
            return self.call_id(v)
        if key in ("tools", "toolName") or (key == "name" and parent == "toolRequests"):
            return self.tool(v)
        if key == "serverName":
            return v if v in BUILTIN_SERVERS else "mcpsynth"
        if key in OPAQUE_KEYS:
            prefix = re.match(r"[a-z]+[_-]", v)
            n = self.opaque.setdefault(v, len(self.opaque) + 1)
            return f"{prefix.group(0) if prefix else 'id-'}synth{self.tag}{n:08d}"
        if key == "message" and v.startswith("Disabled tools: "):  # a tool list the analyser parses
            return "Disabled tools: " + ", ".join(self.tool(t.strip()) for t in v.split(":", 1)[1].split(","))
        if key in TEXT_KEYS or (parent == "arguments" and key in ARGUMENT_TEXT):
            return synth_text(v)  # ids and times inside become filler too, so they never shift the id numbering
        return self.ids_in(v)

    def line(self, line):
        try:
            event = json.loads(line)
        except json.JSONDecodeError:
            return synth_text(line)
        if isinstance(event, dict) and event.get("type") in CONFIG_EVENTS:
            full = [k for k, v in (event.get("data") or {}).items() if isinstance(v, list) and v]
            if full:
                raise Refused(f"{event['type']} has non-empty {', '.join(full)}: they name local skills, agents, "
                              "extensions or servers; empty them before synthesizing")
        return json.dumps(self.value(event, None, None), ensure_ascii=False)


def synth(name, text):
    lines = text.split("\n")
    f = File(name, lines)
    return "\n".join(f.line(line) for line in lines)


def main(paths):
    for path in paths:
        with open(path, encoding="utf-8") as fh:
            text = fh.read()
        try:
            out = synth(os.path.basename(path), text)
        except Refused as e:
            sys.exit(f"{path}: {e}")
        if out != text:
            with open(path, "w", encoding="utf-8") as fh:
                fh.write(out)
            print(f"rewrote {path}")


if __name__ == "__main__":
    main(sys.argv[1:])
