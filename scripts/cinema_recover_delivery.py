"""Recover a verified AI delivery without GPU work or modifying Studio records."""
import argparse, hashlib, json, math, re, subprocess, sys, wave
from pathlib import Path
from fractions import Fraction
from datetime import datetime

EPISODE='6f503307398149c9beda6def872b7155'
CACHE_ID='7ebc73adbd570d757df79843a514e4a745ba34bda9a5186a19bb89d0f1a8a104'

def run(*args):
    p=subprocess.run([str(a) for a in args],capture_output=True,text=True,encoding='utf-8',errors='replace',timeout=1800)
    if p.returncode: raise RuntimeError(f'{args[0]} failed: {p.stderr[-4000:]}')
    return p.stdout,p.stderr

def ff(*args):
    return run('ffmpeg','-nostdin','-hide_banner','-loglevel','error','-n',*args)

def probe(path, count=False):
    args=['ffprobe','-v','error']
    if count: args+=['-count_frames']
    return json.loads(run(*args,'-show_streams','-show_format','-of','json',path)[0])

def stream(info, kind):
    return next(s for s in info['streams'] if s['codec_type']==kind)

def duration(s):
    return float(Fraction(s['time_base'])*int(s['duration_ts'])) if 'duration_ts' in s else float(s['duration'])

def sha(path):
    h=hashlib.sha256()
    with path.open('rb') as f:
        for b in iter(lambda:f.read(1024*1024),b''): h.update(b)
    return h.hexdigest()

def picture(path, frames, width=1920, height=1080):
    s=stream(probe(path,True),'video')
    actual=(s['width'],s['height'],Fraction(s['avg_frame_rate']),int(s['nb_read_frames']),s['codec_name'])
    if actual!=(width,height,24,frames,'h264'): raise RuntimeError(f'Picture mismatch: {path}: {actual}')
    if abs(duration(s)-frames/24)>.001 or abs(float(s.get('start_time',0)))>.001:
        raise RuntimeError(f'Picture timing mismatch: {path}: {s}')
    return s

def measure(path, peak=-2):
    _,err=run('ffmpeg','-nostdin','-hide_banner','-loglevel','info','-i',path,'-map','0:a:0','-vn','-af',f'loudnorm=I=-16:TP={peak}:LRA=11:print_format=json','-f','null','-')
    blocks=re.findall(r'\{[^{}]*"input_i"[^{}]*\}',err)
    if not blocks: raise RuntimeError('Missing loudness measurement')
    d={k:float(v) for k,v in json.loads(blocks[-1]).items() if k in ('input_i','input_tp','input_lra','input_thresh','target_offset')}
    if len(d)!=5 or not all(math.isfinite(v) for v in d.values()): raise RuntimeError('Invalid loudness measurement')
    return d

def video_hash(path):
    return run('ffmpeg','-nostdin','-v','error','-i',path,'-map','0:v:0','-c:v','copy','-f','streamhash','-hash','sha256','-')[0].strip()

