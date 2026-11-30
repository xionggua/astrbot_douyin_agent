#!/usr/bin/env python3
"""真实冒烟：在真实的 AstrBot 里加载本仓库的插件，走真实登录与插件接口。

给 CI 用，也可手动运行。脚本自己建一次性环境、启动真实的 AstrBot、逐项断言，最后自行停止并清理。
安全边界：只监听 127.0.0.1、随机空闲端口、一次性随机密码；只和本脚本自己启动的本机后台通信，
不访问任何外部网站；有副作用的接口（安装 Playwright/Chromium、虚拟屏安装与启动、真正打开浏览器）
一律不调用。

用法：
    python smoke/real_astrbot_smoke.py                  # CI：把仓库复制进临时目录，与线上的目录形态一致
    python smoke/real_astrbot_smoke.py --deploy link    # 本地快速调试：目录联接/符号链接，不复制文件
    python smoke/real_astrbot_smoke.py --coverage 数据文件   # 顺带统计冒烟跑到的插件代码覆盖率
退出码：0 全部通过；1 有失败项；2 环境不满足。

--deploy link 的限制：AstrBot 发现插件页面时会把插件目录解析成真实路径，链接会让它认为
页面不在插件目录之下，所以页面相关的检查在 link 模式下会被跳过。
"""
import argparse
import importlib.metadata
import json
import os
import platform
import re
import secrets
import shutil
import signal
import socket
import subprocess
import sys
import tempfile
import time
import urllib.error
import urllib.parse
import urllib.request
from pathlib import Path

REPO=Path(__file__).resolve().parents[1]
PLUGIN_NAME='astrbot_douyin_agent'
PAGE_NAME='接入设置'
HOST='127.0.0.1'
LLM_TOOLS={'douyin_search_watch','douyin_watch_recommended','douyin_comment_watched','douyin_like_watched',
           'douyin_read_comments','douyin_recent_watched','douyin_share_watched'}
PLUGIN_ROUTES={'status':['GET'],'control':['POST'],'video/transcribe':['POST'],
               'setup/status':['GET'],'setup/browse':['POST'],'setup/save':['POST'],'setup/install':['POST'],
               'setup/install/status':['GET'],'vscreen/status':['GET'],'vscreen/stop':['POST'],
               'context/status':['GET'],'context/conversations':['POST'],'context/settings':['POST'],
               'context/link':['POST'],'group/settings':['POST']}
# 调用会让插件按需启动浏览器工作进程（只待命，不打开浏览器），单独作为一项检查，不放进无副作用的通用探测
WORKER_ROUTE='setup/conversation/select'
DEPENDENCIES={'node','playwright','browser','ffmpeg','ffprobe'}
# 与 deploy.yml 的打包排除项保持一致：测试和线上加载的是同一份文件集合
COPY_IGNORE=shutil.ignore_patterns('.git','.venv','.venv-*','.ci-venv','node_modules','__pycache__','.pytest_cache',
                                   '.ruff_cache','.coverage','*.pyc','data','docs','tests','smoke','scripts','assets','.gitea')
NOT_FOUND='未找到该路由'


class NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self,*args,**kwargs):return None # 后台跳到别处时不跟随


class Response:
    def __init__(self,status,raw):
        self.status=status;self.raw=raw
        try:self.body=json.loads(raw.decode('utf-8'))
        except ValueError:self.body=None


class Client:
    """只和本脚本自己启动的本机后台通信：协议、主机、端口写死，路径必须是站内路径。"""
    def __init__(self,port):
        self.port=port;self.token=None;self.password=''
        self.opener=urllib.request.build_opener(NoRedirect)
    def url(self,path):
        target=urllib.parse.urlsplit(urllib.parse.urljoin('http://%s:%d/'%(HOST,self.port),str(path)))
        if (target.scheme!='http' or target.hostname!=HOST or target.port!=self.port
                or target.username or target.password or not target.path.startswith('/')):
            raise ValueError('只允许访问本脚本启动的本机后台，已拒绝：%s'%str(path)[:200])
        return urllib.parse.urlunsplit((target.scheme,target.netloc,target.path,target.query,''))
    def fetch(self,method,path,payload=None,token=False):
        headers={'Content-Type':'application/json'} if payload is not None else {}
        bearer=self.token if token is True else (None if token is False else token)
        if bearer:headers['Authorization']='Bearer '+bearer
        data=None if payload is None else json.dumps(payload).encode('utf-8')
        request=urllib.request.Request(self.url(path),data=data,method=method,headers=headers)
        try:
            with self.opener.open(request,timeout=30) as response:return Response(response.status,response.read())
        except urllib.error.HTTPError as error:return Response(error.code,error.read())
    def plugin(self,suffix,method=None,payload=None,token=True):
        return self.fetch(method or PLUGIN_ROUTES[suffix][0],'/api/plug/%s/%s'%(PLUGIN_NAME,suffix),payload,token)


