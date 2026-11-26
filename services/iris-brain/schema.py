"""A small JSON-schema validator for skill arguments and the router's reply: just the
keywords the skills use. Standard library only.

Supported: type (object, string, integer, number, boolean, array), enum, required,
properties, additionalProperties (False by default: an unknown key is an error), minimum,
maximum, minLength, maxLength, items, maxItems. `problem(schema, value)` returns "" when
the value fits, else a short fixed-form reason that never repeats the value (it may be his
words). It walks the value with a worklist, not recursion."""

TYPES = {
    "object": dict,
    "string": str,
    "boolean": bool,
    "array": list,
}
BIG = 10**9


def is_type(kind, value):
    if kind == "integer":
        return isinstance(value, int) and not isinstance(value, bool)
    if kind == "number":
        return isinstance(value, (int, float)) and not isinstance(value, bool)
    return isinstance(value, TYPES[kind])


def shape_problem(schema, value, path):
    """A wrong type or a value outside `enum`, else ""."""
    kind = schema.get("type")
    if kind and not is_type(kind, value):
        return f"{path}: not a {kind}"
    if "enum" in schema and value not in schema["enum"]:
        return f"{path}: not one of the allowed values"
    return ""


def text_problem(schema, value, path):
    if len(value) < schema.get("minLength", 0):
        return f"{path}: too short"
    if len(value) > schema.get("maxLength", BIG):
        return f"{path}: too long"
    return ""


def number_problem(schema, value, path):
    if value < schema.get("minimum", value):
        return f"{path}: below the minimum"
    if value > schema.get("maximum", value):
        return f"{path}: above the maximum"
    return ""


def size_problem(schema, value, path):
    """A string too short or long, a number out of range, a list too long, else ""."""
    if isinstance(value, str):
        return text_problem(schema, value, path)
    if isinstance(value, bool):
        return ""
    if isinstance(value, (int, float)):
        return number_problem(schema, value, path)
    if isinstance(value, list) and len(value) > schema.get("maxItems", BIG):
        return f"{path}: too many items"
    return ""


def object_check(schema, value, path):
    """(problem, children) for an object: a missing required key, an unknown key, else the
    (schema, value, path) of each known key."""
    props = schema.get("properties", {})
    for key in schema.get("required", []):
        if key not in value:
            return f"{path}.{key}: missing", []
    strict = schema.get("additionalProperties", False) is False
    if strict and any(key not in props for key in value):
        return f"{path}: unexpected key", []
    return "", [(props[k], v, f"{path}.{k}") for k, v in value.items() if k in props]


def children_of(schema, value, path):
    """(problem, children) of a list or an object; ("", []) for anything else."""
    if isinstance(value, dict):
        return object_check(schema, value, path)
    if isinstance(value, list) and "items" in schema:
        return "", [(schema["items"], v, f"{path}[{i}]") for i, v in enumerate(value)]
    return "", []


def problem(schema, value, path="args"):
    """Why `value` does not fit `schema`, or "" when it does."""
    work = [(schema, value, path)]
    done = 0
    while done < len(work):
        sch, val, where = work[done]
        done += 1
        why = shape_problem(sch, val, where) or size_problem(sch, val, where)
        if not why:
            why, more = children_of(sch, val, where)
            work.extend(more)
        if why:
            return why
    return ""
