"""End-to-end over the real plugin: lifecycle, receive/reply pipeline, LLM hooks,
native tools, proactive send and admin commands (browser boundary scripted)."""
import asyncio
import unittest
import unittest.mock
from pathlib import Path
from types import SimpleNamespace

from astrbot.core.message.components import Plain
from astrbot.core.message.message_event_result import MessageChain

from fakes import FakeProvider
from harness import PEER, PluginFixture, run_agent_round, snapshot_of

URL='https://www.douyin.com/video/7300000000000000031'


def reply_chain(text):return MessageChain(chain=[Plain(text)])
def qq_admin():
    return SimpleNamespace(get_platform_name=lambda:'aiocqhttp',is_admin=lambda:True)


class LifecycleTests(PluginFixture):
    DIAG_OK={'browser_ready':True,'dependencies':[],'remote_cdp':False}

    async def test_initialize_registers_platform_and_routes(self):
        plugin=await self.start_plugin()
        self.assertIn(plugin.platform,self.context.platform_manager.platform_insts)
        self.assertEqual(len(self.context.registered_web_apis),18)
        self.assertEqual(plugin.status()['state'],'not_bound')

    async def test_open_bind_start_pause_lifecycle(self):
        plugin=await self.start_plugin(config={'private_whitelist':[]})
        with unittest.mock.patch.object(plugin.runtime,'diagnose',
                                        unittest.mock.AsyncMock(return_value=dict(self.DIAG_OK))):
            await plugin.control('open')
        self.assertEqual(plugin.state,'ready')
        bound=await plugin.control('bind')
        self.assertTrue(bound['bound'])
        self.assertEqual(plugin.binding['peer']['key'],PEER['key'])
        self.assertIn(PEER['key'],plugin.config['private_whitelist'])
        self.assertTrue(plugin.config.saved,'绑定后白名单应落盘')
        started=await plugin.control('start')
        self.assertEqual(started['state'],'listening')
        self.assertTrue(plugin.config.get('auto_reply_enabled'))
        paused=await plugin.control('pause')
        self.assertEqual(paused['state'],'paused')
        self.assertFalse(plugin.config.get('auto_reply_enabled'))

    async def test_open_refused_when_dependencies_missing(self):
        plugin=await self.start_plugin()
        diag={'browser_ready':False,
              'dependencies':[{'id':'playwright','name':'Playwright','ready':False}],'remote_cdp':False}
        with unittest.mock.patch.object(plugin.runtime,'diagnose',unittest.mock.AsyncMock(return_value=diag)):
            from astrbot_douyin_agent.bridge import BrowserError
            with self.assertRaisesRegex(BrowserError,'浏览器依赖未就绪'):
                await plugin.control('open')

    async def test_bind_requires_verified_direction(self):
        plugin=await self.start_plugin()
        plugin.browser.update(snapshot=snapshot_of(direction=False))
        with unittest.mock.patch.object(plugin.runtime,'diagnose',
                                        unittest.mock.AsyncMock(return_value=dict(self.DIAG_OK))):
            await plugin.control('open')
        from astrbot_douyin_agent.bridge import BrowserError
        with self.assertRaisesRegex(BrowserError,'收发方向'):
            await plugin.control('bind')


