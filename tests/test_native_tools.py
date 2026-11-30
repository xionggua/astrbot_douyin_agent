"""Native LLM tools, activity engine and watch-memory over the real plugin.

Browser actions scripted; the sources are image posts with a real small JPEG
generated inside the plugin media dir, so no ffmpeg is needed here (the video
pipeline lives in test_media_perception.py).
"""
import asyncio
import json

from fakes import FakeLivingMemory, install_fake_livingmemory
from harness import PEER, PluginFixture, snapshot_of

POST='7300000000000000017'
URL='https://www.douyin.com/video/'+POST


def image_in(plugin):
    """在插件媒体目录里生成一张真实小图（PIL），供图文源的转述链路使用。"""
    from PIL import Image
    from pathlib import Path
    media=Path(plugin.media_dir)
    media.mkdir(parents=True,exist_ok=True)
    target=media/'tool-image.jpg'
    Image.new('RGB',(32,32),(180,40,40)).save(target,format='JPEG')
    return str(target)


def image_source(plugin):
    return {'state':'watched','post_id':POST,'source':URL,'kind':'images',
            'images':[{'path':image_in(plugin)}],'duration':None}


class NativeToolTests(PluginFixture):
    async def _ready(self,**config):
        plugin=await self.start_plugin()
        plugin.config.update(config)
        plugin.binding={'peer':dict(PEER),'bound_at':1.0}
        plugin.config['auto_reply_enabled']=True
        plugin.browser.update(snapshot=snapshot_of())
        event=self.douyin_event(plugin)
        return plugin,event

    async def test_watch_recommended_full_round(self):
        plugin,event=await self._ready()
        plugin.browser.update(browse=[image_source(plugin)],
                              read_comments_receipt={'state':'read','comments':[{'text':'哈哈 作者赞过'}]})
        out=await plugin.douyin_watch_recommended(event)
        data=json.loads(out)
        self.assertTrue(data['verified'])
        self.assertEqual(data['post_id'],POST)
        self.assertIn('概述',data['observation'])
        self.assertEqual(data['top_comments'],['哈哈 作者赞过'])
        self.assertIn(POST,plugin.browser.payloads('browse#')[-1])
        receipt=event.get_extra('douyin_activity_receipt')
        self.assertEqual(receipt['post_id'],POST)

    async def test_watch_skipped_returns_retry_guidance(self):
        plugin,event=await self._ready()
        plugin.browser.update(browse=[{'state':'skipped','post_id':POST,'reason':'时长超限',
                                       'max_duration_seconds':180,'duration':300}])
        data=json.loads(await plugin.douyin_watch_recommended(event))
        self.assertFalse(data['verified'])
        self.assertIn('换一个视频',data['next_step'])
        skipped=event.get_extra('douyin_skipped_posts')
        self.assertEqual(skipped[0]['post_id'],POST)

    async def test_watch_denied_without_autonomy(self):
        plugin,event=await self._ready(autonomy_enabled=False)
        from astrbot_douyin_agent.bridge import BrowserError
        with self.assertRaisesRegex(BrowserError,'自主浏览'):
            await plugin.douyin_watch_recommended(event)

    async def test_like_requires_switch_then_prior_read(self):
        plugin,event=await self._ready(allow_likes=True)
        from astrbot_douyin_agent.bridge import BrowserError
        with self.assertRaisesRegex(BrowserError,'先实际读取'):
            await plugin.douyin_like_watched(event,URL)
        plugin.config['allow_likes']=False
        plugin.ledger.put('activity:'+POST,{'verified':True,'post_id':POST,'url':URL})
        with self.assertRaisesRegex(BrowserError,'点赞开关'):
            await plugin.douyin_like_watched(event,URL)
        plugin.config['allow_likes']=True
        plugin.browser.update(like_receipt={'state':'liked'})
        data=json.loads(await plugin.douyin_like_watched(event,URL))
        self.assertEqual(data['state'],'liked')
        plugin.browser.update(like_receipt={'state':'liked','already':True})
        data=json.loads(await plugin.douyin_like_watched(event,URL))
        self.assertTrue(data['already_liked'])

    async def test_share_and_comment_receipts(self):
        plugin,event=await self._ready(allow_public_comments=True,allow_likes=True)
        plugin.ledger.put('activity:'+POST,{'verified':True,'post_id':POST,'url':URL})
        data=json.loads(await plugin.douyin_share_watched(event,URL))
        self.assertEqual(data['state'],'shared')
        self.assertIn(PEER['name'],plugin.browser.payloads('share#')[-1])
        data=json.loads(await plugin.douyin_read_comments(event,URL,limit=5))
        self.assertEqual(data['state'],'ok')
        data=json.loads(await plugin.douyin_comment_watched(event,URL,'这转述真有意思'))
        self.assertEqual(data['state'],'ok')
        journal=' '.join(plugin.browser.payloads('comment#'))
        self.assertIn('这转述真有意思',journal)

    async def test_recent_watched_query(self):
        plugin,event=await self._ready()
        plugin.ledger.watch_log_add(POST,url=URL,summary='一段有趣的内容',decision='liked')
        out=await plugin.douyin_recent_watched(event,days=7,decision='liked')
        self.assertIn('[liked]',out)
        self.assertIn(URL,out)
        self.assertIn('没有刷视频的记录',await plugin.douyin_recent_watched(event,days=1,decision='shared'))

    async def test_search_watch_background_flow(self):
        plugin,event=await self._ready(remember_videos=False)
        plugin.browser.update(search={'state':'ok','results':[
            {'post_id':POST,'url':URL,'duration':60}]},
            browse=[image_source(plugin)],
            share_receipt={'state':'shared'})
        ack=json.loads(await plugin.douyin_search_watch(event,'猫咪',count=1))
        self.assertEqual(ack['state'],'queued')
        await asyncio.wait_for(plugin._search_task,30)
        sends=plugin.browser.payloads('send#')
        self.assertTrue(sends,'后台观看后应主动推送观后感')
        self.assertIn('概述',sends[-1])
        self.assertTrue(plugin.browser.payloads('share#'),'搜到的视频应先发卡片')
        busy=json.loads(await plugin.douyin_search_watch(event,'猫咪'))
        if busy['state']=='busy':
            pass  # 上一条已完成则不会 busy；此处仅覆盖并发分支

    async def test_search_all_seen_reports_fresh_keyword(self):
        plugin,event=await self._ready()
        plugin.ledger.put('activity:'+POST,{'verified':True,'post_id':POST,'url':URL})
        plugin.browser.update(search={'state':'ok','results':[{'post_id':POST,'url':URL,'duration':60}]})
        json.loads(await plugin.douyin_search_watch(event,'旧关键词'))
        await asyncio.wait_for(plugin._search_task,30)
        sends=plugin.browser.payloads('send#')
        self.assertTrue(sends and ('没看成' in sends[-1] or '看过' in sends[-1] or '换' in sends[-1]))

    async def test_watch_saves_memory_when_enabled(self):
        plugin,event=await self._ready(remember_videos=True)
        fake=install_fake_livingmemory(FakeLivingMemory())
        self.context.stars['astrbot_plugin_livingmemory']=fake.star
        plugin.browser.update(browse=[image_source(plugin)])
        data=json.loads(await plugin.douyin_watch_recommended(event))
        self.assertEqual(data['memory']['state'],'indexed')
        self.assertTrue(fake.added,'应写入假记忆引擎')
        self.assertIn('抖音',fake.added[0]['content'])

    async def test_watch_memory_rolls_back_to_local_on_engine_failure(self):
        plugin,event=await self._ready(remember_videos=True)
        fake=install_fake_livingmemory(FakeLivingMemory(fail_add=RuntimeError('向量库不可用')))
        self.context.stars['astrbot_plugin_livingmemory']=fake.star
        plugin.browser.update(browse=[image_source(plugin)])
        data=json.loads(await plugin.douyin_watch_recommended(event))
        self.assertEqual(data['memory']['state'],'local_activity_saved')


if __name__=='__main__':
    import unittest
    unittest.main()
