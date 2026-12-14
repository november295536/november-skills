"""Phase 10 offline (AC-A3, AC-B6, AC-B7): the --schema subset and the answer check (lib/structured.py), the
validation of --schema, --system-file and --instructions-dir, and how a schema failure decides the state."""
import argparse
import json
import os
import unittest

from helpers import Env, cd

import sdk_events as se  # noqa: E402 (lib/ is on sys.path through helpers)
import structured  # noqa: E402

SCHEMA = {"type": "object", "properties": {"verdict": {"type": "string", "enum": ["ok", "bad"]},
                                           "count": {"type": "integer"},
                                           "items": {"type": "array", "items": {"type": "string"}}},
          "required": ["verdict", "count"], "additionalProperties": False}


class Subset(unittest.TestCase):
    def test_the_documented_keywords_are_accepted(self):
        structured.check_schema(SCHEMA)
        structured.check_schema({})
        structured.check_schema({"type": ["string", "null"]})
        structured.check_schema({"type": "object", "additionalProperties": {"type": "number"}})
        structured.check_schema({"enum": [1, "a", None, {"k": [True]}]})

    def test_anything_else_is_refused(self):
        for bad in ({"$schema": "https://json-schema.org/draft/2020-12/schema"}, {"minLength": 1},
                    {"type": "object", "properties": {"a": {"type": "string", "pattern": "x"}}},
                    {"items": {"oneOf": []}}, {"additionalProperties": {"format": "date"}}):
            with self.subTest(bad=bad), self.assertRaisesRegex(structured.SchemaError, "supported keywords"):
                structured.check_schema(bad)

    def test_malformed_values_are_refused(self):
        for bad in ([], "object", {"type": "map"}, {"type": []}, {"type": ["string", "string"]},
                    {"properties": []}, {"properties": {"a": "string"}}, {"required": "a"}, {"required": ["a", "a"]},
                    {"required": [1]}, {"items": [{"type": "string"}]}, {"enum": []}, {"enum": "a"},
                    {"additionalProperties": "no"}):
            with self.subTest(bad=bad), self.assertRaises(structured.SchemaError):
                structured.check_schema(bad)


class Answers(unittest.TestCase):
    def check(self, text, schema=SCHEMA):
        return structured.check_answer(text, schema)

    def test_conforming_json_is_parsed(self):
        value, why = self.check(' {"verdict": "ok", "count": 2, "items": ["a"]}\n')
        self.assertEqual((value, why), ({"verdict": "ok", "count": 2, "items": ["a"]}, None))
        self.assertEqual(self.check('{"verdict": "bad", "count": 3.0}')[1], None)  # 3.0 is an integer in JSON
        self.assertEqual(self.check("null", {"type": "null"}), (None, None))

    def test_non_json_is_refused(self):
        for text in ("", "The verdict is ok.", '```json\n{"verdict": "ok", "count": 1}\n```', "NaN",
                     '{"verdict": "ok", "count": NaN}'):
            with self.subTest(text=text):
                value, why = self.check(text)
                self.assertIsNone(value)
                self.assertTrue(why.startswith("the answer is not JSON"), why)

    def test_wrong_shapes_are_refused(self):
        cases = {'["ok"]': "$: expected object",
                 '{"verdict": "ok"}': "$: missing required property 'count'",
                 '{"verdict": "maybe", "count": 1}': "$.verdict: not one of the enum values",
                 '{"verdict": "ok", "count": 1.5}': "$.count: expected integer",
                 '{"verdict": "ok", "count": true}': "$.count: expected integer",
                 '{"verdict": "ok", "count": 1, "extra": 1}': "$: property 'extra' is not allowed",
                 '{"verdict": "ok", "count": 1, "items": ["a", 2]}': "$.items[1]: expected string"}
        for text, error in cases.items():
            with self.subTest(text=text):
                value, why = self.check(text)
                self.assertIsNone(value)
                self.assertIn(error, why)
                self.assertTrue(why.startswith("the answer does not match --schema"), why)

    def test_enum_and_additional_property_schemas(self):
        self.assertIn("not one of", self.check("1", {"enum": [True]})[1])
        self.assertIsNone(self.check("true", {"enum": [True]})[1])
        open_map = {"type": "object", "additionalProperties": {"type": "integer"}}
        self.assertIsNone(self.check('{"a": 1}', open_map)[1])
        self.assertIn("$.b: expected integer", self.check('{"a": 1, "b": "x"}', open_map)[1])

    def test_a_number_that_overflows_is_a_mismatch(self):
        for text in ('{"n": 1e400}', '[-1e400]', '{"a": {"b": [1e999]}}'):
            with self.subTest(text=text):
                value, why = self.check(text, {})
                self.assertIsNone(value)
                self.assertEqual(why, "the answer holds a number too large to represent")
        self.assertEqual(self.check('{"n": 1e300}', {}), ({"n": 1e300}, None))

    def test_many_errors_are_cut_to_three(self):
        _, why = self.check('{"a": 1, "b": 2, "c": 3, "d": 4}', {"type": "object", "additionalProperties": False})
        self.assertTrue(why.endswith("(and 1 more)"), why)