class ReceiveReplyTests(PluginFixture):
    async def _bound_listening(self,**config):
        plugin=await self.start_plugin(**({'config':config} if config else {}))
        plugin.binding={'peer':dict(PEER),'bound_at':1.0}
        plugin.state='listening'
        plugin.config['auto_reply_enabled']=True
        # 绑定时以历史消息完成基线（产品按防重放设计：无重叠的快照只重建基线不投递）
        self.baseline={'key':'m-old','kind':'text','text':'早','sender':'peer','native_id':'n-0'}
        plugin.ledger.observe(PEER['key'],[self.baseline],prime=True)
        plugin.inbox.discard()
        return plugin

    async def _roundtrip(self,plugin,items,reply_text):
        plugin.browser.update(snapshot=snapshot_of(items=items))
        task=asyncio.create_task(plugin._receive_once())
        event=await asyncio.wait_for(plugin.context.event_queue.get(),5)
        req=await run_agent_round(plugin,event)
        await event.send(reply_chain(reply_text))
        await plugin.reply_finished(event)
        await asyncio.wait_for(task,15)
        return event,req

    async def test_text_message_roundtrip(self):
        plugin=await self._bound_listening(merge_seconds=0)
        item={'key':'m-new','kind':'text','text':'你好呀','sender':'peer','native_id':'n-1'}
        event,req=await self._roundtrip(plugin,[dict(self.baseline),item],'收到啦')
        self.assertEqual(event.message_str,'你好呀')
        texts=''.join(getattr(p,'text','') for p in req.extra_user_content_parts)
        self.assertIn('抖音会话信息',texts)
        self.assertIn('douyin_watch_recommended',texts)
        self.assertEqual(plugin.ledger.db.execute('SELECT state FROM jobs').fetchone()[0],'sent')
        self.assertIn('收到啦',plugin.browser.payloads('send#')[-1])

    async def test_llm_error_fails_the_job(self):
        plugin=await self._bound_listening(merge_seconds=0)
        item={'key':'m-2','kind':'text','text':'在吗','sender':'peer','native_id':'n-2'}
        plugin.browser.update(snapshot=snapshot_of(items=[dict(self.baseline),item]))
        task=asyncio.create_task(plugin._receive_once())
        event=await asyncio.wait_for(plugin.context.event_queue.get(),5)
        await plugin.agent_finished(event,SimpleNamespace(),SimpleNamespace(role='err'))
        await asyncio.wait_for(task,15)
        self.assertEqual(plugin.ledger.db.execute('SELECT state FROM jobs').fetchone()[0],'failed')

    async def test_conversation_switch_blocked_by_whitelist(self):
        plugin=await self._bound_listening()
        plugin.config['private_whitelist']=['someone-else']
        plugin.browser.update(snapshot=snapshot_of(items=[
            dict(self.baseline),
            {'key':'m-3','kind':'text','text':'又来了','sender':'peer','native_id':'n-3'}]))
        from astrbot_douyin_agent.bridge import BrowserError
        with self.assertRaisesRegex(BrowserError,'白名单'):
            await plugin._receive_once()


class CommandTests(PluginFixture):
    async def test_admin_commands_reject_non_admin(self):
        plugin=await self.start_plugin()
        fake=SimpleNamespace(get_platform_name=lambda:'douyin_dm',is_admin=lambda:False)
        self.assertEqual(await plugin._douyin_admin_control(fake,'status'),'仅管理员 QQ 私聊可配置抖音接入。')

    async def test_admin_commands_run_control_for_qq_admin(self):
        plugin=await self.start_plugin()
        out=await plugin._douyin_admin_control(qq_admin(),'status')
        self.assertIn('not_bound',out)

    async def test_command_handlers_delegate(self):
        plugin=await self.start_plugin()
        fake=SimpleNamespace(get_platform_name=lambda:'aiocqhttp',is_admin=lambda:True,
                             plain_result=lambda text:MessageChain(chain=[Plain(text)]))
        results=[chunk async for chunk in plugin.douyin_status(fake)]
        self.assertEqual(len(results),1)
        self.assertIn('not_bound',results[0].chain[0].text)


class ProactiveSendTests(PluginFixture):
    async def test_proactive_send_paths(self):
        plugin=await self.start_plugin()
        plugin.config['enabled']=False
        self.assertEqual((await plugin.proactive_send_text('','x')),
                         {'state':'skipped','reason':'插件未启用。'})
        plugin.config['enabled']=True
        plugin.config['auto_reply_enabled']=True
        plugin.browser.update(snapshot={})  # 未绑定：没有可用会话对象
        self.assertEqual((await plugin.proactive_send_text('','x'))['state'],'skipped')
        plugin.binding={'peer':dict(PEER),'bound_at':1.0}
        plugin.browser.update(snapshot=snapshot_of())
        receipt=await plugin.proactive_send_text('','主动消息测试')
        self.assertEqual(receipt.get('state'),'sent')
        self.assertIn('主动消息测试',plugin.browser.payloads('send#')[-1])
        plugin.browser.update(send_receipt={'state':'unknown','receipt':'no_echo'})
        receipt=await plugin.proactive_send_text('','第二条')
        self.assertEqual(receipt.get('state'),'unknown')