class Smoke:
    def __init__(self):
        self.results=[]
    def run(self,name,check):
        try:
            detail=check()
            self.results.append(('PASS',name,detail or ''))
        except AssertionError as error:self.results.append(('FAIL',name,str(error)))
        except Exception as error: # 任何意外都算失败，不让冒烟半途崩掉
            self.results.append(('FAIL',name,'%s: %s'%(type(error).__name__,error)))
        state,name,detail=self.results[-1]
        print('  [%s] %s%s'%('通过' if state=='PASS' else '失败',name,' —— '+detail if detail else ''),flush=True)
    def skip(self,name,why):
        self.results.append(('SKIP',name,why));print('  [跳过] %s —— %s'%(name,why),flush=True)


def free_port():
    with socket.socket() as probe:
        probe.bind((HOST,0));return probe.getsockname()[1]


def deploy_plugin(root,mode):
    target=root/'data'/'plugins'/PLUGIN_NAME
    target.parent.mkdir(parents=True,exist_ok=True)
    if mode=='copy':shutil.copytree(REPO,target,ignore=COPY_IGNORE)
    elif os.name=='nt':
        import _winapi
        _winapi.CreateJunction(str(REPO),str(target))
    else:os.symlink(str(REPO),str(target),target_is_directory=True)
    return target


def remove_plugin_link(target):
    # 只摘掉链接本身。绝不能对链接做 rmtree：那会顺着链接删到仓库里去。
    if os.path.lexists(target):
        if os.name=='nt':os.rmdir(target)
        else:os.unlink(target)


def read_log(path):
    try:return path.read_text(encoding='utf-8',errors='replace')
    except OSError:return ''


def wait_until_ready(client,process,timeout):
    deadline=time.time()+timeout
    while time.time()<deadline:
        if process.poll() is not None:raise RuntimeError('AstrBot 启动过程中退出，退出码 %s'%process.returncode)
        try:
            response=client.fetch('POST','/api/auth/login',{'username':'astrbot','password':client.password})
            token=(response.body or {}).get('data',{}).get('token') if response.status==200 else None
            if token:client.token=token;return
        except OSError:pass # 端口还没起来
        time.sleep(1)
    raise RuntimeError('%d 秒内 AstrBot 没有就绪'%timeout)


def stop_astrbot(process):
    """尽量优雅停止。返回 (是否发出了停止信号, 说明)。

    Windows 用 Ctrl+Break：它对新建进程组生效且只发给该组。子进程通过启动包装把
    Ctrl+Break 转成正常的键盘中断异常，从而走 AstrBot 的完整关闭流程——直接发送
    Ctrl+Break 会被系统终止进程，覆盖率等退出清理来不及执行；Ctrl+C 对新建进程组
    默认被禁用，发不进去。Linux 直接对进程组发 SIGINT。"""
    if process.poll() is not None:return True,'进程已自行退出'
    if os.name=='nt':
        try:process.send_signal(signal.CTRL_BREAK_EVENT)
        except (OSError,ValueError) as error:return False,'当前终端无法向子进程发送停止信号（%s）'%error
        return True,'Ctrl+Break'
    try:os.killpg(process.pid,signal.SIGINT)
    except OSError:process.send_signal(signal.SIGINT)
    return True,'SIGINT'


