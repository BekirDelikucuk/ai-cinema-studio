"""AI Cinema Studio 04.4.2: staged production using the existing durable API queue.
No database/source modifications, no automatic visual approval, no model downloads.
"""
import argparse, hashlib, json, pathlib, subprocess, sys, time, urllib.request, urllib.parse, urllib.error, html, datetime, uuid
ROOT=pathlib.Path(r'C:\AI\projects\ai-cinema-studio')
OUT=pathlib.Path(r'C:\AI\updates')
BASE='http://127.0.0.1:8765/api'
EP='6f503307398149c9beda6def872b7155'
EXPECTED={'app.py':'808b5929fe65d0a588a266716195021f662ef420c6e3f633c95a7b0d8dfecb84','media.py':'df635a6fc02e85d224324c78aa0901bba4a23de886d6ca74e95a4bd3cbdde702','src/main.tsx':'b0188a9ab878c425bf2fdff1a7bd4cb2bcce2d93ad5928f8e6a3a7b3b42f9c3a'}
ACTIVE={'queued','running','pausing','cancelling'}
def sha(p):
    h=hashlib.sha256()
    with p.open('rb') as f:
        for b in iter(lambda:f.read(1024*1024),b''): h.update(b)
    return h.hexdigest()
def request(url, payload=None):
    req=urllib.request.Request(url,data=None if payload is None else json.dumps(payload).encode(),headers={'Content-Type':'application/json'})
    try:
        with urllib.request.urlopen(req,timeout=180) as r: return json.load(r)
    except urllib.error.HTTPError as e: raise RuntimeError(f'HTTP {e.code}: {e.read().decode(errors="replace")}') from e

def api(route,payload=None): return request(BASE+route,payload)
def shots(ep):
    rows=api('/records?'+urllib.parse.urlencode({'parent':ep,'kind':'shot'}))
    if not isinstance(rows,list) or not rows: raise RuntimeError('No episode shots')
    rows=sorted(rows,key=lambda r:int(r['body']['order']))
    if [int(r['body']['order']) for r in rows]!=list(range(1,len(rows)+1)): raise RuntimeError('Unexpected shot ordering')
    if any(not r['body'].get('direction_notes') for r in rows): raise RuntimeError('Directed shots required')
    return rows

def readiness(ep):
    r=api('/episode/'+ep+'/readiness')
    if r['episode_id']!=ep: raise RuntimeError('Readiness episode mismatch')
    return r

def idle():
    jobs=api('/jobs')
    if any(j['state'] in ACTIVE for j in jobs): raise RuntimeError('Studio queue busy. Do not start duplicate work.')
    return jobs

def gpu_ready():
    q=request('http://127.0.0.1:8189/queue')
    if q['queue_running'] or q['queue_pending']: raise RuntimeError('ComfyUI queue busy')
    p=subprocess.run(['docker','exec','ollama','ollama','ps'],capture_output=True,text=True,check=True,timeout=30)
    lines=[s for s in p.stdout.splitlines() if s.strip()]
    if len(lines)!=1 or not lines[0].lstrip().startswith('NAME'): raise RuntimeError('Ollama has loaded models or unexpected status; unload models first')
    for _ in range(120):
        p=subprocess.run(['nvidia-smi','--query-gpu=temperature.gpu','--format=csv,noheader,nounits'],capture_output=True,text=True,check=True,timeout=15)
        temps=[int(s.strip()) for s in p.stdout.splitlines() if s.strip()]
        if temps and max(temps)<=78:return
        time.sleep(5)
    raise RuntimeError('GPU did not cool to 78 C; stop production and inspect cooling')

def scoped(rows,all_shots):
    return rows if all_shots else [r for r in rows if r['body'].get('scene')==rows[0]['body'].get('scene')]

def file_for(name):
    if not name or pathlib.Path(name).name!=name: raise RuntimeError('Invalid media name')
    p=ROOT/'data'/'media'/name
    if not p.is_file() or p.stat().st_size==0: raise RuntimeError('Missing media: '+name)
    return p

