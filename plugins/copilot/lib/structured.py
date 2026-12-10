"""`--schema` (plan §3 Schema, M14): the documented JSON Schema subset, checked up front, and the final answer checked
against it. Stdlib only."""
import json
import math

KEYWORDS = ("type", "properties", "required", "items", "enum", "additionalProperties")
TYPES = ("object", "array", "string", "number", "integer", "boolean", "null")


class SchemaError(ValueError):
    pass


def check_schema(schema, at="schema"):
    """Raise SchemaError unless `schema` uses only the documented subset."""
    if not isinstance(schema, dict):
        raise SchemaError(f"{at} must be a JSON object")
    unknown = sorted(set(schema) - set(KEYWORDS))
    if unknown:
        raise SchemaError(f"{at} uses {unknown}; the supported keywords are {list(KEYWORDS)}")
    t = schema.get("type")
    if "type" in schema:
        names = t if isinstance(t, list) else [t]
        if not names or any(n not in TYPES for n in names) or len(set(names)) != len(names):
            raise SchemaError(f"{at}.type must be one of {list(TYPES)} or a list of them")
    if "properties" in schema:
        if not isinstance(schema["properties"], dict):
            raise SchemaError(f"{at}.properties must be an object")
        for name, sub in schema["properties"].items():
            check_schema(sub, f"{at}.properties.{name}")
    if "required" in schema:
        r = schema["required"]
        if not isinstance(r, list) or not all(isinstance(x, str) for x in r) or len(set(r)) != len(r):
            raise SchemaError(f"{at}.required must be a list of distinct strings")
    if "items" in schema:
        check_schema(schema["items"], f"{at}.items")
    if "enum" in schema and not (isinstance(schema["enum"], list) and schema["enum"]):
        raise SchemaError(f"{at}.enum must be a non-empty list")
    if "additionalProperties" in schema and not isinstance(schema["additionalProperties"], bool):
        check_schema(schema["additionalProperties"], f"{at}.additionalProperties")


def load_schema(path):
    """The schema in `path`, checked; SchemaError for an unreadable, non-JSON or unsupported file."""
    try:
        with open(path, encoding="utf-8") as f:
            schema = json.load(f, parse_constant=_no_constant)
    except OSError as e:
        raise SchemaError(f"cannot read {path}: {e.strerror or e}") from None
    except ValueError as e:
        raise SchemaError(f"{path} is not valid JSON: {e}") from None
    check_schema(schema)
    return schema


def _is(value, t):
    if t == "object":
        return isinstance(value, dict)
    if t == "array":
        return isinstance(value, list)
    if t == "string":
        return isinstance(value, str)
    if t == "boolean":
        return isinstance(value, bool)
    if t == "null":
        return value is None
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return False
    return t == "number" or isinstance(value, int) or value.is_integer()


def _same(a, b):
    """JSON equality: true is not 1, 1 equals 1.0."""
    if isinstance(a, bool) or isinstance(b, bool):
        return isinstance(a, bool) and isinstance(b, bool) and a == b
    if isinstance(a, (int, float)) and isinstance(b, (int, float)):
        return a == b
    if isinstance(a, list) and isinstance(b, list):
        return len(a) == len(b) and all(_same(x, y) for x, y in zip(a, b))
    if isinstance(a, dict) and isinstance(b, dict):
        return a.keys() == b.keys() and all(_same(a[k], b[k]) for k in a)
    return type(a) is type(b) and a == b


def _errors(value, schema, at):
    t = schema.get("type")
    if t is not None:
        names = t if isinstance(t, list) else [t]
        if not any(_is(value, n) for n in names):
            return [f"{at}: expected {' or '.join(names)}"]
    if "enum" in schema and not any(_same(value, e) for e in schema["enum"]):
        return [f"{at}: not one of the enum values"]
    out = []
    if isinstance(value, dict):
        props = schema.get("properties") or {}
        out += [f"{at}: missing required property {k!r}" for k in schema.get("required", []) if k not in value]
        extra = schema.get("additionalProperties", True)
        for k, v in value.items():
            if k in props:
                out += _errors(v, props[k], f"{at}.{k}")
            elif extra is False:
                out.append(f"{at}: property {k!r} is not allowed")
            elif isinstance(extra, dict):
                out += _errors(v, extra, f"{at}.{k}")
    if isinstance(value, list) and "items" in schema:
        for i, v in enumerate(value):
            out += _errors(v, schema["items"], f"{at}[{i}]")
    return out


def _finite(value):
    """False when a number overflowed to infinity (1e400): it would be written back as Infinity, which is not JSON."""
    if isinstance(value, float):
        return math.isfinite(value)
    if isinstance(value, list):
        return all(_finite(v) for v in value)
    if isinstance(value, dict):
        return all(_finite(v) for v in value.values())
    return True


def _no_constant(name):
    raise ValueError(f"{name} is not JSON")


def check_answer(text, schema):
    """(parsed, None) when `text` is JSON matching `schema`, else (None, why)."""
    try:
        value = json.loads(text, parse_constant=_no_constant)
    except ValueError as e:
        return None, f"the answer is not JSON ({e})"
    if not _finite(value):
        return None, "the answer holds a number too large to represent"
    errors = _errors(value, schema, "$")
    if errors:
        more = f" (and {len(errors) - 3} more)" if len(errors) > 3 else ""
        return None, "the answer does not match --schema: " + "; ".join(errors[:3]) + more
    return value, None
