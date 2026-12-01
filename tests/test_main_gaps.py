"""main.py 补漏：聊天图片下载、行为指引门控、跨渠道话题边界、手动绑定、搜索忙碌态。"""
import asyncio
import base64
import io
import json
import unittest
import unittest.mock
from pathlib import Path
from types import SimpleNamespace

from astrbot_douyin_agent.bridge import BrowserError
from fakes import FakeReq, FakeTool, FakeToolbox
from harness import PEER, PluginFixture


def png_bytes(size=320):
    from PIL import Image
    buf=io.BytesIO()
    Image.new('RGB',(size,size),(200,60,60)).save(buf,format='PNG')
    data=buf.getvalue()
    assert len(data)>=512
    return data


class _FakeProc:
    def __init__(self,out):
        self._out=out;self.returncode=None
        self.killed=False
    async def communicate(self):
        self.returncode=0
        return self._out,b''
    def kill(self):self.killed=True
    async def wait(self):return 0


class ChatImageTests(PluginFixture):
    async def test_data_url_image_is_decoded_locally(self):
        plugin=await self.start_plugin()
        data=png_bytes()
        url='data:image/png;base64,'+base64.b64encode(data).decode('ascii')
        result=await plugin._download_chat_image(url)
        self.assertTrue(result)
        target=Path(result)
        self.assertEqual(target.suffix,'.png')
        self.assertEqual(target.stat().st_size,len(data))

    async def test_data_url_rejects_tiny_and_corrupt_payloads(self):
        plugin=await self.start_plugin()
        tiny=base64.b64encode(b'\x89PNG\r\n\x1a\n'+b'\x00'*10).decode()
        self.assertIsNone(await plugin._download_chat_image('data:image/png;base64,'+tiny))
        self.assertIsNone(await plugin._download_chat_image('data:image/png;base64,!!!!不是base64!!!!'))

    async def test_http_failure_falls_back_to_vm_ssh(self):
        plugin=await self.start_plugin()
        data=png_bytes(400)
        with unittest.mock.patch.dict('sys.modules',{'httpx':None}), \
             unittest.mock.patch('asyncio.create_subprocess_exec',
                                 unittest.mock.AsyncMock(return_value=_FakeProc(base64.b64encode(data)))):
            result=await plugin._download_chat_image('http://127.0.0.1:1/x.png')
        self.assertTrue(result)
        self.assertEqual(Path(result).stat().st_size,len(data))

    async def test_all_layers_failing_returns_none(self):
        plugin=await self.start_plugin()
        garbage=b'not-base64!!'
        with unittest.mock.patch.dict('sys.modules',{'httpx':None}), \
             unittest.mock.patch('asyncio.create_subprocess_exec',
                                 unittest.mock.AsyncMock(return_value=_FakeProc(garbage))):
            result=await plugin._download_chat_image('http://127.0.0.1:1/x.png')
        self.assertIsNone(result)


class _FakeQQEvent:
    unified_msg_origin='napcat:FriendMessage:9001'
    message_obj=SimpleNamespace(raw_message={'platform':'aiocqhttp'})
    def get_extra(self,key,default=None):return default


class HookTests(PluginFixture):
    def _toolbox(self,*names):
        return FakeToolbox([FakeTool(n) for n in names])

    async def test_activity_guide_adds_tools_and_hides_closed_switches(self):
        plugin=await self.start_plugin({'autonomy_enabled':True})
        plugin.binding={'peer':dict(PEER),'bound_at':1.0}
        event=self.douyin_event(plugin)
        req=FakeReq(func_tool=self._toolbox())
        await plugin.douyin_activity_guide(event,req)
        names={t.name for t in req.func_tool.func_list}
        self.assertIn('douyin_watch_recommended',names)
        self.assertIn('douyin_search_watch',names)
        self.assertNotIn('douyin_comment_watched',names)  # 评论开关默认关
        self.assertNotIn('douyin_like_watched',names)     # 点赞开关默认关

    async def test_activity_guide_removes_all_tools_when_autonomy_off(self):
        plugin=await self.start_plugin()
        event=self.douyin_event(plugin)
        req=FakeReq(func_tool=self._toolbox('douyin_watch_recommended','douyin_like_watched'))
        await plugin.douyin_activity_guide(event,req)
        self.assertEqual(req.func_tool.func_list,[])

    async def test_crossguard_marks_boundary_for_linked_qq_rounds(self):
        # 曾是缺陷（CROSSGUARD_FIX1 修复，2026-11-30 老板授权）：.mark_as_temp() 误写在
        # 字符串上，AttributeError 被 except 吞掉，边界说明从未注入。现断言已真实追加。
        plugin=await self.start_plugin()
        plugin.config['conversation_links']=[
            {'source_session':'mimi-douyin:FriendMessage:peer-甲','target_session':'napcat:FriendMessage:9001',
             'bidirectional':True,'share_memory':True}]
        req=FakeReq()
        await plugin.linked_conversation_context(_FakeQQEvent(),req)
        text=''.join(getattr(p,'text','') for p in req.extra_user_content_parts)
        self.assertIn('其它渠道',text)

    async def test_agent_finished_survives_qq_diagnostic_failure(self):
        plugin=await self.start_plugin()
        await plugin.agent_finished(object(),None,None)  # 不抛错即可

    async def test_agent_finished_send_oper_completes_job(self):
        plugin=await self.start_plugin()
        event=self.douyin_event(plugin)
        event._has_send_oper=True
        await plugin.agent_finished(event,SimpleNamespace(),SimpleNamespace(role='ok'))
        self.assertEqual(event.done.result(),'sent')


