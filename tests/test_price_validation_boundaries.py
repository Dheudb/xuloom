"""Public price objects and file settings obey the same numeric contract."""
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

from xuloom.observability.cost import CostMeter, ModelPrice, save_pricing_settings


class PriceValidationBoundaryTests(unittest.TestCase):
    def test_price_objects_require_input_and_output_numbers(self):
        for value in (ModelPrice(None, 1), ModelPrice(1, None), ModelPrice(True, 1),
                      ModelPrice(1, False), {'input': True, 'output': 1},
                      {'input': 1, 'output': 2, 'cache_read': False}):
            with self.subTest(value=value), self.assertRaises((ValueError, TypeError)):
                ModelPrice.coerce(value)

    def test_boolean_usd_cap_is_not_silently_converted_to_zero_or_one(self):
        for value in (False, True):
            with self.subTest(value=value), tempfile.TemporaryDirectory() as folder:
                path = Path(folder) / 'pricing.json'
                with self.assertRaises(ValueError):
                    save_pricing_settings({}, value, path)
                self.assertFalse(path.exists())
                with self.assertRaises(ValueError):
                    CostMeter(limit_usd=value)

    def test_zero_rates_and_zero_caps_remain_valid(self):
        self.assertEqual(ModelPrice.coerce(ModelPrice(0, 0)).cost({'input_tokens': 100}), 0)
        meter = CostMeter({'free': {'input': 0, 'output': 0}}, limit_usd=0)
        self.assertIn('limit reached', meter.blocked_reason('free').lower())

    def test_desktop_does_not_coerce_boolean_caps_before_validation(self):
        from xuloom.desktop.bridge import DesktopBridge
        with tempfile.TemporaryDirectory() as folder:
            path = Path(folder) / 'pricing.json'
            with patch('xuloom.observability.cost.pricing_path', return_value=path):
                for field in ('maxCostUsd', 'maxCostCny'):
                    with self.subTest(field=field), self.assertRaises(ValueError):
                        DesktopBridge.pricing(SimpleNamespace(engine=None), 'pricing.save',
                                              {'models': {}, field: True})
            self.assertFalse(path.exists())
