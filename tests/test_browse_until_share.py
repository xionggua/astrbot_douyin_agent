"""自主刷抖音的分享判定与整轮流程（此前 0% 覆盖）。

产品规则（老板 2026-11-30 拍板）：没有画像时不分享是正确行为——随意分享会污染记忆与用户画像。
下面的测试把这条规则钉住：判 skip 就保持沉默，整轮不做任何"保底分享"，也不多发一次判定请求。
"""
import contextlib
import io
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

from mimi_douyin.activities import ActivityEngine
from mimi_douyin.errors import BrowserError
from mimi_douyin.perception import SHARE_JUDGE_PROMPT, _judge_profile, judge_share
from mimi_douyin.transport import Ledger

PEER='罐头'
POST_BASE=7300000000000000000

def video(n):return 'https://www.douyin.com/video/'+str(POST_BASE+n)
def post_id(n):return str(POST_BASE+n)
def transcript(n):return {'summary':'视频'+str(n)}
def vm(content):return {'choices':[{'message':{'content':content}}]}

def owner(**config):
    ctx=SimpleNamespace(get_provider_by_id=lambda pid:SimpleNamespace(get_model=lambda:'qwen-vl'))
    return SimpleNamespace(config={'video_provider_id':'vl',**config},context=ctx)

def prompt_of(mock):return mock.await_args.args[3][0].content[0].text

def judge_returning(mapping,errors=()):
    """按转述摘要末位数字给出判定的 judge_share 替身；errors 里的序号模拟判定请求失败。"""
    async def judge(own,tr,profile=''):
        n=int(tr['summary'][-1])
        if n in errors:return {'decision':'skip','reason':'判定失败默认划过：OSError'}
        return {'decision':mapping.get(n,'skip'),'reason':'r'+str(n)}
    return AsyncMock(side_effect=judge)

def actions(scenario):return [call.args[0] for call in scenario.browser.call.await_args_list]


class Scenario:
    """真实 Ledger + 脚本化 browser：browse 依次吐出视频，share_card 记下收到的链接。"""
    def __init__(self,count,config=None):
        self.temp=tempfile.TemporaryDirectory()
        self.ledger=Ledger(Path(self.temp.name)/'ledger.db')
        self.config={'autonomy_enabled':True,**(config or {})}
        self.binding={'peer':{'key':'peer-key','name':PEER}}
        self.media_dir=self.temp.name;self.ffmpeg_binary='ffmpeg';self.ffprobe_binary='ffprobe'
        self.inbox=SimpleNamespace(next=lambda:None)
        self.interrupted=False;self.interrupt_after=None;self.fail_perceive_at=None
        self.shared=[]
        self.browser=SimpleNamespace(call=AsyncMock(side_effect=self.call))
        self.sources=[{'state':'watched','post_id':post_id(n),'source':video(n)} for n in range(1,count+1)]
        self.engine=ActivityEngine(self,perceive=self.perceive)
    def _capture(self,snapshot):return self.interrupted
    def close(self): # Windows 下不关连接，临时目录清理时 ledger.db 删不掉
        self.ledger.close();self.temp.cleanup()
    async def perceive(self,own,sources):
        key=sources[0]['post_id']
        if self.fail_perceive_at==key:raise BrowserError('视频转述接口调用失败')
        if self.interrupt_after==key:self.interrupted=True
        return transcript(int(key[-1]))
    async def call(self,action,args=None,timeout=30):
        if action=='browse':return self.sources.pop(0) if self.sources else {'state':'skipped','reason':'没有更多'}
        if action=='snapshot':return {'ready':True,'peer':{'key':'peer-key'},'items':[]}
        if action=='share_card':self.shared.append(args['url']);return {'state':'shared','peer':args['peer']}
        if action in ('read_comments','like'):return {'state':'ok'}
        raise AssertionError('unexpected browser action '+action)


