import json
import os
from pathlib import Path
import sqlite3
import subprocess
import sys
import tempfile
import threading
import unittest
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

APP = ([os.environ["BUGBOO_TEST_CLI"]] if os.environ.get("BUGBOO_TEST_CLI")
       else [sys.executable, '-I', '-m', 'bugboo_reviewer'])


def fixture(root):
    repo = root/'repo'
    repo.mkdir()
    def git(*args):
        return subprocess.check_output(['git','-c','user.name=Bugboo Fixture','-c','user.email=fixture@example.invalid',
                                        '-c','commit.gpgsign=false',*args],cwd=repo,text=True).strip()
    git('init','-q')
    for i in range(7):
        (repo/f'part{i}.py').write_text('timeout_seconds = 30\n')
    git('add','.');git('commit','-qm','base')
    base=git('rev-parse','HEAD')
    for p in repo.glob('*.py'):
        p.write_text('timeout_seconds = 30000\n')
    git('commit','-qam','head')
    head=git('rev-parse','HEAD')
    return {'version':1,'checkout':str(repo),'head':head,'base':{'commit':base},'range':{'from':base,'to':head},
            'scratch':str(root/'diagnostics'),'checkpoint':{'directory':str(root/'checkpoint'),'window':1}}


class Handler(BaseHTTPRequestHandler):
    def log_message(self,*args):
        pass

    def do_POST(self):
        req=json.loads(self.rfile.read(int(self.headers['Content-Length'])))
        data=json.loads(req['messages'][1]['content'])
        stage=data['stage']
        self.server.calls.append((stage,data['path']))
        if self.server.block_on==len(self.server.calls):
            self.server.entered.set()
            self.server.release.wait(12)
        if stage=='discover':
            findings=[]
            if self.server.discovery_finding:
                findings=[{'path':data['path'],'side':'RIGHT','start_line':1,'end_line':1,'severity':'high',
                           'title':'Wrong units','body':'The consumer expects seconds.','quote':'timeout_seconds = 30000'}]
            out={'findings':findings,'reads':[],'notes':[]}
        elif stage=='investigate':
            findings=[{'path':'part0.py','side':'RIGHT','start_line':1,'end_line':1,'severity':'high',
                       'title':'Wrong units','body':'The consumer expects seconds.'}] if self.server.propose else []
            out={'findings':findings,'terms':[],'reads':[],'patches':[]}
        else:
            out={'verdicts':[{'id':'f1','keep':True,'reason':'Consumer requires seconds.'}]}
        body=json.dumps({'choices':[{'finish_reason':'stop','message':{'content':json.dumps(out)}}],
                         'usage':{'prompt_tokens':2,'completion_tokens':1}}).encode()
        self.send_response(200);self.send_header('Content-Length',str(len(body)));self.end_headers()
        try:self.wfile.write(body)
        except (BrokenPipeError,ConnectionResetError):pass