def args(**kw):
    ns = argparse.Namespace(**{k: None for k in cd.DEFAULTS}, policy=None)
    for k, v in kw.items():
        setattr(ns, k, v)
    return ns


class Options(Env):
    def write(self, name, text):
        path = os.path.join(self.tmp, name)
        with open(path, "w") as f:
            f.write(text)
        return path

    def resolve(self, engine="sdk", **kw):
        return cd.resolve_options(args(model="m1", cwd=self.tmp, **kw), engine)

    def test_schema_is_loaded_and_kept(self):
        path = self.write("s.json", json.dumps(SCHEMA))
        self.assertEqual(self.resolve(schema=path)["schema"], SCHEMA)
        self.assertIsNone(self.resolve()["schema"])

    def test_bad_schemas_are_usage_errors(self):
        for text, message in (("{", "not valid JSON"), ('{"minLength": 1}', "supported keywords"),
                              ('{"type": "map"}', "schema.type must be")):
            with self.subTest(text=text), self.assertRaisesRegex(cd.UsageError, message):
                self.resolve(schema=self.write("bad.json", text))
        with self.assertRaisesRegex(cd.UsageError, "--schema: cannot read"):
            self.resolve(schema=os.path.join(self.tmp, "missing.json"))
        for constant in ("NaN", "Infinity", "-Infinity"):
            with self.subTest(constant=constant), self.assertRaisesRegex(cd.UsageError, f"{constant} is not JSON"):
                self.resolve(schema=self.write("c.json", '{"enum": [%s]}' % constant))

    def test_empty_paths_are_usage_errors(self):
        for kw, message in ((dict(schema=""), "--schema needs a file"),
                            (dict(system_file=""), "--system-file needs a file"),
                            (dict(instructions_dirs=[""]), "--instructions-dir needs a directory")):
            with self.subTest(kw=kw), self.assertRaisesRegex(cd.UsageError, message):
                self.resolve(**kw)

    def test_instructions_dirs_with_no_instructions_are_refused(self):
        d = os.path.join(self.tmp, "inst")
        os.makedirs(d)
        with self.assertRaisesRegex(cd.UsageError, "--instructions-dir has no effect with --no-instructions"):
            self.resolve(instructions=False, instructions_dirs=[d])
        pol = self.write("p.json", json.dumps({"instructions": False}))
        with self.assertRaisesRegex(cd.UsageError, "has no effect with --no-instructions"):
            self.resolve(policy=pol, instructions_dirs=[d])

    def test_system_file_text_is_kept_with_its_path(self):
        path = self.write("sys.md", "Always answer in French.\n")
        o = self.resolve(system_file=path)
        self.assertEqual((o["system_file"], o["system_append"]), (os.path.realpath(path), "Always answer in French.\n"))
        self.assertIsNone(self.resolve()["system_append"])
        with self.assertRaisesRegex(cd.UsageError, "is empty"):
            self.resolve(system_file=self.write("empty.md", " \n"))
        with self.assertRaisesRegex(cd.UsageError, "--system-file: cannot read"):
            self.resolve(system_file=os.path.join(self.tmp, "missing.md"))
        with open(os.path.join(self.tmp, "bin.md"), "wb") as f:
            f.write(b"\xff\xfe\x00")
        with self.assertRaisesRegex(cd.UsageError, "--system-file: cannot read"):
            self.resolve(system_file=os.path.join(self.tmp, "bin.md"))

    def test_instructions_dirs_are_real_distinct_directories(self):
        d = os.path.join(self.tmp, "inst")
        os.makedirs(d)
        os.symlink(d, os.path.join(self.tmp, "link"))
        o = self.resolve(instructions_dirs=[d, os.path.join(self.tmp, "link")])
        self.assertEqual(o["instructions_dirs"], [os.path.realpath(d)])
        with self.assertRaisesRegex(cd.UsageError, "--instructions-dir is not a directory"):
            self.resolve(instructions_dirs=[self.write("f.txt", "x")])

    def test_policy_fields_merge_with_flags(self):
        a, b = os.path.join(self.tmp, "a"), os.path.join(self.tmp, "b")
        os.makedirs(a)
        os.makedirs(b)
        schema = self.write("s.json", json.dumps({"type": "object"}))
        pol = self.write("p.json", json.dumps({"schema": schema, "system_file": self.write("x.md", "X"),
                                               "instructions_dirs": [a]}))
        o = self.resolve(policy=pol, instructions_dirs=[b], system_file=self.write("y.md", "Y"))
        self.assertEqual((o["schema"], o["system_append"], o["instructions_dirs"]), ({"type": "object"}, "Y", [a, b]))
        for field, value in (("schema", {"type": "object"}), ("system_file", 1), ("instructions_dirs", "a")):
            with self.subTest(field=field), self.assertRaisesRegex(cd.UsageError, f"--policy field {field}"):
                self.resolve(policy=self.write("bad.json", json.dumps({field: value})))

    def test_the_cli_engine_refuses_them(self):
        d = os.path.join(self.tmp, "inst")
        os.makedirs(d)
        for kw, flag in ((dict(schema=self.write("s.json", "{}")), "--schema"),
                         (dict(system_file=self.write("x.md", "X")), "--system-file"),
                         (dict(instructions_dirs=[d]), "--instructions-dir")):
            with self.subTest(flag=flag), self.assertRaisesRegex(cd.UsageError,
                                                                 f"^{flag} needs the SDK engine"):
                self.resolve("cli", **kw)
        # Given but empty or falsy is still given: refused, never silently dropped (also for a resumed record).
        for kw, flag in ((dict(schema=""), "--schema"), (dict(system_file=""), "--system-file"),
                         (dict(instructions_dirs=[""]), "--instructions-dir")):
            with self.subTest(flag=flag), self.assertRaisesRegex(cd.UsageError, f"^{flag} needs the SDK engine"):
                self.resolve("cli", **kw)
        with self.assertRaisesRegex(cd.UsageError, "--schema needs the SDK engine"):
            cd.check_resumed_options("r1", dict(cd.DEFAULTS, tools="all", schema={}), "cli")
        self.assertIsNone(self.resolve("cli")["system_append"])  # the same option keys on every engine

    def test_run_exits_3_before_anything_starts(self):
        os.environ["COPILOT_DELEGATE_ENGINE"] = "sdk"
        for extra in (["--schema", self.write("bad.json", '{"pattern": "x"}')],
                      ["--system-file", os.path.join(self.tmp, "missing.md")],
                      ["--instructions-dir", os.path.join(self.tmp, "missing")]):
            with self.subTest(extra=extra):
                code, out = self.cli("run", "--model", "m1", "--prompt-file", self.brief(), "--cwd", self.tmp,
                                     *extra)
                self.assertEqual((code, out["kind"]), (3, "usage"), out)
        self.assertFalse(os.path.exists(cd.runs_dir()) and os.listdir(cd.runs_dir()))

    def test_older_records_read_the_new_options_as_unset(self):
        opts, _ = cd.resumed_level("r1", {"tools": "all", "model": "m1"}, None)
        self.assertEqual({k: opts[k] for k in ("schema", "system_file", "system_append", "instructions_dirs")},
                         {"schema": None, "system_file": None, "system_append": None, "instructions_dirs": []})


