"""Named generation connections and defaults never require a provider request."""
import copy
import json
import os
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

from xuloom.media import config
from xuloom.media.tool import MediaInput, MediaTool


class MediaPreferenceTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.root = Path(self.temp.name)
        self.addCleanup(self.temp.cleanup)
        self.env = patch.dict(os.environ, {'XULOOM_CONFIG_DIR': str(self.root), 'XULOOM_DATA_DIR': str(self.root/'data')})
        self.env.start(); self.addCleanup(self.env.stop)
        self.cfg = patch.multiple('xuloom.core.config', CONFIG_DIR=self.root, CONFIG_FILE=self.root/'config.json')
        self.cfg.start(); self.addCleanup(self.cfg.stop)

    def add(self, name='First API', kind='image', key='FIRST_FIXTURE', base='http://127.0.0.1:1/v1'):
        before = {(m['connectionId'], m['id']) for m in config.public_models()}
        rows = config.save_model({'connectionName': name, 'kind': kind, 'base_url': base, 'apiKey': key, 'model': 'same-model'})
        return next(row for row in rows if (row['connectionId'], row['id']) not in before)

    def test_named_same_model_and_same_endpoint_connections_remain_distinct(self):
        a, b = self.add(), self.add('Second API')
        self.assertNotEqual(a['connectionId'], b['connectionId'])
        self.assertEqual([m['connectionName'] for m in config.public_models()], ['First API', 'Second API'])
        self.assertNotIn('FIRST_FIXTURE', json.dumps(config.public_models()))

    def test_rename_preserves_key_binding_jobs_and_defaults(self):
        row = self.add()
        binding, key = config.resolve(row['connectionId'], row['id'])
        config.set_default('image', row['connectionId'], row['id'])
        config.rename_connection(row['connectionId'], 'Renamed 中文')
        self.assertEqual(config.resolve(row['connectionId'], row['id'], frozen=binding), (binding, key))
        self.assertEqual(config.public_models()[0]['connectionName'], 'Renamed 中文')
        self.assertEqual(config.default_models()['image'], {'connectionId': row['connectionId'], 'modelId': row['id']})

    def test_every_kind_has_an_independent_default(self):
        rows = {kind: self.add(kind=kind) for kind in sorted(config.KINDS)}
        for kind, row in rows.items():
            config.set_default(kind, row['connectionId'], row['id'])
        for kind, row in rows.items():
            self.assertEqual(config.choose_target(kind), (row['connectionId'], row['id']))
        with self.assertRaises(ValueError):
            config.set_default('video', rows['image']['connectionId'], rows['image']['id'])
        with self.assertRaises(ValueError):
            config.set_default('image', 'missing', 'missing')

    def test_partial_targets_and_ambiguous_models_are_not_guessed(self):
        a, b = self.add(), self.add('Second')
        with self.assertRaises(ValueError):
            config.choose_target('image')
        with self.assertRaises(ValueError):
            MediaInput(action='submit', kind='image', connection=a['connectionId'], prompt='fixture')
        config.set_default('image', b['connectionId'], b['id'])
        self.assertEqual(config.choose_target('image', a['connectionId'], a['id']), (a['connectionId'], a['id']))
        config.set_default('image', None, None)
        self.assertNotIn('image', config.default_models())

    def test_default_is_frozen_before_approval(self):
        a, b = self.add(), self.add('Second')
        config.set_default('image', a['connectionId'], a['id'])
        tool = MediaTool(); tool.context = {'session_cwd': str(self.root)}
        values = tool.prepare_input(MediaInput(action='submit', kind='image', prompt='fixture').model_dump())
        revision = values['_target_revision']
        config.set_default('image', b['connectionId'], b['id'])
        self.assertEqual((values['connection'], values['model']), (a['connectionId'], a['id']))
        self.assertEqual(revision, config.revision(*config.resolve(a['connectionId'], a['id'])))

    def test_split_model_moves_its_default_without_changing_siblings(self):
        a = self.add(); b = self.add(kind='video')
        config.set_default('image', a['connectionId'], a['id'])
        config.set_default('video', b['connectionId'], b['id'])
        old = copy.deepcopy(config.resolve(b['connectionId'], b['id']))
        rows = config.save_model({'connectionId': a['connectionId'], 'id': a['id'], 'kind': 'image', 'model': 'new-model',
                                 'base_url': 'http://127.0.0.1:2/v1', 'apiKey': 'SECOND_FIXTURE'})
        moved = next(m for m in rows if m['id'] == a['id'])
        self.assertEqual(config.choose_target('image'), (moved['connectionId'], moved['id']))
        self.assertEqual(config.resolve(b['connectionId'], b['id']), old)
        config.remove_model(moved['connectionId'], moved['id'])
        self.assertNotIn('image', config.default_models())
        self.assertIn('video', config.default_models())

    def test_adding_to_saved_connection_reuses_key_and_rename_rejects_blank(self):
        a = self.add()
        config.save_model({'connectionId': a['connectionId'], 'kind': 'video', 'model': 'video-model',
                           'base_url': 'http://127.0.0.1:1/v1', 'apiKey': ''})
        self.assertEqual(len(config.connections()), 1)
        self.assertEqual(len(config.connections()[0]['models']), 2)
        with self.assertRaises(ValueError):
            config.rename_connection(a['connectionId'], '   ')
        config.remove(a['connectionId'])
        self.assertEqual(config.public_models(), [])

    async def test_cli_uses_the_same_names_and_defaults_without_generation(self):
        import argparse
        from xuloom.media.cli import configure, dispatch
        parser = argparse.ArgumentParser(); configure(parser)
        row = self.add()
        args = parser.parse_args(['rename', '--connection', row['connectionId'], '--name', 'CLI name', '--json'])
        await dispatch(args, lambda _: None)
        self.assertEqual(config.public_models()[0]['connectionName'], 'CLI name')
        args = parser.parse_args(['default', '--kind', 'image', '--connection', row['connectionId'], '--model', row['id'], '--json'])
        value = await dispatch(args, lambda _: None)
        self.assertEqual(value['defaults']['image']['connectionId'], row['connectionId'])
        args = parser.parse_args(['generate', '--kind', 'image', '--prompt', 'fixture'])
        self.assertEqual(args.kind, 'image'); self.assertIsNone(args.connection)
        await dispatch(parser.parse_args(['default', '--kind', 'image', '--clear']), lambda _: None)
        self.assertNotIn('image', config.default_models())


if __name__ == '__main__':
    unittest.main()
