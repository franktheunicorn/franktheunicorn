import json, subprocess
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
ps=(json.loads(Path('data/pulls_1.json').read_text())+json.loads(Path('data/pulls_2.json').read_text()))[:120]
def gh(p):
    r=subprocess.run(['gh','api',p],capture_output=True,text=True); return json.loads(r.stdout) if r.returncode==0 else []
def one(p):
    n=p['number']
    Path(f'data/comments/{n}.json').write_text(json.dumps(gh(f'repos/apache/spark/issues/{n}/comments?per_page=100')))
    Path(f'data/comments/{n}_review.json').write_text(json.dumps(gh(f'repos/apache/spark/pulls/{n}/comments?per_page=100')))
    cs=gh(f'repos/apache/spark/pulls/{n}/commits?per_page=100')
    hist=[]
    for c in cs[-6:]:
        cr=gh(f"repos/apache/spark/commits/{c['sha']}/check-runs?check_name=Build")
        b=(cr.get('check_runs') or [{}])[0] if isinstance(cr,dict) else {}
        hist.append({'sha':c['sha'],'msg':c['commit']['message'][:120],'date':c['commit']['committer']['date'],
                     'build':b.get('conclusion'),'status':b.get('status'),'title':(b.get('output') or {}).get('title'),'text':(b.get('output') or {}).get('text')})
    Path(f'data/commits/{n}.json').write_text(json.dumps({'n_commits':len(cs),'hist':hist}))
with ThreadPoolExecutor(8) as ex: list(ex.map(one,ps))