def snapshot(rows,kind):
    result=[]
    for r in rows:
        b=r['body']; speaking=bool(str(b.get('dialogue') or '').strip())
        key='reference' if kind=='references' else ('synced' if speaking else 'video')
        if not b.get(key): continue
        p=file_for(b[key])
        result.append(dict(id=r['id'],revision=r['revision'],order=b['order'],title=b['title'],dialogue=b.get('dialogue',''),file=b[key],sha256=sha(p)))
    return result

def gallery(rows,kind,ep,folder,all_shots):
    entries=snapshot(rows,kind)
    data={'episode_id':ep,'kind':kind,'all_shots':all_shots,'entries':entries}
    (folder/'review_source.json').write_text(json.dumps(data,ensure_ascii=False,indent=2),encoding='utf-8')
    cards=[]
    for e in entries:
        esc=html.escape; uri=esc(file_for(e['file']).resolve().as_uri(),quote=True)
        media=f'<img src="{uri}" loading="lazy">' if kind=='references' else f'<video src="{uri}" controls preload="none"></video>'
        cards.append(f'<section><h3>{e["order"]:03d} — {esc(e["title"])}</h3>{media}<p>{esc(e["dialogue"])}</p><label><input type="checkbox" value="{esc(e["id"],quote=True)}"> Reviewed and accepted</label></section>')
    present={e['id'] for e in entries}
    for r in rows:
        if r['id'] not in present:
            b=r['body']; cards.append(f'<section><h3>{int(b["order"]):03d} — {html.escape(b["title"])}</h3><p>Missing or rejected media — cannot approve.</p></section>')
    encoded=json.dumps(data,ensure_ascii=True).replace('<','\\u003c')
    page='''<!doctype html><meta charset="utf-8"><title>Cinema review</title><style>body{font:16px system-ui;background:#151821;color:#eee;margin:24px}main{display:grid;grid-template-columns:repeat(auto-fit,minmax(360px,1fr));gap:18px}section{background:#222733;padding:14px;border-radius:8px}img,video{width:100%;aspect-ratio:832/480;object-fit:contain;background:#000}button{padding:12px;margin:12px 0}h3{font-size:16px}</style><h1>Production review</h1><p>Inspect identity, framing, continuity and artifacts. For clips, listen to dialogue and watch full motion. Select only acceptable items. Nothing is preselected.</p><button id="save">Save selected review JSON</button><main>'''+''.join(cards)+'''</main><script>const data='''+encoded+''';document.getElementById('save').onclick=()=>{const ids=new Set([...document.querySelectorAll('input:checked')].map(x=>x.value));const selected={...data,entries:data.entries.filter(x=>ids.has(x.id))};const a=document.createElement('a');a.href=URL.createObjectURL(new Blob([JSON.stringify(selected,null,2)],{type:'application/json'}));a.download='accepted_'+data.kind+'.json';a.click();};</script>'''
    path=folder/'review.html';path.write_text(page,encoding='utf-8'); print('REVIEW:',path,flush=True);return path

def verify_review(path,rows,kind,ep,all_shots,require_all=False):
    data=json.loads(path.read_text(encoding='utf-8-sig'))
    if (data.get('episode_id'),data.get('kind'),data.get('all_shots'))!=(ep,kind,all_shots): raise RuntimeError('Review scope mismatch')
    current={e['id']:e for e in snapshot(rows,kind)}; selected=data['entries']
    if not selected or len({e['id'] for e in selected})!=len(selected): raise RuntimeError('Empty or duplicate review selection')
    for e in selected:
        if current.get(e['id'])!=e: raise RuntimeError('Review stale or mismatched: '+str(e.get('order')))
    if require_all and (len(selected)!=len(rows) or set(current)!={e['id'] for e in selected}): raise RuntimeError('Every clip must be reviewed before delivery')
    return selected

class JobFailure(RuntimeError):
    def __init__(self, job):
        self.job=job
        super().__init__(f"Job {job['id']}: {job['state']}: {job.get('error','')}")

def reference_rejection(job):
    return job.get("action")=="scene_reference" and job.get("state")=="failed" and str(job.get("error", "")).startswith("Scene reference not replaced after two attempts:")

