"""Component-level tests: cache ownership/purge, bridge pieces, runtime detection,
video_transcription re-exports and the proactive stage (fake proactive modules)."""
import sys
import types
import unittest
import unittest.mock
import uuid
from pathlib import Path
from types import SimpleNamespace

from astrbot.core.message.components import Plain
from astrbot.core.message.message_event_result import MessageChain

from astrbot_douyin_agent.bridge import BrowserError, DouyinEvent, addressed_to_bot, add_channel_identity
from fakes import install_fake_livingmemory, FakeLivingMemory
from harness import PEER, PluginFixture, snapshot_of


def family_file(root,family,suffix='.mp4',mtime=None):
    target=Path(root)/('%s%s'%(family,suffix))
    target.write_bytes(b'\x00'*32)
    if mtime:
        import os
        stamp=mtime.timestamp()
        os.utime(target,(stamp,stamp))
    return target


class CacheTests(PluginFixture):
    async def _cache(self,**config):
        plugin=await self.start_plugin(config={'cache_cleanup_enabled':True,**config} if config else None)
        return plugin

    async def test_register_and_purge_owned_files(self):
        plugin=await self._cache(cache_retention_hours=0)
        root=Path(plugin.media_dir);root.mkdir(parents=True,exist_ok=True)
        family=str(uuid.uuid4())
        keep=root/('%s-small.mp4'%family)
        gone=root/('%s-model.mp4'%family)
        for target in (keep,gone):target.write_bytes(b'\x00'*64)
        plugin.cache.files.register(root,{'path':str(keep)})
        report=await plugin.cache.run_due(now=__import__('time').time()+10**9)
        self.assertEqual(report['deleted_files'],1)
        self.assertFalse(gone.exists())
        self.assertTrue(keep.exists())
        last=plugin.cache.files.last_report()
        self.assertEqual(last['deleted_files'],1)

    async def test_purge_skips_files_without_ownership_in_mixed_dirs(self):
        custom=str(Path(self.root)/'custom-media')
        plugin=await self._cache(cache_retention_hours=0,media_dir=custom)
        root=Path(plugin.media_dir);root.mkdir(parents=True,exist_ok=True)
        stranger=root/('%s.mp4'%uuid.uuid4())
        stranger.write_bytes(b'\x00'*32)
        report=await plugin.cache.run_due(now=__import__('time').time()+10**9)
        self.assertEqual(report['deleted_files'],0)
        self.assertTrue(stranger.exists())

    async def test_settings_changed_updates_schedule(self):
        plugin=await self._cache(cache_cleanup_enabled=True)
        plugin.cache.settings_changed()
        self.assertIsNotNone(plugin.cache.next_run)
        plugin.config['cache_cleanup_enabled']=False
        plugin.cache.settings_changed()
        self.assertIsNone(plugin.cache.next_run)


class BridgeTests(PluginFixture):
    async def _platform(self,plugin):
        return plugin.platform

    def group_event(self,plugin,sender='u1'):
        items=[{'key':'g1','kind':'text','text':'大家好','sender':'peer','sender_id':sender,'native_id':'g-1'}]
        peer={**PEER,'conversation_type':'group','name':'测试群'}
        return DouyinEvent(plugin,uuid.uuid4().hex,items,[],[],peer=peer)

    async def test_group_event_requires_sender(self):
        plugin=await self.start_plugin()
        peer={**PEER,'conversation_type':'group'}
        with self.assertRaisesRegex(BrowserError,'发送者'):
            DouyinEvent(plugin,'j',[],[],[],peer=peer)

    async def test_send_by_session_uses_current_event(self):
        plugin=await self.start_plugin()
        plugin.binding={'peer':dict(PEER),'bound_at':1.0}
        plugin.config['auto_reply_enabled']=True
        event=self.douyin_event(plugin)
        plugin.current_event=event
        await plugin.platform.send_by_session(event.unified_msg_origin,MessageChain(chain=[Plain('hi')]))
        self.assertEqual(plugin.browser.payloads('send')[-1]['text'],'hi')

    async def test_send_by_session_proactive_path(self):
        plugin=await self.start_plugin()
        plugin.binding={'peer':dict(PEER),'bound_at':1.0}
        plugin.config['auto_reply_enabled']=True
        plugin.browser.update(snapshot=snapshot_of())
        receipt=await plugin.platform.send_by_session('mimi-douyin:FriendMessage:peer-甲',
                                                       MessageChain(chain=[Plain('主动消息')]))
        self.assertIsNone(receipt)
        self.assertEqual(plugin.browser.payloads('send')[-1]['text'],'主动消息')

    async def test_send_by_session_unconfirmed_raises(self):
        plugin=await self.start_plugin()
        plugin.browser.update(send_receipt={'state':'unknown','receipt':'no_echo'})
        with self.assertRaisesRegex(BrowserError,'未确认'):
            await plugin.platform.send_by_session('mimi-douyin:FriendMessage:peer-甲',
                                                  MessageChain(chain=[Plain('x')]))

    async def test_addressed_and_identity(self):
        await self.start_plugin()
        items=[{'key':'k','kind':'text','text':'@机器人 你看','sender':'peer'}]
        peer=with_aliases()
        self.assertTrue(addressed_to_bot(items,peer))
        raw={'source':'douyin_dm','conversation_type':'private','bot_display_name':'机器人',
             'bot_aliases':['机器人'],'mentioned_self':True}
        event=SimpleNamespace(message_obj=SimpleNamespace(raw_message=raw))
        req=SimpleNamespace(extra_user_content_parts=[])
        add_channel_identity(event,req)
        text=''.join(getattr(p,'text','') for p in req.extra_user_content_parts)
        self.assertIn('抖音会话信息',text)


