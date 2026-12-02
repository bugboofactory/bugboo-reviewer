#!/usr/bin/env python3
"""Run Bugboo's first review and an independent, revision-bound follow-up."""
import argparse
import hashlib
import json
import math
import os
from pathlib import Path
import sqlite3
import subprocess
from dataclasses import replace
import sys
import tempfile
import time

ROOT=Path(__file__).resolve().parent
from .follow.sf_review.cli import read_text, rules_for, save
from .follow.sf_review.engine import ReviewConfig
from .follow.sf_review.followup import extend
from .follow.sf_review.provider import ChatProvider
from .follow.sf_review.repo import load_change
from .follow.sf_review.standard import decision, summary

VERSION='0.5.0rc5'
from .checkpoint import digest, encode, locked, retain, spec_for
from .first.sf_review import cli as first_cli
from .first.sf_review.repo import _commit
from .first.sf_review.provider import ProviderError as FirstProviderError
from .follow.sf_review.provider import ProviderError

def budgets(q):
    seconds=min(float(q.get('timeout_sec',760)),float(os.getenv('SF_REVIEW_SECONDS','760')))
    calls=int(os.getenv('SF_REVIEW_CALLS','54'))
    if not math.isfinite(seconds) or seconds<=0 or calls<1:
        raise ValueError('positive finite review budget required')
    reserve=min(6,max(0,calls//3))
    if q.get('ci_only'):
        reserve=0
    first_seconds=min(520,seconds*520/760) if reserve else seconds
    return seconds,calls,reserve,first_seconds

def request_context(q):
    ctx=q.get('context') or {}
    contents=[read_text(q.get('background')),read_text(q.get('plan_file')),rules_for(q)]
    contents.extend(read_text(ctx.get(k),4000) for k in ('history','changemap','failing_checks'))
    return '\n'.join(s for s in contents if s)

def fingerprint(q,path):
    first=subprocess.check_output([sys.executable,'-I',str(ROOT/'_launch.py'),'--internal-first-pass','--fingerprint',str(path)],text=True).strip()
    digest=hashlib.sha256(first.encode())
    for src in [ROOT/'cli.py',ROOT/'checkpoint.py',*sorted((ROOT/'follow/sf_review').glob('*.py'))]:
        digest.update(src.name.encode()+b'\0'+src.read_bytes())
    digest.update(repr(budgets(q)).encode())
    digest.update(request_context(q).encode())
    return digest.hexdigest()

def run(q,folder,probes,journal=None):
    total, calls, reserve, first_seconds=budgets(q)
    req=folder/'first-request.json'
    raw=folder/'first-output.json'
    first={**q,'timeout_sec':first_seconds,'result':str(raw),'scratch':str(probes/'first') if probes else None}
    save(req,first)
    env=dict(os.environ,SF_REVIEW_SECONDS=str(first_seconds),SF_REVIEW_CALLS=str(calls-reserve))
    start=time.monotonic()
    if journal is None:
        p=subprocess.run([sys.executable,'-I',str(ROOT/'_launch.py'),'--internal-first-pass',str(req)],env=env,timeout=total)
        if not raw.is_file():
            raise RuntimeError(f'first review exited {p.returncode} without a result')
        prior=json.loads(raw.read_text())
    else:
        config=replace(first_cli.cfg(first),max_calls=calls-reserve,max_seconds=first_seconds)
        prior=first_cli.run_request(first,config=config,journal=journal,
                                    diagnostics=probes/'first' if probes else None)
    if probes:save(probes/'first-native.json',prior)
    prior['engine']={**prior['engine'],'version':VERSION}
    if q.get('ci_only') or prior.get('error') or prior.get('status')=='nothing_to_review':
        return prior
    left=min(240,total-(time.monotonic()-start))
    if reserve<2 or left<=0 or not all(f['evidence']=='reviewed_against_change' for f in prior['editorial']['findings']):
        out={**prior,'status':'partial','coverage':{**prior['coverage'],'state':'partial'},
             'skipped':[*prior.get('skipped',[]),{'path':'(follow-up)','reason':'insufficient budget or prior findings unverified'}]}
        editorial={**prior['editorial'],'coverage':'partial'}
        if editorial['recommendation']!='request_changes':editorial['recommendation']='incomplete'
        out.update(editorial=editorial,summary=summary(editorial))
        return out
    # The first review validated the overlay. Only inspect the actual head for the independent follow-up.
    change=load_change(q['checkout'],q['range']['from'],q['head'],three_dot=False)
    config=ReviewConfig(max_calls=reserve,max_seconds=left,max_reads=5,context_chars=15000)
    out,trace=extend(change,prior,provider=ChatProvider.from_env(),context=request_context(q),
                     excluded=q.get('exclude',[]),config=config)
    if probes:save(probes/'followup.json',trace)
    out['engine']['version']=VERSION
    return out

def checkpoint_review(q, path, folder, probes):
    directory,window=spec_for(q)
    repo=Path(q['checkout']).resolve()
    q=dict(q)
    q['head']=_commit(repo,q['head'])
    q['range']={k:_commit(repo,q['range'][k]) for k in ('from','to')}
    base=dict(q.get('base') or {})
    if base.get('commit'):
        base['commit']=_commit(repo,base['commit'])
    q['base']=base
    ci=(q.get('context') or {}).get('ci')
    identity={'engine':fingerprint(q,path),'repo':q.get('repo') or str(repo),'pr':q.get('pr'),
              'head':q['head'],'base':base,'range':q['range'],'version':q.get('version'),
              'ci':hashlib.sha256(Path(ci).read_bytes()).hexdigest() if ci else None}
    with locked(directory) as journal:
        saved=journal.open_window(digest(encode(identity)),window)
        if saved is not None:
            return saved
        out=run(q,folder,probes,journal)
        if out.get('error'):
            return out
        retain(out,journal.read(f'window/{window-1}'),first_cli.cfg(q).verify)
        out['checkpoint']={'window':window,'restored_first_pass_calls':journal.restored}
        journal.write(f'window/{window}',out)
        return out

def main():
    parser=argparse.ArgumentParser(description=__doc__)
    parser.add_argument('request',nargs='?')
    for name in ('repo','base','head','plan','output','probes'):parser.add_argument('--'+name)
    parser.add_argument('--describe',action='store_true')
    parser.add_argument('--fingerprint',action='store_true')
    parser.add_argument('--checkpoint-dir')
    parser.add_argument('--window',type=int)
    a=parser.parse_args()
    if a.describe:
        print(json.dumps({'name':'bugboo-reviewer','version':VERSION}));return 0
    q={}
    try:
        with tempfile.TemporaryDirectory(prefix='bugboo-review-') as name:
            folder=Path(name)
            if a.request:
                path=Path(a.request);q=json.loads(path.read_text())
            else:
                if not a.repo or not a.base:parser.error('supply a request or --repo and --base')
                change=load_change(a.repo,a.base,a.head or 'HEAD')
                q={'version':1,'checkout':str(change.repo),'base':{'commit':change.start},'head':change.head,
                   'range':{'from':change.start,'to':change.head},'plan_file':a.plan,'result':a.output}
                path=folder/'request.json';save(path,q)
            if not isinstance(q,dict):raise ValueError('request must be an object')
            if a.checkpoint_dir is not None or a.window is not None:
                if 'checkpoint' in q or not a.checkpoint_dir or a.window is None:
                    raise ValueError("Supply the checkpoint directory and window together in either the request or CLI")
                q['checkpoint']={'directory':a.checkpoint_dir,'window':a.window}
            if a.fingerprint:
                value=fingerprint(q,path)
                if 'checkpoint' in q:
                    directory,window=spec_for(q)
                    value=digest(encode([value,str(directory),window]))
                print(value);return 0
            destination=a.probes or q.get('scratch')
            probes=Path(destination) if destination else None
            if 'checkpoint' in q:
                out=checkpoint_review(q,path,folder,probes)
            else:
                out=run(q,folder,probes)
    except (OSError,ValueError,KeyError,TypeError,RuntimeError,sqlite3.Error,FirstProviderError,ProviderError,subprocess.SubprocessError) as exc:
        if a.fingerprint:print('Fingerprint unavailable',file=sys.stderr);return 1
        out={'version':1,'engine':{'name':'bugboo-reviewer','version':VERSION},'status':'partial','comments':[],
             'coverage':{'state':'partial'},'skipped':[],'error':str(exc)[:240],'summary':'Review incomplete.'}
    target=q.get('result') if isinstance(q,dict) else None
    if target:save(target,out)
    else:print(json.dumps(out,ensure_ascii=True))
    return int(bool(out.get('error')))
if __name__=='__main__':raise SystemExit(main())