def lip_quality_rejection(job):
    if job.get('action')!='lipsync' or job.get('state')!='failed':return False
    # Match the terminal exception, not intermediate traceback text.
    import re
    lines=str(job.get('error','')).strip().splitlines()
    return bool(lines and re.fullmatch(r'ValueError: Face preflight at [0-9.]+s \(frame [0-9]+\): Multiple prominent faces detected\. Use a single-speaker shot\.',lines[-1].strip()))

def prior_lip_rejections(jobs):
    # API returns newest first. A newer successful lip job supersedes a rejection.
    seen=set(); blocked={}
    for j in jobs:
        if j.get('action')!='lipsync':continue
        targets=json.loads(j['targets']); cursor=int(j['cursor'])
        for i,target in enumerate(targets):
            if i>cursor or (i==cursor and j.get('state')!='failed'):continue
            sid=target[0]
            if sid in seen:continue
            seen.add(sid)
            if i==cursor and lip_quality_rejection(j):blocked[sid]=j
    return blocked

def prior_rejections(jobs):
    result={}
    for job in jobs:
        if reference_rejection(job):
            targets=json.loads(job["targets"])
            target=targets[int(job["cursor"])][0]
            result.setdefault(target,job)
    return result

def reference_batch(rows,missing,folder):
    known=prior_rejections(idle()); blocked=[]
    try:
        for r in rows:
            if r["id"] not in missing: continue
            job=known.get(r["id"])
            if job is None:
                try: run_job("scene_reference",[r["id"]],folder)
                except JobFailure as exc:
                    if not reference_rejection(exc.job): raise
                    job=exc.job
            if job is not None:
                item={"id":r["id"],"order":r["body"]["order"],"title":r["body"]["title"],"job_id":job["id"],"error":job["error"]}
                blocked.append(item)
                print("REFERENCE BLOCKED:",item["order"],item["title"],flush=True)
                (folder/"reference_blockers.json").write_text(json.dumps(blocked,ensure_ascii=False,indent=2),encoding="utf-8")
    finally:
        (folder/"reference_blockers.json").write_text(json.dumps(blocked,ensure_ascii=False,indent=2),encoding="utf-8")
    return blocked

def wait_job(jid):
    last=None
    while True:
        job=next((j for j in api('/jobs') if j['id']==jid),None)
        if job is None: raise RuntimeError('Job disappeared: '+jid)
        state=(job['state'],job['cursor'])
        if state!=last: print('JOB',jid,*state,flush=True);last=state
        if job['state']=='complete': return
        if job['state'] not in ACTIVE: raise JobFailure(job)
        time.sleep(5)

def run_job(action,ids,folder):
    if not ids:return
    idle();gpu_ready();idle()
    jid=api('/jobs',{'action':action,'ids':ids,'force':False})['id']
    with (folder/'jobs.jsonl').open('a',encoding='utf-8') as f: f.write(json.dumps({'action':action,'id':jid,'targets':ids})+'\n');f.flush()
    wait_job(jid)

# Visual Continuity Engine: explicit anchor enrollment and reviewable assignment.
LIB_VERSION=1
FIELDS=('reference','reference_anchor','prompt','character','location','dialogue','direction_notes')

def digest(value):
    return hashlib.sha256(json.dumps(value,sort_keys=True,ensure_ascii=False,separators=(',',':')).encode('utf-8')).hexdigest()

def reference_digest(b):
    return digest({'fields':{k:b.get(k) or '' for k in FIELDS},'image_sha256':sha(file_for(b['reference']))})

def series_for(ep):
    matches=[]
    for s in api('/records?kind=series'):
        for season in api('/records?'+urllib.parse.urlencode({'parent':s['id'],'kind':'season'})):
            for e in api('/records?'+urllib.parse.urlencode({'parent':season['id'],'kind':'episode'})):
                if e['id']==ep: matches.append(s['id'])
    if len(matches)!=1: raise RuntimeError('Episode series not uniquely resolved')
    return matches[0]

def atomic_json(path,data):
    path.parent.mkdir(parents=True,exist_ok=True)
    tmp=path.with_name(path.name+'.'+uuid.uuid4().hex+'.tmp')
    try:
        tmp.write_text(json.dumps(data,ensure_ascii=False,indent=2),encoding='utf-8')
        tmp.replace(path)
    finally:
        if tmp.exists(): tmp.unlink()

