import argparse, hashlib, json, pathlib, subprocess, sys, time, shutil, math

MODEL_HASH = '49fafd45f8fd7aa8d31ab2a22d14d91b536c34494a5cfe31eb5d89c2fa266abb'
HASHES = {'comfy/utils.py':'9a37b484d66f03a2f33e7c4bf1d6a38d6944a77cf09b6b8b149a26c179d69abd', 'comfy/model_management.py':'d94fe621f54c53828f2382a8903b68296c3ced2de971e6f4bae5a23ba8a23b2c', 'comfy_extras/nodes_upscale_model.py':'9c1332b15585c3f88291639bedf32d51c3bf3b2e8d9347018e7df49d92382531'}

def digest(path):
    with open(path,'rb') as f: return hashlib.file_digest(f,'sha256').hexdigest()

def verify(path, expected):
    if digest(path)!=expected: raise RuntimeError(f'SHA256 mismatch: {path}')

def run(*args): return subprocess.check_output([str(x) for x in args])

def count_video(p):
    j=json.loads(run('ffprobe','-v','error','-count_frames','-show_streams','-of','json',p))
    s=next(x for x in j['streams'] if x['codec_type']=='video')
    return (s['width'],s['height'],s['avg_frame_rate'],int(s['nb_read_frames']))

def audio(p): return run('ffmpeg','-v','error','-i',p,'-map','0:a:0','-c:a','copy','-f','hash','-hash','sha256','-').decode().strip()

def read_exact(pipe,n):
    b=bytearray()
    while len(b)<n:
        part=pipe.read(n-len(b))
        if not part: break
        b.extend(part)
    return b


COMFY_ROOT = pathlib.Path('C:/AI/tools/ComfyUI_ipadapter_research')
MODEL_PATH = pathlib.Path('C:/AI/models/upscale/RealESRGAN_x2plus.pth')

def render_episode_cuts(cuts, folder):
    manifest=folder/'upscale_manifest.json'
    report=folder/'upscale_report.json'
    manifest.write_text(json.dumps(cuts),encoding='utf-8')
    python=COMFY_ROOT/'python_embeded/python.exe'
    if not python.is_file(): raise RuntimeError('ComfyUI Python missing')
    log=pathlib.Path(__file__).resolve().parent/'data'/('upscale-'+folder.name+'.log')
    with log.open('wb') as stream:
        proc=subprocess.run([str(python),str(pathlib.Path(__file__).resolve()),'--manifest',str(manifest),'--report',str(report)],stdout=stream,stderr=subprocess.STDOUT)
    if proc.returncode or not report.is_file():
        raise RuntimeError('AI upscale failed; previous export retained. See '+str(log))
    result=json.loads(report.read_text(encoding='utf-8'))
    if not result.get('pass') or len(result['cuts'])!=len(cuts): raise RuntimeError('AI upscale report invalid')
    return result

def process_cut(cut, infer):
    src=pathlib.Path(cut['source']); target=pathlib.Path(cut['target'])
    start=float(cut['start']); duration=float(cut['duration'])
    if not math.isfinite(start) or not math.isfinite(duration) or start<0 or duration<=0: raise ValueError('Invalid cut timing')
    # Source is never rewritten. Decode the timeline trim at delivery FPS before AI.
    source_hash=digest(src)
    temp=target.with_suffix('.video.mp4'); dec=enc=None; frames=0
    try:
        dec=subprocess.Popen(['ffmpeg','-nostdin','-v','error','-ss',str(start),'-i',str(src),'-map','0:v:0','-t',str(duration),'-vf','fps=24','-pix_fmt','rgb24','-f','rawvideo','pipe:1'],stdout=subprocess.PIPE)
        enc=subprocess.Popen(['ffmpeg','-v','error','-n','-f','rawvideo','-pixel_format','rgb24','-video_size','1664x960','-framerate','24','-i','pipe:0','-vf','crop=1664:936:0:12,scale=1920:1080:flags=lanczos,setsar=1','-c:v','libx264','-preset','medium','-crf','18','-pix_fmt','yuv420p',str(temp)],stdin=subprocess.PIPE)
        while True:
            raw=read_exact(dec.stdout,832*480*3)
            if not raw: break
            if len(raw)!=832*480*3: raise RuntimeError('Truncated source frame')
            enc.stdin.write(infer(raw).tobytes()); frames+=1
            if frames%24==0: print(f'{target.name}: {frames} frames',flush=True)
        if dec.wait()!=0 or frames==0: raise RuntimeError('Source decoder failed')
        enc.stdin.close()
        if enc.wait()!=0: raise RuntimeError('AI video encoder failed')
    finally:
        for p in (dec,enc):
            if p is not None:
                if p.poll() is None: p.kill(); p.wait()
                for pipe in (p.stdin,p.stdout):
                    if pipe is not None: pipe.close()
    if abs(frames-duration*24)>1.1: raise RuntimeError('Unexpected timeline frame count')
    args=['-ss',str(start),'-i',str(src)] if cut['has_audio'] else ['-f','lavfi','-i','anullsrc=r=48000:cl=stereo']
    run('ffmpeg','-nostdin','-v','error','-n','-i',temp,*args,'-map','0:v:0','-map','1:a:0','-c:v','copy','-af','apad','-t',str(frames/24),'-c:a','aac','-ar','48000','-ac','2',target)
    if count_video(target)!=(1920,1080,'24/1',frames): raise RuntimeError('AI cut validation failed')
    verify(src,source_hash); temp.unlink()
    return {'frames':frames,'source_sha256':source_hash,'target':target.name}

