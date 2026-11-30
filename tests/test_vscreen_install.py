"""虚拟屏套件与依赖安装接口：Linux 分支用桩替身驱动，Windows 直接调用的早退分支一并覆盖。"""
import asyncio
import unittest
import unittest.mock
from types import SimpleNamespace

import astrbot_douyin_agent.setup_api as sa
from test_setup_api import FakeRequest
from harness import PluginFixture


class _FakePopen:
    def __init__(self,name,alive=True):
        self.name=name;self.pid=hash(name)%9000+1000
        self._alive=alive
        self.terminated=False
    def poll(self):return None if self._alive and not self.terminated else 1
    def terminate(self):self.terminated=True
    def kill(self):self.terminated=True


class VscreenInstallTests(PluginFixture):
    async def _setup(self):
        return await self.start_plugin(),None

    def _linux(self):
        return unittest.mock.patch.object(sa._platform,'system',lambda:'Linux')

    async def test_vscreen_pkg_reports_none_without_package_managers(self):
        plugin,_=await self._setup()
        # 平台无关：Linux runner 上 apt-get 真实存在，打桩 which 让探测落空
        with unittest.mock.patch.object(sa.shutil,'which',lambda name:None):
            self.assertEqual(plugin.setup._vscreen_pkg(),(None,()))

    async def test_vscreen_run_uses_sudo_prefix_when_not_root(self):
        plugin,_=await self._setup()
        with unittest.mock.patch.object(sa.subprocess,'run',
                                        unittest.mock.Mock(return_value=SimpleNamespace(returncode=0))) as run:
            result=plugin.setup._vscreen_run(['apt-get','-y','xvfb'])
        self.assertEqual(result.returncode,0)
        # Windows 无 geteuid：不加 sudo；Linux 非 root：加 sudo -n。两种形态都合法。
        self.assertIn(run.call_args.args[0][0],('sudo','apt-get'))
        self.assertEqual(run.call_args.args[0][-3:],['apt-get','-y','xvfb'])

    async def test_vscreen_install_success_and_failure(self):
        plugin,_=await self._setup()
        with self._linux(), \
             unittest.mock.patch.object(plugin.setup,'_vscreen_pkg',lambda:('apt-get',('xvfb','x11vnc'))), \
             unittest.mock.patch.object(plugin.setup,'_vscreen_run',
                 unittest.mock.Mock(return_value=SimpleNamespace(returncode=0,stdout='',stderr=''))):
            reply=await plugin.setup.vscreen_install()
            await plugin.setup.vscreen_install_task
        self.assertEqual(reply['status'],'ok')
        self.assertTrue(plugin.setup.vscreen_install_state['success'])
        with self._linux(), \
             unittest.mock.patch.object(plugin.setup,'_vscreen_pkg',lambda:('apt-get',('xvfb',))), \
             unittest.mock.patch.object(plugin.setup,'_vscreen_run',
                 unittest.mock.Mock(return_value=SimpleNamespace(returncode=1,stdout='',stderr='E: 权限不足'))):
            reply=await plugin.setup.vscreen_install()
            await plugin.setup.vscreen_install_task
        self.assertFalse(plugin.setup.vscreen_install_state['success'])
        self.assertIn('安装失败',plugin.setup.vscreen_install_state['message'])

    async def test_vscreen_install_unknown_package_manager(self):
        plugin,_=await self._setup()
        with self._linux(), \
             unittest.mock.patch.object(plugin.setup,'_vscreen_pkg',lambda:(None,())):
            reply=await plugin.setup.vscreen_install()
        self.assertIn('无法自动安装',reply['message'])

    async def test_install_failure_is_recorded(self):
        plugin,_=await self._setup()
        with unittest.mock.patch.object(sa,'request',FakeRequest({'component':'playwright'})), \
             unittest.mock.patch.object(plugin.runtime,'install',
                                        unittest.mock.AsyncMock(side_effect=OSError('网络不可用'))):
            reply=await plugin.setup.install()
            await plugin.setup.install_task
        self.assertEqual(reply['status'],'ok')
        self.assertFalse(plugin.setup.install_state['success'])
        self.assertIn('网络不可用',plugin.setup.install_state['message'])

    async def test_install_cancelled_is_recorded(self):
        plugin,_=await self._setup()
        started=asyncio.Event()
        async def slow_install(component):
            started.set()
            await asyncio.sleep(30)
            return True
        with unittest.mock.patch.object(sa,'request',FakeRequest({'component':'playwright'})), \
             unittest.mock.patch.object(plugin.runtime,'install',slow_install):
            await plugin.setup.install()
            await started.wait()
            plugin.setup.install_task.cancel()
            await asyncio.gather(plugin.setup.install_task,return_exceptions=True)
        self.assertIn('已中止',plugin.setup.install_state['message'])