def main(argv=None):
    parser=argparse.ArgumentParser(description='在真实的 AstrBot 里对插件做真实冒烟。')
    parser.add_argument('--deploy',choices=('copy','link'),default='copy',help='插件放进临时环境的方式，默认 copy')
    parser.add_argument('--timeout',type=int,default=120,help='等待 AstrBot 启动的秒数')
    parser.add_argument('--keep',action='store_true',help='结束后保留临时目录，便于排查')
    parser.add_argument('--coverage',metavar='FILE',help='把冒烟期间插件代码的覆盖率数据写到这个文件')
    args=parser.parse_args(argv)

    try:astrbot_version=importlib.metadata.version('astrbot')
    except importlib.metadata.PackageNotFoundError:
        print('环境不满足：当前 Python 没有安装 AstrBot，无法做真实冒烟。');return 2
    if args.deploy=='link' and args.coverage:
        print('环境不满足：--coverage 需要配合 --deploy copy（覆盖率要按真实文件路径统计）。');return 2

    root=Path(tempfile.mkdtemp(prefix='astrbot-smoke-')).resolve()
    process=None;log_path=root/'astrbot.log';smoke=Smoke()
    print('真实冒烟开始：AstrBot %s，Python %s，%s，插件部署方式=%s'%(astrbot_version,platform.python_version(),
          platform.system(),args.deploy),flush=True)
    try:
        client=Client(free_port());client.password='Smoke-'+secrets.token_hex(8)
        env={key:value for key,value in os.environ.items()
             if not key.startswith('ASTRBOT_') and not key.startswith('DASHBOARD_')}
        env.update(PYTHONUTF8='1',PYTHONIOENCODING='utf-8',PYTHONUNBUFFERED='1',
                   DASHBOARD_HOST=HOST,DASHBOARD_PORT=str(client.port))
        subprocess.run([sys.executable,'-m','astrbot.cli','init','--yes'],cwd=root,check=True,timeout=120,
                       env={**env,'ASTRBOT_DASHBOARD_INITIAL_PASSWORD':client.password},
                       stdout=subprocess.DEVNULL,stderr=subprocess.DEVNULL)
        target=deploy_plugin(root,args.deploy)

        # Windows 下经过一个几行的启动包装：把 Ctrl+Break 转成正常中断，保证停止时
        # 走 AstrBot 的完整关闭流程（覆盖率等退出清理需要这次正常退出）
        if os.name=='nt':
            wrapper=root/'_sigbreak_run.py'
            wrapper.write_text('import runpy,sys,signal\n'
                               "signal.signal(signal.SIGBREAK, signal.default_int_handler)\n"
                               "sys.argv=['astrbot','run']\n"
                               "runpy.run_module('astrbot.cli',run_name='__main__')\n",encoding='utf-8')
            entry=str(wrapper)
        else:entry=None
        if args.coverage:
            command=[sys.executable,'-m','coverage','run','--source=%s'%target,
                     '--data-file=%s'%Path(args.coverage).resolve(),*([entry] if entry else ['-m','astrbot.cli','run'])]
        else:
            command=[sys.executable,*([entry] if entry else ['-m','astrbot.cli','run'])]
        with log_path.open('wb') as log:
            process=subprocess.Popen(command,cwd=root,env=env,stdout=log,stderr=subprocess.STDOUT,
                                     creationflags=subprocess.CREATE_NEW_PROCESS_GROUP if os.name=='nt' else 0,
                                     start_new_session=os.name!='nt')
        wait_until_ready(client,process,args.timeout)
        print('AstrBot 已就绪（%s:%d），开始逐项检查：'%(HOST,client.port),flush=True)

        def plugin_row():
            body=client.fetch('GET','/api/plugin/get',token=True).body
            return next((row for row in (body or {}).get('data') or [] if row.get('name')==PLUGIN_NAME),{})
        def setup_status():return client.plugin('setup/status').body.get('data') or {}
        def control(action,payload=None):
            return client.plugin('control','POST',{'action':action} if payload is None else payload).body or {}

        def check_boot():
            log=read_log(log_path)
            assert '[抖音Agent] 接入已加载' in log,'启动日志里没有出现插件的加载成功标记'
            assert 'Removed module data.plugins.%s'%PLUGIN_NAME not in log,'AstrBot 加载插件后把它移除了（加载失败）'
            return '加载成功标记已出现'
        def check_login():
            wrong=client.fetch('POST','/api/auth/login',{'username':'astrbot','password':'Wrong-'+secrets.token_hex(6)})
            assert wrong.status==401,'错误密码竟然登录成功'
            assert client.plugin('status',token=False).status==401,'不带登录凭证也能调用插件接口'
            assert client.plugin('status',token='not-a-real-token').status==401,'伪造的登录凭证也能调用插件接口'
            return '错误密码、无凭证、伪造凭证均被拒绝'
        def check_registered():
            row=plugin_row()
            assert row.get('activated') is True,'插件没有被启用'
            version=re.search(r'^version:\s*(\S+)',(REPO/'metadata.yaml').read_text(encoding='utf-8'),re.M)[1]
            assert row.get('version')==version,'后台登记的版本 %r 与 metadata.yaml 的 %r 不一致'%(row.get('version'),version)
            return '已启用，版本 %s'%version
        def check_tools():
            registered=set(re.findall(r'Added llm tool: (douyin_\w+)',read_log(log_path)))
            assert registered==LLM_TOOLS,'注册的 AI 工具不符：缺 %s，多 %s'%(sorted(LLM_TOOLS-registered),sorted(registered-LLM_TOOLS))
            return '%d 个 AI 工具全部注册'%len(registered)
        def check_routes():
            missing=[suffix for suffix,methods in PLUGIN_ROUTES.items()
                     if (client.plugin(suffix,methods[0],{} if methods[0]=='POST' else None).body or {}).get('message')==NOT_FOUND]
            assert not missing,'接口没有挂上：%s'%missing
            assert (client.plugin('no/such/route','GET').body or {}).get('message')==NOT_FOUND,'不存在的接口应当返回「%s」'%NOT_FOUND
            return '%d 个接口全部挂载，未知接口有明确回应'%len(PLUGIN_ROUTES)
        def check_fresh_state():
            data=client.plugin('status').body.get('data') or {}
            assert data.get('state')=='not_bound','全新安装的状态应为「未绑定」，实际 %r'%data.get('state')
            assert data.get('auto_reply_enabled') is False and data.get('binding') is None,'全新安装不应开启自动回复或带有绑定'
            assert data.get('browser_running') is False,'没有打开过浏览器，却报告浏览器在运行'
            assert data.get('session_id')=='' and data.get('pending_messages')=={} and data.get('recent_jobs')==[],'全新安装不应有会话、待处理消息或任务记录'
            media=Path(str(data.get('media_dir',''))).resolve()
            assert media.is_relative_to(root),'视频保存目录应落在本插件的运行目录内，实际 %s'%media
            return '状态、目录均符合全新安装'
        def check_dependencies():
            data=setup_status();rows={row['id']:row for row in data.get('dependencies',[])}
            assert set(rows)==DEPENDENCIES,'依赖清单不符：%s'%sorted(rows)
            if shutil.which('node'):
                assert rows['node'].get('ready') is True,'系统里有 Node.js，插件却没检测到'
            ready={name for name,row in rows.items() if row.get('ready')}
            assert data.get('browser_ready') is (DEPENDENCIES-{'ffmpeg','ffprobe'}<=ready),'「浏览器就绪」与依赖检测结果不一致'
            assert data.get('video_ready') is ({'ffmpeg','ffprobe'}<=ready),'「视频处理就绪」与依赖检测结果不一致'
            assert data.get('remote_cdp') is False,'全新安装不应处于远程浏览器模式'
            assert data.get('system')==platform.system(),'系统识别为 %r'%data.get('system')
            assert (data.get('bot') or {}).get('state')=='not_bound' and data.get('autonomy_enabled') is False,'设置页的状态与插件状态不一致'
            return '依赖检测如实反映本机：就绪 %s；未就绪 %s'%(','.join(sorted(ready)) or '无','、'.join(sorted(DEPENDENCIES-ready)) or '无')
        def check_guards():
            ready={row['id'] for row in setup_status().get('dependencies',[]) if row.get('ready')}
            expected={}
            if not {'playwright','browser'}&ready:expected['open']='浏览器依赖未就绪'
            expected.update({'watch_recommended':'请先开启自主浏览开关。','browse_until_share':'请先开启自主浏览开关。',
                             'index_pending_videos':'请先绑定私信。','no_such_action':'可用操作'})
            for action,message in expected.items():
                body=control(action)
                assert body.get('status')=='error' and str(body.get('message','')).startswith(message),\
                    '操作 %s 应提示「%s」，实际 %s'%(action,message,json.dumps(body,ensure_ascii=False)[:160])
            assert control(None,['不是','对象']).get('message')=='请求格式应为对象。','格式错误的请求应当被拒绝'
            play=control('play_status').get('data') or {}
            assert play.get('uses_existing_proactive_schedule') is False and play.get('proactive_tools')==[],\
                '没装主动消息插件，不应报告主动消息能力可用'
            return '%d 项前置条件校验都给出了正确的引导'%len(expected)
        def check_settings():
            body=client.plugin('setup/save','POST',{}).body or {}
            assert body.get('message')=='请填写视频保存目录，留空使用默认目录。','保存设置缺少必填项时没有提示'
            body=client.plugin('setup/save','POST',{'media_dir':'','max_download_mb':'abc'}).body or {}
            assert body.get('message')=='作品下载大小上限应为整数。','非数字的下载上限没有被拦截'
            body=client.plugin('setup/save','POST',{'media_dir':'','max_download_mb':123,'account_display_name':'冒烟测试',
                                                    'group_mention_names':'甲, 乙'}).body or {}
            assert body.get('status')=='ok','合法的设置保存失败：%s'%body.get('message')
            assert (body.get('data') or {}).get('max_download_mb')==123,'保存结果没有回显新的下载上限'
            data=setup_status()
            assert data.get('account_display_name')=='冒烟测试' and data.get('group_mention_names')==['甲','乙'],'保存后设置页没有反映出新设置'
            restored=client.plugin('setup/save','POST',{'media_dir':'','account_display_name':'','group_mention_names':''}).body or {}
            assert restored.get('status')=='ok','恢复默认设置失败：%s'%restored.get('message')
            assert setup_status().get('max_download_mb')==123,'未改动的设置在再次保存后被重置了'
            return '非法输入被拦截，合法设置保存并生效'
        def check_context_settings():
            body=client.plugin('context/settings','POST',{'enabled':'yes'}).body or {}
            assert body.get('message')=='共享上下文开关应为布尔值。','非法的共享上下文开关没有被拦截'
            body=client.plugin('context/settings','POST',{'enabled':True,'max_messages':12}).body or {}
            assert body.get('status')=='ok' and ((body.get('data') or {}).get('settings') or {}).get('max_messages')==12,'共享上下文设置没有保存成功'
            assert (client.plugin('context/status').body.get('data') or {}).get('settings',{}).get('max_messages')==12,'共享上下文设置没有生效'
            client.plugin('context/settings','POST',{'enabled':False})
            body=client.plugin('context/link','POST',{'action':'add','target_session':'napcat:FriendMessage:1'}).body or {}
            assert body.get('message')=='请先绑定一个抖音私聊或群聊。','未绑定时关联对话应当被拒绝'
            data=client.plugin('context/conversations','POST',{}).body.get('data') or {}
            assert data.get('conversations')==[] and data.get('total')==0,'全新的 AstrBot 不应有可选对话'
            body=client.plugin('setup/browse','POST',{}).body or {}
            assert body.get('status')=='ok' and isinstance((body.get('data') or {}).get('directories'),list),'目录浏览接口没有返回目录列表'
            return '共享上下文与目录浏览行为正确'
        def check_side_effect_guards():
            body=client.plugin('setup/install','POST',{'component':'nope'}).body or {}
            assert body.get('message')=='请选择 Playwright 或 Chromium。','未指定组件时不应触发安装'
            assert (client.plugin('vscreen/status').body.get('data') or {}).get('running') is False,'没有启动过虚拟屏，却报告在运行'
            body=client.plugin('video/transcribe','POST',{}).body or {}
            assert body.get('message')=='请提供插件视频缓存目录中的 video_path。','转述接口缺少参数时没有提示'
            return '安装、虚拟屏、转述接口的入参校验正确'
        def check_page_listed():
            pages=plugin_row().get('pages')
            assert pages==[PAGE_NAME],'后台登记的插件页面应为 [%s]，实际 %r'%(PAGE_NAME,pages)
            return '设置页已被后台发现'
        def check_page_served():
            # 新式路由挂在 /api/v1 下（页面资源路径由后台自己拼出来，冒烟里以返回值为准）
            path='/api/v1/plugins/%s/views/%s'%(PLUGIN_NAME,urllib.parse.quote(PAGE_NAME))
            entry=client.fetch('GET',path,token=True).body or {}
            assert entry.get('status')=='ok','后台没有给出设置页入口：%s'%entry.get('message')
            base=str((entry.get('data') or {}).get('content_path','')).split('?')[0]
            assert '/_t/' in base and base.endswith('/'),'设置页入口地址格式异常：%s'%base
            page=client.fetch('GET',base,token=True);script=client.fetch('GET',base+'app.js',token=True);style=client.fetch('GET',base+'style.css',token=True)
            assert page.status==200 and '抖音接入设置' in page.raw.decode('utf-8','replace'),'设置页内容没有取到'
            assert script.status==200 and len(script.raw)>1000 and style.status==200 and len(style.raw)>100,'设置页的脚本或样式没有取到'
            bridge=client.fetch('GET','/api/v1/plugins/page-bridge-sdk.js',token=True)
            assert bridge.status==200 and b'window.AstrBotPluginPage' in bridge.raw,'后台没有提供设置页脚本依赖的桥接对象'
            return '页面、脚本、样式、后台桥接对象均可加载'
        def check_worker():
            assert shutil.which('node'),'本机没有 Node.js'
            body=client.plugin(WORKER_ROUTE,'POST',{}).body or {}
            assert body.get('status')=='error' and body.get('message') and body.get('message')!=NOT_FOUND,\
                '浏览器还没打开时，选择会话应返回明确的原因，实际 %s'%json.dumps(body,ensure_ascii=False)[:160]
            running=client.plugin('status').body.get('data',{}).get('browser_running')
            assert running is True,'调用过后，浏览器工作进程应处于待命状态'
            return '工作进程已按需启动并待命，未打开浏览器时的操作返回了明确原因'
        def check_shutdown(signalled,how):
            assert signalled,'%s，没能验证正常停止'%how
            normal=(0,) if os.name=='nt' else (0,-signal.SIGINT)
            assert process.returncode in normal,'收到 %s 后退出码异常：%s'%(how,process.returncode)
            if args.coverage:
                assert Path(args.coverage).exists(),'覆盖率数据没有写出（进程没有正常退出）'
                return '通过 %s 正常停止，覆盖率数据已写出'%how
            return '通过 %s 正常停止'%how

        smoke.run('插件在真实的 AstrBot 里加载成功',check_boot)
        smoke.run('后台登录校验生效',check_login)
        smoke.run('插件已启用且版本正确',check_registered)
        smoke.run('AI 工具全部注册',check_tools)
        smoke.run('全新安装的初始状态正确',check_fresh_state)
        smoke.run('依赖检测与实际环境一致',check_dependencies)
        smoke.run('前置条件不满足时给出正确引导',check_guards)
        smoke.run('插件接口全部挂载',check_routes)
        smoke.run('接入设置可以保存并生效',check_settings)
        smoke.run('接入设置可以保存并生效',check_settings)
        smoke.run('共享上下文与目录浏览正确',check_context_settings)
        smoke.run('有副作用的接口不会被误触发',check_side_effect_guards)
        if shutil.which('node'):smoke.run('浏览器工作进程能按需启动并规范回应',check_worker)
        else:smoke.skip('浏览器工作进程能按需启动并规范回应','本机没有 Node.js')
        if args.deploy=='copy':
            smoke.run('后台能发现「接入设置」页面',check_page_listed)
            smoke.run('「接入设置」页面能打开',check_page_served)
        else:
            why='插件以链接方式部署，AstrBot 发现不了链接内的页面；CI 默认的 copy 模式会检查'
            smoke.skip('后台能发现「接入设置」页面',why);smoke.skip('「接入设置」页面能打开',why)

        signalled,how=stop_astrbot(process)
        try:process.wait(timeout=30)
        except subprocess.TimeoutExpired:process.kill();process.wait(timeout=10)
        smoke.run('AstrBot 收到停止信号后正常退出',lambda:check_shutdown(signalled,how))
    except Exception as error:
        smoke.results.append(('FAIL','冒烟过程本身出错','%s: %s'%(type(error).__name__,error)))
        print('  [失败] 冒烟过程本身出错 —— %s: %s'%(type(error).__name__,error),flush=True)
        if process and process.poll() is None:process.kill();process.wait(timeout=10)
        for line in [line for line in read_log(log_path).splitlines() if line.strip()][-12:]:print('    | '+line[:200],flush=True)
    finally:
        if args.keep:print('临时目录已保留：%s'%root,flush=True)
        else:
            if args.deploy=='link':
                # link 模式必须先摘掉链接，否则 rmtree 会顺着链接删进仓库
                try:remove_plugin_link(target)
                except (OSError,NameError,UnboundLocalError) as error:print('警告：没能摘掉插件链接：%s'%error,flush=True)
            if args.deploy=='link' and 'target' in vars() and os.path.lexists(target):
                print('警告：插件链接仍在，为避免误删仓库，临时目录未清理：%s'%root,flush=True)
            else:
                shutil.rmtree(root,ignore_errors=True)
                if os.path.lexists(root):print('警告：临时目录没能清理干净：%s'%root,flush=True)
    failed=[name for state,name,_ in smoke.results if state=='FAIL']
    print('真实冒烟结束：通过 %d，跳过 %d，失败 %d'%(sum(state=='PASS' for state,_,_ in smoke.results),
          sum(state=='SKIP' for state,_,_ in smoke.results),len(failed)),flush=True)
    return 1 if failed else 0


if __name__=='__main__':
    sys.exit(main())