def main():
    ap=argparse.ArgumentParser(); ap.add_argument('--manifest',required=True,type=pathlib.Path); ap.add_argument('--report',required=True,type=pathlib.Path)
    a=ap.parse_args(); sys.argv=[sys.argv[0]]
    cuts=json.loads(a.manifest.read_text(encoding='utf-8')); comfy=COMFY_ROOT/'ComfyUI'; model=MODEL_PATH
    verify(model,MODEL_HASH)
    for name,h in HASHES.items(): verify(comfy/name,h)
    sys.path.insert(0,str(comfy)); start=time.perf_counter()
    import numpy as np
    import torch
    from spandrel import ModelLoader, ImageModelDescriptor
    import comfy.utils as cu
    if not torch.cuda.is_available(): raise RuntimeError('CUDA unavailable')
    torch.cuda.init()
    torch.cuda.set_device(0)
    device=torch.device('cuda:0')
    cuda_probe=torch.zeros(1,device=device)
    torch.cuda.synchronize(device)
    del cuda_probe
    torch.cuda.reset_peak_memory_stats(device)
    print(f'CUDA READY | {torch.cuda.get_device_name(device)}',flush=True)
    sd=cu.load_torch_file(str(model),safe_load=True)
    if 'module.layers.0.residual_group.blocks.0.norm1.weight' in sd: sd=cu.state_dict_prefix_replace(sd,{'module.':''})
    descriptor=ModelLoader().load_from_state_dict(sd).eval()
    if not isinstance(descriptor,ImageModelDescriptor) or descriptor.scale!=2: raise RuntimeError('Unexpected model descriptor')
    if getattr(descriptor,'supports_half',True) is False: raise RuntimeError('Model descriptor does not support FP16')
    descriptor.model.to(device=device,dtype=torch.float16); del sd
    if any(p.dtype != torch.float16 for p in descriptor.model.parameters() if p.is_floating_point()): raise RuntimeError('FP16 weight verification failed')
    if torch.cuda.mem_get_info(device)[0] < 2*1024**3: raise RuntimeError('Insufficient free GPU memory; close other GPU jobs and retry')
    descriptor.model.to(memory_format=torch.channels_last)
    torch.cuda.synchronize(device); torch.cuda.empty_cache(); torch.cuda.reset_peak_memory_stats(device)
    print('MODEL READY | FP16 Full Channels Last',flush=True)
    def infer(raw):
        x=torch.from_numpy(np.frombuffer(raw,dtype=np.uint8).reshape(480,832,3)).float().div_(255).unsqueeze(0).movedim(-1,-3).to(device)
        y=descriptor(x.half().contiguous(memory_format=torch.channels_last)).float().cpu()
        if not torch.isfinite(y).all().item(): raise RuntimeError('Non-finite output')
        rgb=np.clip(255.0*y.clamp(0,1).movedim(1,-1)[0].numpy(),0,255).astype(np.uint8)
        if rgb.shape!=(960,1664,3): raise RuntimeError('Unexpected output shape')
        torch.cuda.synchronize(device)
        return rgb

    results=[]
    with torch.inference_mode():
        for cut in cuts:
            src=pathlib.Path(cut['source'])
            props=json.loads(run('ffprobe','-v','error','-show_streams','-of','json',src))
            stream=next(s for s in props['streams'] if s['codec_type']=='video' and not s.get('disposition',{}).get('attached_pic'))
            if (stream['width'],stream['height'])!=(832,480): raise RuntimeError('Unsupported AI source dimensions')
            results.append(process_cut(cut,infer))
            if torch.cuda.max_memory_reserved(device)>3072*1048576: raise RuntimeError('AI VRAM budget exceeded')
    verify(model,MODEL_HASH)
    report={'pass':True,'mode':'full_channels_last','frames':sum(x['frames'] for x in results),'cuts':results,'seconds':time.perf_counter()-start,'peak_reserved_mib':torch.cuda.max_memory_reserved(device)/1048576}
    a.report.write_text(json.dumps(report,indent=2),encoding='utf-8'); print(json.dumps(report),flush=True)

if __name__=='__main__': main()
