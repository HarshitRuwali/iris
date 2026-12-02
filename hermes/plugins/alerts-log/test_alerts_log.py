"""Run: python3 -I hermes/plugins/alerts-log/test_alerts_log.py (from the repo root).

Standard library only; no Hermes. The events are plain objects, the file lives in a
temporary directory.
"""

import importlib.util
import json
import pathlib
import stat
import sys
import tempfile
import unittest
from types import SimpleNamespace

HERE = pathlib.Path(__file__).resolve().parent
spec = importlib.util.spec_from_file_location("alerts_log_plugin", HERE / "__init__.py")
plugin = importlib.util.module_from_spec(spec)
spec.loader.exec_module(plugin)


def event(
    text, name="Homelab Alerts", chat_id="!alerts:example.org", platform="matrix"
):
    source = SimpleNamespace(
        platform=SimpleNamespace(value=platform), chat_id=chat_id, chat_name=name
    )
    return SimpleNamespace(text=text, source=source)


class Parse(unittest.TestCase):
    def test_firing_and_resolved_share_a_title(self):
        firing = plugin.parse_alert("[FIRING:1] DiskFull (instance=pve1)\nmore text")
        resolved = plugin.parse_alert("[RESOLVED] DiskFull (instance=pve1)")
        self.assertEqual(firing, ("DiskFull (instance=pve1)", "firing"))
        self.assertEqual(resolved, ("DiskFull (instance=pve1)", "resolved"))

    def test_emoji_and_markdown_are_removed(self):
        self.assertEqual(
            plugin.parse_alert("🔥 **FIRING**: `HighLoad` on pve2"),
            ("HighLoad on pve2", "firing"),
        )
        self.assertEqual(
            plugin.parse_alert("✅ Resolved: HighLoad on pve2"),
            ("HighLoad on pve2", "resolved"),
        )

    def test_chatter_is_ignored(self):
        self.assertIsNone(plugin.parse_alert("thanks, looking at it"))
        self.assertIsNone(plugin.parse_alert(""))

    def test_title_is_capped(self):
        title, _ = plugin.parse_alert("[FIRING:1] " + "x" * 400)
        self.assertEqual(len(title), plugin.TITLE_MAX)


class Hook(unittest.TestCase):
    def setUp(self):
        self.dir = pathlib.Path(tempfile.mkdtemp(prefix="iris-test-alerts-"))
        self.path = self.dir / "alerts.jsonl"
        self.hook = plugin.AlertsLog(self.path, env={})

    def lines(self):
        if not self.path.exists():
            return []
        return [json.loads(x) for x in self.path.read_text().splitlines()]

    def test_records_an_alert_and_returns_none(self):
        out = self.hook.pre_gateway_dispatch(event=event("[FIRING:1] DiskFull"))
        self.assertIsNone(out)
        (line,) = self.lines()
        self.assertEqual(line["title"], "DiskFull")
        self.assertEqual(line["status"], "firing")
        self.assertEqual(line["room"], "Homelab Alerts")
        self.assertEqual(sorted(line), ["room", "status", "title", "ts"])

    def test_the_body_is_never_stored(self):
        self.hook.pre_gateway_dispatch(
            event=event("[FIRING:1] DiskFull\nsecret-token=abc123 body text")
        )
        self.assertNotIn("abc123", self.path.read_text())

    def test_file_is_private(self):
        self.hook.pre_gateway_dispatch(event=event("[FIRING:1] DiskFull"))
        self.assertEqual(stat.S_IMODE(self.path.stat().st_mode), 0o600)

    def test_other_rooms_and_platforms_are_ignored(self):
        self.hook.pre_gateway_dispatch(event=event("[FIRING:1] X", name="Dev"))
        self.hook.pre_gateway_dispatch(event=event("[FIRING:1] X", platform="discord"))
        self.assertEqual(self.lines(), [])

    def test_room_id_setting_matches_by_id(self):
        hook = plugin.AlertsLog(self.path, env={"IRIS_ALERTS_ROOMS": "!a:x, !b:x"})
        hook.pre_gateway_dispatch(
            event=event("[FIRING:1] X", name="Other", chat_id="!b:x")
        )
        self.assertEqual(len(self.lines()), 1)

    def test_a_broken_event_never_raises(self):
        self.assertIsNone(self.hook.pre_gateway_dispatch(event=None))
        self.assertIsNone(self.hook.pre_gateway_dispatch())
        bad = SimpleNamespace(text=object(), source=event("x").source)
        self.assertIsNone(self.hook.pre_gateway_dispatch(event=bad))

    def test_unwritable_path_is_swallowed(self):
        hook = plugin.AlertsLog(self.dir / "alerts.jsonl" / "nested", env={})
        self.path.write_text("")  # a file where the directory should be
        self.assertIsNone(hook.pre_gateway_dispatch(event=event("[FIRING:1] X")))

    def test_rotates_at_one_mebibyte(self):
        self.path.write_text("x" * (plugin.ROTATE_BYTES + 1))
        self.hook.pre_gateway_dispatch(event=event("[FIRING:1] X"))
        self.assertTrue((self.dir / "alerts.jsonl.1").exists())
        self.assertEqual(len(self.lines()), 1)


class Register(unittest.TestCase):
    def test_registers_only_in_the_gateway(self):
        calls = []
        ctx = SimpleNamespace(register_hook=lambda *a: calls.append(a))
        saved = sys.argv
        try:
            sys.argv = ["hermes", "chat"]
            plugin.register(ctx)
            self.assertEqual(calls, [])
            sys.argv = ["hermes", "gateway", "run"]
            plugin.register(ctx)
        finally:
            sys.argv = saved
        self.assertEqual([c[0] for c in calls], ["pre_gateway_dispatch"])


if __name__ == "__main__":
    unittest.main()