def with_aliases():
    peer=dict(PEER)
    peer['self_aliases']=['机器人']
    peer['self_user_name']='机器人'
    return peer


class RuntimeTests(PluginFixture):
    async def test_settings_and_diagnose_reflect_environment(self):
        plugin=await self.start_plugin()
        settings=plugin.runtime.settings()
        for key in ('node_binary','playwright_package','media_cache_registry','browser_profile','media_dir'):
            self.assertIn(key,settings)
        from astrbot_douyin_agent.mimi_douyin.runtime import RuntimeEnvironment
        env=RuntimeEnvironment(plugin.config,plugin._test_root)  # 未打补丁的真实探测
        diag=await env.diagnose()
        rows={row['id']:row for row in diag['dependencies']}
        self.assertIn(rows['node']['ready'],(True,False))
        self.assertFalse(diag['remote_cdp'])
        self.assertIn('browser_ready',diag)
        self.assertIn('video_ready',diag)
        self.assertTrue(diag['npm_available'] in (True,False))

    async def test_install_reports_progress_through_runtime(self):
        plugin=await self.start_plugin()
        responses=iter([(0,'v22.14.0'),(0,'added 1 package'),(0,'added 1 package')])
        async def fake_run(args,timeout=20,env=None):
            return next(responses,(0,'v22.14.0'))
        # CI runner 可能只有 node 没有 npm：npm_cli 一并打桩，专注验证安装流程本身
        with unittest.mock.patch.object(plugin.runtime,'run',fake_run), \
             unittest.mock.patch.object(plugin.runtime,'npm_cli',
                                        unittest.mock.Mock(return_value='/usr/bin/npm')):
            result=await plugin.runtime.install('playwright')
        self.assertTrue(result)

    async def test_install_rejects_unknown_component(self):
        plugin=await self.start_plugin()
        with self.assertRaisesRegex(BrowserError,'仅支持安装'):
            await plugin.runtime.install('nope')