class AutoReopenTests(PluginFixture):
    """REOPENFIX_V1：浏览器单独重启后接线员仍存活、巡检不再自动重开的缺陷（长卿案例实测）。"""
    MESSAGE='请先打开浏览器，并登录机器人的抖音账号。'

    async def test_reopens_after_browser_restart_with_cooldown(self):
        plugin=await self.start_plugin()
        plugin.browser.update(status={'open':False,'logged_in':False,'state':'browser_closed'})
        self.assertTrue(await plugin._maybe_reopen_browser(self.MESSAGE))
        self.assertTrue(plugin.browser.payloads('open'))
        # 同类报错在冷却期内不重复重开
        self.assertFalse(await plugin._maybe_reopen_browser(self.MESSAGE))
        self.assertEqual(len(plugin.browser.payloads('open')),1)
        plugin._last_browser_reopen=0.0
        self.assertTrue(await plugin._maybe_reopen_browser(self.MESSAGE))
        self.assertEqual(len(plugin.browser.payloads('open')),2)

    async def test_skips_when_page_still_alive(self):
        plugin=await self.start_plugin()
        plugin.browser.update(status={'open':True,'logged_in':True,'state':'waiting_for_conversation'})
        message='抖音浏览器连接已关闭，请重试读取或重新绑定；未自动重发消息。'
        self.assertFalse(await plugin._maybe_reopen_browser(message))
        self.assertEqual(plugin.browser.payloads('open'),[])

    async def test_ignores_unrelated_errors(self):
        plugin=await self.start_plugin()
        self.assertFalse(await plugin._maybe_reopen_browser('当前私信对象不在白名单中，不调用模型或发送回复。'))
        self.assertEqual(plugin.browser.journal,[])

    async def test_status_failure_counts_as_disconnected(self):
        plugin=await self.start_plugin()
        plugin.browser.update(fail={'status':'抖音浏览器连接已关闭'})
        self.assertTrue(await plugin._maybe_reopen_browser(self.MESSAGE))
        self.assertTrue(plugin.browser.payloads('open'))


class ToolBindTests(PluginFixture):
    async def test_search_watch_reports_busy_while_previous_round_running(self):
        plugin=await self.start_plugin()
        sleeper=asyncio.create_task(asyncio.sleep(30))
        plugin._search_task=sleeper
        try:
            out=json.loads(await plugin.douyin_search_watch(self.douyin_event(plugin),'猫'))
            self.assertEqual(out['state'],'busy')
        finally:
            sleeper.cancel()

    async def test_admin_control_reports_unknown_action(self):
        plugin=await self.start_plugin()
        event=SimpleNamespace(get_platform_name=lambda:'aiocqhttp',is_admin=lambda:True)
        text=await plugin._douyin_admin_control(event,'不存在的操作')
        self.assertIn('可用操作',text)

    async def test_manual_bind_works_without_browser(self):
        plugin=await self.start_plugin({'manual_bind_enabled':True,'manual_peer_key':'peer-manual',
                                        'manual_peer_name':'手动对象'})
        result=await plugin.control('bind')
        self.assertTrue(result['bound'])
        self.assertTrue(result['manual'])
        self.assertEqual(plugin.binding['peer']['key'],'peer-manual')
        self.assertIn('peer-manual',plugin.config['private_whitelist'])
        self.assertEqual(plugin.state,'bound_paused')

    async def test_manual_group_bind_requires_group_switch(self):
        plugin=await self.start_plugin({'manual_bind_enabled':True,'manual_peer_key':'group-9',
                                        'manual_peer_group':True,'group_chat_enabled':False})
        with self.assertRaisesRegex(BrowserError,'群聊接入'):
            await plugin.control('bind')


if __name__=='__main__':
    unittest.main()
