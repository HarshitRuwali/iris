"""services/iris-tts/warm.txt only helps while the voice relay still says these exact words."""

import ast
import pathlib
import unittest

ROOT = pathlib.Path(__file__).resolve().parent.parent
WARM = ROOT / "services/iris-tts/warm.txt"
RELAY = ROOT / "services/iris-voice-relay/iris_voice_relay.py"


class WarmListTest(unittest.TestCase):
    def test_every_warm_reply_is_a_relay_string(self):
        said = {
            node.value
            for node in ast.walk(ast.parse(RELAY.read_text()))
            if isinstance(node, ast.Constant) and isinstance(node.value, str)
        }
        listed = [
            line.strip()
            for line in WARM.read_text().splitlines()
            if line.strip() and not line.startswith("#")
        ]
        self.assertTrue(listed)
        self.assertEqual([t for t in listed if t not in said], [])


if __name__ == "__main__":
    unittest.main()
