"""Framework fakes for the integration harness. The plugin code stays real."""
import asyncio
import json
from types import SimpleNamespace


class FakeConfig(dict):
    def __init__(self,*args,**kwargs):
        super().__init__(*args,**kwargs)
        self.saved=[]
    def save_config(self):self.saved.append(dict(self))


class FakeProvider:
    def __init__(self,model='qwen-vl-max'):
        self._model=model
        self.provider_config={'key':'test-key'}
    def get_model(self):return self._model


class FakeTool:
    def __init__(self,name,active=True):
        self.name=name
        self.active=active


class FakeToolbox:
    def __init__(self,tools):
        self.func_list=tools
    def get_tool(self,name):return next((t for t in self.func_list if t.name==name),None)
    def add_tool(self,tool):self.func_list.append(tool)
    def remove_tool(self,name):self.func_list=[t for t in self.func_list if t.name!=name]


class FakeReq:
    def __init__(self,func_tool=None):
        self.extra_user_content_parts=[]
        self.func_tool=func_tool


class FakeContext:
    """AstrBot framework services. Records calls; scripted returns."""
    def __init__(self):
        self.event_queue=asyncio.Queue()
        self.platform_manager=SimpleNamespace(platform_insts=[])
        self.registered_web_apis=[]
        self.providers={'chat-provider':FakeProvider(),'vl-provider':FakeProvider()}
        self.stars={}
        self.conversations={}
        self.llm_calls=[]
        self.llm_script=[]
        self.configs={}
        self.current_provider_id='chat-provider'
        self.tool_manager=FakeToolbox([FakeTool(n) for n in (
            'douyin_watch_recommended','douyin_comment_watched','douyin_like_watched',
            'douyin_read_comments','douyin_share_watched','douyin_search_watch',
            'douyin_recent_watched')])
    def get_event_queue(self):return self.event_queue
    def register_web_api(self,route,handler,methods,scope=''):
        self.registered_web_apis.append((route,handler,methods))
    def get_provider_by_id(self,provider_id):return self.providers.get(str(provider_id))
    async def get_current_chat_provider_id(self,umo):return self.current_provider_id
    def get_registered_star(self,name):return self.stars.get(name)
    def get_config(self,umo):return self.configs.get(umo,{})
    def get_llm_tool_manager(self):return self.tool_manager
    async def llm_generate(self,chat_provider_id=None,contexts=None,max_tokens=None,**kwargs):
        self.llm_calls.append({'provider':chat_provider_id,'contexts':contexts,'max_tokens':max_tokens})
        script=self.llm_script.pop(0) if self.llm_script else {'summary':'默认转述'}
        if isinstance(script,Exception):raise script
        if isinstance(script,str):return SimpleNamespace(role='ok',completion_text=script)
        return SimpleNamespace(role='ok',completion_text=json.dumps(script,ensure_ascii=False))
    async def new_conversation(self,umo,persona_id=None):
        self.conversations[umo]='new-conv';return 'new-conv'
    async def get_curr_conversation_id(self,umo):
        return self.conversations.get(umo,'conv-1')
    async def update_conversation(self,**kwargs):pass
    async def get_conversation(self,*args,**kwargs):return None
    @property
    def conversation_manager(self):return self
    async def get_default_persona_v3(self):return {'name':'默认人格'}


class FakeLivingMemory:
    """LivingMemory stand-in: star + initializer.memory_engine, as real code expects."""
    def __init__(self,storage=None,fail_add=None,search_results=None):
        self.storage=storage if storage is not None else {}
        self.fail_add=fail_add
        self.added=[]
        self.config_manager=SimpleNamespace()
        self.search_results=search_results if search_results is not None else []
        self.star=SimpleNamespace(activated=True,star_cls=self)
        self.initializer=SimpleNamespace(memory_engine=SimpleNamespace(
            db_connection=None,add_memory=self._add,search_memories=self._search))
    async def _add(self,**kwargs):
        if self.fail_add:raise self.fail_add
        doc='mem-%d'%(len(self.added)+1)
        self.added.append(kwargs)
        self.storage[doc]=kwargs
        return doc
    async def _search(self,**kwargs):return self.search_results


def install_fake_livingmemory(fake):
    """Mount fake LivingMemory modules for the real watch_memory importlib imports."""
    import sys,types
    pkg='astrbot_plugin_livingmemory'
    fake.__class__.__module__=pkg+'.plugin'
    scope=types.ModuleType(pkg+'.core.memory_scope')
    scope.is_event_memory_allowed=lambda *a,**k:True
    scope.resolve_memory_scope=lambda *a,**k:'lm:canonical:session'
    scope.linked_private_sessions=lambda *a,**k:['napcat:FriendMessage:900']
    utils=types.ModuleType(pkg+'.core.utils')
    async def get_persona_id(context,event):return 'persona-1'
    utils.get_persona_id=get_persona_id
    shared=types.ModuleType(pkg+'.core.shared_context')
    async def build_shared_context(context,config_manager,target,persona):return '来自QQ侧的背景资料'
    shared.build_shared_context=build_shared_context
    core=types.ModuleType(pkg+'.core')
    core.memory_scope=scope
    core.utils=utils
    core.shared_context=shared
    module=types.ModuleType(pkg)
    module.core=core
    sys.modules.setdefault(pkg,module)
    sys.modules.setdefault(pkg+'.core',core)
    sys.modules.setdefault(pkg+'.core.memory_scope',scope)
    sys.modules.setdefault(pkg+'.core.utils',utils)
    sys.modules.setdefault(pkg+'.core.shared_context',shared)
    return fake