def event(type_, data=None, **extra):
    return dict({"type": type_, "data": data or {}}, **extra)


class States(unittest.TestCase):
    def analysed(self, *messages, tool_between=False):
        evs = [event(se.SEND, {"kind": "initial"}), event("user.message", {"messageId": "m"})]
        for i, text in enumerate(messages):
            if tool_between and i:
                evs += [event("tool.execution_start", {"toolCallId": f"t{i}", "toolName": "view"}),
                        event("tool.execution_complete", {"toolCallId": f"t{i}", "success": True})]
            evs.append(event("assistant.message", {"content": text}))
        evs.append(event("session.idle"))
        return se.analyse_sdk(evs, "all")

    def test_the_final_message_is_the_last_answer_message(self):
        a = self.analysed("thinking", '{"a": 1}')
        self.assertEqual((a["answer"], a["final_message"]), ('thinking\n\n{"a": 1}', '{"a": 1}'))
        a = self.analysed('{"a": 0}', '{"a": 1}', tool_between=True)
        self.assertEqual((a["answer"], a["final_message"]), ('{"a": 1}', '{"a": 1}'))
        self.assertEqual(self.analysed()["final_message"], "")

    def test_a_schema_failure_comes_after_the_other_failures(self):
        a = self.analysed("not json")
        self.assertEqual(se.decide_state_sdk(a, [], schema_error="why"), ("failed", "schema_mismatch"))
        self.assertEqual(se.decide_state_sdk(a, [], stopped=True, schema_error="why"), ("aborted", "aborted"))
        # A blank answer under --schema is a mismatch, not no_answer (the follow-up check passes no schema_error).
        self.assertEqual(se.decide_state_sdk(self.analysed(), [], schema_error="why"), ("failed", "schema_mismatch"))
        self.assertEqual(se.decide_state_sdk(self.analysed(), []), ("failed", "no_answer"))
        self.assertEqual(se.decide_state_sdk(self.analysed(), ["f"], schema_error="why"),
                         ("failed", "schema_mismatch"))
        self.assertEqual(se.decide_state_sdk(a, []), ("done", None))


if __name__ == "__main__":
    unittest.main()
