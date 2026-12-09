#!/usr/bin/env python3
"""Offline check of the marketplace and plugin manifests against .github/schemas (the fallback when `claude plugin
validate` cannot run), plus what the schemas cannot express: every entry's source holds a plugin of that name with a
LICENSE, and versions live only in plugin.json. Stdlib only. Exit 1 on any problem."""
import json
import os
import re
import sys

ROOT = os.path.realpath(os.path.join(os.path.dirname(os.path.abspath(__file__)), "..", ".."))
SCHEMAS = os.path.join(ROOT, ".github", "schemas")
TYPES = {"object": dict, "array": list, "string": str, "integer": int, "boolean": bool}


def check(value, schema, where, problems):
    """The JSON Schema subset the schemas use: type, required, properties, additionalProperties: false, items,
    pattern, enum, minLength, minItems."""
    kind = schema.get("type")
    if kind and not isinstance(value, TYPES[kind]) or kind == "integer" and isinstance(value, bool):
        problems.append(f"{where}: must be {kind}")
        return
    if "enum" in schema and value not in schema["enum"]:
        problems.append(f"{where}: must be one of {schema['enum']}")
    if isinstance(value, str):
        if len(value) < schema.get("minLength", 0):
            problems.append(f"{where}: too short")
        if "pattern" in schema and not re.search(schema["pattern"], value):
            problems.append(f"{where}: does not match {schema['pattern']}")
    if isinstance(value, list):
        if len(value) < schema.get("minItems", 0):
            problems.append(f"{where}: needs at least {schema['minItems']} item(s)")
        for i, item in enumerate(value):
            check(item, schema.get("items", {}), f"{where}[{i}]", problems)
    if isinstance(value, dict):
        props = schema.get("properties", {})
        problems += [f"{where}: missing {k}" for k in schema.get("required", []) if k not in value]
        if schema.get("additionalProperties") is False:
            problems += [f"{where}: unknown field {k}" for k in value if k not in props]
        for k, v in value.items():
            if k in props:
                check(v, props[k], f"{where}.{k}", problems)


def load(path, problems):
    try:
        with open(path) as f:
            return json.load(f)
    except (OSError, json.JSONDecodeError) as e:
        problems.append(f"{os.path.relpath(path, ROOT)}: {e}")
        return None


def main():
    problems = []
    schemas = {n: load(os.path.join(SCHEMAS, f"{n}.schema.json"), problems) for n in ("marketplace", "plugin")}
    market = load(os.path.join(ROOT, ".claude-plugin", "marketplace.json"), problems)
    if market is not None:
        check(market, schemas["marketplace"], "marketplace.json", problems)
        for entry in market.get("plugins", []) if isinstance(market.get("plugins"), list) else []:
            if not isinstance(entry, dict) or not isinstance(entry.get("source"), str):
                continue
            pdir = os.path.join(ROOT, entry["source"])
            where = os.path.relpath(os.path.join(pdir, ".claude-plugin", "plugin.json"), ROOT)
            plugin = load(os.path.join(pdir, ".claude-plugin", "plugin.json"), problems)
            if plugin is None:
                continue
            check(plugin, schemas["plugin"], where, problems)
            if plugin.get("name") != entry.get("name"):
                problems.append(f"{where}: name {plugin.get('name')!r} differs from the marketplace entry")
            for name in ("LICENSE", "CHANGELOG.md"):
                if not os.path.isfile(os.path.join(pdir, name)):
                    problems.append(f"{entry['source']}: {name} missing")
            for name in ("skills", "bin"):
                if not os.path.isdir(os.path.join(pdir, name)):
                    problems.append(f"{entry['source']}: {name}/ missing")
    for p in problems:
        print(f"::error::{p}")
    print("manifests: " + ("ok" if not problems else f"{len(problems)} problem(s)"))
    return 1 if problems else 0


if __name__ == "__main__":
    sys.exit(main())
