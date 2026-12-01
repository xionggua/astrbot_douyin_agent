"""Real ffmpeg pipeline and transcribe_video branches (browser/LLM boundaries scripted).

Fixtures are real media files generated once per run with the local ffmpeg;
audio-only, compression and truncation paths run the actual binaries.
"""
import asyncio
import json
import tempfile
import unittest
import unittest.mock
from pathlib import Path
from types import SimpleNamespace

from astrbot_douyin_agent.bridge import BrowserError
from astrbot_douyin_agent.mimi_douyin.media import inspect_video, prepare_video
from fakes import FakeProvider
from harness import FFMPEG, FFPROBE, PluginFixture, skip_if_no_ffmpeg

FIXTURES=Path(tempfile.mkdtemp(prefix='douyin-media-'))


def _ffmpeg(*args):
    asyncio.run(_run(list(map(str,args))))

async def _run(args):
    process=await asyncio.create_subprocess_exec(str(FFMPEG),*args,
        stdout=asyncio.subprocess.DEVNULL,stderr=asyncio.subprocess.DEVNULL)
    code=await process.wait()
    if code:raise RuntimeError('fixture 生成失败，exit '+str(code)+'：'+' '.join(args[:6]))

def _media(name):
    return str(FIXTURES/name)

if FFMPEG:
    _ffmpeg('-hide_banner','-loglevel','error','-f','lavfi','-i','testsrc=duration=2:size=320x240:rate=10',
            '-f','lavfi','-i','sine=frequency=440:duration=2','-c:v','libx264','-preset','ultrafast',
            '-crf','30','-c:a','aac','-shortest','-y',_media('small.mp4'))
    _ffmpeg('-hide_banner','-loglevel','error','-f','lavfi','-i','testsrc2=duration=45:size=640x360:rate=15',
            '-c:v','libx264','-preset','ultrafast','-crf','18','-pix_fmt','yuv420p',
            '-c:a','aac','-b:a','64k','-shortest','-y',_media('long.mp4'))
    _ffmpeg('-hide_banner','-loglevel','error','-f','lavfi','-i','sine=frequency=330:duration=2',
            '-c:a','libmp3lame','-b:a','32k','-y',_media('audio-only.mp3'))


class MediaPipelineTests(PluginFixture):
    def stage(self,name):
        from harness import stage_media
        return stage_media(self.root,name,FIXTURES/name)

    @skip_if_no_ffmpeg
    async def test_prepare_passes_through_small_files(self):
        plugin=await self.start_plugin()
        staged=self.stage('small.mp4')
        out=await prepare_video(staged,plugin.media_dir,str(FFMPEG),18,ffprobe_binary=str(FFPROBE))
        self.assertEqual(Path(out).name,'small.mp4')

    @skip_if_no_ffmpeg
    async def test_prepare_rejects_files_outside_media_dir(self):
        plugin=await self.start_plugin()
        with self.assertRaisesRegex(BrowserError,'媒体目录'):
            await prepare_video(_media('small.mp4'),plugin.media_dir,str(FFMPEG),18)

    @skip_if_no_ffmpeg
    async def test_inspect_rejects_audio_only_files(self):
        with self.assertRaisesRegex(BrowserError,'没有视频画面'):
            await inspect_video(_media('audio-only.mp3'),str(FFMPEG),str(FFPROBE))

    @skip_if_no_ffmpeg
    async def test_prepare_compresses_oversized_videos(self):
        plugin=await self.start_plugin()
        staged=self.stage('long.mp4')
        self.assertGreater(Path(staged).stat().st_size,2*1024*1024)
        out=await prepare_video(staged,plugin.media_dir,str(FFMPEG),2,ffprobe_binary=str(FFPROBE))
        self.assertIn('-model.mp4',Path(out).name)
        self.assertLess(Path(out).stat().st_size,2*1024*1024)
        duration=await inspect_video(out,str(FFMPEG),str(FFPROBE))
        self.assertGreater(duration,40)

    @skip_if_no_ffmpeg
    async def test_prepare_flags_partial_downloads_instead_of_rejecting(self):
        plugin=await self.start_plugin()
        staged=self.stage('small.mp4')
        note={}
        with self.assertRaisesRegex(BrowserError,'时长与原视频不符'):
            await prepare_video(staged,plugin.media_dir,str(FFMPEG),18,expected_duration=999,
                                ffprobe_binary=str(FFPROBE))
        out=await prepare_video(staged,plugin.media_dir,str(FFMPEG),18,expected_duration=999,
                                ffprobe_binary=str(FFPROBE),partial_note=note)
        self.assertTrue(note['truncated'])
        self.assertEqual(Path(out).name,'small.mp4')

    @skip_if_no_ffmpeg
    async def test_prepare_truncation_budget_runs_real_compression(self):
        plugin=await self.start_plugin()
        staged=self.stage('long.mp4')
        out=await prepare_video(staged,plugin.media_dir,str(FFMPEG),2,
                                ffprobe_binary=str(FFPROBE),max_seconds=30)
        self.assertIn('-model.mp4',Path(out).name)
        duration=await inspect_video(out,str(FFMPEG),str(FFPROBE))
        self.assertLessEqual(duration,31)
        self.assertGreaterEqual(duration,30)