class ProactiveStageTests(PluginFixture):
    def _fake_proactive_modules(self):
        pkg='astrbot_plugin_proactive_chat'
        domain=types.ModuleType(pkg+'.core.domain.domain_enums')
        class HookPoint:DELIBERATE='deliberate'
        class StageResult:CONTINUE='continue';RESCHEDULE='reschedule'
        domain.HookPoint=HookPoint;domain.StageResult=StageResult
        protocol=types.ModuleType(pkg+'.core.pipeline.stage_protocol')
        class BaseStage:
            def __init__(self,orchestrator):self.orchestrator=orchestrator
        protocol.BaseStage=BaseStage
        flow=types.ModuleType(pkg+'.core.pipeline.flow_orchestrator')
        manifest=types.ModuleType(pkg+'.core.features.feature_manifest')
        manifest.build_default_features=lambda orchestrator:[]
        flow.build_default_features=manifest.build_default_features
        core=types.ModuleType(pkg+'.core')
        features_pkg=types.ModuleType(pkg+'.core.features')
        pipeline_pkg=types.ModuleType(pkg+'.core.pipeline')
        domain_pkg=types.ModuleType(pkg+'.core.domain')
        root=types.ModuleType(pkg)
        root.core=core;core.domain=domain_pkg;core.pipeline=pipeline_pkg;core.features=features_pkg
        domain_pkg.domain_enums=domain;pipeline_pkg.stage_protocol=protocol
        pipeline_pkg.flow_orchestrator=flow;features_pkg.feature_manifest=manifest
        for name,mod in [(pkg,root),(pkg+'.core',core),(pkg+'.core.domain',domain_pkg),
                         (pkg+'.core.pipeline',pipeline_pkg),(pkg+'.core.features',features_pkg),
                         (pkg+'.core.domain.domain_enums',domain),(pkg+'.core.pipeline.stage_protocol',protocol),
                         (pkg+'.core.pipeline.flow_orchestrator',flow),(pkg+'.core.features.feature_manifest',manifest)]:
            sys.modules.setdefault(name,mod)
        return sys.modules[pkg+'.core.pipeline.flow_orchestrator']  # 复用首个实例（补丁打在它身上）

    def _douyin_star(self,control_result):
        async def control(action):return control_result
        return SimpleNamespace(activated=True,star_cls=SimpleNamespace(control=control))

    async def test_inject_registers_stage_and_silent_round(self):
        flow=self._fake_proactive_modules()
        plugin=await self.start_plugin()
        plugin.config['autonomy_enabled']=True
        from astrbot_douyin_agent.mimi_douyin import proactive_integ as pi
        self.assertTrue(pi.ensure_proactive_integ(plugin))
        class _ProactivePlugin:
            def __init__(self,star):self.context=SimpleNamespace(get_registered_star=lambda name:star)
        self._proactive_plugin=_ProactivePlugin(self._douyin_star(
            {'shared':None,'watched':3,'liked':0,'reason':'exhausted'}))
        orchestrator=SimpleNamespace(plugin=self._proactive_plugin)
        features=flow.build_default_features(orchestrator)
        self.assertEqual(len(features),1)
        registry=SimpleNamespace(add_stage=lambda **kw:stage_holder.append(kw))
        stage_holder=[]
        features[0].register(registry)
        stage=stage_holder[0]['stage']
        abort_holder=[]
        plugin.browser.update(snapshot=snapshot_of())
        ctx=SimpleNamespace(session_id='mimi-douyin:FriendMessage:peer-甲',
                            abort=abort_holder.append,orchestrator=orchestrator)
        result=await stage.handle(ctx)
        self.assertEqual(result,'reschedule')
        self.assertEqual(abort_holder,['douyin_silent_round'])

    async def test_stage_shares_material_on_success(self):
        flow=self._fake_proactive_modules()
        plugin=await self.start_plugin()
        plugin.config['autonomy_enabled']=True
        from astrbot_douyin_agent.mimi_douyin import proactive_integ as pi
        pi.ensure_proactive_integ(plugin)
        class _ProactivePlugin:
            def __init__(self,star):self.context=SimpleNamespace(get_registered_star=lambda name:star)
        orchestrator=SimpleNamespace(plugin=_ProactivePlugin(self._douyin_star(
            {'shared':{'post_id':'7301','transcript':{'summary':'有趣的视频'},
                       'url':'https://www.douyin.com/video/7301','title':'标题'},'watched':2,'liked':1})))
        features=flow.build_default_features(orchestrator)
        registry=SimpleNamespace(add_stage=lambda **kw:stage_holder.append(kw))
        stage_holder=[]
        features[0].register(registry)
        stage=stage_holder[0]['stage']
        abort_holder=[]
        ctx=SimpleNamespace(session_id='mimi-douyin:FriendMessage:peer-甲',
                            abort=abort_holder.append,extra={},orchestrator=orchestrator)
        result=await stage.handle(ctx)
        self.assertEqual(result,'continue')
        self.assertEqual(abort_holder,[])
        self.assertIn('有趣的视频',ctx.extra['platform_context'])

    async def test_qq_sessions_pass_through(self):
        flow=self._fake_proactive_modules()
        plugin=await self.start_plugin()
        from astrbot_douyin_agent.mimi_douyin import proactive_integ as pi
        pi.ensure_proactive_integ(plugin)
        features=flow.build_default_features(object())
        registry=SimpleNamespace(add_stage=lambda **kw:stage_holder.append(kw))
        stage_holder=[]
        features[0].register(registry)
        stage=stage_holder[0]['stage']
        ctx=SimpleNamespace(session_id='napcat:FriendMessage:123',abort=lambda tag:self.fail('不应中止'),
                            orchestrator=SimpleNamespace(plugin=None))
        result=await stage.handle(ctx)
        self.assertEqual(result,'continue')


class MemoryIndexTests(PluginFixture):
    URL='https://www.douyin.com/video/7300000000000000099'

    async def test_index_pending_videos(self):
        fake=install_fake_livingmemory(FakeLivingMemory())
        plugin=await self.start_plugin()
        self.context.stars['astrbot_plugin_livingmemory']=fake.star
        plugin.binding={'peer':dict(PEER),'bound_at':1.0}
        umo=plugin.session_id()
        record={'state':'pending_index','scope':'lm:canonical:session','persona_id':'persona-1',
                'content':'观看回忆','metadata':{'memory_origin':'douyin_video_watch','video_watch_key':'vk1',
                'source_session_id':umo,'video_urls':[self.URL]}}
        plugin.ledger.put('watch-record:vk1',record)
        other=dict(record);other['metadata']={**record['metadata'],'source_session_id':'other-session'}
        plugin.ledger.put('watch-record:vk2',other)
        event=self.douyin_event(plugin)
        from astrbot_douyin_agent.watch_memory import index_pending_video_memories
        result=await index_pending_video_memories(plugin,event)
        self.assertEqual(result['indexed'],['mem-1'])
        self.assertEqual(len(result['skipped']),1)
        self.assertTrue(fake.added)
        again=await index_pending_video_memories(plugin,event)  # 状态已改为 indexed：不再重复处理
        self.assertEqual(again['indexed'],[])
        self.assertEqual([row['key'] for row in again['skipped']],['watch-record:vk2'])  # 范围不匹配的记录保持原样


if __name__=='__main__':
    unittest.main()
