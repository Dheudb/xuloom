import unittest
from unittest.mock import patch
import httpx
from xuloom.tools.search_services import execute
from xuloom.tools.web_tool import WebFetchTool

ZH = "系统监测到您的网络环境存在异常，为保证您的正常访问，请点击下方验证按钮进行验证。开始验证 登录知乎"
CF = "## Performing security verification\nThis website uses a security service to protect against malicious bots. This page is displayed while the website verifies you are not a bot."


class WebAccessTests(unittest.IsolatedAsyncioTestCase):
    async def service(self, body, url=None):
        settings = {'provider':'jina','api_key':'fixture','base_url':'https://search.invalid','reader_url':'https://reader.invalid','network_mode':'direct'}
        with patch('xuloom.core.network.model_http_client', side_effect=lambda **kw: httpx.AsyncClient(transport=httpx.MockTransport(lambda r: httpx.Response(200,json=body)))):
            return await execute(settings,'topic',5,url=url)

    async def test_jina_challenge_is_not_a_successful_page_or_source(self):
        for title, text in [('安全验证 - 知乎', ZH), ('Just a moment...', CF)]:
            result = await self.service({'data':{'title':title,'content':text}},url='https://example.org/paper')
            self.assertFalse(result['ok'])
            self.assertEqual(result['metadata']['code'],'access_restricted')
            self.assertFalse(result['metadata']['page_read'])
            self.assertFalse(result['metadata'].get('sources'))
            self.assertNotIn(text,result['content'])

    async def test_mixed_search_retains_valid_results_and_labels_blocked_entries(self):
        result = await self.service({'data':[{'title':'Just a moment...','url':'https://blocked.org','content':CF},
            {'title':'Research paper','url':'https://example.org/paper','content':'Actual scientific evidence'}]})
        self.assertTrue(result['ok'])
        self.assertEqual(result['metadata']['result_count'],1)
        self.assertEqual(result['metadata']['restricted_count'],1)
        self.assertNotIn('https://blocked.org',[s['url'] for s in result['metadata']['sources']])
        self.assertNotIn('protect against malicious bots',result['content'])
        self.assertIn('access restricted',result['content'])

    async def test_only_challenges_are_reported_as_unusable_results(self):
        result = await self.service({'data':[{'title':'Just a moment...','url':'https://blocked.org','content':CF}]})
        self.assertFalse(result['ok'])
        self.assertEqual(result['metadata']['code'],'access_restricted')
        self.assertEqual(result['metadata']['result_count'],0)

    async def test_search_snippet_survives_when_only_fetched_body_is_blocked(self):
        result = await self.service({'data':[{'title':'A real paper','url':'https://example.org/paper',
            'description':'An abstract about multi-agent research.','content':CF}]})
        self.assertTrue(result['ok'])
        self.assertIn('An abstract about multi-agent research.',result['content'])
        self.assertEqual(result['metadata']['restricted_content_count'],1)
        self.assertNotIn('protect against malicious bots',result['content'])

    async def test_static_fetch_detects_same_challenge(self):
        tool=WebFetchTool();tool.context={}
        html=('<title>Just a moment...</title><main>'+CF+'</main>').encode()
        with patch('xuloom.tools.search_services.resolve',return_value=None), patch('xuloom.tools.web_tool.fetch_page',return_value=(html,'text/html','https://example.org','utf-8')):
            result=await tool.execute('https://example.org')
        self.assertFalse(result['ok'])
        self.assertEqual(result['metadata']['code'],'access_restricted')

    async def test_article_about_verification_is_not_filtered(self):
        text=('This research paper studies CAPTCHA and browser security verification. We compare accessibility and accuracy. '*100)
        result=await self.service({'data':{'title':'Evaluating CAPTCHA systems','content':text}},url='https://example.org/paper')
        self.assertTrue(result['ok'])
        self.assertEqual(result['content'],text)

    async def test_short_normal_page_is_not_a_challenge(self):
        result=await self.service({'data':{'title':'Example Domain','content':'This domain is for use in documentation examples.'}},url='https://example.org')
        self.assertTrue(result['ok'])

    async def test_short_article_quoting_a_verification_prompt_is_not_blocked(self):
        result=await self.service({'data':{'title':'CAPTCHA accessibility guide','content':"This tutorial explains the 'verify you are human' prompt and discusses accessibility."}},url='https://example.org/tutorial')
        self.assertTrue(result['ok'])