def library_path(series):
    if not series or not all(c.isalnum() or c in '-_' for c in series): raise RuntimeError('Invalid series id')
    return OUT/'Cinema_Visual_Library'/series/'anchors.json'

def load_library(series):
    p=library_path(series)
    data=json.loads(p.read_text(encoding='utf-8-sig')) if p.exists() else {'version':LIB_VERSION,'series':series,'entries':[]}
    if data.get('version')!=LIB_VERSION or data.get('series')!=series or not isinstance(data.get('entries'),list): raise RuntimeError('Invalid library')
    return data

def framing(b):
    return str(json.loads(b['direction_notes']).get('framing') or '')

def make_entry(r,ep,prop=''):
    b=r['body']; actor=b.get('character') or ''; location=b.get('location') or ''
    if not location: raise RuntimeError('Anchor requires a location')
    if not actor and not prop: raise RuntimeError('Object anchor requires explicit --prop tag')
    if actor and prop: raise RuntimeError('Prop anchor must be a character-free shot')
    if not actor and str(b.get('dialogue') or '').strip(): raise RuntimeError('Object anchor cannot contain dialogue')
    return {'id':r['id'],'episode':ep,'order':b['order'],'title':b['title'],'actor':actor,'location':location,'framing':framing(b),'prop':prop,'file':b['reference'],'sha256':sha(file_for(b['reference'])),'source_digest':reference_digest(b)}

def validate_entry(e,series,cache):
    try:
        ep=e['episode']
        if ep not in cache:
            if series_for(ep)!=series: return False
            cache[ep]={r['id']:r for r in shots(ep)}
        r=cache[ep].get(e['id'])
        return bool(r and make_entry(r,ep,e['prop'])==e)
    except (ValueError,KeyError,TypeError,OSError,RuntimeError): return False

def choose_anchor(target,entries,prop=''):
    b=target['body']; actor=b.get('character') or ''; loc=b.get('location') or ''; frame=framing(b)
    if not actor and not prop: return None
    if actor and prop: return None
    candidates=[e for e in entries if e['id']!=target['id'] and e['episode']==target['parent'] and e['actor']==actor and e['location']==loc and e['prop']==prop and e['framing']==frame]
    # Never infer a prop's identity or silently substitute a different shot size.
    return sorted(candidates,key=lambda e:(e['episode'],int(e['order']),e['id']))[0] if candidates else None

def eligible(r):
    b=r['body']
    if any(b.get(k) for k in ('video','native_video','synced')):return 'existing video protected'
    if b.get('reference_review_sha256'):
        try:
            if b['reference_review_sha256']==reference_digest(b): return 'approved reference protected'
        except (OSError,ValueError,RuntimeError): pass
    if b.get('reference_anchor'):return 'existing anchor protected'
    if b.get('quality') not in ('wan_high','wan_optimized'):return 'unsupported quality'
    return ''

def make_plan(rows,entries,ep,series,orders=None,prop=''):
    todo=[]; blocked=[]
    for r in rows:
        b=r['body']; order=int(b['order'])
        if orders is not None and order not in orders:continue
        if orders is None and b.get('reference'):continue
        reason=eligible(r)
        e=None if reason else choose_anchor(r,entries,prop)
        if not e:blocked.append({'order':order,'reason':reason or 'No approved library anchor matching actor/location/framing/prop'});continue
        todo.append({'id':r['id'],'order':order,'revision':r['revision'],'previous_body_sha256':digest(b),'previous_reference':b.get('reference') or '', 'anchor':e})
    return {'version':1,'episode':ep,'series':series,'items':todo,'blocked':blocked}

def parse_orders(text):
    if text is None:return None
    vals=[int(x) for x in text.split(',')]
    if not vals or min(vals)<1 or len(set(vals))!=len(vals):raise RuntimeError('Invalid order list')
    return set(vals)