class JudgeShareTests(unittest.IsolatedAsyncioTestCase):
    async def test_missing_provider_is_skip_without_model_call(self):
        with patch('mimi_douyin.perception._vm_generate',AsyncMock()) as gen:
            decision=await judge_share(owner(video_provider_id=''),transcript(1))
        assert decision=={'decision':'skip','reason':'未配置判定模型。'}
        gen.assert_not_awaited()

    async def test_no_profile_sends_the_plain_prompt_only(self):
        # 产品规则：没有画像时不给判定模型任何"按普遍兴趣放宽"的补充说明
        with patch('mimi_douyin.perception._vm_generate',
                   AsyncMock(return_value=vm('{"decision":"skip","reason":"拿不准"}'))) as gen:
            decision=await judge_share(owner(),transcript(1),'')
        assert prompt_of(gen)==SHARE_JUDGE_PROMPT+str(transcript(1))
        assert decision=={'decision':'skip','reason':'拿不准'}

    async def test_profile_is_injected_into_the_prompt(self):
        with patch('mimi_douyin.perception._vm_generate',
                   AsyncMock(return_value=vm('{"decision":"share","reason":"对味"}'))) as gen:
            decision=await judge_share(owner(),transcript(1),'喜欢猫')
        assert prompt_of(gen)==SHARE_JUDGE_PROMPT+chr(10)+'【对方画像（真实长期记忆，判定参考，禁止凭空脑补对方状态）】喜欢猫'+str(transcript(1))
        assert decision=={'decision':'share','reason':'对味'}

    async def test_decision_is_lowercased_and_reason_kept(self):
        with patch('mimi_douyin.perception._vm_generate',
                   AsyncMock(return_value=vm('```json\n{"decision":"SHARE","reason":"很对味"}\n```'))):
            decision=await judge_share(owner(),transcript(1),'')
        assert decision=={'decision':'share','reason':'很对味'}

    async def test_unknown_decision_is_skip(self):
        with patch('mimi_douyin.perception._vm_generate',
                   AsyncMock(return_value=vm('{"decision":"repost","reason":"x"}'))):
            decision=await judge_share(owner(),transcript(1),'')
        assert decision=={'decision':'skip','reason':'x'}

    async def test_unparseable_response_is_skip_with_raw_snippet(self):
        with patch('mimi_douyin.perception._vm_generate',AsyncMock(return_value=vm('好的，这条不错'))):
            decision=await judge_share(owner(),transcript(1),'')
        assert decision=={'decision':'skip','reason':'judge未能解析，raw:好的，这条不错'}

    async def test_empty_response_names_response_type(self):
        with patch('mimi_douyin.perception._vm_generate',AsyncMock(return_value={})):
            decision=await judge_share(owner(),transcript(1),'')
        assert decision=={'decision':'skip','reason':'judge响应异常:dict'}

    async def test_model_failure_is_skip(self):
        with patch('mimi_douyin.perception._vm_generate',AsyncMock(side_effect=OSError('ssh'))):
            decision=await judge_share(owner(),transcript(1),'')
        assert decision=={'decision':'skip','reason':'判定失败默认划过：OSError'}