class TranscribeTests(PluginFixture):
    def video_source(self,name='small.mp4'):
        from harness import stage_media
        return {'path':stage_media(self.root,name,FIXTURES/name)}

    async def _transcribe(self,plugin,sources,**config):
        provider=FakeProvider(model='qwen-vl-max')
        plugin.context.providers['vl-provider']=provider
        overrides={'video_provider_id':'vl-provider'}
        overrides.update(config)
        plugin.config.update(overrides)
        from astrbot_douyin_agent.mimi_douyin import perception as p
        return await p.transcribe_video(plugin,sources)

    @skip_if_no_ffmpeg
    async def test_transcribe_happy_path_and_cache(self):
        plugin=await self.start_plugin({'video_separate_audio':False})
        source=self.video_source()
        plugin.context.llm_script=[{'summary':'一段测试画面','key_facts':['开场'],
                                    'audio':'440Hz 正弦音','onscreen_text':'','meaning':'','uncertain':[]}]
        first=await self._transcribe(plugin,[dict(source)])
        self.assertEqual(first['summary'],'一段测试画面')
        self.assertFalse(first['cache_hit'])
        second=await self._transcribe(plugin,[dict(source)])
        self.assertTrue(second['cache_hit'])
        self.assertEqual(len(plugin.context.llm_calls),1)

    @skip_if_no_ffmpeg
    async def test_transcribe_degrades_on_garbage_output(self):
        plugin=await self.start_plugin({'video_separate_audio':False})
        plugin.context.llm_script=['这不是JSON，只是普通文字回复。']
        result=await self._transcribe(plugin,[self.video_source()])
        self.assertIn('普通文字回复',result['summary'])
        self.assertTrue(any('降级' in item for item in result['uncertain']))

    @skip_if_no_ffmpeg
    async def test_transcribe_image_post(self):
        plugin=await self.start_plugin()
        from PIL import Image
        media=Path(plugin.media_dir);media.mkdir(parents=True,exist_ok=True)
        target=media/'post.jpg'
        Image.new('RGB',(48,48),(20,120,220)).save(target,format='JPEG')
        source={'kind':'images','images':[{'path':str(target)}],'duration':None}
        plugin.context.llm_script=[{'summary':'一张纯色图','key_facts':[],'audio':'','onscreen_text':'','meaning':'','uncertain':[]}]
        result=await self._transcribe(plugin,[source])
        self.assertEqual(result['summary'],'一张纯色图')
        self.assertEqual(result['inspected_image_count'],1)

    @skip_if_no_ffmpeg
    async def test_transcribe_audio_split_uses_two_models(self):
        plugin=await self.start_plugin({'video_separate_audio':True,'audio_provider_id':'audio-provider'})
        plugin.context.providers['audio-provider']=FakeProvider(model='qwen-audio')
        source=self.video_source()
        plugin.context.llm_script=[{'summary':'画面内容','key_facts':[],'onscreen_text':'','meaning':'','uncertain':[]}]
        asr_payload={'choices':[{'message':{'content':'440Hz 正弦音，无对白'}}]}
        class _FakeAsrResponse:
            def __enter__(self):return self
            def __exit__(self,*args):return False
            def read(self):return json.dumps(asr_payload).encode('utf-8')
        def _fake_asr_http(req,timeout=None):return _FakeAsrResponse()
        import urllib.request
        import os
        previous=os.getcwd()
        if os.name=='nt':os.chdir('C:/')  # _vm_asr 的中间文件固定写 /tmp/...（Windows 下解析为当前盘符 \tmp，潜伏缺陷，已记录）
        try:
            with unittest.mock.patch.object(urllib.request,'urlopen',_fake_asr_http):
                result=await self._transcribe(plugin,[dict(source)])
        finally:
            os.chdir(previous)
        self.assertEqual(result['summary'],'画面内容')
        self.assertIn('正弦音',result['audio'])
        self.assertEqual(len(plugin.context.llm_calls),1)  # 音频走 VM 直传，不经 llm_generate

    @skip_if_no_ffmpeg
    @skip_if_no_ffmpeg
    async def test_transcribe_vm_ready_uses_direct_channel(self):
        plugin=await self.start_plugin({'video_separate_audio':False,
                                        'browser_remote_cdp':'http://127.0.0.1:9222'})
        provider=FakeProvider(model='qwen-vl-max')
        provider.api_base='https://fake.example/v1'
        plugin.context.providers['vl-provider']=provider
        from astrbot_douyin_agent.mimi_douyin import perception as p
        from harness import stage_media
        staged=stage_media(self.root,'small.mp4',FIXTURES/'small.mp4')
        Path(staged+'.vmpath').write_text('/vm/path/video.mp4',encoding='utf-8')
        dashscope={'choices':[{'message':{'content':'{"summary":"VM转述直传","key_facts":[],"onscreen_text":"","meaning":"","uncertain":[]}'}}]}
        calls=[]
        async def fake_exec(*args,**kwargs):
            command=' '.join(map(str,args))
            class _Proc:
                stdin=None
                def __init__(self):self.returncode=None
                async def communicate(self,input=None):
                    calls.append((command,input))
                    code,out=(0,'abc123  /opt/douyin_llm.py') if 'md5sum' in command else (0,json.dumps(dashscope))
                    self.returncode=code
                    return out.encode('utf-8'),b''
                def kill(self):self.returncode=-9
                async def wait(self):return
            return _Proc()
        import os
        previous=os.getcwd()
        if os.name=='nt':os.chdir('C:/')
        try:
            with unittest.mock.patch.object(p.asyncio,'create_subprocess_exec',fake_exec):
                result=await p.transcribe_video(plugin,[{'path':staged}])
        finally:
            os.chdir(previous)
        self.assertEqual(result['summary'],'VM转述直传')
        self.assertEqual(result['provider_id'],'vl-provider')
        run_calls=[item for item in calls if 'md5sum' not in item[0]]
        payload=json.loads(run_calls[-1][1].decode('utf-8'))
        video_urls=[part['video_url']['url'] for part in payload['messages'][0]['content']
                    if part.get('type')=='video_url']
        self.assertEqual(video_urls,['__VM_FILE__/vm/path/video.mp4'])

    @skip_if_no_ffmpeg
    async def test_transcribe_reports_error_frames_on_provider_failure(self):
        plugin=await self.start_plugin({'video_separate_audio':False})
        plugin.context.llm_script=[RuntimeError('接口超时'),RuntimeError('接口超时')]  # 重试会再取一次
        from astrbot_douyin_agent.mimi_douyin import perception as p
        with self.assertRaisesRegex(BrowserError,'视频转述接口调用失败'):
            await p.transcribe_video(plugin,[self.video_source()])