def continuity_main():
    p=argparse.ArgumentParser(description='Visual Continuity Engine; human-approved anchors only')
    p.add_argument('stage',choices=['library-review','register','plan','generate']);p.add_argument('--episode',default=EP);p.add_argument('--all',action='store_true');p.add_argument('--review',type=pathlib.Path);p.add_argument('--orders');p.add_argument('--prop',default='');p.add_argument('--plan',type=pathlib.Path)
    a=p.parse_args(); orders=parse_orders(a.orders); prop=a.prop.strip().casefold()
    for name,expected in EXPECTED.items():
        if sha(ROOT/name)!=expected:raise RuntimeError('Source SHA256 mismatch: '+name)
    idle(); rows=shots(a.episode); series=series_for(a.episode); lib=load_library(series)
    folder=OUT/('Cinema_Continuity_'+datetime.datetime.now().strftime('%Y%m%d-%H%M%S')+'_'+uuid.uuid4().hex[:6]);folder.mkdir(parents=True)
    print('REPORT FOLDER:',folder,flush=True)
    if a.stage=='library-review':
        path=gallery(scoped(rows,a.all),'references',a.episode,folder,a.all)
        page=path.read_text(encoding='utf-8').replace('Inspect identity, framing, continuity and artifacts. For clips, listen to dialogue and watch full motion. Select only acceptable items. Nothing is preselected.','Select only reusable visual anchors. This is NOT approval for video rendering. Nothing is preselected.').replace('Production review','Visual anchor library review').replace('Reviewed and accepted','Accept as reusable anchor ONLY').replace('accepted_','library_')
        path.write_text(page,encoding='utf-8');return 0
    if a.stage=='register':
        if not a.review:raise RuntimeError('--review required')
        selected=verify_review(a.review,scoped(rows,a.all),'references',a.episode,a.all)
        byid={r['id']:r for r in rows}; new=[make_entry(byid[e['id']],a.episode,prop) for e in selected]
        if prop and len(new)!=1:raise RuntimeError('Register one explicitly identified prop at a time')
        existing={(e['id'],e['prop']):e for e in lib['entries']}
        existing.update({(e['id'],e['prop']):e for e in new});lib['entries']=list(existing.values());atomic_json(library_path(series),lib)
        print('LIBRARY REGISTERED:',len(new),'anchors; no shot approvals changed',flush=True);return 0
    cache={a.episode:{r['id']:r for r in rows}}
    valid=[e for e in lib['entries'] if validate_entry(e,series,cache)]
    if a.stage=='plan':
        if prop and (orders is None or len(orders)!=1):raise RuntimeError('Explicit prop plan requires exactly one target order')
        scope=scoped(rows,a.all)
        if orders is not None and not orders<={int(r['body']['order']) for r in scope}:raise RuntimeError('Target outside scope')
        plan=make_plan(scope,valid,a.episode,series,orders,prop);atomic_json(folder/'anchor_plan.json',plan)
        for i in plan['items']:print('PLAN:',i['order'],'<- anchor',i['anchor']['order'],i['anchor']['title'],flush=True)
        for i in plan['blocked']:print('BLOCKED:',i['order'],i['reason'],flush=True)
        print('PLAN ONLY: no Studio records changed',flush=True);return 0
    if not a.plan:raise RuntimeError('--plan required')
    plan=json.loads(a.plan.read_text(encoding='utf-8-sig'))
    if (plan.get('version'),plan.get('episode'),plan.get('series'))!=(1,a.episode,series):raise RuntimeError('Plan scope mismatch')
    items=plan['items']; ids={i['id'] for i in items}
    if not items or len(ids)!=len(items):raise RuntimeError('Empty or duplicate plan')
    byid={r['id']:r for r in rows}; scopeids={r['id'] for r in scoped(rows,a.all)}
    def check(i,r):
        if not r or i['id'] not in scopeids or r['revision']!=i['revision'] or digest(r['body'])!=i['previous_body_sha256']:raise RuntimeError('Stale plan: '+str(i['order']))
        if eligible(r):raise RuntimeError('Protected shot: '+str(i['order']))
        if i['previous_reference']!=(r['body'].get('reference') or '') or int(i['order'])!=int(r['body']['order']):raise RuntimeError('Plan target metadata mismatch')
        e=i['anchor']
        if e not in valid or choose_anchor(r,[e],e['prop'])!=e:raise RuntimeError('Invalid or mismatched anchor')
    for i in items:check(i,byid.get(i['id']))
    atomic_json(folder/'plan_used.json',plan)
    blocked=[]
    for i in items:
        idle();gpu_ready();idle();fresh={r['id']:r for r in shots(a.episode)};r=fresh.get(i['id']);check(i,r)
        if not validate_entry(i['anchor'],series,{}):raise RuntimeError('Anchor changed after planning')
        atomic_json(folder/('before_'+str(i['order'])+'.json'),r)
        b=dict(r['body'],reference_anchor=i['anchor']['file'])
        updated=api_put('/records/'+r['id'],{'parent':r['parent'],'kind':'shot','body':b,'revision':r['revision']})
        if updated['body'].get('reference_anchor')!=i['anchor']['file']:raise RuntimeError('Anchor not saved')
        jid=api('/jobs',{'action':'scene_reference','ids':[r['id']],'force':bool(i['previous_reference'])})['id']
        with (folder/'jobs.jsonl').open('a',encoding='utf-8') as f:f.write(json.dumps({'id':jid,'shot':r['id'],'order':i['order']})+'\n')
        try:wait_job(jid)
        except JobFailure as exc:
            if not reference_rejection(exc.job):raise
            blocked.append({'order':i['order'],'error':exc.job.get('error')});atomic_json(folder/'reference_blockers.json',blocked)
        finally:atomic_json(folder/'reference_blockers.json',blocked)
    gallery(scoped(shots(a.episode),a.all),'references',a.episode,folder,a.all)
    print('GENERATION COMPLETE; blocked:',len(blocked),flush=True);return 2 if blocked else 0