class BrowseUntilShareTests(unittest.IsolatedAsyncioTestCase):
    def scenario(self,count,config=None):
        made=Scenario(count,config);self.addCleanup(made.close);return made

    async def run_round(self,scenario,judge,videos=5,minutes=20):
        with patch('mimi_douyin.perception._judge_profile',AsyncMock(return_value='')), \
             patch('mimi_douyin.perception.judge_share',judge), contextlib.redirect_stdout(io.StringIO()) as out:
            result=await scenario.engine.browse_until_share(scenario,max_videos=videos,max_minutes=minutes)
        return result,out.getvalue()

    async def test_direct_share_ends_round_immediately(self):
        s=self.scenario(5)
        result,_=await self.run_round(s,judge_returning({2:'share'}))
        assert result['shared']['url']==video(2) and result['shared']['judge_reason']=='r2'
        assert (result['watched'],result['liked'])==(2,0)
        assert s.shared==[video(2)]

    async def test_no_profile_all_skipped_stays_silent_with_no_fallback(self):
        # 产品规则：没有画像、全部判 skip → 整轮沉默。不多发判定请求，不保底分享。
        s=self.scenario(3);judge=judge_returning({})
        result,out=await self.run_round(s,judge)
        assert result=={'shared':None,'reason':'exhausted','watched':3,'liked':0}
        assert s.shared==[]
        assert judge.await_count==3
        assert '兜底' not in out

    async def test_likes_are_counted_and_never_shared(self):
        s=self.scenario(3,{'allow_likes':True})
        result,_=await self.run_round(s,judge_returning({1:'like',2:'like',3:'like'}))
        assert result=={'shared':None,'reason':'exhausted','watched':3,'liked':3}
        assert s.shared==[]
        assert actions(s).count('like')==3

    async def test_likes_respect_the_switch(self):
        s=self.scenario(3)  # allow_likes 未开启
        result,_=await self.run_round(s,judge_returning({1:'like',2:'like',3:'like'}))
        assert result=={'shared':None,'reason':'exhausted','watched':3,'liked':0}
        assert 'like' not in actions(s)

    async def test_judge_failures_count_as_skip_and_round_stays_silent(self):
        s=self.scenario(3)
        result,_=await self.run_round(s,judge_returning({},errors=(1,2,3)))
        assert result=={'shared':None,'reason':'exhausted','watched':3,'liked':0}
        assert s.shared==[]

    async def test_user_message_interrupts_without_sharing(self):
        s=self.scenario(3);s.interrupt_after=post_id(1);judge=judge_returning({2:'share',3:'share'})
        result,_=await self.run_round(s,judge)
        assert result=={'shared':None,'interrupted':True,'watched':1,'liked':0}
        assert judge.await_count==1
        assert s.shared==[]

    async def test_single_watch_failure_does_not_abort_the_round(self):
        s=self.scenario(3);s.fail_perceive_at=post_id(2)
        result,out=await self.run_round(s,judge_returning({3:'share'}))
        assert result['shared']['url']==video(3)
        assert (result['watched'],result['liked'])==(2,0)
        assert '[b2s] 单条观看失败跳过:BrowserError' in out

    async def test_time_budget_return_shape(self):
        s=self.scenario(3)
        result,_=await self.run_round(s,judge_returning({}),minutes=-1)
        assert result=={'shared':None,'reason':'budget','watched':0,'liked':0}
        assert actions(s)==[]


class JudgeProfileTests(unittest.IsolatedAsyncioTestCase):
    def own_with_profiles(self,profiles,links=()):
        own=owner();own.config['conversation_links']=list(links)
        own.browser=SimpleNamespace(call=AsyncMock(return_value={'peer':{'key':'pk'}}))
        async def get_profile(scope,persona_id):return profiles.get((scope,persona_id))
        engine=SimpleNamespace(profile_manager=SimpleNamespace(get_profile=get_profile))
        star=SimpleNamespace(activated=True,star_cls=SimpleNamespace(
            initializer=SimpleNamespace(memory_engine=engine)))
        own.context.get_registered_star=lambda name:star
        return own

    async def test_miss_keeps_the_grep_signature(self):
        own=self.own_with_profiles({('mimi-douyin:FriendMessage:pk',None):None},
                                   links=[{'target_session':'napcat:FriendMessage:1','share_memory':True}])
        out=io.StringIO()
        with contextlib.redirect_stdout(out):
            assert await _judge_profile(own)==''
        assert '[b2s] judge画像未命中（scope候选=2），judge 无画像运行' in out.getvalue().splitlines()

    async def test_hit_returns_the_profile_text(self):
        own=self.own_with_profiles({('mimi-douyin:FriendMessage:pk',None):{'profile_json':'喜欢猫和做菜'}})
        out=io.StringIO()
        with contextlib.redirect_stdout(out):
            assert await _judge_profile(own)=='喜欢猫和做菜'
        assert '[b2s] judge画像命中 scope=mimi-douyin:FriendMessage:pk' in out.getvalue()

    async def test_hit_via_linked_session_scope(self):
        own=self.own_with_profiles({('napcat:FriendMessage:1',None):{'profile':'QQ端的画像'}},
                                   links=[{'target_session':'napcat:FriendMessage:1','share_memory':True}])
        out=io.StringIO()
        with contextlib.redirect_stdout(out):
            assert await _judge_profile(own)=='QQ端的画像'
        assert 'napcat:FriendMessage:1' in out.getvalue()
        assert '[b2s] judge画像命中' in out.getvalue()


if __name__=='__main__':
    unittest.main()
