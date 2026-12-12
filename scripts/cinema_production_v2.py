"""AI Cinema Studio 04.4.1: staged production using the existing durable API queue.
No database/source modifications, no automatic visual approval, no model downloads.
"""
import argparse, hashlib, json, pathlib, subprocess, sys, time, urllib.request, urllib.parse, urllib.error, html, datetime, uuid
ROOT=pathlib.Path(r'C:\AI\projects\ai-cinema-studio')
OUT=pathlib.Path(r'C:\AI\updates')
BASE='http://127.0.0.1:8765/api'
EP='6f503307398149c9beda6def872b7155'
EXPECTED={'app.py':'63464f31a1030984b79f68a6b4ba578783fe87d3553245f5a600c2185ac6523d','media.py':'df635a6fc02e85d224324c78aa0901bba4a23de886d6ca74e95a4bd3cbdde702','src/main.tsx':'b0188a9ab878c425bf2fdff1a7bd4cb2bcce2d93ad5928f8e6a3a7b3b42f9c3a'}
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

def main():
    p=argparse.ArgumentParser(description=__doc__);p.add_argument('stage',choices=['references','review-references','approve-references','render','review-clips','deliver']);p.add_argument('--episode',default=EP);p.add_argument('--all',action='store_true');p.add_argument('--review',type=pathlib.Path);a=p.parse_args()
    for name,expected in EXPECTED.items():
        if sha(ROOT/name)!=expected: raise RuntimeError('Source SHA256 mismatch: '+name)
    idle();rows=scoped(shots(a.episode),a.all); report=readiness(a.episode); ids={r['id'] for r in rows}; print('SCOPE:',len(rows),'shots; source SHA256 PASS',flush=True)
    folder=OUT/('Cinema_Production_'+datetime.datetime.now().strftime('%Y%m%d-%H%M%S')+'_'+uuid.uuid4().hex[:6]);folder.mkdir(parents=True)
    (folder/'readiness_before.json').write_text(json.dumps(report,indent=2,ensure_ascii=False),encoding='utf-8')
    try:
        if a.stage=='references':
            missing=[s['id'] for s in report['shots'] if s['id'] in ids and 'reference_missing' in s['issues']]
            # Existing broken paths are not overwritten by a non-force job. Stop explicitly.
            for r in rows:
                if r['id'] in missing and r['body'].get('reference'): raise RuntimeError('Broken saved reference must be repaired in Studio first')
            blocked=reference_batch(rows,set(missing),folder)
            gallery(scoped(shots(a.episode),a.all),'references',a.episode,folder,a.all)
            if blocked:
                print('PARTIAL: references; blocked:',len(blocked),flush=True)
                return 2
        elif a.stage=='review-references': gallery(rows,'references',a.episode,folder,a.all)
        elif a.stage=='approve-references':
            if not a.review: raise RuntimeError('--review required')
            selected=verify_review(a.review,rows,'references',a.episode,a.all)
            for e in selected:
                idle();api('/shot/'+e['id']+'/reference/approve',{'revision':e['revision']})
        elif a.stage=='render':
            issues={s['id']:s['issues'] for s in report['shots'] if s['id'] in ids}
            if any(set(i)&{'reference_pending','reference_missing','invalid_media'} for i in issues.values()): raise RuntimeError('Resolve missing/unapproved references or invalid media first')
            if any(r['body'].get('quality') not in ('wan_high','wan_optimized') or r['body'].get('wan_mode')!='image' or int(r['body'].get('wan_frames') or 0)!=121 for r in rows):raise RuntimeError('Expected Wan High/Optimized I2V 121 frames')
            for action,key,field in [('voice','voice_missing','speech'),('video','video_missing','video'),('lipsync','sync_missing','synced')]:
                now=readiness(a.episode); fresh={r['id']:r for r in shots(a.episode)}; todo=[s['id'] for s in now['shots'] if s['id'] in ids and key in s['issues']]
                if any(fresh[i]['body'].get(field) for i in todo): raise RuntimeError('Broken existing media must be repaired explicitly: '+field)
                run_job(action,todo,folder)
            gallery(scoped(shots(a.episode),a.all),'clips',a.episode,folder,a.all)
        elif a.stage=='review-clips': gallery(rows,'clips',a.episode,folder,a.all)
        elif a.stage=='deliver':
            if not a.all or not a.review: raise RuntimeError('Delivery requires --all and --review')
            if not report['ready_for_ai_export']:raise RuntimeError('Episode not technically ready')
            verify_review(a.review,rows,'clips',a.episode,True,require_all=True)
            # Find episode through its parent hierarchy (no direct record GET in this API).
            series=api('/records?kind=series'); matches=[]
            for s in series:
                for season in api('/records?'+urllib.parse.urlencode({'parent':s['id'],'kind':'season'})):
                    matches.extend(e for e in api('/records?'+urllib.parse.urlencode({'parent':season['id'],'kind':'episode'})) if e['id']==a.episode)
            if len(matches)!=1:raise RuntimeError('Episode not uniquely found')
            b=matches[0]['body']; tracks=[b.get(k) for k in ('music','ambience','effects')]
            if any(tracks):raise RuntimeError('Existing audio tracks require explicit timeline review in Studio; no overwrite or stale reuse')
            if b.get('export'):raise RuntimeError('Existing final export protected')
            run_job('audio',[a.episode],folder)
            verify_review(a.review,shots(a.episode),'clips',a.episode,True,require_all=True)
            if not readiness(a.episode)['ready_for_ai_export']:raise RuntimeError('Readiness changed before export')
            run_job('export_ai',[a.episode],folder)
        print('STAGE COMPLETE:',a.stage,flush=True)
    finally:
        try:(folder/'readiness_after.json').write_text(json.dumps(readiness(a.episode),indent=2,ensure_ascii=False),encoding='utf-8')
        except Exception as e:print('Could not collect final readiness:',e,file=sys.stderr)
        print('REPORT FOLDER:',folder,flush=True)

if __name__=='__main__':
    try:sys.exit(main())
    except KeyboardInterrupt: print('Collector stopped. Existing Studio job may still run. Inspect queue.',file=sys.stderr);sys.exit(130)
    except Exception as exc: print('STOP:',exc,file=sys.stderr);sys.exit(1)