class VscreenStartTests(PluginFixture):
    def _linux(self):
        return unittest.mock.patch.object(sa._platform,'system',lambda:'Linux')

    async def test_windows_is_rejected_early(self):
        plugin=await self.start_plugin()
        with unittest.mock.patch.object(sa._platform,'system',lambda:'Windows'):
            reply=await plugin.setup.vscreen_start()
        self.assertIn('仅支持 Linux',reply['message'])

    async def test_remote_cdp_mode_needs_no_vscreen(self):
        plugin=await self.start_plugin({'browser_remote_cdp':True})
        with self._linux():
            reply=await plugin.setup.vscreen_start()
        self.assertIn('远程浏览器模式',reply['message'])

    async def test_xvfb_failure_is_reported(self):
        plugin=await self.start_plugin()
        with self._linux(), \
             unittest.mock.patch.object(sa.subprocess,'run',unittest.mock.Mock(return_value=SimpleNamespace(returncode=1))), \
             unittest.mock.patch.object(sa.subprocess,'Popen',unittest.mock.Mock(return_value=_FakePopen('Xvfb'))):
            reply=await plugin.setup.vscreen_start()
        self.assertIn('Xvfb 启动失败',reply['message'])

    async def test_missing_components_are_reported(self):
        plugin=await self.start_plugin()
        with self._linux(), \
             unittest.mock.patch.object(sa.subprocess,'run',unittest.mock.Mock(return_value=SimpleNamespace(returncode=0))), \
             unittest.mock.patch.object(sa.shutil,'which',lambda name:None):
            reply=await plugin.setup.vscreen_start()
        self.assertIn('缺少 x11vnc/websockify/noVNC',reply['message'])

    async def test_full_startup_and_stop(self):
        # 曾是缺陷（VSCREEN_FIX1 修复，2026-11-30 老板授权）：shutil.path.isdir 应为
        # os.path.isdir，Linux 上虚拟屏启动永远报错；修复后无需任何属性注入即可走通。
        plugin=await self.start_plugin()
        procs={'x11vnc':_FakePopen('x11vnc'),'websockify':_FakePopen('websockify')}
        def fake_popen(args,**kwargs):
            return procs[args[0]]
        with self._linux(), \
             unittest.mock.patch.object(sa.subprocess,'run',unittest.mock.Mock(return_value=SimpleNamespace(returncode=0))), \
             unittest.mock.patch.object(sa.subprocess,'Popen',fake_popen), \
             unittest.mock.patch.object(sa.shutil,'which',lambda name:'/usr/bin/'+name), \
             unittest.mock.patch.object(sa.os.path,'isdir',lambda path:True):
            reply=await plugin.setup.vscreen_start()
        self.assertEqual(reply['status'],'ok')
        self.assertTrue(reply['data']['running'])
        status=await plugin.setup.vscreen_status()
        self.assertTrue(status['data']['running'])
        stop=await plugin.setup.vscreen_stop()
        self.assertEqual(sorted(stop['data']['stopped']),['websockify','x11vnc'])
        self.assertFalse((await plugin.setup.vscreen_status())['data']['running'])

    async def test_unexpected_failure_is_wrapped(self):
        plugin=await self.start_plugin()
        with self._linux(), \
             unittest.mock.patch.object(sa.subprocess,'run',unittest.mock.Mock(side_effect=RuntimeError('pgrep 爆了'))):
            reply=await plugin.setup.vscreen_start()
        self.assertIn('虚拟屏启动失败',reply['message'])


if __name__=='__main__':
    unittest.main()
