"""Real loopback Hub + outbound Agent used by integration and browser tests."""
from __future__ import annotations
import contextlib, json, os, subprocess, sys, time, uuid
from pathlib import Path
import httpx
from hub.store import Store
from shared.crypto import password_hash, token
from shared.util import atomic_json

BASE = Path(__file__).resolve().parent.parent


def fixture_http_client(base_url):
    """Keep fixture auth state without pooling idle control-side connections.

    Browser actions can leave the test client's connections idle for long periods.
    Each control request gets a fresh connection; errors still surface without
    replaying requests. The browser and product HTTP transports are unchanged.
    """
    return httpx.Client(
        base_url=base_url, timeout=35, trust_env=False,
        limits=httpx.Limits(max_connections=100, max_keepalive_connections=0),
    )


def wait_for(fn, timeout=12):
    end=time.monotonic()+timeout
    last=None
    while time.monotonic()<end:
        try:
            result=fn()
            if result: return result
        except Exception as exc: last=exc
        time.sleep(.1)
    raise AssertionError(f"Condition timed out: {last}")


def wait_for_bound_port(process, receipt, timeout=45):
    end=time.monotonic()+timeout
    while time.monotonic()<end:
        code=process.poll()
        if code is not None:
            raise AssertionError(f'Fixture Hub exited with code {code}; inspect its hub.log')
        if receipt.exists():
            value=json.loads(receipt.read_text())['port']
            if type(value) is not int or not 1 <= value <= 65535:
                raise AssertionError('Fixture Hub published an invalid port')
            return value
        time.sleep(.1)
    raise AssertionError('Fixture Hub did not publish a bound port; inspect its hub.log')


def wait_for_hub(process,url,timeout=45):
    """Probe the same owned child within a bounded cold-import budget.

    Concurrent Chromium/WebKit matrices can starve a cold Python import beyond
    12 seconds. Never restart a failed child or query an environmental proxy.
    """
    end=time.monotonic()+timeout
    last='no response'
    with httpx.Client(timeout=1,trust_env=False) as client:
        while time.monotonic()<end:
            code=process.poll()
            if code is not None:
                raise AssertionError(f'Fixture Hub exited with code {code}; inspect its hub.log')
            try:
                response=client.get(url+'/healthz')
                last=f'HTTP {response.status_code}: {response.text[:160]}'
                data=response.json()
                if response.status_code==200 and isinstance(data,dict) and data.get('status')=='ok':
                    return
            except (httpx.HTTPError,ValueError) as exc:
                last=type(exc).__name__
            time.sleep(.1)
    raise AssertionError(f'Fixture Hub did not become healthy within {timeout}s: {last}; inspect its preserved hub.log')


def wait_for_agent(process, is_online, timeout=45):
    """Observe one owned Agent through bounded cold-start/reconnect latency."""
    end = time.monotonic() + timeout
    last = 'not online'
    while time.monotonic() < end:
        code = process.poll()
        if code is not None:
            raise AssertionError(f'Fixture Agent exited with code {code}; inspect its agent.log')
        try:
            if is_online():
                return
            last = 'not online'
        except (httpx.HTTPError, ValueError) as exc:
            last = type(exc).__name__
        time.sleep(.1)
    raise AssertionError(f'Fixture Agent did not become online within {timeout}s: {last}; inspect its preserved agent.log')


def _mcp_sse_result(response, request_id):
    """Hub emits keepalive comments and exactly one final JSON-RPC message."""
    assert response.status_code == 200, response.status_code
    accepted = {v.strip().lower() for v in response.request.headers.get('accept', '').split(',')}
    assert {'application/json', 'text/event-stream'} <= accepted, 'unnegotiated MCP stream'
    stream = response.content.decode('utf-8').replace('\r\n', '\n').replace('\r', '\n')
    assert stream.endswith('\n\n'), 'truncated MCP stream'
    messages = []
    for block in stream.split('\n\n'):
        fields = [line for line in block.split('\n') if line and not line.startswith(':')]
        if not fields:
            continue
        assert fields[0] in ('event: message', 'event:message'), 'unexpected MCP event'
        data = fields[1:]
        assert data and all(line.startswith('data:') for line in data), 'invalid MCP event'
        messages.append(json.loads('\n'.join(line[5:].removeprefix(' ') for line in data)))
    assert len(messages) == 1, 'expected one MCP terminal frame'
    body = messages[0]
    assert isinstance(body, dict) and body.get('jsonrpc') == '2.0'
    assert type(body.get('id')) is type(request_id) and body['id'] == request_id
    assert 'error' not in body, body.get('error')
    assert isinstance(body.get('result'), dict)
    return body['result']


