"""Mode initiative must not become a mandatory planning protocol."""
import json
import unittest
from unittest.mock import AsyncMock, patch

from tests import test_tool_recovery as recovery
from xuloom.core.tool_catalog import visible
from xuloom.tools.web_tool import WebSearchTool


class CollaborationModesTests(unittest.IsolatedAsyncioTestCase):
    asyncSetUp = recovery.RecoveryTests.asyncSetUp
    asyncTearDown = recovery.RecoveryTests.asyncTearDown
    fixture = recovery.RecoveryTests.fixture

    async def test_ultra_first_request_can_search_and_work_without_a_plan(self):
        self.engine.set_collaboration_mode('ultra')
        self.engine.permission_manager.approval_policy.set_mode('full')
        self.fixture([('web_search_tool', '{"query":"fixture evidence"}'),
            ('record_tool', '{"value":"MAIN_WORK"}'), 'SYNTHESIS'])
        search = AsyncMock(return_value='LOCAL_EVIDENCE')
        with patch.object(WebSearchTool, 'execute', search):
            result = await self.engine._run_loop('Compare the evidence', sys_print_callback=lambda _: None)
        self.assertTrue(result.ok, result)
        search.assert_awaited_once()
        self.assertEqual(self.tool.calls, ['MAIN_WORK'])
        self.assertEqual(len(self.requests), 3)
        names = {t['function']['name'] for t in self.requests[0]['tools']}
        self.assertTrue({'spawn_agent', 'web_search_tool', 'file_read_tool', 'record_tool'} <= names)
        self.assertNotIn('ultra_prepare', names)
        self.assertNotIn('assessment', self.engine.tool_context['collaboration_run'])
        self.assertNotIn('parallel_tool_calls', self.requests[0])
        self.assertIn('LOCAL_EVIDENCE', json.dumps(self.requests[-1]['messages']))

    async def test_optional_prepare_can_be_discovered_without_blocking_other_tools(self):
        self.engine.set_collaboration_mode('ultra')
        search = self.engine.available_tools['tool_search_tool']
        result = await search.execute(query='ultra_prepare', activate=['ultra_prepare'])
        self.assertIn('ultra_prepare', result['content'])
        self.assertIn('ultra_prepare', visible(self.engine))
        self.assertIn('file_read_tool', visible(self.engine))
        self.assertNotIn('ultra_answer', visible(self.engine))

    async def test_each_mode_can_answer_simply_without_classification(self):
        self.engine.reasoning_profile = None
        self.engine.reasoning_effort = 'high'
        for mode in ('solo', 'auto', 'ultra'):
            with self.subTest(mode=mode):
                self.engine.set_collaboration_mode(mode)
                self.requests = []
                self.fixture(['Hello'])
                result = await self.engine._run_loop('Hello', sys_print_callback=lambda _: None)
                self.assertTrue(result.ok, result)
                self.assertEqual(len(self.requests), 1)
                self.assertEqual(self.requests[0]['reasoning_effort'], 'high')
                self.assertEqual(self.engine.subagent_registry, [])
                self.assertNotIn('assessment', self.engine.tool_context['collaboration_run'])

    async def test_solo_and_auto_can_search_without_changing_mode(self):
        self.engine.permission_manager.approval_policy.set_mode('full')
        for mode in ('solo', 'auto'):
            with self.subTest(mode=mode):
                self.engine.set_collaboration_mode(mode)
                self.requests = []
                self.fixture([('web_search_tool', '{"query":"fixture evidence"}'), 'CITED_RESULT'])
                search = AsyncMock(return_value='LOCAL_EVIDENCE')
                with patch.object(WebSearchTool, 'execute', search):
                    result = await self.engine._run_loop('Check evidence', sys_print_callback=lambda _: None)
                self.assertTrue(result.ok, result)
                search.assert_awaited_once()
                self.assertEqual(self.engine.collaboration_mode, mode)
                self.assertEqual(self.engine.subagent_registry, [])

    async def test_hidden_legacy_answer_cannot_be_activated_through_discovery(self):
        self.engine.set_collaboration_mode('ultra')
        result = await self.engine.available_tools['tool_search_tool'].execute(
            query='ultra_answer', activate=['ultra_answer'])
        self.assertEqual(result['metadata']['activated'], [])
        self.assertNotIn('ultra_answer', visible(self.engine))
