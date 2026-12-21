"""Run: python3 -I services/iris-brain/tests/test_schema.py (from the repo root).

The argument validator: each keyword it supports, and that a reason never repeats the value."""

import pathlib
import sys
import unittest

sys.path.insert(0, str(pathlib.Path(__file__).resolve().parent))
from loader import brain

problem = brain.schema.problem
SCHEMA = {
    "type": "object",
    "properties": {
        "a": {"type": "string", "enum": ["x", "y"]},
        "n": {"type": "integer", "minimum": 1, "maximum": 5},
        "f": {"type": "number"},
        "b": {"type": "boolean"},
        "s": {"type": "string", "minLength": 2, "maxLength": 4},
        "l": {"type": "array", "items": {"type": "integer"}, "maxItems": 2},
        "any": {},
    },
    "required": ["a"],
}


class Schema(unittest.TestCase):
    def test_valid(self):
        for value in (
            {"a": "x"},
            {
                "a": "y",
                "n": 5,
                "f": 1.5,
                "b": False,
                "s": "abc",
                "l": [1, 2],
                "any": [1],
            },
            {"a": "x", "f": 2},
        ):
            self.assertEqual(problem(SCHEMA, value), "", value)

    def test_each_failure(self):
        bad = [
            ([], "not a object"),
            ({}, "a: missing"),
            ({"a": "z"}, "not one of"),
            ({"a": "x", "n": 0}, "below the minimum"),
            ({"a": "x", "n": 6}, "above the maximum"),
            ({"a": "x", "n": 1.5}, "not a integer"),
            ({"a": "x", "n": True}, "not a integer"),
            ({"a": "x", "f": "1"}, "not a number"),
            ({"a": "x", "f": False}, "not a number"),
            ({"a": "x", "b": 1}, "not a boolean"),
            ({"a": "x", "s": "a"}, "too short"),
            ({"a": "x", "s": "abcde"}, "too long"),
            ({"a": "x", "l": [1, 2, 3]}, "too many items"),
            ({"a": "x", "l": [1, "2"]}, "l[1]: not a integer"),
            ({"a": "x", "other": 1}, "unexpected key"),
        ]
        for value, words in bad:
            self.assertIn(words, problem(SCHEMA, value), value)

    def test_a_reason_never_repeats_the_value(self):
        why = problem(SCHEMA, {"a": "my secret words"})
        self.assertNotIn("secret", why)
        why = problem(SCHEMA, {"a": "x", "my secret key": 1})
        self.assertNotIn("secret", why)

    def test_additional_properties_can_be_allowed(self):
        loose = {"type": "object", "additionalProperties": True}
        self.assertEqual(problem(loose, {"x": 1}), "")


if __name__ == "__main__":
    unittest.main()
