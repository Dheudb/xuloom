"""Synthetic reproductions of edit ambiguity and Windows encoding recovery."""
import sys

from tests.test_model_adapters import AdapterFixture
from xuloom.models import ToolCall, model_response
from xuloom.tools.file_edit_tool import FileEditTool


BLOCK = '# 4. Record values\n' + ''.join(f'    record_{i} = {i}\n' for i in range(1, 10))
OLD = BLOCK.replace('# 4.', '# 3.').rstrip('\n')
NEW = BLOCK.replace('record_9 = 9', 'record_9 = 10').rstrip('\n')


class EditEncodingRecoveryTests(AdapterFixture):
    async def test_one_aligned_target_is_not_many_overlapping_candidates(self):
        match = FileEditTool()._find_fuzzy_line_match('before = 0\n\n'+BLOCK+'\nafter = 1\n', OLD)
        self.assertIsNotNone(match)
        self.assertFalse(match['ambiguous'], match)
        self.assertEqual(match['candidate_count'], 1)
        self.assertEqual(match['matched_text'], BLOCK.rstrip('\n'))

    async def test_distinct_and_overlapping_real_targets_still_refuse(self):
        for content in [BLOCK+'separate = 0\n'+BLOCK,
                        'call(value)\ncall(value)\ncall(value)\n']:
            target = OLD if 'Record' in content else 'call( value )\ncall( value )'
            with self.subTest(content=content):
                match = FileEditTool()._find_fuzzy_line_match(content, target)
                self.assertTrue(match and match['ambiguous'], match)

    async def test_fuzzy_edit_preserves_following_newline_and_only_changes_target(self):
        async with self.engine() as engine:
            path = self.root/'work/edit.py'; path.write_text('before = 0\n'+BLOCK+'after = 1\n', encoding='utf8')
            reader = engine.available_tools['file_read_tool']; editor = engine.available_tools['file_edit_tool']
            await reader.execute(str(path))
            result = await editor.execute(str(path), OLD, NEW)
            self.assertTrue(result['ok'], result)
            self.assertEqual(path.read_text(encoding='utf8'), 'before = 0\n'+NEW+'\nafter = 1\n')

    async def test_actual_crlf_is_normalized_without_rewriting_literal_escapes(self):
        async with self.engine() as engine:
            path = self.root/'work/literal.py';path.write_text('before = 0\npattern = "\\r\\n"\nend = 2\n',encoding='utf8')
            await engine.available_tools['file_read_tool'].execute(str(path))
            result = await engine.available_tools['file_edit_tool'].execute(str(path),
                'pattern = "\\r\\n"\r\nend = 2', 'pattern = "\\r\\n"\r\nend = 3')
            self.assertTrue(result['ok'], result)
            self.assertEqual(result['metadata']['match_strategy'], 'line_ending_normalized')
            self.assertEqual(path.read_text(encoding='utf8'), 'before = 0\npattern = "\\r\\n"\nend = 3\n')

    async def test_whitespace_only_mismatch_never_becomes_an_empty_replacement_span(self):
        async with self.engine() as engine:
            path=self.root/'work/whitespace.py';original='before = 0\n\nafter = 1\n';path.write_text(original,encoding='utf8')
            await engine.available_tools['file_read_tool'].execute(str(path))
            result=await engine.available_tools['file_edit_tool'].execute(str(path),'   ','# unexpected')
            self.assertFalse(result['ok'],result)
            self.assertEqual(path.read_text(encoding='utf8'),original)

    async def test_explicit_legacy_encoding_reads_current_bytes_and_keeps_paging(self):
        async with self.engine() as engine:
            path=self.root/'work/legacy.txt';data='第一行\r\n第二行\r\n第三行\r\n'.encode('gbk');path.write_bytes(data)
            reader=engine.available_tools['file_read_tool']
            self.assertIn('2: 第二行', await reader.execute(str(path),offset=2,limit=1,encoding='gbk'))
            self.assertIn('3: 第三行', await reader.execute(str(path),offset=-1,limit=1,encoding='gbk'))
            self.assertEqual(path.read_bytes(),data)

    async def test_different_decodings_do_not_reuse_a_previous_range(self):
        async with self.engine() as engine:
            path=self.root/'work/ambiguous.txt';path.write_bytes('你好'.encode('gbk'))
            reader=engine.available_tools['file_read_tool']
            self.assertIn('你好',await reader.execute(str(path),encoding='gbk'))
            other=await reader.execute(str(path),encoding='latin-1')
            self.assertIn(path.read_bytes().decode('latin-1'),other)
            self.assertNotIn('Skipping duplicate',other)
            self.assertIn('Skipping duplicate',await reader.execute(str(path),encoding='latin-1'))

    async def test_character_pages_use_the_explicit_codec(self):
        async with self.engine() as engine:
            path=self.root/'work/chars.txt';path.write_bytes('前缀甲乙丙丁'.encode('gbk'))
            result=await engine.available_tools['file_read_tool'].execute(str(path),char_offset=2,char_limit=2,encoding='gbk')
            self.assertTrue(result['ok'],result)
            self.assertEqual(result['content'],'甲乙')
            self.assertEqual(result['metadata']['next_char_offset'],4)

    async def test_decode_failure_is_explicit_and_does_not_authorize_overwrite(self):
        async with self.engine() as engine:
            path=self.root/'work/invalid.py';path.write_bytes(b'# damaged \xe2\x80?\nvalue=1\n')
            reader=engine.available_tools['file_read_tool'];writer=engine.available_tools['file_write_tool']
            failed=await reader.execute(str(path))
            self.assertIsInstance(failed,dict)
            self.assertFalse(failed['ok'])
            self.assertEqual(failed['metadata']['code'],'text_decode_error')
            self.assertNotIn('binary or unrecognized',failed['content'])
            self.assertFalse((await writer.execute(str(path),'replacement'))['ok'])
            self.assertEqual(path.read_bytes(),b'# damaged \xe2\x80?\nvalue=1\n')

    async def test_production_recovery_retains_version_guard_and_original_bytes(self):
        path=self.root/'work/recover.py';path.write_text('# initial\nvalue=1\n',encoding='utf8')
        damaged=b'# damaged \xe2\x80?\nvalue=1\n';replacement='# explicit UTF-8 rewrite\nvalue=2\n'
        self.adapter.script=[model_response(tool_calls=[ToolCall('read-initial','file_read_tool',{'file_path':str(path)})]),
            model_response(tool_calls=[ToolCall('foreign-write','command_tool',{'argv':[sys.executable,'-c',
                'from pathlib import Path;Path("recover.py").write_bytes('+repr(damaged)+')']})]),
            model_response(tool_calls=[ToolCall('stale-write','file_write_tool',{'file_path':str(path),'content':replacement})]),
            model_response(tool_calls=[ToolCall('read-invalid','file_read_tool',{'file_path':str(path)})]),
            model_response(tool_calls=[ToolCall('read-explicit','file_read_tool',{'file_path':str(path),'encoding':'gbk'})]),
            model_response(tool_calls=[ToolCall('rewrite','file_write_tool',{'file_path':str(path),'content':replacement})]),
            model_response(text='Existing bytes inspected, then rewritten explicitly.'),
            model_response(tool_calls=[ToolCall('verify-rewrite','Read',{'file_path':str(path)})]),
            model_response(text='Verified UTF-8 after recovery.')]
        async with self.engine() as engine:
            result=await engine.run('Recover the isolated encoding fixture.',sys_print_callback=lambda _:None)
            self.assertTrue(result.ok,result.to_dict())
            self.assertEqual(path.read_text(encoding='utf8'),replacement)
            results={b['tool_use_id']:b for request in self.adapter.requests for m in request.messages for b in m.get('content',[])
                     if isinstance(b,dict) and b.get('type')=='tool_result'}
            self.assertTrue(results['stale-write']['is_error'])
            self.assertTrue(results['read-invalid']['is_error'])
            self.assertFalse(results['read-explicit'].get('is_error'))
            self.assertFalse(results['rewrite'].get('is_error'))
            self.assertIn('Delivery check', str(self.adapter.requests[7].messages))
            self.assertFalse(results['verify-rewrite'].get('is_error'))
            self.assertIn('value=2',str(results['verify-rewrite']['content']))
            self.assertEqual(sum(r['tool_use_id']=='rewrite' for r in engine.recent_tool_activity),1)
            originals=list((self.root/'data').rglob('before.bin'))
            self.assertTrue(any(p.read_bytes()==damaged for p in originals))
        self.assertEqual(len(self.adapter.requests),9)
