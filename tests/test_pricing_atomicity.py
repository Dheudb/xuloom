"""Isolated interleavings between settings import and desktop price writes."""
import json
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

from xuloom.core import config
from xuloom.core.session_lock import SessionBusyError, SessionLock
from xuloom.maintenance.archive import import_settings
from xuloom.observability.cost import load_pricing_settings, save_pricing_settings
from tests.test_model_adapters import AdapterFixture


class PricingAtomicityTests(unittest.TestCase):
    def test_desktop_reads_prices_and_both_caps_from_one_snapshot(self):
        from xuloom.desktop.bridge import DesktopBridge
        with tempfile.TemporaryDirectory() as folder:
            prices = Path(folder) / 'pricing.json'
            old = json.dumps({'models': {'old': {'input': 1, 'output': 2}},
                              'max_cost_usd': 3, 'max_cost_cny': 4})
            new = json.dumps({'models': {'new': {'input': 9, 'output': 9}},
                              'max_cost_usd': 8, 'max_cost_cny': 7})
            original = Path.read_text
            reads = []

            def changing_read(path, *args, **kwargs):
                if path == prices:
                    reads.append(path)
                    return old if len(reads) == 1 else new
                return original(path, *args, **kwargs)

            with patch('xuloom.observability.cost.pricing_path', return_value=prices), \
                    patch.object(Path, 'read_text', changing_read):
                result = DesktopBridge.pricing(SimpleNamespace(engine=None), 'pricing.get', {})
            self.assertEqual((list(result['models']), result['maxCostUsd'], result['maxCostCny']),
                             (['old'], 3, 4))
            self.assertEqual(len(reads), 1)

    def test_desktop_omitted_cny_cap_is_preserved_at_write_time(self):
        from xuloom.desktop.bridge import DesktopBridge
        from xuloom.observability import cost
        with tempfile.TemporaryDirectory() as folder:
            prices = Path(folder) / 'pricing.json'
            save_pricing_settings({}, None, prices, max_cost_cny=1)
            original = cost.save_pricing_settings

            def intervening_save(*args, **kwargs):
                original({}, None, prices, max_cost_cny=9)
                return original(*args, **kwargs)

            with patch.object(cost, 'pricing_path', return_value=prices), \
                    patch.object(cost, 'save_pricing_settings', side_effect=intervening_save):
                result = DesktopBridge.pricing(SimpleNamespace(engine=None), 'pricing.save', {'models': {}})
            self.assertEqual(result['maxCostCny'], 9)

    def test_import_rollback_cannot_erase_an_acknowledged_price_save(self):
        with tempfile.TemporaryDirectory() as folder:
            root = Path(folder)
            cfg, prices = root / 'config.json', root / 'pricing.json'
            cfg.write_text('{}', encoding='utf-8')
            save_pricing_settings({'old': {'input': 1, 'output': 2}}, None, prices)
            (root / 'restored-settings.json').write_text(json.dumps({
                'connections': {'model_connections': []}, 'pricing': {'models': {}}
            }), encoding='utf-8')
            accepted = []

            def interrupted_save(_):
                # A desktop/CLI writer arrives after the import's rollback snapshot.
                try:
                    save_pricing_settings({'new': {'input': 3, 'output': 4}}, 5, prices)
                except SessionBusyError:
                    accepted.append(False)
                else:
                    accepted.append(True)
                raise OSError('simulated import failure')

            with patch.object(config, 'CONFIG_FILE', cfg), \
                    patch('xuloom.observability.cost.pricing_path', return_value=prices), \
                    patch.object(config, 'save_config', side_effect=interrupted_save):
                with self.assertRaisesRegex(OSError, 'simulated import failure'):
                    import_settings(root)
            self.assertEqual(len(accepted), 1)
            if accepted[0]:
                self.assertIn('new', load_pricing_settings(prices)[0],
                              'A successful save must survive another operation rolling back')
            else:
                self.assertIn('old', load_pricing_settings(prices)[0])
                # Failed import must release both leases so a retry can succeed.
                save_pricing_settings({'new': {'input': 3, 'output': 4}}, 5, prices)
                self.assertIn('new', load_pricing_settings(prices)[0])
            gate = SessionLock(root, 'config-writer')
            gate.acquire()
            gate.close()

    def test_preserving_cny_cap_cannot_overwrite_a_concurrent_explicit_cap(self):
        from xuloom.observability import cost
        with tempfile.TemporaryDirectory() as folder:
            prices = Path(folder) / 'pricing.json'
            save_pricing_settings({}, None, prices, max_cost_cny=1)
            original = cost.load_cny_limit
            accepted = []

            def read_then_other_save(path):
                old = original(path)
                try:
                    save_pricing_settings({}, None, path, max_cost_cny=9)
                except SessionBusyError:
                    accepted.append(False)
                else:
                    accepted.append(True)
                return old

            with patch.object(cost, 'load_cny_limit', side_effect=read_then_other_save):
                save_pricing_settings({}, None, prices)
            self.assertEqual(len(accepted), 1)
            if accepted[0]:
                self.assertEqual(original(prices), 9)
            else:
                save_pricing_settings({}, None, prices, max_cost_cny=9)
                self.assertEqual(original(prices), 9)


class PricingIntegrityTests(AdapterFixture):
    async def test_invalid_pricing_cannot_silently_remove_the_saved_budget(self):
        from xuloom.models import model_response
        prices = self.root / 'home' / '.xuloom' / 'pricing.json'
        prices.parent.mkdir(parents=True, exist_ok=True)
        for content in ('{"models": {}, "max_cost_usd":', json.dumps({
                'models': {'m': {'input': -1, 'output': 2}}, 'max_cost_usd': 1})):
            with self.subTest(content=content):
                prices.write_text(content, encoding='utf-8')
                self.adapter.script = [model_response(text='Budget was ignored')]
                with self.assertRaisesRegex(ValueError, 'pricing'):
                    async with self.engine() as engine:
                        await engine.run('hello', sys_print_callback=lambda *_: None)
        self.assertEqual(len(self.adapter.requests), 0)


if __name__ == '__main__':
    unittest.main()