def api_put(route,payload):
    req=urllib.request.Request(BASE+route,data=json.dumps(payload).encode(),headers={'Content-Type':'application/json'},method='PUT')
    with urllib.request.urlopen(req,timeout=180) as r:return json.load(r)


# Unified supervised production console. No external dependencies.
def final_main():
    import os, webbrowser
    p=argparse.ArgumentParser(description='Cinema Studio unified production console')
    p.add_argument('--episode',default=EP); p.add_argument('--scene-only',action='store_true'); a=p.parse_args()
    for name,expected in EXPECTED.items():
        if sha(ROOT/name)!=expected: raise RuntimeError('Source SHA256 mismatch: '+name)
    idle(); ep=a.episode; all_shots=not a.scene_only; series=series_for(ep)
    folder=OUT/('Cinema_Final_'+datetime.datetime.now().strftime('%Y%m%d-%H%M%S')+'_'+uuid.uuid4().hex[:6]);folder.mkdir(parents=True)
    print('REPORT:',folder,flush=True)
    def rows():return scoped(shots(ep),all_shots)
    def report():
        r=readiness(ep);atomic_json(folder/'readiness.json',r);return {x['id']:set(x['issues']) for x in r['shots']}
    def record(name,data):
        with (folder/'events.jsonl').open('a',encoding='utf-8') as f:f.write(json.dumps({'time':datetime.datetime.now().isoformat(),'event':name,'data':data},ensure_ascii=False)+'\n')
    def fresh(r):
        n=next(x for x in shots(ep) if x['id']==r['id'])
        if n!=r:raise RuntimeError('Shot changed; refresh before continuing')
        return n
    def update_shot(r,changes):
        idle();fresh(r);record('before_update',r)
        b=dict(r['body'],**changes)
        return api_put('/records/'+r['id'],{'parent':r['parent'],'kind':'shot','body':b,'revision':r['revision']})
    def pick(prompt,scope):
        val=input(prompt).strip()
        if not val:return []
        orders={int(r['body']['order']):r for r in scope}
        chosen=set(orders) if val.upper()=='ALL' else parse_orders(val)
        if not chosen<=set(orders):raise RuntimeError('Selection outside available shots')
        return [orders[n] for n in sorted(chosen)]
    def open_gallery(kind):
        sub=folder/(kind+'_'+uuid.uuid4().hex[:6]);sub.mkdir()
        scope=rows();path=gallery(scope,kind,ep,sub,all_shots)
        if os.name=='nt':os.startfile(str(path))
        else:webbrowser.open(path.resolve().as_uri())
        return scope,json.loads((sub/'review_source.json').read_text(encoding='utf-8'))['entries']
    def job(action,r,force=False):
        idle();gpu_ready();idle();fresh(r)
        jid=api('/jobs',{'action':action,'ids':[r['id']],'force':force})['id'];record('job',{'id':jid,'action':action,'shot':r['id'],'force':force})
        wait_job(jid)
    def references(repair=False):
        scope=rows();issues=report();lib=load_library(series);cache={ep:{r['id']:r for r in shots(ep)}}
        valid=[e for e in lib['entries'] if validate_entry(e,series,cache)]
        if repair:
            candidates=[r for r in scope if not eligible(r) and choose_anchor(r,valid)]
            for r in candidates:print(r['body']['order'],r['body']['title'])
            todo=pick('Repair shot numbers (blank cancels): ',candidates)
        else:todo=[r for r in scope if 'reference_missing' in issues[r['id']] and not r['body'].get('reference')]
        known=prior_rejections(idle());blocked=[]
        for r in todo:
            b=r['body'];anchor=choose_anchor(r,valid) if not eligible(r) else None
            if r['id'] in known and not anchor:
                blocked.append(b['order']);continue
            if anchor:
                if not validate_entry(anchor,series,{}):raise RuntimeError('Anchor changed')
                r=update_shot(r,{'reference_anchor':anchor['file']})
            try:job('scene_reference',r,force=bool(b.get('reference')))
            except JobFailure as exc:
                if not reference_rejection(exc.job):raise
                blocked.append(b['order']);record('reference_rejected',exc.job)
        print('BLOCKED REFERENCES:',blocked,flush=True);open_gallery('references')
    def approve():
        scope,entries=open_gallery('references');byid={e['id']:e for e in entries};available=[r for r in scope if r['id'] in byid]
        print('Inspect gallery first. Approve only acceptable stills; do not approve wrong props or actors.')
        selected=pick('Accepted shot numbers, or ALL only if every visible image is acceptable (blank cancels): ',available)
        current={e['id']:e for e in snapshot(rows(),'references')}
        for r in selected:
            if byid[r['id']]!=current.get(r['id']):raise RuntimeError('Review changed')
        for r in selected:
            idle();fresh(r);api('/shot/'+r['id']+'/reference/approve',{'revision':r['revision']});record('reference_approved',byid[r['id']])
    def render():
        issues=report();scope=[r for r in rows() if not issues[r['id']] & {'reference_pending','reference_missing','invalid_media'}]
        if not scope:print('No approved shots ready for rendering');return
        known=prior_lip_rejections(idle());blocked=[]
        def block(r,j):
            item={'id':r['id'],'order':r['body']['order'],'title':r['body']['title'],'video':r['body'].get('video'),'job_id':j['id'],'error':j.get('error','')}
            blocked.append(item);record('lip_quality_rejected',item);atomic_json(folder/'lipsync_blockers.json',blocked)
            print('LIP SYNC BLOCKED:',item['order'],item['title'],flush=True)
        atomic_json(folder/'lipsync_blockers.json',blocked)
        for action,key,field in [('voice','voice_missing','speech'),('video','video_missing','video'),('lipsync','sync_missing','synced')]:
            ids={r['id'] for r in scope};now=report()
            for r in rows():
                if r['id'] not in ids or key not in now[r['id']]:continue
                if r['body'].get(field):raise RuntimeError('Broken existing media; explicit repair required')
                if r['body'].get('quality') not in ('wan_high','wan_optimized') or r['body'].get('wan_mode')!='image' or int(r['body'].get('wan_frames') or 0)!=121:raise RuntimeError('Unsupported shot profile')
                if action=='lipsync' and r['id'] in known:
                    block(r,known[r['id']]);continue
                try:job(action,r)
                except JobFailure as exc:
                    if action!='lipsync' or not lip_quality_rejection(exc.job):raise
                    block(r,exc.job)
        report();print('BLOCKED LIP SYNC SHOTS:',[x['order'] for x in blocked],flush=True)
        open_gallery('clips')
    def high_repair():
        issues=report();scope=[r for r in rows() if r['body'].get('video') and not issues[r['id']] & {'reference_pending','reference_missing','voice_missing'}]
        for r in scope:print(r['body']['order'],r['body']['title'])
        selected=pick('Explicitly rejected video shot numbers for Wan High replacement: ',scope)
        for r in selected:
            if r['body'].get('quality')!='wan_high':r=update_shot(r,{'quality':'wan_high'})
            else:record('before_high_retry',r)
            job('video',r,True)
            r=next(x for x in rows() if x['id']==r['id'])
            if str(r['body'].get('dialogue') or '').strip():
                try:job('lipsync',r)
                except JobFailure as exc:
                    if not lip_quality_rejection(exc.job):raise
                    record('high_repair_lip_rejected',{'order':r['body']['order'],'job':exc.job})
                    print('LIP SYNC STILL BLOCKED:',r['body']['order'],flush=True)
        open_gallery('clips')
    def deliver():
        if not all_shots:raise RuntimeError('Final export requires full episode scope')
        if not readiness(ep)['ready_for_ai_export']:raise RuntimeError('Episode is not technically ready')
        scope,entries=open_gallery('clips')
        if len(entries)!=len(scope):raise RuntimeError('Missing clips')
        print('Watch ALL clips with sound. Reject any incorrect face, prop, dialogue, motion or continuity.')
        if input('Type APPROVE ALL CLIPS only after reviewing every clip: ').strip()!='APPROVE ALL CLIPS':return
        def unchanged():
            if snapshot(rows(),'clips')!=entries or not readiness(ep)['ready_for_ai_export']:raise RuntimeError('Reviewed media changed')
        unchanged();atomic_json(folder/'accepted_clips.json',entries)
        matches=[]
        for s in api('/records?kind=series'):
            for season in api('/records?'+urllib.parse.urlencode({'parent':s['id'],'kind':'season'})):
                matches.extend(e for e in api('/records?'+urllib.parse.urlencode({'parent':season['id'],'kind':'episode'})) if e['id']==ep)
        if len(matches)!=1:raise RuntimeError('Episode not uniquely found')
        b=matches[0]['body']
        if b.get('export'):raise RuntimeError('Existing export protected')
        if any(b.get(k) for k in ('music','ambience','effects')):
            if input('Existing audio tracks: review in Studio, then type REUSE AUDIO to retain: ').strip()!='REUSE AUDIO':return
        else:
            idle();gpu_ready();idle();jid=api('/jobs',{'action':'audio','ids':[ep],'force':False})['id'];record('job',{'id':jid,'action':'audio'});wait_job(jid)
        unchanged();idle();gpu_ready();idle();jid=api('/jobs',{'action':'export_ai','ids':[ep],'force':False})['id'];record('job',{'id':jid,'action':'export_ai'});wait_job(jid)
        print('EXPORT COMPLETE. Review final MP4 and SRT in Export Studio before release.')
    while True:
        idle();r=report();scope=rows();print('\nSCOPE:',len(scope),'shots; technically ready:',sum(not r[x['id']] for x in scope))
        print('1 Missing references | 2 Repair references with registered anchors | 3 Review/approve stills\n4 Render approved missing media | 5 Review clips | 6 Replace rejected videos with Wan High\n7 Final episode export | 0 Exit')
        action=input('Choose: ').strip()
        if action=='0':return 0
        if action=='1':references()
        elif action=='2':references(True)
        elif action=='3':approve()
        elif action=='4':render()
        elif action=='5':open_gallery('clips')
        elif action=='6':high_repair()
        elif action=='7':deliver()
        else:print('Unknown option')

if __name__=='__main__':
    try:sys.exit(final_main())
    except KeyboardInterrupt:print('Stopped. Existing Studio job may still run; inspect queue.',file=sys.stderr);sys.exit(130)
    except Exception as exc:print('STOP:',exc,file=sys.stderr);sys.exit(1)
