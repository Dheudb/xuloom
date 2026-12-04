"""Concurrent CLI/desktop plugin changes must not silently lose an acknowledged edit."""
import concurrent.futures
import json
import tempfile
import threading
import unittest
from pathlib import Path
from unittest.mock import patch

from xuloom import plugins
from xuloom.core.session_lock import SessionBusyError, SessionLock


class PluginSettingsAtomicityTests(unittest.TestCase):
    def test_interleaved_toggles_are_preserved_or_explicitly_refused(self):
        with tempfile.TemporaryDirectory() as folder:
            home = Path(folder)
            entered, release = threading.Event(), threading.Event()
            marker = threading.local()
            read = plugins._read_plugin_settings
            def held_read(where):
                value = read(where)
                if getattr(marker, "first", False) and not entered.is_set():
                    entered.set()
                    if not release.wait(5): raise TimeoutError("Fixture release missing")
                return value
            def first():
                marker.first = True
                return plugins.set_plugin_enabled("alpha", True, home)
            retry = False
            with patch.object(plugins, "_read_plugin_settings", side_effect=held_read), concurrent.futures.ThreadPoolExecutor() as pool:
                pending = pool.submit(first)
                try:
                    self.assertTrue(entered.wait(5))
                    try:
                        plugins.set_plugin_enabled("beta", True, home)
                    except (plugins.PluginError, SessionBusyError):
                        retry = True
                finally:
                    release.set()
                pending.result(5)
            if retry: plugins.set_plugin_enabled("beta", True, home)
            self.assertEqual(set(plugins.enabled_plugin_names(home)), {"alpha", "beta"})

    def test_invalid_settings_are_retained_and_lock_is_released(self):
        with tempfile.TemporaryDirectory() as folder:
            home = Path(folder)
            path = plugins.plugins_home(home) / "plugins.json"
            path.parent.mkdir(parents=True)
            path.write_text("not JSON", encoding="utf-8")
            with self.assertRaises(ValueError): plugins.set_plugin_enabled("alpha", True, home)
            self.assertEqual(path.read_text(), "not JSON")
            self.assertFalse(SessionLock(path.parent, "plugins-writer").locked())
            path.write_text(json.dumps({"enabled": [], "disabled": []}), encoding="utf-8")
            plugins.set_plugin_enabled("alpha", True, home)
            self.assertIn("alpha", plugins.enabled_plugin_names(home))
