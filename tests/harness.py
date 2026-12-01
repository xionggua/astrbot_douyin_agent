"""Integration harness: real plugin code, scripted browser boundary (in-process).

The real JSON-line transport is covered by test_transport*.py; here the browser
boundary is an in-process scripted object so page behaviour is deterministic.
"""
import asyncio
import json
import shutil
import tempfile
import unittest
import unittest.mock
import uuid
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

import astrbot_douyin_agent.main as plugin_main
from astrbot_douyin_agent.main import MimiDouyinDM
from astrbot_douyin_agent.bridge import DouyinEvent, BrowserError
from fakes import FakeContext, FakeConfig, FakeReq

REPO=Path(__file__).resolve().parents[1]

# ─── ffmpeg discovery (real binary; media tests skip when absent) ───

def find_ffmpeg():
    env=__import__('os').environ.get('DOUYIN_TEST_FFMPEG')
    if env and Path(env).is_file():return Path(env).resolve()
    located=__import__('shutil').which('ffmpeg')
    if located:return Path(located).resolve()
    for candidate in REPO.parents[1].glob('tools/ffmpeg*/bin/ffmpeg.exe'): # 本地工作区 tools 目录
        return candidate.resolve()
    return None

FFMPEG=find_ffmpeg()
FFPROBE=(FFMPEG.with_name('ffprobe.exe' if __import__('os').name=='nt' else 'ffprobe') if FFMPEG else None)
skip_if_no_ffmpeg=unittest.skipIf(FFMPEG is None,'本机没有可用的 ffmpeg，跳过真实媒体链路用例')

SAFE_NAME=__import__('re').compile(r'(?!\.)(?:[A-Za-z0-9][A-Za-z0-9._ -]{0,119})(?<!\.)\Z')


def stage_media(root,name,fixture):
    """Copy a real media fixture into the plugin media dir (name validated)."""
    if not SAFE_NAME.match(name):raise ValueError('媒体文件名不安全: '+name)
    fixture=Path(fixture).resolve()
    if not fixture.is_file():raise FileNotFoundError(str(fixture))
    media_dir=Path(root)/'plugin_data'/'astrbot_douyin_agent'/'media'
    media_dir.mkdir(parents=True,exist_ok=True)
    target=media_dir/name
    shutil.copyfile(fixture,target)
    return str(target)


class ScriptedBrowser:
    """Browser boundary: dispatches plugin actions to a per-test python dict."""
    def __init__(self,script=None):
        self.script=script if script is not None else {}
        self.journal=[]  # (action, args) tuples, asserted by tests
        self.process=None
        self.opened=False
    def update(self,**kwargs):
        for key,value in kwargs.items():
            if value is None:self.script.pop(key,None)
            else:self.script[key]=value
    def _pop(self,key):
        queue=self.script.get(key) or []
        if not queue:return None
        item=queue.pop(0)
        if not queue:self.script.pop(key,None)
        return item
    async def call(self,action,args=None,timeout=30):
        self.journal.append((action,args or {}))
        s=self.script
        failure=(s.get('fail') or {}).get(action)
        if failure:raise BrowserError(failure)
        if action=='open':
            self.opened=True
            snap=s.get('snapshot') or {}
            return {'ready':True,'peer':snap.get('peer'),'items':snap.get('items',[]),
                    'direction_proven':snap.get('direction_proven',True)}
        if action=='configure':
            s.setdefault('settings',{}).update(args or {})
            return {'media_dir':(args or {}).get('media_dir')}
        if action=='snapshot':return dict(s.get('snapshot') or {})
        if action=='status':return dict(s.get('status') or {'open':False,'logged_in':False,'state':'browser_closed'})
        if action=='select_conversation':
            sel=s.get('select_result') or {}
            if sel.get('peer'):
                snap=s.setdefault('snapshot',{})
                snap.update(peer=dict(sel['peer']),direction_proven=True,ready=True)
            return sel or {'ready':True,'peer':dict(sel.get('peer') or {}),'items':[]}
        if action in ('download','browse'):
            item=self._pop(action)
            if item is None:
                return {'state':'error','reason':action+' 队列已空'}
            self.journal.append((action+'#',str(item.get('post_id') or '')))
            return item
        if action=='search':return s.get('search') or {'state':'error','reason':'未编排搜索'}
        if action=='send':
            self.journal.append(('send#',json.dumps(args or {},ensure_ascii=False)))
            return s.get('send_receipt') or {'state':'sent'}
        if action=='share_card':
            self.journal.append(('share#',json.dumps(args or {},ensure_ascii=False)))
            return s.get('share_receipt') or {'state':'shared'}
        if action in ('like','comment','read_comments'):
            self.journal.append((action+'#',json.dumps(args or {},ensure_ascii=False)))
            return s.get(action+'_receipt') or {'state':'ok'}
        return {'echo':action}
    async def open(self,peer=None):
        args={'restore_peer':peer}
        result=await self.call('open',args)
        result['state']='ready'
        return result
    async def close(self):
        self.opened=False
        return {'closed':True}
    def payloads(self,action):
        return [payload for name,payload in self.journal if name==action]


