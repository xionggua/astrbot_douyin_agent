"""感知层补漏：音轨/画面预处理、分离音轨双请求、VM 返回降级矩阵、OpenAI 官方分支。"""
import json
import os
import unittest
import unittest.mock
from pathlib import Path
from types import SimpleNamespace

from astrbot_douyin_agent.bridge import BrowserError
from astrbot_douyin_agent.mimi_douyin import perception as p
from astrbot_douyin_agent.video_transcription import _Context
from fakes import FakeProvider, FakeContext
from harness import FFMPEG, FFPROBE, PluginFixture, skip_if_no_ffmpeg, stage_media
from test_media_perception import FIXTURES, _media


class MediaHelperTests(PluginFixture):
    @skip_if_no_ffmpeg
    async def test_audio_parts_wraps_real_track_as_data_url(self):
        plugin=await self.start_plugin()
        path=stage_media(self.root,'small.mp4',FIXTURES/'small.mp4')
        parts=await p._audio_parts(plugin,[path])
        self.assertEqual(len(parts),1)
        self.assertTrue(parts[0].file['file_data'].startswith('data:audio/mpeg;base64,'))
        self.assertEqual(await p._audio_parts(plugin,[]),[])

    @skip_if_no_ffmpeg
    async def test_audio_parts_skips_silent_video(self):
        plugin=await self.start_plugin()
        import subprocess
        code=subprocess.run([str(FFMPEG),'-hide_banner','-loglevel','error','-f','lavfi',
            '-i','testsrc=duration=1:size=160x120:rate=5','-c:v','libx264','-preset','ultrafast',
            '-crf','35','-y',_media('silent.mp4')],capture_output=True)
        self.assertEqual(code.returncode,0)
        parts=await p._audio_parts(plugin,[_media('silent.mp4')])
        self.assertEqual(parts,[])

    @skip_if_no_ffmpeg
    async def test_visual_paths_copies_video_stream_without_audio(self):
        plugin=await self.start_plugin()
        path=stage_media(self.root,'small.mp4',FIXTURES/'small.mp4')
        result=await p._visual_paths(plugin,[path])
        self.assertEqual(len(result),1)
        self.assertTrue(Path(result[0]).is_file())
        self.assertIn('-vision.mp4',result[0])

    @skip_if_no_ffmpeg
    async def test_media_process_raises_on_unreadable_file(self):
        garbage=Path(self.root)/'garbage.bin'
        garbage.write_bytes(b'this is not media')
        with self.assertRaisesRegex(BrowserError,'音轨读取失败'):
            await p._media_process(str(FFPROBE),'-v','error','-show_entries','stream=codec_type',
                                   '-of','json',str(garbage))


class SplitAudioTranscribeTests(PluginFixture):
    @skip_if_no_ffmpeg
    async def test_transcribe_runs_two_requests_and_merges_audio(self):
        plugin=await self.start_plugin({'video_separate_audio':True})
        path=stage_media(self.root,'small.mp4',FIXTURES/'small.mp4')
        plugin.context.llm_script=[
            {'summary':'画面描述','key_facts':[],'onscreen_text':'','meaning':'','uncertain':[]},
            {'audio':'有人说话','uncertain':['背景音不确定']}]
        result=await p.transcribe_video(plugin,[{'path':path}])
        self.assertEqual(result['audio'],'有人说话')
        self.assertIn('背景音不确定',result['uncertain'])
        self.assertEqual(len(plugin.context.llm_calls),2)


class _FakeProc:
    def __init__(self,out):
        self._out=out;self.returncode=None
    async def communicate(self,input=None):
        self.returncode=0
        return self._out.encode('utf-8'),b''
    def kill(self):self.returncode=-9
    async def wait(self):return 0


