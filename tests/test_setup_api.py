"""SetupAPI handlers driven directly with a stubbed request object."""
import asyncio
import unittest
import unittest.mock

import astrbot_douyin_agent.setup_api as sa
from harness import PluginFixture, snapshot_of


class FakeRequest:
    def __init__(self,payload):
        self._payload=payload
        self.calls=[]
    async def json(self,default=None):
        self.calls.append(self._payload)
        return self._payload


class SetupApiTests(PluginFixture):
    async def _setup(self):
        plugin=await self.start_plugin()
        plugin.browser.update(snapshot=snapshot_of())
        return plugin,plugin.setup

    async def test_setup_status_aggregates_everything(self):
        plugin,setup=await self._setup()
        data=(await setup.status())['data']
        for key in ('dependencies','bot','install','vscreen','system','models','max_download_mb'):
            self.assertIn(key,data)

    async def test_save_validates_and_persists(self):
        plugin,setup=await self._setup()
        with unittest.mock.patch.object(sa,'request',FakeRequest(None)), \
             unittest.mock.patch.object(plugin.runtime,'install',
                                        unittest.mock.AsyncMock(return_value={'ok':True})):
            bad=await setup.save()
        self.assertIn('请填写视频保存目录',bad['message'])
        fake=FakeRequest({'media_dir':'','max_download_mb':'abc'})
        with unittest.mock.patch.object(sa,'request',fake):
            bad=await setup.save()
        self.assertIn('应为整数',bad['message'])
        fake=FakeRequest({'media_dir':'','max_download_mb':256,'account_display_name':'面板改名',
                          'group_mention_names':'甲,乙','autonomy_enabled':True})
        with unittest.mock.patch.object(sa,'request',fake):
            ok=await setup.save()
        self.assertEqual(ok['status'],'ok')
        self.assertEqual(plugin.config.get('max_download_mb'),256)
        self.assertEqual(plugin.config.get('group_mention_names'),['甲','乙'])
        self.assertTrue(plugin.config.saved)
        fake=FakeRequest({'media_dir':'','max_download_mb':0})
        with unittest.mock.patch.object(sa,'request',fake):
            bad=await setup.save()
        self.assertIn('应在 1',bad['message'])
        self.assertTrue(plugin.config.saved)

    async def test_context_settings_and_link_guards(self):
        plugin,setup=await self._setup()
        fake=FakeRequest({'enabled':'yes'})
        import astrbot_douyin_agent.setup_api as sa
        with unittest.mock.patch.object(sa,'request',fake):
            body=await setup.context_settings()
        self.assertIn('布尔值',body['message'])
        fake=FakeRequest({'enabled':True,'max_messages':50,'max_total_chars':5000})
        with unittest.mock.patch.object(sa,'request',fake):
            body=await setup.context_settings()
        self.assertEqual(body['data']['settings']['max_messages'],50)
        self.assertEqual(plugin.config['shared_context']['max_total_chars'],5000)
        fake=FakeRequest({'enabled':True,'max_messages':1000})
        with unittest.mock.patch.object(sa,'request',fake):
            body=await setup.context_settings()
        self.assertIn('应为 1～100',body['message'])
        plugin.binding={'peer':{'key':'peer-甲','name':'甲'},'bound_at':1.0}
        fake=FakeRequest({'action':'add','target_session':'napcat:FriendMessage:900'})
        with unittest.mock.patch.object(sa,'request',fake):
            body=await setup.context_link()
        self.assertEqual(body['status'],'error')  # LivingMemory 未安装时关联被拒
        fake=FakeRequest({'action':'remove','source_session':'mimi-douyin:FriendMessage:peer-甲'})
        with unittest.mock.patch.object(sa,'request',fake):
            body=await setup.context_link()
        self.assertEqual(body['data'],{'removed':True})

    async def test_group_settings_validation(self):
        plugin,setup=await self._setup()
        import astrbot_douyin_agent.setup_api as sa
        fake=FakeRequest({'context_enabled':True,'reply_probability':'invalid'})
        with unittest.mock.patch.object(sa,'request',fake):
            body=await setup.group_settings()
        self.assertEqual(body['status'],'error')
        fake=FakeRequest({'context_enabled':True,'reply_probability':0.5,'reply_cooldown_seconds':120})
        with unittest.mock.patch.object(sa,'request',fake):
            body=await setup.group_settings()
        self.assertEqual(body['status'],'ok')
        self.assertEqual(plugin.config['group_conversation']['reply_cooldown_seconds'],120)

    async def test_select_conversation_uses_worker(self):
        plugin,setup=await self._setup()
        plugin.browser.update(select_result={'ready':True,
            'peer':{'key':'new-peer','conversation_id':'c-9','conversation_type':'private'},'items':[]})
        fake=FakeRequest({'conversation_id':'c-9'})
        import astrbot_douyin_agent.setup_api as sa
        with unittest.mock.patch.object(sa,'request',fake):
            body=await setup.select_conversation()
        self.assertEqual(body['status'],'ok')
        self.assertEqual(body['data']['peer']['key'],'new-peer')
        self.assertEqual(plugin.browser.payloads('select_conversation')[-1],
                         {'conversation_id':'c-9'})

    async def test_install_and_vscreen_guards(self):
        plugin,setup=await self._setup()
        fake=FakeRequest({'component':'nope'})
        import astrbot_douyin_agent.setup_api as sa
        with unittest.mock.patch.object(sa,'request',fake):
            body=await setup.install()
        self.assertIn('请选择 Playwright',body['message'])
        fake=FakeRequest({'component':'playwright'})
        with unittest.mock.patch.object(sa,'request',fake), \
             unittest.mock.patch.object(plugin.runtime,'install',
                                        unittest.mock.AsyncMock(return_value={'ok':True})):
            body=await setup.install()
            self.assertEqual(body['data']['running'],True)
            for _ in range(100):
                status=await setup.install_status()
                if not status['data'].get('running'):break
                await asyncio.sleep(0.05)
        self.assertTrue(status['data'].get('success'))
        self.assertEqual(status['data'].get('result'),{'ok':True})
        with unittest.mock.patch.object(sa._platform,'system',lambda:'Windows'):
            # 本用例验证的是 Windows 守卫分支；显式钉住平台，Linux runner 上 apt-get 真实存在
            body=await setup.vscreen_install()
            self.assertEqual(body['status'],'error')
            body=await setup.vscreen_start()
            self.assertEqual(body['status'],'error')
            body=await setup.vscreen_stop()
            self.assertEqual(body['status'],'ok')

    async def test_browse_directories(self):
        plugin,setup=await self._setup()
        fake=FakeRequest({'path':str(self.root)})
        import astrbot_douyin_agent.setup_api as sa
        with unittest.mock.patch.object(sa,'request',fake):
            body=await setup.browse()
        self.assertEqual(body['status'],'ok')
        names=[row['name'] for row in body['data']['directories']]
        self.assertIn('plugin_data',names)


if __name__=='__main__':
    unittest.main()