class ProbeControlTests(PluginFixture):
    def _video_item(self,plugin):
        from PIL import Image
        import uuid as _uuid
        media=Path(plugin.media_dir);media.mkdir(parents=True,exist_ok=True)
        target=media/('probe-%s.jpg'%_uuid.uuid4().hex)
        Image.new('RGB',(32,32),(90,90,200)).save(target,format='JPEG')
        item={'key':'v-1','kind':'video','sender':'peer','native_id':'v-1','links':[URL]}
        return item,target

    async def _bound(self):
        plugin=await self.start_plugin()
        plugin.binding={'peer':dict(PEER),'bound_at':1.0}
        plugin.browser.update(snapshot=snapshot_of())
        return plugin

    async def test_probe_video_downloads_shares_request(self):
        plugin=await self._bound()
        item,target=self._video_item(plugin)
        plugin.browser.update(snapshot=snapshot_of(items=[item]),
                              download=[{'state':'watched','post_id':'7309','source':URL,'kind':'images',
                                        'images':[{'path':str(target)}],'duration':None}])
        result=await plugin.control('probe_video')
        self.assertEqual(result['state'],'watched')
        args=plugin.browser.payloads('download')[-1]
        self.assertEqual(args['peer_key'],PEER['key'])

    async def test_probe_transcript_reads_real_content(self):
        plugin=await self._bound()
        item,target=self._video_item(plugin)
        plugin.context.providers['vl-provider']=FakeProvider()
        plugin.browser.update(snapshot=snapshot_of(items=[item]),
                              download=[{'state':'watched','post_id':'7309','source':URL,'kind':'images',
                                        'images':[{'path':str(target)}],'duration':None}])
        plugin.context.llm_script=[{'summary':'探针转述成功','key_facts':[],'audio':'','onscreen_text':'','meaning':'','uncertain':[]}]
        result=await plugin.control('probe_transcript')
        self.assertEqual(result['state'],'read')
        self.assertEqual(result['transcript']['summary'],'探针转述成功')

    async def test_probe_transcript_reports_failure_frames(self):
        plugin=await self._bound()
        item,target=self._video_item(plugin)
        plugin.context.providers['vl-provider']=FakeProvider()
        plugin.browser.update(snapshot=snapshot_of(items=[item]),
                              download=[{'state':'watched','post_id':'7309','source':URL,'kind':'images',
                                        'images':[{'path':str(target)}],'duration':None}])
        plugin.context.llm_script=[RuntimeError('x'),RuntimeError('x')]
        result=await plugin.control('probe_transcript')
        self.assertEqual(result['state'],'failed')
        self.assertTrue(result['errors'])

    async def test_probe_feed_requires_idle_lock(self):
        plugin=await self._bound()
        async with plugin.job_lock:
            from astrbot_douyin_agent.bridge import BrowserError
            with self.assertRaisesRegex(BrowserError,'请等'):
                await plugin.control('probe_feed')

    async def test_memory_status_reports_linked_checks(self):
        from fakes import FakeLivingMemory,install_fake_livingmemory
        fake=install_fake_livingmemory(FakeLivingMemory(search_results=[
            SimpleNamespace(doc_id='doc-1',metadata={'memory_origin':'douyin_video_watch'})]))
        plugin=await self._bound()
        self.context.stars['astrbot_plugin_livingmemory']=fake.star
        plugin.config['defer_video_memory_indexing']=False
        result=await plugin.control('memory_status')
        self.assertEqual(result['linked_sessions'],['napcat:FriendMessage:900'])
        self.assertEqual(len(result['checks']),1)
        self.assertEqual(result['checks'][0]['recalled_video_memory_ids'],['doc-1'])
        self.assertGreaterEqual(result['checks'][0]['other_channel_context_chars'],0)

    async def test_agent_finished_on_qq_events_is_diagnostic_only(self):
        plugin=await self._bound()
        fake=SimpleNamespace(uno='napcat:FriendMessage:1',is_stopped=lambda:False,
                             get_extra=lambda *a,**k:None)
        await plugin.agent_finished(fake,SimpleNamespace(),SimpleNamespace(role='ok'))

    async def test_attach_native_video_requires_gemini(self):
        plugin=await self._bound()
        event=self.douyin_event(plugin,video_paths=['E:/outside.mp4'])
        self.context.providers['chat-provider']=FakeProvider(model='qwen-max')
        plugin.config['provider_id']='chat-provider'
        from astrbot_douyin_agent.bridge import BrowserError
        with self.assertRaisesRegex(BrowserError,'Gemini'):
            await plugin.attach_native_video(event,SimpleNamespace(messages=[]))
        gemini=FakeProvider(model='gemini-2.5-flash')
        self.context.providers['chat-provider']=gemini
        plugin.config['provider_id']='chat-provider'
        media=Path(plugin.media_dir);media.mkdir(parents=True,exist_ok=True)
        inside=media/'inside.mp4';inside.write_bytes(b'\x00'*64)
        event=self.douyin_event(plugin,video_paths=[str(inside)])
        ctx=SimpleNamespace(messages=[])
        await plugin.attach_native_video(event,ctx)
        self.assertTrue(event.get_extra('douyin_video_attached'))
        self.assertTrue(any(getattr(m,'role','')=='user' for m in ctx.messages))