class WireTests(PluginFixture):
    @skip_if_no_ffmpeg
    async def test_insert_native_videos_happy_and_errors(self):
        from astrbot_douyin_agent.mimi_douyin.wire import insert_native_videos
        plugin=await self.start_plugin()
        staged=self.stage('small.mp4') if hasattr(self,'stage') else None
        from harness import stage_media
        staged=stage_media(self.root,'small.mp4',FIXTURES/'small.mp4')
        messages=[]
        insert_native_videos(messages,[staged],plugin.media_dir,18)
        parts=messages[0].content
        self.assertTrue(any(getattr(part,'type','')=='video_url' for part in parts))
        with self.assertRaisesRegex(BrowserError,'不符合当前设置'):
            insert_native_videos(messages,[staged],plugin.media_dir,0)
        with self.assertRaisesRegex(BrowserError,'不符合当前设置'):
            insert_native_videos(messages,[_media('small.mp4')],plugin.media_dir,18)


class VMDirectTests(PluginFixture):
    """VM 直传通道：ssh 子进程边界脚本化，请求/响应协议真实。"""

    def _fake_ssh(self,dashscope):
        """按命令内容应答：md5 校验返回固定哈希，模型调用返回 canned 百炼响应。"""
        calls=[]
        async def fake_exec(*args,**kwargs):
            command=' '.join(map(str,args))
            class _Proc:
                stdin=None
                def __init__(self):
                    self.returncode=None;self.stdout=None
                async def communicate(self,input=None):
                    calls.append((command,input))
                    if 'md5sum' in command:
                        code,out=0,'abc123  /opt/douyin_llm.py'
                    else:
                        code,out=0,json.dumps(dashscope)
                    self.returncode=code
                    return out.encode('utf-8'),b''
                def kill(self):self.returncode=-9
                async def wait(self):return
            return _Proc()
        return fake_exec,calls

    def _provider(self,plugin):
        provider=FakeProvider(model='qwen-vl-max')
        provider.api_base='https://fake.example/v1'
        plugin.context.providers['vl-provider']=provider
        return provider

    def _video_path(self):
        from harness import stage_media
        self._staged=True
        return stage_media(self.root,'small.mp4',FIXTURES/'small.mp4')

    @skip_if_no_ffmpeg
    async def test_vm_generate_deploys_script_and_calls_model(self):
        plugin=await self.start_plugin()
        provider=self._provider(plugin)
        from astrbot_douyin_agent.mimi_douyin import perception as p
        dashscope={'choices':[{'message':{'content':'{"summary":"VM直传成功"}'}}]}
        fake_exec,calls=self._fake_ssh(dashscope)
        import os
        previous=os.getcwd()
        if os.name=='nt':os.chdir('C:/')  # _vm_generate 的请求文件固定写 /tmp/...（Windows 潜伏缺陷，已记录）
        try:
            with unittest.mock.patch.object(p.asyncio,'create_subprocess_exec',fake_exec):
                result=await p._vm_generate(plugin,provider,[self._video_path()],[],300,60,provider_id='vl-provider')
        finally:
            os.chdir(previous)
        self.assertEqual(result['choices'][0]['message']['content'],'{"summary":"VM直传成功"}')
        self.assertTrue(any('md5sum' in command for command,_ in calls))
        run_calls=[item for item in calls if 'md5sum' not in item[0]]
        payload=json.loads(run_calls[-1][1].decode('utf-8'))
        self.assertEqual(payload['model'],'qwen-vl-max')
        self.assertTrue(payload['messages'][0]['content'][0]['video_url']['url'].startswith('__VM_FILE__'))

    async def test_vm_generate_without_key_fails_clearly(self):
        plugin=await self.start_plugin()
        provider=SimpleNamespace(get_model=lambda:'qwen-vl-max',provider_config={},api_base='https://fake.example/v1')
        plugin.context.providers['vl-provider']=provider
        from astrbot_douyin_agent.mimi_douyin import perception as p
        with self.assertRaisesRegex(BrowserError,'缺少API Key'):
            await p._vm_generate(plugin,provider,[],[],300,60,provider_id='vl-provider')

    async def test_provider_key_fallback_chain(self):
        from astrbot_douyin_agent.mimi_douyin import perception as p
        provider=SimpleNamespace(get_current_key=lambda:'current-key')
        self.assertEqual(p._provider_live_key(provider),'current-key')
        provider=SimpleNamespace(get_keys=lambda:['k1','k2'])
        self.assertEqual(p._provider_live_key(provider),'k1')
        provider=SimpleNamespace(provider_config={'key':['cfg-key','other']})
        self.assertEqual(p._provider_live_key(provider),'cfg-key')
        provider=SimpleNamespace(provider_config={'key':'plain-key'})
        self.assertEqual(p._provider_live_key(provider),'plain-key')
        self.assertIsNone(p._provider_live_key(SimpleNamespace()))
        with self.assertRaisesRegex(BrowserError,'缺少API Key'):
            p._vm_resolve_key(SimpleNamespace(),'')

    async def test_search_digest_builds_context_and_unwraps_json(self):
        plugin=await self.start_plugin()
        self._provider(plugin)
        from astrbot_douyin_agent.mimi_douyin import perception as p
        dashscope={'choices':[{'message':{'content':json.dumps('这条猫咪视频很有趣')}}]}
        fake_exec,calls=self._fake_ssh(dashscope)
        import os
        previous=os.getcwd()
        if os.name=='nt':os.chdir('C:/')  # 同上：/tmp 请求文件在 Windows 下的潜伏缺陷
        try:
            with unittest.mock.patch.object(p.asyncio,'create_subprocess_exec',fake_exec):
                digest=await p.search_digest(plugin,'猫咪','画面里有一只猫',['哈哈 作者赞过','好可爱'],
                                             history=[('user','帮我找猫的视频'),('assistant','找到了')])
        finally:
            os.chdir(previous)
        self.assertIn('猫咪视频',digest)
        payload=json.loads(calls[-1][1].decode('utf-8'))
        roles=[m['role'] for m in payload['messages']]
        self.assertEqual(roles,['user','assistant','user'])
        self.assertIn('第2条',payload['messages'][-1]['content'][0]['text'])

    def _envelope(self):
        # 罐头案例（ENVELOPEFIX_V1，2026-12-01 实锤）：JSONMODE 下模型偶发编出完整
        # “消息对象”外壳（假 id/假时间戳），而非纯正文；长正文还会被 max_tokens 截断。
        return {'message':'刚看完一条，讲的是图书馆被围剿的高能片段，台词又毒又带感。','role':'assistant',
                'type':'text','timestamp':1718467200000,'status':'sent','id':'msg_1234567890abcdef',
                'reply_to':None,'is_forwarded':False,'is_pinned':False,'is_read':True}

    async def _digest_with(self,content):
        plugin=await self.start_plugin()
        self._provider(plugin)
        from astrbot_douyin_agent.mimi_douyin import perception as p
        fake_exec,_=self._fake_ssh({'choices':[{'message':{'content':content}}]})
        import os
        previous=os.getcwd()
        if os.name=='nt':os.chdir('C:/')
        try:
            with unittest.mock.patch.object(p.asyncio,'create_subprocess_exec',fake_exec):
                return await p.search_digest(plugin,'图书馆','画面内容',[])
        finally:
            os.chdir(previous)

    async def test_search_digest_unwraps_model_invented_message_envelope(self):
        digest=await self._digest_with(json.dumps(self._envelope(),ensure_ascii=False))
        self.assertEqual(digest,'刚看完一条，讲的是图书馆被围剿的高能片段，台词又毒又带感。')

    async def test_search_digest_salvages_text_from_truncated_envelope(self):
        truncated=json.dumps(self._envelope(),ensure_ascii=False)[:-30]
        self.assertRaises(ValueError,json.loads,truncated)  # 确认现场：残缺 JSON 非法
        digest=await self._digest_with(truncated)
        self.assertEqual(digest,'刚看完一条，讲的是图书馆被围剿的高能片段，台词又毒又带感。')

    async def test_search_digest_unsalvageable_garbage_returns_empty(self):
        self.assertEqual(await self._digest_with('完全不是JSON的一段话'),'')

    async def test_vm_response_json_extracts_from_prose(self):
        from astrbot_douyin_agent.mimi_douyin import perception as p
        payload={'choices':[{'message':{'content':'好的，结果：{"summary":"提取成功"} 请查收'}}]}
        self.assertEqual(p._vm_response_json(payload)['summary'],'提取成功')
        fenced={'choices':[{'message':{'content':'```json\n{"summary":"围栏内提取"}\n```\n附加说明'}}]}
        self.assertEqual(p._vm_response_json(fenced)['summary'],'围栏内提取')


if __name__=='__main__':
    unittest.main()