class VmDegradeTests(PluginFixture):
    """VM 直连通道里百炼返回不合规范时的降级矩阵（requests 走 ssh 边界脚本）。"""

    def _fake_ssh(self,content):
        async def fake_exec(*args,**kwargs):
            command=' '.join(map(str,args))
            if 'md5sum' in command:
                return _FakeProc('abc123  /opt/douyin_llm.py')
            return _FakeProc(json.dumps({'choices':[{'message':{'content':content}}]}))
        return fake_exec

    async def _vm_transcribe(self,content):
        plugin=await self.start_plugin({'browser_remote_cdp':'root@127.0.0.1:2222',
                                        'video_separate_audio':False})
        path=stage_media(self.root,'small.mp4',FIXTURES/'small.mp4')
        Path(str(path)+'.vmpath').write_text('/vm/remote/video.mp4',encoding='utf-8')
        provider=FakeProvider(model='qwen-vl-max')
        provider.api_base='https://fake.example/v1'
        plugin.context.providers['vl-provider']=provider
        fake_exec=self._fake_ssh(content)
        previous=os.getcwd()
        if os.name=='nt':os.chdir('C:/')  # 请求文件固定写 /tmp/...（Windows 潜伏缺陷，已记录）
        try:
            with unittest.mock.patch('asyncio.create_subprocess_exec',fake_exec):
                return await p.transcribe_video(plugin,[{'path':path}])
        finally:
            os.chdir(previous)

    @skip_if_no_ffmpeg
    async def test_vm_prose_response_degrades_to_plain_summary(self):
        result=await self._vm_transcribe('这不是JSON，就是一段普通文字描述。')
        self.assertIn('普通文字描述',result['summary'])
        self.assertTrue(any('未按约定JSON返回' in item for item in result['uncertain']))

    @skip_if_no_ffmpeg
    async def test_vm_empty_content_falls_back_to_raw_payload(self):
        result=await self._vm_transcribe('')
        self.assertTrue(result['summary'])
        self.assertTrue(any('非约定JSON' in item for item in result['uncertain']))

    @skip_if_no_ffmpeg
    async def test_vm_wrong_types_are_patched_into_schema(self):
        content=json.dumps({'onscreen_text':['字','幕'],'summary':'画面有字幕',
                            'key_facts':'单条事实','uncertain':'没听清'},ensure_ascii=False)
        result=await self._vm_transcribe(content)
        self.assertEqual(result['onscreen_text'],'字、幕')
        self.assertEqual(result['key_facts'],['单条事实'])
        self.assertEqual(result['uncertain'],['没听清'])

    @skip_if_no_ffmpeg
    async def test_llm_branch_ultimate_degrade_keeps_raw_text(self):
        plugin=await self.start_plugin({'video_separate_audio':False})
        path=stage_media(self.root,'small.mp4',FIXTURES/'small.mp4')
        plugin.context.llm_script=['{"summary":123}']
        result=await p.transcribe_video(plugin,[{'path':path}])
        self.assertIn('123',result['summary'])
        self.assertTrue(any('降级' in item for item in result['uncertain']))


class OpenAiOfficialBranchTests(unittest.IsolatedAsyncioTestCase):
    def _official_provider(self,completion):
        from astrbot.core.provider.sources.openai_source import ProviderOpenAIOfficial
        provider=object.__new__(ProviderOpenAIOfficial)
        provider.provider_config={'custom_extra_body':{'tools':['x'],'tool_choice':'auto'}}
        provider.get_model=lambda:'gpt-4o-mini'
        provider.client=SimpleNamespace(chat=SimpleNamespace(completions=SimpleNamespace(
            create=unittest.mock.AsyncMock(return_value=completion))))
        return provider

    def _message(self):
        from astrbot_douyin_agent.mimi_douyin.wire import Message as WireMessage
        from astrbot_douyin_agent.mimi_douyin.wire import TextPart
        return WireMessage(role='user',content=[TextPart(text='请描述画面')])

    async def _run(self,provider,completion):
        ctx=FakeContext();ctx.providers['vl-provider']=provider
        wrapper=_Context(ctx)
        return await wrapper.llm_generate(chat_provider_id='vl-provider',
                                          contexts=[self._message()],max_tokens=100)

    async def test_official_provider_returns_completion_text(self):
        completion=SimpleNamespace(choices=[SimpleNamespace(message=SimpleNamespace(
            content='画面中有字幕',tool_calls=None))])
        provider=self._official_provider(completion)
        result=await self._run(provider,completion)
        self.assertEqual(result.completion_text,'画面中有字幕')
        create=provider.client.chat.completions.create
        self.assertEqual(create.call_args.kwargs['tool_choice'],'none')
        self.assertEqual(create.call_args.kwargs['tools'],[])
        self.assertNotIn('tools',create.call_args.kwargs['extra_body'])

    async def test_official_provider_rejects_bad_completions(self):
        provider=self._official_provider(SimpleNamespace(choices=[]))
        with self.assertRaisesRegex(BrowserError,'候选内容'):
            await self._run(provider,provider.client.chat.completions.create.return_value)
        provider=self._official_provider(SimpleNamespace(choices=[SimpleNamespace(message=SimpleNamespace(
            content='x',tool_calls=[SimpleNamespace()]))]))
        with self.assertRaisesRegex(BrowserError,'工具调用'):
            await self._run(provider,provider.client.chat.completions.create.return_value)
        provider=self._official_provider(SimpleNamespace(choices=[SimpleNamespace(message=SimpleNamespace(
            content=[{'type':'text','text':'分段'},{'type':'text','text':'文字'}],tool_calls=None))]))
        result=await self._run(provider,provider.client.chat.completions.create.return_value)
        self.assertEqual(result.completion_text,'分段文字')
        provider=self._official_provider(SimpleNamespace(choices=[SimpleNamespace(message=SimpleNamespace(
            content='   ',tool_calls=None))]))
        with self.assertRaisesRegex(BrowserError,'没有返回可用'):
            await self._run(provider,provider.client.chat.completions.create.return_value)


if __name__=='__main__':
    unittest.main()
