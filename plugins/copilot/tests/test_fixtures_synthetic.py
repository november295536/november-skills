"""AC-I7: the CLI stream fixtures keep the real event shape, but every id, timestamp and text is synthetic
(tests/tools/synth_streams.py), and state-v1 replays them through the fake."""
import glob
import hashlib
import json
import lzma
import os
import re
import sys
import unittest

import offline  # noqa: F401

HERE = os.path.dirname(os.path.abspath(__file__))
FIXTURES = os.path.join(HERE, "fixtures")
sys.path.insert(0, os.path.join(HERE, "tools"))
import synth_streams  # noqa: E402

UUID = re.compile(r"[0-9a-fA-F]{8}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{12}")
TIME = re.compile(r"\d{4}-\d\d-\d\dT\d\d:\d\d:\d\d(?:\.\d+)?Z")


def streams():
    return sorted(glob.glob(os.path.join(FIXTURES, "*.jsonl")))


def read(path):
    with open(path, encoding="utf-8") as f:
        return f.read()


class SyntheticStreams(unittest.TestCase):
    def test_fixtures_are_the_scripts_output(self):
        self.assertEqual(len(streams()), 11)
        for path in streams():
            text = read(path)
            self.assertEqual(synth_streams.synth(os.path.basename(path), text), text, path)

    def check_ids(self, text, tag, allowed=()):
        for u in UUID.findall(text):
            self.assertTrue(u.startswith(tag + "-0000-4000-8000-") or u in allowed, u)
        self.assertEqual(re.findall(r"\btoolu_(?!synth)\w*|\bcall_(?!synth|start\b|finished\b|final_result\b)\w*",
                                    text), [])
        for key in synth_streams.CALL_KEYS:
            for v in re.findall(rf'"{key}": "([^"]*)"', text):
                self.assertIn("synth" + tag, v)
        for t in TIME.findall(text):
            self.assertTrue(t.startswith("2026-01-01T"), t)
        for key in synth_streams.OPAQUE_KEYS:
            for v in re.findall(rf'"{key}": "([^"]*)"', text):
                self.assertIn("synth" + tag, v)

    def test_ids_and_timestamps_are_synthetic(self):
        for path in streams():
            name = os.path.basename(path)
            self.check_ids(read(path), hashlib.sha256(name.encode()).hexdigest()[:8])

    def test_tool_and_server_names_are_built_in_or_synthetic(self):
        def tools(x, key=None, parent=None):
            if isinstance(x, dict):
                for k, v in x.items():
                    yield from tools(v, k, key)
            elif isinstance(x, list):
                for v in x:
                    yield from tools(v, key, parent)
            elif isinstance(x, str):
                if key in ("tools", "toolName") or (key == "name" and parent == "toolRequests"):
                    yield "tool", x
                elif key == "serverName":
                    yield "server", x
                elif key == "message" and x.startswith("Disabled tools: "):
                    yield from (("tool", t.strip()) for t in x.split(":", 1)[1].split(","))
        seen = 0
        for path in streams():
            for line in read(path).split("\n"):
                if not line.startswith("{"):
                    continue
                for kind, name in tools(json.loads(line)):
                    seen += 1
                    if kind == "server":
                        self.assertTrue(name in synth_streams.BUILTIN_SERVERS or name == "mcpsynth", name)
                    else:
                        self.assertTrue(name in synth_streams.BUILTIN_TOOLS
                                        or synth_streams.SYNTH_TOOL.fullmatch(name), (path, name))
        self.assertGreater(seen, 100)

    def test_state_v1_replays_the_synthetic_stream(self):
        tag = hashlib.sha256(b"normal.jsonl").hexdigest()[:8]
        runs = glob.glob(os.path.join(FIXTURES, "state-v1", "root", "state", "runs", "*"))
        with open(os.path.join(FIXTURES, "state-v1", "manifest.json")) as f:
            m = json.load(f)["runs"]
        self.assertEqual(sorted(os.path.basename(r) for r in runs),
                         sorted([m["done"], m["read_shell"], m["lost"], *m["session"]]))
        # A result names the run's own conversation: the fake writes the session uuid the old code chose.
        own = {json.loads(read(os.path.join(r, "run.json")))["session_uuid"] for r in runs}
        for u in own:
            self.assertRegex(u, r"^5e551000-0000-4000-8000-[0-9a-f]{12}$")
        for r in runs:
            meta = json.loads(read(os.path.join(r, "run.json")))
            sup = json.loads(read(os.path.join(r, "supervisor.json")))
            self.assertTrue(meta["run_id"].startswith("20260101-"), meta["run_id"])
            self.assertEqual(int(meta["created"]) // 86400, 1767225600 // 86400)
            self.assertTrue(sup["pid"] >= 90000 and sup["start"].startswith("Thu Jan  1 "), sup)
        seen = 0
        for r in runs:
            for name in ("stdout.raw", "stdout.raw.xz"):
                path = os.path.join(r, name)
                if os.path.exists(path):
                    with open(path, "rb") as f:
                        data = f.read()
                    text = (lzma.decompress(data) if name.endswith(".xz") else data).decode("utf-8")
                    self.assertTrue(any(line.startswith("{") for line in text.splitlines()), path)
                    self.check_ids(text, tag, own)
                    seen += 1
        self.assertEqual(seen, len(runs))

    def test_config_lists_are_refused(self):
        for event in ({"type": "session.skills_loaded", "data": {"skills": [{"name": "zq-private-skill"}]}},
                      {"type": "session.mcp_servers_loaded", "data": {"servers": [{"name": "zq-private-mcp"}]}},
                      {"type": "session.custom_agents_updated",
                       "data": {"agents": [], "warnings": ["/somewhere/zq-agent.md: bad"], "errors": []}}):
            with self.assertRaisesRegex(synth_streams.Refused, event["type"]):
                synth_streams.synth("x.jsonl", json.dumps(event))
        empty = json.dumps({"type": "session.skills_loaded", "data": {"skills": []}})
        self.assertEqual(synth_streams.synth("x.jsonl", empty), empty)

    def test_synth_replaces_text_and_keeps_cli_messages(self):
        line = json.dumps({"type": "assistant.message", "id": "11111111-2222-4333-8444-555555555555",
                           "timestamp": "2025-05-05T05:05:05.123Z",
                           "data": {"content": "Secret Plan 2026: " + synth_streams.KEEP_SAMPLE, "model": "m",
                                    "toolRequests": [{"name": "bash", "toolCallId": "call_AbCdEfGhIjKlMnOpQrStUvWx",
                                                      "arguments": {"command": "cat /etc/hosts"}}]}})
        out = json.loads(synth_streams.synth("x.jsonl", line))
        content = out["data"]["content"]
        self.assertEqual(len(content), len(json.loads(line)["data"]["content"]))
        self.assertTrue(content.endswith(": " + synth_streams.KEEP_SAMPLE))
        self.assertNotRegex(content, "Secret|Plan|2026")
        self.assertEqual(out["timestamp"], "2026-01-01T00:00:00.000Z")
        self.assertRegex(out["id"], r"-0000-4000-8000-000000000001$")
        req = out["data"]["toolRequests"][0]
        self.assertEqual((req["name"], out["data"]["model"]), ("bash", "m"))
        self.assertRegex(req["toolCallId"], r"^call_synth[0-9a-f]{8}00000001$")
        self.assertNotIn("hosts", req["arguments"]["command"])


if __name__ == "__main__":
    unittest.main()
