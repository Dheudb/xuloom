"""An older plugin rollback must not remove or resurrect another registration."""
import itertools
import unittest
from types import SimpleNamespace

from xuloom.models import ModelAdapter, get_adapter, register_adapter, unregister_adapter
from xuloom.plugins import load_plugins


class AdapterRollbackTests(unittest.TestCase):
    def setUp(self):
        class Adapter(ModelAdapter):
            name = "audit-adapter-rollback"
        self.adapter_type = Adapter
        self.name = Adapter.name
        self.loaded = []

    def tearDown(self):
        for plugin in reversed(self.loaded): plugin.rollback_adapters()
        unregister_adapter(self.name)

    def load(self):
        adapter = self.adapter_type()
        plugin = load_plugins([SimpleNamespace(name="audit-rollback", register=lambda api: api.add_model_adapter(adapter))])[0]
        self.loaded.append(plugin)
        return plugin, adapter

    def test_older_rollback_keeps_newer_success_and_never_resurrects_retired_adapter(self):
        first, _ = self.load()
        second, latest = self.load()
        first.rollback_adapters()
        self.assertIs(get_adapter(self.name), latest)
        second.rollback_adapters()
        self.assertIsNone(get_adapter(self.name))

    def test_all_interleavings_restore_only_live_registrations(self):
        for order in itertools.permutations(range(3)):
            with self.subTest(order=order):
                rows = [self.load() for _ in range(3)]
                live = {0, 1, 2}
                for index in order:
                    rows[index][0].rollback_adapters()
                    live.remove(index)
                    self.assertIs(get_adapter(self.name), rows[max(live)][1] if live else None)
                self.loaded.clear()

    def test_explicit_host_replacement_of_same_instance_is_not_rolled_back(self):
        plugin, adapter = self.load()
        register_adapter(adapter, replace=True, owner="host")
        plugin.rollback_adapters()
        self.assertIs(get_adapter(self.name), adapter)

    def test_reused_singleton_adapter_has_separate_registration_ownership(self):
        adapter = self.adapter_type()
        spec = SimpleNamespace(name="audit-rollback", register=lambda api: api.add_model_adapter(adapter))
        first, second = load_plugins([spec])[0], load_plugins([spec])[0]
        self.loaded.extend([first, second])
        first.rollback_adapters()
        self.assertIs(get_adapter(self.name), adapter)
        second.rollback_adapters()
        self.assertIsNone(get_adapter(self.name))

    def test_failed_registration_cannot_undo_another_thread_success(self):
        import concurrent.futures
        import threading
        from unittest.mock import patch
        from xuloom.models import registry
        from xuloom.plugins import PluginError
        first_adapter, second_adapter = self.adapter_type(), self.adapter_type()
        entered, release = threading.Event(), threading.Event()
        register = registry._register_for_plugin
        def held_register(adapter, owner):
            result = register(adapter, owner)
            if adapter is first_adapter:
                entered.set()
                if not release.wait(5): raise TimeoutError("Fixture release missing")
            return result
        class InvalidBuiltin(ModelAdapter):
            name = "openai"
        def bad(api):
            api.add_model_adapter(first_adapter)
            api.add_model_adapter(InvalidBuiltin())
        native = get_adapter("openai")
        with patch.object(registry, "_register_for_plugin", side_effect=held_register), concurrent.futures.ThreadPoolExecutor() as pool:
            first = pool.submit(load_plugins, [SimpleNamespace(name="audit-rollback", register=bad)])
            try:
                self.assertTrue(entered.wait(5))
                second = load_plugins([SimpleNamespace(name="audit-rollback", register=lambda api: api.add_model_adapter(second_adapter))])[0]
                self.loaded.append(second)
            finally:
                release.set()
            with self.assertRaises(PluginError): first.result(5)
        self.assertIs(get_adapter(self.name), second_adapter)
        self.assertIs(get_adapter("openai"), native)
        second.rollback_adapters()
        self.assertIsNone(get_adapter(self.name))
