"""Offline Codex Responses fixture. Run inside a disposable network-disabled container."""
import json
import os
import subprocess
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
import shutil
from audit_spawn import audit

requests = []
done = threading.Event()
class Handler(BaseHTTPRequestHandler):
    def log_message(self, *args):
        pass

    def do_POST(self):
        raw = self.rfile.read(int(self.headers['Content-Length']))
        data = json.loads(raw)
        requests.append(data)
        n = len(requests)
        s = str(data['input'])
        child = data['client_metadata']['thread_id'] != requests[0]['client_metadata']['thread_id']
        if n == 1:
            assert 'fork_turns' in s
        if child:
            children.append(data['input'])
        self.send_response(200)
        self.send_header('Content-Type','text/event-stream')
        self.end_headers()
        def emit(event, **fields):
            payload = json.dumps(dict(type='response.'+event, **fields))
            self.wfile.write(('data: '+payload+'\n\n').encode())
        response = dict(id='resp_'+str(n))
        emit('created',response=response)
        if child and len(children) == 1:
            cmd = 'test "$CODEX_THREAD_ID" = '+data['client_metadata']['thread_id']+' && test -r /task/PROMPT.md && PM_AGENT=lookup ./pm handoff lookup'
            item = dict(type='custom_tool_call',name='exec',call_id='call2',
                        input='text(await tools.exec_command({cmd:'+json.dumps(cmd)+'}))')
        elif n == 1:
            item = dict(type='custom_tool_call',name='exec',call_id='parent_call',
                        input='text(await tools.exec_command({cmd:"cat /tmp/history"}))')
        elif n == 2:
            args = dict(task_name='lookup', message='CHILD_TASK: run PM_AGENT=lookup ./pm handoff lookup')
            if mode == 'none':
                args['fork_turns'] = 'none'
            item = dict(type='function_call',namespace='collaboration',name='spawn_agent',arguments=json.dumps(args),call_id='call1')
        else:
            if not child:
                done.wait(6)
            else:
                done.set()
            item = dict(type='message',role='assistant',content=[dict(type='output_text',text='done')])
        emit('output_item.done',item=item)
        emit('completed',response=response)

server = ThreadingHTTPServer(('127.0.0.1',0),Handler)
threading.Thread(target=server.serve_forever,daemon=True).start()
shutil.copytree('/src/work','/work',ignore=shutil.ignore_patterns('state','__pycache__'))
os.chdir('/work')
Path('/task').mkdir()
shutil.copyfile('/src/task/PROMPT.md','/task/PROMPT.md')
spec = dict(benchmark_id='smoke',base_import='Semantic_Base.Semantic_Root',
            contracts=[dict(id='c0001',name='demo',statement='lemma demo: "True"',context=[])])
Path('/task/benchmark.json').write_text(json.dumps(spec))
Path('/tmp/history').write_text('PRIVATE_RESULT' * 500)
subprocess.run(['./pm','plan','lookup'],check=True,stdout=subprocess.DEVNULL)
Path('/home/fixture').mkdir()
env = dict(PATH=os.environ['PATH'],HOME='/tmp',CODEX_HOME='/home/fixture',OPENAI_API_KEY='fixture')
args = ['/runtime/codex','exec','--skip-git-repo-check','--json','--dangerously-bypass-approvals-and-sandbox',
        '--model','gpt-6.3-astra','-c','features.multi_agent=true','-c','features.multi_agent_v2=false',
        '-c','agents.max_depth=1','-c','agents.max_threads=1','-c','model_provider="fixture"',
        '-c','model_providers.fixture={name="fixture",base_url="http://127.0.0.1:%s/v1",wire_api="responses"}'%server.server_port]
for mode in ('omitted','none'):
    env['CODEX_HOME'] = '/home/fixture/' + mode
    Path(env['CODEX_HOME']).mkdir()
    requests.clear()
    children = []
    done.clear()
    p = subprocess.run(args+['PARENT_PRIVATE'],env=env,capture_output=True,text=True,timeout=25)
    assert p.returncode == 0 and len(children) == 2, (p.stderr[-500:],p.stdout[-800:])
    first = json.dumps(children[0])
    assert 'CHILD_TASK' in first
    assert ('PARENT_PRIVATE' in first) == ('PRIVATE_RESULT' in first) == (mode == 'omitted')
    output = str(children[-1][-1])
    assert 'open_ids' in output and 'c0001' in output, output[-500:]
    report = audit(Path(env['CODEX_HOME']))
    assert report['spawns'] == {mode: 1} and report['passed'] == (mode == 'none'), report
    print(mode, 'parent tool output inherited:', 'PRIVATE_RESULT' in first,
          'first input JSON bytes:',len(first),'handoff OK')