def recover(cache, output, frames, width=1920,height=1080):
    samples=frames*2000
    original=cache/'episode.mp4'; mix=cache/'mixed.mov'; master=cache/'master.mov'
    for p in (original,mix,master):
        if not p.is_file(): raise RuntimeError(f'Missing {p}')
        info=probe(p); v=stream(info,'video'); a=stream(info,'audio')
        print(f'{p.name}: video={duration(v):.9f}s audio={duration(a):.9f}s audio_start={a.get("start_time")} video_start={v.get("start_time")}',flush=True)
    v=picture(original,frames,width,height)
    a=stream(probe(mix),'audio')
    # Only fix small container/encoder timing drift, never conceal missing audio.
    if abs(duration(a)-samples/48000)>.1 or abs(float(a.get('start_time',0)))>.025:
        raise RuntimeError('Mixed audio has significant duration or start offset; refusing automatic correction.')
    output.mkdir(parents=True,exist_ok=False)
    print('PICTURE VERIFIED; copying encoded video, no GPU.',flush=True)
    before_hash=video_hash(original)
    for peak in (-2,-3):
        before=measure(mix,peak)
        filt=(f'loudnorm=I=-16:TP={peak}:LRA=11:measured_I={before["input_i"]}:measured_TP={before["input_tp"]}:'
              f'measured_LRA={before["input_lra"]}:measured_thresh={before["input_thresh"]}:offset={before["target_offset"]}:linear=true,'
              f'aresample=48000,aformat=channel_layouts=stereo,apad,atrim=end_sample={samples},asetpts=N/SR/TB')
        wav=output/f'mastered_{abs(peak)}.wav'
        ff('-i',mix,'-map','0:a:0','-vn','-af',filt,'-c:a','pcm_s16le','-ar',48000,'-ac',2,wav)
        with wave.open(str(wav),'rb') as w:
            if (w.getnchannels(),w.getframerate(),w.getnframes())!=(2,48000,samples): raise RuntimeError('PCM sample count mismatch')
        candidate=output/f'candidate_{abs(peak)}.mp4'
        ff('-i',original,'-i',wav,'-map','0:v:0','-map','1:a:0','-c:v','copy','-c:a','aac','-b:a','256k','-ar',48000,'-ac',2,'-video_track_timescale','24000','-movie_timescale','48000','-movflags','+faststart',candidate)
        a=stream(probe(candidate),'audio'); v=stream(probe(candidate),'video')
        ad,vd=duration(a),duration(v)
        print(f'CANDIDATE: video={vd:.9f}s audio={ad:.9f}s delta={abs(ad-vd)*1000:.3f}ms',flush=True)
        if (a['codec_name'],int(a['sample_rate']),a['channels'])!=('aac',48000,2) or abs(ad-samples/48000)>.025 or abs(vd-frames/24)>.001 or abs(ad-vd)>.025 or abs(float(a.get('start_time',0)))>.001:
            raise RuntimeError('Candidate timing/format check failed; original files retained.')
        after=measure(candidate)
        if abs(after['input_i']+16)>1 or after['input_tp']>-1.5:
            print(f'LOUDNESS RETRY: {after}',flush=True); continue
        picture(candidate,frames,width,height)
        if video_hash(candidate)!=before_hash: raise RuntimeError('Encoded picture changed')
        report={'frames':frames,'samples':samples,'video_seconds':vd,'audio_seconds':ad,'difference_ms':abs(ad-vd)*1000,'integrated_lufs':after['input_i'],'true_peak_dbtp':after['input_tp'],'video_stream_hash':before_hash,'source_cache':str(cache)}
        final=output/'The_Timestamp_FullHD.mp4'; candidate.rename(final)
        report['sha256']=sha(final)
        (output/'delivery_report.json').write_text(json.dumps(report,indent=2),encoding='utf-8')
        print(json.dumps(report,indent=2),flush=True); print(f'DELIVERY PASS: {final}',flush=True)
        return final
    raise RuntimeError('Loudness target not met; no final delivered.')

def main():
    p=argparse.ArgumentParser(); p.add_argument('--root',type=Path,default=Path('C:/AI/projects/ai-cinema-studio')); p.add_argument('--output',type=Path,default=Path('C:/AI/updates')); args=p.parse_args()
    cache=args.root/'data'/'delivery-cache'/EPISODE/CACHE_ID
    checkpoint=json.loads((cache/'verified-upscale.json').read_text(encoding='utf-8'))
    entries=checkpoint['files']; frames=sum(int(e['frames']) for e in entries)
    if len(entries)!=119 or frames!=14399 or checkpoint['report']['frames']!=frames: raise RuntimeError('Unexpected episode checkpoint')
    for i,e in enumerate(entries):
        expected=f'cut-{i:04}.mp4'
        if e['name']!=expected or sha(cache/expected)!=e['sha256']: raise RuntimeError(f'Cache verification failed: {expected}')
    print('119 UPSCALED CUT HASHES: PASS',flush=True)
    recover(cache,args.output/('Timestamp_Recovery_'+datetime.now().strftime('%Y%m%d-%H%M%S-%f')),frames)

if __name__=='__main__':
    try: main()
    except Exception as e: print(f'STOP: {e}',file=sys.stderr,flush=True); sys.exit(1)