class GroupFlowTests(PluginFixture):
    def _group_peer(self):
        return {**PEER,'key':'group-1','conversation_type':'group','name':'测试群'}

    def _group_items(self):
        return [{'key':'g-old','kind':'text','text':'早','sender':'peer','sender_id':'u1','native_id':'g-0'},
                {'key':'g-new','kind':'text','text':'@机器人 大家看这个','sender':'peer','sender_id':'u2','native_id':'g-1'}]

    async def _group_bound(self,**config):
        plugin=await self.start_plugin(**({'config':config} if config else {}))
        plugin.binding={'peer':self._group_peer(),'bound_at':1.0}
        plugin.config['auto_reply_enabled']=True
        plugin.config['group_mention_names']=['机器人']
        # 防重放：基线需与快照有重叠（先记下旧消息）才会投递新消息
        plugin.ledger.observe('group-1',[self._group_items()[0]],prime=True)
        plugin.inbox.discard()
        return plugin

    async def test_group_mention_triggers_reply(self):
        plugin=await self._group_bound(group_whitelist=['group-1'])
        peer=self._group_peer()
        plugin.browser.update(snapshot=snapshot_of(peer=peer,items=self._group_items()))
        task=asyncio.create_task(plugin._receive_once())
        event=await asyncio.wait_for(plugin.context.event_queue.get(),5)
        req=await run_agent_round(plugin,event)
        await event.send(reply_chain('群聊回复'))
        await plugin.reply_finished(event)
        await asyncio.wait_for(task,15)
        texts=''.join(getattr(p,'text','') for p in req.extra_user_content_parts)
        self.assertIn('群聊',texts)
        self.assertEqual(plugin.ledger.db.execute('SELECT state FROM jobs').fetchone()[0],'sent')
        self.assertEqual(plugin.browser.payloads('send')[-1]['text'],'群聊回复')

    async def test_group_unmentioned_stays_silent(self):
        plugin=await self._group_bound(group_whitelist=['group-1'],group_reply_mode='仅@机器人')
        peer=self._group_peer()
        # 两条普通闲聊，都不带 @机器人
        items=[self._group_items()[0],{**self._group_items()[1],'text':'大家好'}]
        plugin.browser.update(snapshot=snapshot_of(peer=peer,items=items))
        task=asyncio.create_task(plugin._receive_once())
        await asyncio.wait_for(task,15)
        self.assertEqual(plugin.context.event_queue.qsize(),0)
        self.assertEqual(plugin.ledger.db.execute('SELECT state FROM jobs').fetchall(),[])

    async def test_admin_command_handlers_cover_all_actions(self):
        plugin=await self.start_plugin()
        fake=SimpleNamespace(get_platform_name=lambda:'aiocqhttp',is_admin=lambda:True,
                             plain_result=lambda text:MessageChain(chain=[Plain(text)]))
        for handler in (plugin.douyin_status,plugin.douyin_current):
            chunks=[chunk async for chunk in handler(fake)]
            self.assertTrue(chunks)
        plugin.browser.update(select_result={'ready':True,
            'peer':{'key':'peer-甲','conversation_id':'conv-1','conversation_type':'private'},'items':[]})
        chunks=[chunk async for chunk in plugin.douyin_open(fake)]
        self.assertIn('ready',chunks[0].chain[0].text)
        chunks=[chunk async for chunk in plugin.douyin_bind(fake)]
        self.assertIn('bound',chunks[0].chain[0].text)
        chunks=[chunk async for chunk in plugin.douyin_start(fake)]
        self.assertIn('listening',chunks[0].chain[0].text)
        chunks=[chunk async for chunk in plugin.douyin_pause(fake)]
        self.assertIn('paused',chunks[0].chain[0].text)


if __name__=='__main__':
    unittest.main()