PEER={'key':'peer-甲','name':'甲','conversation_id':'conv-1','conversation_type':'private',
      'self_user_id':'bot-001','self_user_name':'机器人'}

def snapshot_of(peer=None,items=(),ready=True,direction=True):
    return {'ready':ready,'peer':dict(peer or PEER),'items':list(items),
            'direction_proven':direction,'reason':'' if ready else '面板未开'}


def base_config(**overrides):
    config={'enabled':True,'auto_reply_enabled':False,'autonomy_enabled':True,'whitelist_enabled':True,
        'private_whitelist':[PEER['key']],'group_whitelist':[],'provider_id':'chat-provider',
        'video_provider_id':'vl-provider','media_dir':'','poll_seconds':0.2,'reply_timeout_seconds':30,
        'max_model_video_mb':18,'remember_videos':False,'defer_video_memory_indexing':False,
        'video_transcription_timeout_seconds':30,'max_video_duration_seconds':180}
    if FFMPEG:config['ffmpeg_binary']=str(FFMPEG)
    if FFPROBE:config['ffprobe_binary']=str(FFPROBE)
    config.update(overrides)
    return config


async def _idle_monitor(self):
    """监控循环待机替身：真实循环行为由冒烟脚本覆盖。"""
    while not self.closed:
        await asyncio.sleep(0.2)


def make_plugin(root,config=None,script=None,context=None):
    context=context or FakeContext()
    fake_config=FakeConfig(base_config(**(config or {})))
    data_dir=root/'plugin_data'/'astrbot_douyin_agent'
    with patch.object(plugin_main,'StarTools',SimpleNamespace(get_data_dir=lambda name:data_dir)):
        plugin=MimiDouyinDM(context,fake_config)
    plugin._test_root=root
    plugin.browser=ScriptedBrowser(script)
    return plugin,context


async def run_agent_round(plugin,event,req=None,response=None):
    """Simulate the AstrBot pipeline hooks on an already-committed event."""
    req=req or FakeReq()
    await plugin.describe_video_input(event,req)
    await plugin.linked_conversation_context(event,req)
    await plugin.douyin_activity_guide(event,req)
    await plugin.agent_finished(event,SimpleNamespace(),response or SimpleNamespace(role='ok'))
    return req


class PluginFixture(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.root=Path(tempfile.mkdtemp(prefix='douyin-plugin-test-')).resolve()
        self.addCleanup(shutil.rmtree,self.root,True)

    async def asyncTearDown(self):
        plugin=getattr(self,'plugin',None)
        if plugin:await plugin.terminate()

    async def start_plugin(self,config=None,**context_attrs):
        self.plugin,self.context=make_plugin(self.root,config,script=None)
        self.plugin.browser.update(snapshot=snapshot_of())
        for name,value in context_attrs.items():setattr(self.context,name,value)
        # 依赖探测与浏览器进程托管属于环境边界：诊断固定就绪，监控循环待机
        # （真实依赖探测与监控循环由真实冒烟脚本覆盖）
        diag={'browser_ready':True,'dependencies':[],'remote_cdp':False}
        diag_patch=unittest.mock.patch.object(self.plugin.runtime,'diagnose',
                                              unittest.mock.AsyncMock(return_value=diag))
        diag_patch.start();self.addCleanup(diag_patch.stop)
        monitor_patch=unittest.mock.patch.object(MimiDouyinDM,'_monitor',_idle_monitor)
        monitor_patch.start();self.addCleanup(monitor_patch.stop)
        await self.plugin.initialize()
        return self.plugin

    async def bind_and_start(self,**config_overrides):
        plugin=await self.start_plugin(**({'config':config_overrides} if config_overrides else {}))
        plugin.config['auto_reply_enabled']=True
        plugin.state='listening'
        return plugin

    def douyin_event(self,plugin,items=None,video_text='',image_paths=None,video_paths=(),errors=()):
        items=items if items is not None else [{'key':'k1','kind':'text','text':'你好','sender':'peer'}]
        peer=(plugin.binding or {}).get('peer') or PEER
        return DouyinEvent(plugin,uuid.uuid4().hex,items,list(video_paths),list(errors),
            peer=peer,video_text=video_text,image_paths=image_paths)