class Stack:
    def __init__(self, directory):
        self.directory=Path(directory); self.directory.mkdir(parents=True,exist_ok=True)
        self.port=0
        self.url=f'http://127.0.0.1:{self.port}'
        self.password='Integration-only-'+token(18)
        self.root=self.directory/'projects'; self.root.mkdir()
        self.projectalpha=self.root/'ProjectAlpha'; self.projectalpha.mkdir()
        self.projectgamma=self.root/'ProjectGamma'; self.projectgamma.mkdir()
        self.projectbeta=self.root/'ProjectBeta'; self.projectbeta.mkdir()
        for path in (self.projectalpha,self.projectgamma,self.projectbeta):
            (path/'src').mkdir(); (path/'tests').mkdir()
            (path/'README.md').write_text('# '+path.name+'\n\nIntegration fixture, not user repository.\n',encoding='utf-8')
            (path/'src'/'main.py').write_text('"""Local development workspace."""\n\ndef greeting(name: str) -> str:\n    return f"Hello, {name}!"\n\nif __name__ == "__main__":\n    print(greeting("CodePier"))\n',encoding='utf-8')
            (path/'tests'/'test_main.py').write_text('def test_example():\n    assert 2 + 2 == 4\n',encoding='utf-8')
            (path/'.env').write_text('SECRET=never-return-this\n')
            subprocess.run(['git','init','-q',str(path)],check=True,capture_output=True)
            subprocess.run(['git','-C',str(path),'add','README.md','src','tests'],check=True,capture_output=True)
            subprocess.run(['git','-C',str(path),'-c','user.name=CodePier Test','-c','user.email=codepier@example.invalid','commit','-qm','Initial test fixture'],check=True,capture_output=True)
        self.hubdir=self.directory/'hub-data'
        store=Store(self.hubdir)
        store.execute('INSERT INTO users VALUES (?,?,?,?)',(uuid.uuid4().hex,'admin',password_hash(self.password),time.time())); store.close()
        self.hub_log=(self.directory/'hub.log').open('w'); self.agent_log=(self.directory/'agent.log').open('w')
        self.env={**os.environ,'HUB_PUBLIC_URL':self.url,'MCP_PUBLIC_URL':self.url,'HUB_DATA_DIR':str(self.hubdir),'PYTHONUNBUFFERED':'1'}
        self.hub=None; self.agent=None
        self.start_hub()
        self.client=fixture_http_client(self.url)
        self.login()
        r=self.client.post('/api/devices',json={'name':'Demo Device','hub_url':self.url}); self.must(r)
        self.pairing=r.json()['pairing']; self.device=self.pairing['device_id']
        self.config_path=self.directory/'agent-config'/'config.json'
        self.config={**self.pairing,'state_dir':str(self.directory/'agent-state'),'allowed_roots':[{'path':str(self.root),'writable':True,'allow_tasks':True}],
          'tasks':{
            'smoke':{'command':[sys.executable,'-u','-c','print("PASS: local task completed")'],'projects':['ProjectAlpha','ProjectGamma','ProjectBeta'],'timeout':15,'description':'本机示例检查'},
            'slow':{'command':[sys.executable,'-u','-c','import time; print("STARTED",flush=True); time.sleep(20); print("DONE")'],'projects':['ProjectAlpha'],'timeout':60},
            'timeout':{'command':[sys.executable,'-u','-c','import time; print("WAIT"); time.sleep(10)'],'projects':['ProjectAlpha'],'timeout':1},
            'failure':{'command':[sys.executable,'-u','-c','import sys; print("EXPECTED FAILURE"); sys.exit(3)'],'projects':['ProjectAlpha'],'timeout':5}
          }}
        atomic_json(self.config_path,self.config); self.start_agent()
        self.projects=[]
        for p in (self.projectalpha,self.projectgamma,self.projectbeta):
            self.projects.append(self.create_project({'alias':p.name,'root':str(p),'device_id':self.device,'description':p.name+' 本地联调示例','mode':'write','allow_tasks':True}))
        self.project=self.projects[0]
        r=self.client.post('/api/grants',json={'label':'ChatGPT · integration fixture','scopes':['read','write','execute'],'projects':[p['id'] for p in self.projects],'days':1});self.must(r)
        self.pat=r.json()['token'];self.grant=r.json()['grant_id']
    @staticmethod
    def must(r):
        assert r.is_success, f'{r.status_code}: {r.text[:1000]}'
        return r.json()
    def create_project(self, body):
        body={'idempotency_key':uuid.uuid4().hex,**body}
        response=self.client.post('/api/projects',json=body)
        if response.status_code==409 and response.json().get('error',{}).get('code')=='VALIDATION_PENDING':
            operation=self.poll(response.json()['error']['operation_id'],timeout=45)
            assert operation['state']=='succeeded',operation
            response=self.client.post('/api/projects',json=body)
        return self.must(response)
    def login(self):
        r=self.client.post('/api/login',json={'username':'admin','password':self.password});self.must(r);self.client.headers['X-RD-CSRF']=r.json()['csrf']
    def start_hub(self):
        receipt=self.directory/('hub-port-'+uuid.uuid4().hex+'.json')
        self.hub=subprocess.Popen([os.environ.get('CODEPIER_TEST_STACK_PYTHON') or sys.executable,'-m','tests.fixture_hub','--data-dir',str(self.hubdir),'--port',str(self.port),'--receipt',str(receipt)],cwd=BASE,env=self.env,stdout=self.hub_log,stderr=subprocess.STDOUT)
        try:
            self.port=wait_for_bound_port(self.hub,receipt)
            self.url=f'http://127.0.0.1:{self.port}'
            for key in ('HUB_PUBLIC_URL','MCP_PUBLIC_URL'):
                if self.env.get(key)=='http://127.0.0.1:0':
                    self.env[key]=self.url
            wait_for_hub(self.hub,self.url)
        except AssertionError as exc:
            from shared.audit_redaction import redact_text
            details=redact_text((self.directory/'hub.log').read_text(encoding='utf-8',errors='replace'))[-6000:]
            raise AssertionError(f'{exc}\n{details}') from exc
    def start_agent(self):
        # A killed child can remain online in the Hub until its socket closes.
        # Drain that connection before accepting online as the new child's readiness.
        if self.agent is not None and self.agent.poll() is not None:
            wait_for(lambda:not any(d['id']==self.device and d['online'] for d in self.client.get('/api/devices').json().get('devices',[])),timeout=16)
        self.agent=subprocess.Popen([os.environ.get('CODEPIER_TEST_STACK_PYTHON') or sys.executable,'-m','agent','--config',str(self.config_path),'run'],cwd=BASE,env=self.env,stdout=self.agent_log,stderr=subprocess.STDOUT)
        try:
            wait_for_agent(self.agent, lambda:any(d['id']==self.device and d['online']
                           for d in self.client.get('/api/devices',timeout=1).json().get('devices',[])))
        except AssertionError as exc:
            from shared.audit_redaction import redact_text
            details=redact_text((self.directory/'agent.log').read_text(encoding='utf-8',errors='replace'))[-6000:]
            raise AssertionError(f'{exc}\n{details}') from exc
    def stop_agent(self):
        if getattr(self,'agent',None) and self.agent.poll() is None:
            self.agent.terminate()
            try:self.agent.wait(timeout=8)
            except subprocess.TimeoutExpired:self.agent.kill();self.agent.wait()
    def call(self,name,args=None,raw=False):
        r=self.client.post('/api/tools/call',json={'tool':name,'arguments':args or {}})
        return r if raw else self.must(r)
    def fs(self,name,**args): return self.call(name,{'project':'ProjectAlpha',**args})
    def rpc(self,method,params=None,token_value=None,id=1,headers=None,*,url='/mcp'):
        h={'Accept':'application/json, text/event-stream','Content-Type':'application/json','Authorization':'Bearer '+(token_value or self.pat),'MCP-Protocol-Version':'2025-11-25',**(headers or {})}
        return self.client.post(url,headers=h,json={'jsonrpc':'2.0','id':id,'method':method,'params':params or {}})
    def mcp(self,name,args=None,token_value=None):
        r=self.rpc('tools/call',{'name':name,'arguments':args or {}},token_value)
        if r.headers.get('content-type', '').partition(';')[0].strip().lower() == 'text/event-stream':
            return _mcp_sse_result(r, request_id=1)
        return self.must(r)['result']
    def poll(self,id,timeout=8):
        return wait_for(lambda:(lambda r:r if r['state'] not in {'running','queued','unknown','reconnecting','cancelling'} else None)(self.client.get('/api/operations/'+id).json()),timeout)
    def close(self):
        self.stop_agent()
        if getattr(self,'hub',None) and self.hub.poll() is None:
            self.hub.terminate()
            try:self.hub.wait(timeout=12)
            except subprocess.TimeoutExpired:self.hub.kill();self.hub.wait()
        if hasattr(self,'client'):self.client.close()
        for name in ('hub_log','agent_log'):
            handle=getattr(self,name,None)
            if handle:handle.close()

@contextlib.contextmanager
def running_stack(directory):
    s=Stack.__new__(Stack)
    try:
        s.__init__(directory)
        yield s
    finally:s.close()