class Resume(unittest.TestCase):
    def setUp(self):
        temp=tempfile.TemporaryDirectory();self.addCleanup(temp.cleanup)
        self.root=Path(temp.name);self.q=fixture(self.root)
        self.server=ThreadingHTTPServer(('127.0.0.1',0),Handler)
        self.server.calls=[];self.server.propose=True;self.server.discovery_finding=False;self.server.block_on=None
        self.server.entered=threading.Event();self.server.release=threading.Event()
        threading.Thread(target=self.server.serve_forever,daemon=True).start()
        self.addCleanup(self.server.server_close);self.addCleanup(self.server.shutdown);self.addCleanup(self.server.release.set)
        self.env=dict(os.environ,SF_MODEL='fixture',SF_MODEL_BASE_URL=f'http://127.0.0.1:{self.server.server_port}/v1',
                      SF_MODEL_STRUCTURED='on',SF_REVIEW_CALLS='6',PYTHONDONTWRITEBYTECODE='1')

    def launch(self):
        path=self.root/'request.json';path.write_text(json.dumps(self.q))
        return subprocess.Popen([*APP,str(path)],env=self.env,stdout=subprocess.PIPE,text=True)

    def review(self,success=True):
        p=self.launch();s,_=p.communicate(timeout=20);r=json.loads(s)
        self.assertEqual(p.returncode,0 if success else 1,r)
        return r

    def test_two_windows_receipts_and_retention(self):
        a=self.review()
        self.assertEqual(a['status'],'partial');self.assertEqual(len(a['comments']),1)
        self.server.propose=False;self.q['checkpoint']['window']=2
        b=self.review()
        self.assertEqual(b['status'],'complete');self.assertEqual(b['comments'],a['comments'])
        self.assertEqual(b['editorial']['findings'],a['editorial']['findings'])
        self.assertEqual(b['editorial']['recommendation'],'request_changes')
        self.assertEqual(b['checkpoint']['restored_first_pass_calls'],4)
        self.assertEqual(b['coverage']['tool_calls']['total'],4)
        paths=[path for stage,path in self.server.calls if stage=='discover']
        self.assertEqual(len(set(paths)),7);self.assertEqual(len(paths),7)
        calls=len(self.server.calls);self.assertEqual(self.review(),b)
        self.q['checkpoint']['window']=1;self.assertEqual(self.review(),a)
        self.assertEqual(len(self.server.calls),calls)

    def test_process_kill_concurrent_retry(self):
        self.server.block_on=2;p=self.launch()
        try:
            self.assertTrue(self.server.entered.wait(10))
            self.assertIn('busy',self.review(False)['error'])
        finally:
            p.kill();p.communicate();self.server.release.set()
        r=self.review()
        self.assertEqual(r['checkpoint']['restored_first_pass_calls'],1)
        self.assertEqual(self.server.calls.count(('discover','part0.py')),1)
        self.assertEqual(self.server.calls.count(('discover','part1.py')),2)

    def test_binding_and_order(self):
        self.q['checkpoint']['window']=2;self.review(False)
        self.q['checkpoint']['window']=1;self.review()
        calls=len(self.server.calls)
        self.q['checkpoint']['window']=3;self.review(False)
        self.q['checkpoint']['window']=2
        plan=self.root/'plan';plan.write_text('Review timeout units');self.q['plan_file']=str(plan)
        self.assertIn('different',self.review(False)['error']);del self.q['plan_file']
        self.q['head']=self.q['base']['commit'];self.assertIn('different',self.review(False)['error'])
        self.assertEqual(len(self.server.calls),calls)

    def test_resume_pending_verification(self):
        self.server.discovery_finding=True
        self.env['SF_REVIEW_CALLS']='1'
        a=self.review()
        self.assertEqual(a['status'],'partial')
        self.assertEqual(a['comments'],[])
        self.q['checkpoint']['window']=2
        b=self.review()
        self.assertEqual(self.server.calls,[('discover','part0.py'),('verify','part0.py')])
        self.assertEqual(b['comments'][0]['path'],'part0.py')
        self.assertEqual(b['checkpoint']['restored_first_pass_calls'],1)

    def test_standalone_flags(self):
        args=[*APP,'--repo',self.q['checkout'],'--base',self.q['base']['commit'],'--head',self.q['head'],
              '--checkpoint-dir',str(self.root/'cli-checkpoint'),'--window']
        first=json.loads(subprocess.check_output([*args,'1'],env=self.env))
        second=json.loads(subprocess.check_output([*args,'2'],env=self.env))
        self.assertEqual(first['checkpoint']['restored_first_pass_calls'],0)
        self.assertEqual(second['checkpoint']['restored_first_pass_calls'],4)
        self.assertEqual(second['status'],'complete')

    def test_corrupt_reply(self):
        self.review()
        with sqlite3.connect(self.root/'checkpoint/review.sqlite3') as db:
            db.execute("UPDATE records SET value='{}' WHERE key LIKE 'reply/%'")
        self.q['checkpoint']['window']=2
        self.assertIn('integrity',self.review(False)['error'])

    def test_ordinary_request(self):
        del self.q['checkpoint'];r=self.review()
        self.assertNotIn('checkpoint',r);self.assertEqual(r['engine']['version'],'0.5.0rc5')
        self.assertEqual(len(r['comments']),1);self.assertFalse((self.root/'checkpoint').exists())


if __name__=='__main__':
    unittest.main(verbosity=2)
