"""Observed PDF pagination/status and Windows raw-shell failures, no remote model."""
import json
import os
import sys
import unittest
from unittest.mock import AsyncMock, patch

try:
    import pymupdf
except ImportError:
    pymupdf = None

from tests.test_model_adapters import AdapterFixture
from xuloom.models import ToolCall, model_response
from xuloom.tools.file_read_tool import FileReadTool


class PdfShellBoundaries(AdapterFixture):
    def pdf(self):
        if pymupdf is None: self.skipTest('needs the pdf extra')
        path=self.root/'work/paper.pdf'
        with pymupdf.open() as document:
            for page in range(1,4):
                document.new_page().insert_text((50,50),'\n'.join(f'P{page}_LINE{i}' for i in range(1,71)),fontsize=8)
            document.save(path)
        return path

    async def test_pdf_offset_limit_are_text_lines_not_pages(self):
        path=self.pdf()
        result=await FileReadTool().execute(str(path),offset=60,limit=2,pdf_mode='text')
        self.assertIsInstance(result,str)
        self.assertIn('60: P1_LINE59',result)
        self.assertIn('61: P1_LINE60',result)
        self.assertIn('next offset=62',result)
        self.assertNotIn('P1_LINE61',result)

    async def test_pdf_large_line_limit_stops_at_text_eof(self):
        result=await FileReadTool().execute(str(self.pdf()),limit=2000,pdf_mode='text')
        self.assertIn('P3_LINE70',str(result))
        self.assertIn('End of PDF text',str(result))
        self.assertNotIn('Error',str(result))

    async def test_pdf_negative_and_past_eof_text_offsets(self):
        path=self.pdf();tool=FileReadTool()
        last=await tool.execute(str(path),offset=-1,limit=1,pdf_mode='text')
        self.assertIn('P3_LINE70',str(last))
        beyond=await tool.execute(str(path),offset=9999,limit=1,pdf_mode='text')
        self.assertIn('End of PDF text',str(beyond))
        self.assertNotIn('Error',str(beyond))

    async def test_pdf_explicit_pages_remain_page_selection(self):
        result=await FileReadTool().execute(str(self.pdf()),pages='2',pdf_mode='text')
        self.assertIn('P2_LINE1',str(result))
        self.assertNotIn('P1_LINE1',str(result))
        self.assertNotIn('P3_LINE1',str(result))

    async def test_pdf_failure_is_a_structured_error_in_engine_and_saved_receipt(self):
        self.pdf()
        self.adapter.script=[model_response(tool_calls=[ToolCall('bad-page','file_read_tool',{'file_path':'paper.pdf','pages':'99'})]),model_response(text='Use a valid range.')]
        events=[]
        async with self.engine() as engine:
            engine.set_event_handler(events.append)
            async for event in engine.submit_message('Inspect the requested PDF.',sys_print_callback=lambda _:None):events.append(event)
            record=next(e for e in events if e['type']=='tool_result')
            self.assertTrue(record['is_error'])
            self.assertEqual(record['status'],'error')
            result=next(b for m in self.adapter.requests[1].messages for b in m.get('content',[]) if isinstance(b,dict) and b.get('tool_use_id')=='bad-page')
            self.assertTrue(result['is_error'])
            self.assertIn('pdf_read_error',result['content'])
            self.assertTrue(engine.recent_tool_activity[-1]['tool_result']['is_error'])
            session=engine.session_id
        async with self.engine() as restored:
            self.assertTrue(restored.load_session(session))
            self.assertTrue(restored.recent_tool_activity[-1]['tool_result']['is_error'])

    async def test_damaged_pdf_is_structured_error(self):
        path=self.root/'work/broken.pdf';path.write_bytes(b'not a PDF')
        result=await FileReadTool().execute(str(path))
        self.assertIsInstance(result,dict)
        self.assertTrue(result['is_error'])
        self.assertFalse(result['ok'])

    async def test_pdf_image_line_offsets_and_invalid_text_cursors_are_errors(self):
        path=self.pdf();tool=FileReadTool();tool.context={'model_input_modalities':['text','image']}
        for values in ({'pages':'1','pdf_mode':'image','offset':1},{'pdf_mode':'image','offset':1},{'offset':0},{'char_offset':0}):
            result=await tool.execute(str(path),**values)
            self.assertIsInstance(result,dict)
            self.assertTrue(result['is_error'],values)

    async def test_native_pdf_with_line_window_uses_text(self):
        path=self.pdf();tool=FileReadTool()
        tool.context={'model_provider':'anthropic','api_base_url':'https://api.anthropic.com','model_input_modalities':['text','document']}
        result=await tool.execute(str(path),offset=60,limit=2)
        self.assertIsInstance(result,str)
        self.assertIn('P1_LINE59',result)

    async def test_archived_text_character_page_uses_actual_bounded_cursor(self):
        (self.root/'work/extracted.txt').write_text('x'*9000,encoding='utf8')
        self.adapter.script=[model_response(tool_calls=[ToolCall('chars','file_read_tool',{'file_path':'extracted.txt','char_offset':0,'char_limit':6000})]),model_response(text='Use the returned cursor.')]
        async with self.engine() as engine: await engine.run('Read a bounded text page.',sys_print_callback=lambda _:None)
        result=next(b for m in self.adapter.requests[1].messages for b in m.get('content',[]) if isinstance(b,dict) and b.get('tool_use_id')=='chars')
        self.assertFalse(result.get('is_error'),result)
        self.assertIn('next_char_offset: 4000',result['content'])
        self.assertIn('chars_returned: 4000',result['content'])

    @unittest.skipUnless(os.name=='nt','Windows raw cmd boundary')
    async def test_windows_multiline_is_nonexecuted_error_without_any_spawn(self):
        program="\nfrom pathlib import Path\nPath('should-not-exist.txt').write_text('x')\n"
        self.adapter.script=[model_response(tool_calls=[ToolCall('raw','command_tool',{
            'command':f'"{sys.executable}" -c "{program}" > redirected.txt 2>&1'})]),model_response(text='Use argv for the script.')]
        async with self.engine() as engine:
            with patch('asyncio.create_subprocess_shell',new=AsyncMock(side_effect=AssertionError('Must reject before spawn'))) as spawn:
                await engine.run('Run this local fixture.',sys_print_callback=lambda _:None)
            self.assertEqual(spawn.call_count,0)
        result=next(b for m in self.adapter.requests[1].messages for b in m.get('content',[]) if isinstance(b,dict) and b.get('tool_use_id')=='raw')
        self.assertTrue(result['is_error'])
        receipt=json.loads(result['content'])
        self.assertFalse(receipt['executed'])
        self.assertEqual(receipt['error']['code'],'unsupported_multiline_shell')
        self.assertFalse((self.root/'work/should-not-exist.txt').exists())
        self.assertFalse((self.root/'work/redirected.txt').exists())

    async def test_multiline_python_via_argv_and_stdin_runs_once(self):
        program="from pathlib import Path\np=Path('once.txt')\np.write_text(p.read_text()+'x' if p.exists() else 'x')\n"
        self.adapter.script=[model_response(tool_calls=[ToolCall('stdin','command_tool',{'argv':[sys.executable,'-'],'stdin':program})]),model_response(text='Written once.')]
        async with self.engine() as engine:result=await engine.run('Run the local multiline script.',sys_print_callback=lambda _:None)
        self.assertTrue(result.ok)
        self.assertEqual((self.root/'work/once.txt').read_text(),'x')

    async def test_multiline_python_c_argument_remains_literal(self):
        program="from pathlib import Path\nPath('literal.txt').write_text('ARGV_OK')\n"
        self.adapter.script=[model_response(tool_calls=[ToolCall('argv','command_tool',{'argv':[sys.executable,'-c',program]})]),model_response(text='Done.')]
        async with self.engine() as engine: result=await engine.run('Run the literal argument.',sys_print_callback=lambda _:None)
        self.assertTrue(result.ok)
        self.assertEqual((self.root/'work/literal.txt').read_text(),'ARGV_OK')

    async def test_posix_native_shell_keeps_multiline_support(self):
        from xuloom.utils.shell import validate_native_shell
        with patch('xuloom.utils.shell.os.name','posix'):
            validate_native_shell("printf 'first\\n'\nprintf 'second\\n'")

    @unittest.skipUnless(os.name=='nt','Windows task manager boundary')
    async def test_background_manager_cannot_start_partial_multiline_command(self):
        from xuloom.utils.shell_tasks import ShellTaskManager
        manager=ShellTaskManager(str(self.root/'shell-logs'))
        with patch('asyncio.create_subprocess_shell',new=AsyncMock(side_effect=AssertionError('Must reject before spawn'))) as spawn:
            with self.assertRaisesRegex(ValueError,'line breaks'):
                await manager.start_task('echo first\necho second',cwd=str(self.root/'work'))
        self.assertEqual(spawn.call_count,0)
        self.assertEqual(manager.tasks,{})
        self.assertFalse((self.root/'shell-logs').exists())

    @unittest.skipUnless(os.name=='nt','Windows legacy shell boundary')
    async def test_legacy_foreground_and_background_do_not_bypass_guard(self):
        from xuloom.tools.bash_tool import BashTool
        tool=BashTool();manager=type('Manager',(),{'start_task':AsyncMock()})()
        tool.context={'session_cwd':str(self.root/'work'),'shell_task_manager':manager}
        for background in (False,True):
            with patch('asyncio.create_subprocess_shell',new=AsyncMock(side_effect=AssertionError('Must reject before spawn'))) as spawn:
                result=await tool.execute(command='echo first\necho second',run_in_background=background)
            self.assertTrue(result['is_error'])
            self.assertFalse(result['metadata']['executed'])
            self.assertEqual(spawn.call_count,0)
        manager.start_task.assert_not_called()
