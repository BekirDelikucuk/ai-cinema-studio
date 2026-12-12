import json
import hashlib
import random
import shutil
import subprocess
import time
from pathlib import Path
from urllib.request import Request, build_opener, ProxyHandler
from urllib.parse import urlencode
from uuid import uuid4

ROOT = Path(__file__).resolve().parent
DATA = ROOT / 'data'
MEDIA = DATA / 'media'
MEDIA.mkdir(parents=True, exist_ok=True)
LEGACY = ROOT.parent / 'ai-film-studio'
COMFY = 'http://127.0.0.1:8189'
COMFY_ROOT = Path('C:/AI/tools/ComfyUI_ipadapter_research')
OLLAMA = 'http://127.0.0.1:11434'
HTTP = build_opener(ProxyHandler({}))
CHECKPOINT = 'Realistic_Vision_V5.1_fp16-no-ema.safetensors'
VAE = 'vae-ft-mse-840000-ema-pruned.safetensors'
VIDEO_FILTER = 'scale={w}:{h}:flags=lanczos:force_original_aspect_ratio=decrease,pad={w}:{h}:(ow-iw)/2:(oh-ih)/2,setsar=1,fps={fps}'
# Experimental profiles; the larger graphs require a real hardware check.
QUALITY_PROFILES = {'preview': (512, 288, 12), 'quality': (640, 360, 20), 'cinema': (768, 432, 24)}

def quality_profile(name):
    name = name or 'cinema'
    if name not in QUALITY_PROFILES:
        raise ValueError('Select preview, quality or cinema.')
    return QUALITY_PROFILES[name]

def generation_seed(value=None):
    if value is None or value == '':
        return random.randrange(2**32)
    if isinstance(value, bool) or not str(value).isdigit() or not 0 <= int(value) < 2**32:
        raise ValueError('Seed must be an integer between 0 and 4294967295.')
    return int(value)


def request(base, route, body=None, raw=False, timeout=20):
    payload = None if body is None else json.dumps(body).encode()
    with HTTP.open(Request(base + route, payload, {'Content-Type': 'application/json'}),
                   timeout=timeout) as response:
        return response.read() if raw else json.load(response)


def run(*args, cwd=None, payload=None):
    process = subprocess.run(list(map(str, args)), cwd=cwd, input=payload,
                             capture_output=True, timeout=1200)
    if process.returncode:
        raise RuntimeError(process.stderr.decode(errors='replace')[-2000:])
    return process.stdout


def ffmpeg(*args):
    return run('ffmpeg', '-nostdin', '-hide_banner', '-loglevel', 'error', '-y', *args)


def asset(name):
    path = MEDIA / Path(name).name
    if path.name != name or not path.is_file():
        raise ValueError(f'Media unavailable: {name}')
    return path


def probe(path, kind='video'):
    data = json.loads(run('ffprobe', '-v', 'error', '-show_streams', '-show_format', '-of', 'json', path))
    stream = next((s for s in data['streams'] if s['codec_type'] == kind
                   and not s.get('disposition', {}).get('attached_pic')), None)
    if stream is None:
        raise ValueError(f'{path.name} has no {kind} stream')
    return stream, float(data['format']['duration'])


def voice(text, voice_id, target):
    root = LEGACY / 'output/phase-m/t002-kokoro'
    profile = json.loads((LEGACY / 'output/phase-s/the-second-signal/speech-runtime-profile.json').read_bytes())
    if voice_id not in profile['voices']:
        raise ValueError('Select an installed Kokoro voice for the speaking character.')
    worker = LEGACY / 'src/ai_film_studio/speech_provider/infrastructure/kokoro_worker.py'
    model = root / 'model'
    payload = dict(text=text, voice=str(model / profile['voices'][voice_id]),
                   config=str(model / 'config.json'), model=str(model / 'kokoro-v1_0.pth'),
                   packages=profile['packages'])
    run(profile['python'], worker, cwd=target.parent, payload=json.dumps(payload).encode())
    (target.parent / 'speech.wav').replace(target)


def lipsync_available():
    runtime = DATA / 'lipsync'
    return all((runtime / file).is_file() for file in (
        'models/verified.txt', 'models/face_detection_yunet_2023mar.onnx',
        'models/MuseTalk/musetalkV15/unet.pth',
        'models/whisper-tiny/model.safetensors',
        'models/sd-vae-ft-mse/diffusion_pytorch_model.safetensors',
        'packages/diffusers/__init__.py', 'packages/cv2/__init__.py',
    ))


def wan_frames_for_audio(seconds):
    import math
    return 4 * math.ceil(max(0, math.ceil(seconds * 24) - 1) / 4) + 1


def dialogue_timing(speech, seconds):
    import math
    stream, duration = probe(speech, 'audio')
    duration = float(stream.get('duration') or duration)
    if not math.isfinite(duration) or not 0.2 <= duration <= 15:
        raise ValueError('Dialogue recording must be 0.2–15 seconds.')
    if duration > seconds + .001:
        raise ValueError(f'Dialogue is {duration:.3f}s; shot is {seconds:.3f}s. Shorten dialogue or select a longer supported clip. No automatic speech truncation.')
    return {'speech_seconds': round(duration, 4), 'shot_seconds': round(seconds, 4),
            'dialogue_headroom_seconds': round(seconds-duration, 4)}


def video_geometry(path):
    from fractions import Fraction
    data = json.loads(run('ffprobe', '-v', 'error', '-select_streams', 'v:0', '-count_frames', '-show_streams', '-of', 'json', path))
    stream = data['streams'][0]
    if Fraction(stream['avg_frame_rate']) != 24:
        raise RuntimeError('Expected 24 FPS video.')
    count = int(stream['nb_read_frames'])
    if count < 1:
        raise RuntimeError('Empty video.')
    return (stream['width'], stream['height'], count)


def validate_sync_output(source, target):
    expected = video_geometry(source)
    if video_geometry(target) != expected:
        raise RuntimeError('Lip sync changed source resolution or frame count; output rejected.')
    stream, duration = probe(target, 'audio')
    duration = float(stream.get('duration') or duration)
    if abs(duration - expected[2]/24) > .05:
        raise RuntimeError('Synchronized audio/video durations differ by more than 50 ms.')
    return expected


def speech_activity_intervals(audio, length):
    """Conservative energy-based activity, not phoneme recognition."""
    import math
    import struct
    import wave
    with wave.open(str(audio), 'rb') as wav:
        if (wav.getnchannels(), wav.getsampwidth(), wav.getframerate()) != (1, 2, 16000):
            raise ValueError('Expected mono 16 kHz PCM dialogue.')
        raw = wav.readframes(wav.getnframes())
    samples = struct.unpack('<' + 'h' * (len(raw)//2), raw)
    hop = 320  # 20 ms
    levels = [math.sqrt(sum(x*x for x in samples[i:i+hop])/len(samples[i:i+hop]))
              for i in range(0, len(samples), hop)]
    # Retain quiet phonemes: threshold no higher than -48 dBFS, with relative floor.
    peak = max(levels, default=0)
    if peak < 32:
        raise ValueError('Dialogue recording has no usable activity.')
    threshold = min(32768 * 10**(-48/20), peak * 0.015)
    active = [i for i, rms in enumerate(levels) if rms >= threshold]
    if not active:
        raise ValueError('Dialogue recording has no detected activity.')
    ranges = []
    for i in active:
        a, b = max(0., i*.02-.20), min(length, (i+1)*.02+.20)
        if ranges and a <= ranges[-1][1]+.45:
            ranges[-1][1] = max(ranges[-1][1], b)
        else:
            ranges.append([a,b])
    return ranges


def preserve_silent_reactions(source, synchronized, audio, target):
    geometry = video_geometry(source)
    if video_geometry(synchronized) != geometry:
        raise RuntimeError('Cannot blend videos with different geometry.')
    length = geometry[2]/24
    intervals = speech_activity_intervals(audio, length)
    # Full-frame crossfade only at speech boundaries. No face-mask claim.
    # A = original Wan frame, B = MuseTalk frame. Protect speech with 200 ms guard.
    terms = [f'clip(min((T-{a:.6f}+0.125)/0.125,({b:.6f}+0.125-T)/0.125),0,1)'
             for a,b in intervals]
    weight = terms[0]
    for term in terms[1:]:
        weight = f'max({weight},{term})'
    expr = f'A*(1-({weight}))+B*({weight})'
    ffmpeg('-i', source, '-i', synchronized, '-filter_complex',
           f"[0:v]setpts=PTS-STARTPTS,format=yuv420p[a];[1:v]setpts=PTS-STARTPTS,format=yuv420p[b];[a][b]blend=all_expr='{expr}':shortest=1,settb=1/24,setpts=N,fps=24[out]",
           '-map', '[out]', '-an', '-c:v', 'libx264', '-crf', 16, '-threads', 2,
           '-pix_fmt', 'yuv420p', target)
    if video_geometry(target) != geometry:
        raise RuntimeError('Speech-aware composition changed video geometry.')
    return intervals


def lip_sync(video, speech, folder, preserve_reactions=False):
    if not lipsync_available():
        raise RuntimeError('The local MuseTalk runtime is missing.')
    cool_gpu()
    source, audio = folder / 'source.mp4', folder / 'audio.wav'
    ffmpeg('-i', video, '-an', '-vf', 'fps=24', '-c:v', 'libx264', '-crf', 16, '-threads', 2, '-pix_fmt', 'yuv420p', source)
    geometry = video_geometry(source)
    length = geometry[2]/24
    if not 0.2 <= length <= 15:
        raise ValueError('Use a moving clip of 0.2–15 seconds per shot.')
    dialogue_timing(speech, length)
    ffmpeg('-i', speech, '-ac', 1, '-ar', 16000, '-c:a', 'pcm_s16le', audio)
    silent = folder / 'synchronized-video.mp4'
    run(COMFY_ROOT / 'python_embeded/python.exe', ROOT / 'lipsync_worker.py', source, audio, silent)
    if video_geometry(silent) != geometry:
        raise RuntimeError('MuseTalk changed source resolution or frame count; output rejected.')
    if preserve_reactions:
        blended = folder / 'speech-aware-video.mp4'
        intervals = preserve_silent_reactions(source, silent, audio, blended)
        (folder / 'speech-activity.json').write_text(json.dumps({'intervals': intervals, 'method': 'energy_guarded_crossfade_v1'}, indent=2), encoding='utf-8')
        silent = blended
    target = folder / 'synchronized.mp4'
    ffmpeg('-i', silent, '-i', speech, '-map', '0:v:0', '-map', '1:a:0', '-c:v', 'copy',
           '-af', 'apad', '-t', f'{length:.9f}', '-c:a', 'aac', '-movflags', '+faststart', target)
    validate_sync_output(source, target)
    return target


def workflow(prompt, reference=None, motion=False, frames=24, quality='cinema', seed=None, portrait=False):
    if portrait and (motion or reference):
        raise ValueError('Portrait generation must be a single new still.')
    width, height, steps = (512, 512, 28) if portrait else (quality_profile(quality) if motion else (1024, 576, 28))
    def node(kind, **inputs):
        return {'class_type': kind, 'inputs': inputs}

    graph = {
        '1': node('CheckpointLoaderSimple', ckpt_name=CHECKPOINT),
        '2': node('VAELoader', vae_name=VAE),
        '7': node('CLIPTextEncode', clip=['1', 1], text=prompt),
        '8': node('CLIPTextEncode', clip=['1', 1], text=('blurry, distorted anatomy, watermark, text, collage, diptych, triptych, split screen, contact sheet, multiple people, duplicate face, two heads, cropped head' if portrait else 'blurry, distorted anatomy, watermark, text')),
        '12': node('VAEDecode', samples=['11', 0], vae=['2', 0]),
        '13': node('SaveImage', images=['12', 0], filename_prefix='cinema/studio'),
    }
    if reference:
        graph.update({
            '3': node('LoadImage', image=reference),
            '4': node('ImageScale', image=['3', 0], upscale_method='lanczos',
                      width=width, height=height, crop='center'),
            '5': node('VAEEncode', pixels=['4', 0], vae=['2', 0]),
        })
    else:
        graph['5'] = node('EmptyLatentImage', width=width, height=height, batch_size=1)
    model, latent = ['1', 0], ['5', 0]
    if motion:
        graph.update({
            '6': node('RepeatLatentBatch', samples=latent, amount=frames),
            '9': node('ADE_StandardStaticContextOptions', context_length=8, context_overlap=2),
            '10': node('ADE_AnimateDiffLoaderGen1', model=model, model_name='mm_sd_v15_v2.ckpt',
                       beta_schedule='autoselect', context_options=['9', 0]),
        })
        model, latent = ['10', 0], ['6', 0]
    graph['11'] = node('KSampler', model=model, latent_image=latent, seed=generation_seed(seed),
                       steps=steps, cfg=7.0, sampler_name='dpmpp_2m',
                       scheduler='karras', positive=['7', 0], negative=['8', 0],
                       denoise=0.45 if reference else 1.0)
    return graph


def directed_still_workflow(prompt, reference, size, seed, denoise, framing):
    """Object inserts start from noise unless an explicit composition anchor is supplied."""
    graph = workflow(prompt, reference, seed=seed)
    width, height = size
    if reference:
        graph['4']['inputs'].update(width=width, height=height)
        graph['11']['inputs']['denoise'] = denoise
    else:
        graph['5']['inputs'].update(width=width, height=height)
    graph['11']['inputs']['steps'] = 30
    graph['8']['inputs']['text'] += ', people, face, person, silhouette, collage, split screen'
    if framing == 'insert':
        graph['8']['inputs']['text'] += ', wide room view, full room, establishing shot, distant subject, tiny object'
        if 'analog signal strength meter' in prompt.casefold():
            graph['8']['inputs']['text'] += ', light bulb, glowing filament, syringe, sewing needle, freestanding needle, dangling probe, exposed wire, medical instrument, LCD, digital display, seven segment digits, numeric screen'
    return graph


def comfy_frames(prompt, folder, reference=None, frames=1, quality='cinema', seed=None, portrait=False, *, still_composition=None, still_denoise=.45, still_framing='insert'):
    cool_gpu()
    queue = request(COMFY, '/queue')
    if queue.get('queue_running') or queue.get('queue_pending'):
        raise RuntimeError('ComfyUI is busy. Wait for the existing job; do not retry concurrently.')
    name = None
    if reference:
        inputs = DATA / 'comfy/input'
        inputs.mkdir(parents=True, exist_ok=True)
        name = uuid4().hex + '.png'
        ffmpeg('-i', reference, '-frames:v', 1, inputs / name)
    if still_composition is not None:
        if frames != 1 or portrait:
            raise ValueError('Directed still composition requires a single still image.')
        graph = directed_still_workflow(prompt, name, still_composition, seed, still_denoise, still_framing)
    else:
        graph = workflow(prompt, name, frames > 1, frames, quality, seed, portrait=portrait)
    try:
        submitted = request(COMFY, '/prompt', {'prompt': graph})
    except Exception as exc:
        raise RuntimeError(f'ComfyUI submission failed: {exc}') from exc
    task = submitted['prompt_id']
    deadline = time.monotonic() + (900 if quality == 'preview' else 3600)
    try:
        while time.monotonic() < deadline:
            history = request(COMFY, '/history/' + task).get(task)
            if history:
                (folder / 'comfy-history.json').write_text(json.dumps(history), encoding='utf-8')
                if history.get('status', {}).get('status_str') != 'success':
                    raise RuntimeError(str(history.get('status'))[-1500:])
                images = history['outputs']['13']['images']
                if len(images) != frames:
                    raise RuntimeError(f'Expected {frames} frames, received {len(images)}')
                for index, item in enumerate(images):
                    image = request(COMFY, '/view?' + urlencode({k: item[k] for k in
                                    ('filename', 'subfolder', 'type')}), raw=True)
                    (folder / f'{index:04}.png').write_bytes(image)
                return
            time.sleep(2)
        raise RuntimeError(f'ComfyUI timed out for {task}. Inspect ComfyUI before retrying.')
    finally:
        if name:
            (inputs / name).unlink(missing_ok=True)


def cool_gpu():
    if not shutil.which('nvidia-smi'):
        return
    for _ in range(30):
        temperatures = run('nvidia-smi', '--query-gpu=temperature.gpu',
                           '--format=csv,noheader,nounits').decode().splitlines()
        if all(int(value) <= 78 for value in temperatures if value.strip().isdigit()):
            return
        time.sleep(2)
    raise RuntimeError('The GPU remained above 78 °C before launch. Resume when it cools.')


def encode_motion(folder, frames, quality):
    # Check the native frames before adding synthetic intermediate frames.
    hashes = run('ffmpeg', '-v', 'error', '-framerate', '8', '-i', folder / '%04d.png',
                 '-frames:v', frames, '-f', 'framemd5', '-')
    rows = [line for line in hashes.splitlines() if not line.startswith(b'#')]
    if len(rows) != frames or len({line.split(b',')[-1] for line in rows}) < 2:
        raise RuntimeError('Missing frames or no changed native decoded frames.')
    native = folder / 'motion-native.mp4'
    ffmpeg('-framerate', 8, '-i', folder / '%04d.png', '-frames:v', frames,
           '-c:v', 'libx264', '-crf', 16, '-pix_fmt', 'yuv420p', native)
    target = folder / 'motion.mp4'
    # Pad the tail for the interpolation filter's look-ahead, then preserve exact length.
    vf = ('fps=24' if quality == 'preview' else
          'tpad=stop_mode=clone:stop_duration=0.5,minterpolate=fps=24:mi_mode=mci:mc_mode=aobmc:me_mode=bidir:vsbmc=1')
    ffmpeg('-framerate', 8, '-i', folder / '%04d.png', '-vf', vf, '-frames:v', frames * 3,
           '-c:v', 'libx264', '-crf', 16, '-preset', 'slow', '-threads', 2,
           '-pix_fmt', 'yuv420p', '-movflags', '+faststart', target)
    stream, duration = probe(target)
    if int(stream.get('nb_frames', 0)) != frames * 3 or abs(duration - frames / 8) > .05:
        raise RuntimeError('Interpolated clip has unexpected duration or frame count.')
    return target


def motion(prompt, folder, reference, frames=24, quality='cinema', seed=None):
    started = time.monotonic()
    quality_profile(quality)
    comfy_frames(prompt, folder, reference, frames, quality, seed)
    target = encode_motion(folder, frames, quality)
    return target, round(time.monotonic() - started, 2)


def publish(path, suffix):
    name = uuid4().hex + suffix
    shutil.copyfile(path, MEDIA / name)
    return name


# Wan profiles tested on the user's RTX 3050 Ti with 49 frames.
WAN_PROFILES = {
    'wan_standard': (640, 352, 20),
    'wan_high': (832, 480, 30),
    'wan_optimized': (832, 480, 8),
    'wan_cinema': (1024, 576, 30),
    'wan_ultra': (1280, 704, 30),
}


def wan_workflow(prompt, reference, frames, quality, seed):
    width, height, steps = WAN_PROFILES[quality]
    if frames not in (49, 121, 241):
        raise ValueError('Choose 49, 121 or 241 Wan frames (long clips are experimental).')
    optimized = quality == 'wan_optimized'
    if optimized and (frames != 121 or not reference):
        raise ValueError('Wan Optimized requires Image-to-Video and 121 final frames (61 native).')
    def node(kind, **inputs):
        return {'class_type': kind, 'inputs': inputs}
    graph = {
        '1': node('UnetLoaderGGUF', unet_name='Wan2.2-TI2V-5B-Q4_K_M.gguf'),
        '2': node('CLIPLoaderGGUF', clip_name='umt5-xxl-encoder-Q4_K_M.gguf', type='wan'),
        '3': node('VAELoader', vae_name='wan2.2_vae.safetensors'),
        '4': node('ModelSamplingSD3', model=['1', 0], shift=8.0),
        '5': node('CLIPTextEncode', clip=['2', 0], text=prompt),
        '6': node('CLIPTextEncode', clip=['2', 0], text='cartoon, anime, CGI appearance, blurry, distorted face, deformed hands, extra fingers, flickering, jitter, ghosting, warped background, unnatural motion, unstable identity, static image, low quality'),
        '7': node('Wan22ImageToVideoLatent', vae=['3', 0], width=width, height=height, length=61 if optimized else frames, batch_size=1),
        '8': node('KSampler', model=['4', 0], positive=['5', 0], negative=['6', 0], latent_image=['7', 0], seed=generation_seed(seed), steps=steps, cfg=5.0, sampler_name='uni_pc', scheduler='simple', denoise=1.0),
        '9': node('VAEDecodeTiled', samples=['8', 0], vae=['3', 0], tile_size=384 if optimized else 256, overlap=64, temporal_size=32, temporal_overlap=8),
        '10': node('CreateVideo', images=['9', 0], fps=24.0),
        '11': node('SaveVideo', video=['10', 0], filename_prefix='wan22/studio_' + uuid4().hex, format='mp4', codec='h264'),
    }
    if reference:
        graph['12'] = node('LoadImage', image=reference)
        graph['7']['inputs']['start_image'] = ['12', 0]
    return graph


RIFE_MODEL = 'rife_v4.26.safetensors'
RIFE_SHA256 = '151874592c877740e5db11522f4514df569eeafb0a0fcb2696f16e9e8d317c94'


def require_rife():
    model = DATA / 'comfy/models/frame_interpolation' / RIFE_MODEL
    if not model.is_file() or hashlib.sha256(model.read_bytes()).hexdigest() != RIFE_SHA256:
        raise RuntimeError('Verified RIFE v4.26 model missing or SHA256 mismatch. No render started.')
    for name in ('LoadVideo', 'GetVideoComponents', 'FrameInterpolationModelLoader', 'FrameInterpolate', 'CreateVideo', 'SaveVideo'):
        info = request(COMFY, '/object_info/' + name).get(name)
        if not info:
            raise RuntimeError('RIFE node missing: ' + name)
        if name == 'FrameInterpolationModelLoader':
            spec = info['input']['required']['model_name']
            options = spec[0] if isinstance(spec[0], list) else spec[1].get('options', [])
            if RIFE_MODEL not in options:
                raise RuntimeError('RIFE model not detected by ComfyUI.')


def validate_optimized_video(path, frames):
    from fractions import Fraction
    data = json.loads(run('ffprobe', '-v', 'error', '-select_streams', 'v:0', '-count_frames', '-show_streams', '-show_format', '-of', 'json', path))
    stream = data['streams'][0]
    if ((stream['width'], stream['height']) != (832, 480)
        or Fraction(stream['avg_frame_rate']) != 24
        or int(stream['nb_read_frames']) != frames
        or abs(float(data['format']['duration']) - frames / 24) > .06):
        raise RuntimeError(f'Optimized output does not match 832x480, 24 FPS, {frames} frames.')


def rife_workflow(name, prefix):
    def n(cls, **inputs): return {'class_type': cls, 'inputs': inputs}
    return {'1': n('LoadVideo', file=name),
            '2': n('GetVideoComponents', video=['1', 0]),
            '3': n('FrameInterpolationModelLoader', model_name=RIFE_MODEL),
            '4': n('FrameInterpolate', interp_model=['3', 0], images=['2', 0], multiplier=2),
            '5': n('CreateVideo', images=['4', 0], fps=24.0),
            '6': n('SaveVideo', video=['5', 0], filename_prefix=prefix, format='mp4', codec='h264')}


def rife_interpolate(native, folder):
    started = time.monotonic()
    validate_optimized_video(native, 61)
    queue = request(COMFY, '/queue')
    if queue.get('queue_running') or queue.get('queue_pending'):
        raise RuntimeError('ComfyUI busy before RIFE interpolation.')
    tag = uuid4().hex
    name = 'studio_rife_' + tag + '.mp4'
    staged = DATA / 'comfy/input' / name
    staged.parent.mkdir(parents=True, exist_ok=True)
    graph = rife_workflow(name, 'rife/studio_' + tag)
    task = None
    submitted = False
    finished = False
    try:
        shutil.copyfile(native, staged)
        submitted = True
        task = request(COMFY, '/prompt', {'prompt': graph})['prompt_id']
        deadline = time.monotonic() + 600
        while time.monotonic() < deadline:
            history = request(COMFY, '/history/' + task).get(task)
            if history:
                status = history.get('status', {})
                if status.get('status_str') == 'error' or status.get('completed'):
                    finished = True
                    (folder / 'rife-history.json').write_text(json.dumps(history), encoding='utf-8')
                    if status.get('status_str') != 'success':
                        raise RuntimeError('RIFE failed: ' + str(status)[-2500:])
                    items = [i for v in history.get('outputs', {}).get('6', {}).values() if isinstance(v, list) for i in v if isinstance(i, dict) and i.get('filename', '').endswith('.mp4')]
                    if len(items) != 1:
                        raise RuntimeError('RIFE output not uniquely identified.')
                    target = folder / 'rife-final.mp4'
                    target.write_bytes(request(COMFY, '/view?' + urlencode({k: items[0][k] for k in ('filename', 'subfolder', 'type')}), raw=True, timeout=60))
                    validate_optimized_video(target, 121)
                    return target, round(time.monotonic() - started, 3)
            time.sleep(.25)
        raise RuntimeError(f'RIFE job {task} timed out. Inspect ComfyUI before retrying.')
    finally:
        if not submitted or finished:
            staged.unlink(missing_ok=True)


def wan_motion(prompt, folder, reference, frames, quality, seed):
    started = time.monotonic()
    optimized = quality == 'wan_optimized'
    if optimized:
        if frames != 121 or not reference:
            raise ValueError('Wan Optimized requires Image-to-Video and 121 final frames (61 native).')
        require_rife()
    cool_gpu()
    queue = request(COMFY, '/queue')
    if queue.get('queue_running') or queue.get('queue_pending'):
        raise RuntimeError('ComfyUI is busy. Do not retry concurrently.')
    inputs = DATA / 'comfy/input'
    name = None
    task = None
    finished = False
    try:
        if reference:
            inputs.mkdir(parents=True, exist_ok=True)
            name = uuid4().hex + '.png'
            ffmpeg('-i', reference, '-frames:v', 1, inputs / name)
        graph = wan_workflow(prompt, name, frames, quality, seed)
        # Never substitute an older engine if Wan is unavailable.
        for key in ('UnetLoaderGGUF', 'CLIPLoaderGGUF', 'Wan22ImageToVideoLatent', 'SaveVideo'):
            if not request(COMFY, '/object_info/' + key).get(key):
                raise RuntimeError('Wan node missing: ' + key + '. Restart ComfyUI with wan22-paths.yaml.')
        task = request(COMFY, '/prompt', {'prompt': graph})['prompt_id']
        # Longer native clips can take hours on low-VRAM hardware.
        deadline = time.monotonic() + 6 * 3600
        while time.monotonic() < deadline:
            history = request(COMFY, '/history/' + task).get(task)
            if not history:
                time.sleep(3)
                continue
            finished = True
            (folder / 'comfy-history.json').write_text(json.dumps(history), encoding='utf-8')
            if history.get('status', {}).get('status_str') != 'success':
                raise RuntimeError('Wan generation failed: ' + str(history.get('status'))[-2500:])
            # SaveVideo output metadata may use images or videos depending on ComfyUI version.
            prefix = graph['11']['inputs']['filename_prefix'].split('/')[-1]
            output = DATA / 'comfy/output/wan22'
            candidates = list(output.glob(prefix + '_*.mp4'))
            if len(candidates) != 1:
                raise RuntimeError(f'Wan output not uniquely found for {task}: {output}')
            target = folder / 'motion.mp4'
            shutil.copyfile(candidates[0], target)
            if optimized:
                validate_optimized_video(target, 61)
                native = folder / 'motion-native.mp4'
                target.replace(native)
                wan_seconds = round(time.monotonic() - started, 3)
                final, rife_seconds = rife_interpolate(native, folder)
                (folder / 'optimized-timing.json').write_text(json.dumps({'wan_seconds': wan_seconds, 'rife_seconds': rife_seconds}), encoding='utf-8')
                return final, round(time.monotonic() - started, 2)
            stream, duration = probe(target)
            from fractions import Fraction
            width, height, _ = WAN_PROFILES[quality]
            if ((stream['width'], stream['height']) != (width, height)
                or Fraction(stream['r_frame_rate']) != 24
                or int(stream.get('nb_frames', 0)) != frames
                or abs(duration - frames / 24) > .06):
                raise RuntimeError('Wan output does not match the requested native video settings.')
            return target, round(time.monotonic() - started, 2)
        raise RuntimeError(f'Wan job {task} timed out. Inspect ComfyUI before retrying.')
    finally:
        # Keep the input if the remote task may still be running.
        if name and (task is None or finished):
            (inputs / name).unlink(missing_ok=True)


def portrait_geometry(faces, width, height):
    """Conservative single-face gate; not an identity or collage classifier."""
    if faces is None or len(faces) != 1:
        return f'Expected one visible face; detected {0 if faces is None else len(faces)}.'
    x, y, w, h = map(float, faces[0][:4])
    if min(w, h) < 64 or h / height < .25 or w / width < .17:
        return 'Face too small for a master portrait.'
    if not .28 <= (x + w / 2) / width <= .72:
        return 'Face must be centered in the master portrait.'
    if x < 0 or y < 0 or x + w > width or y + h > height:
        return 'Face is clipped by the portrait boundary.'
    return ''


def inspect_portrait_local(path):
    import sys
    sys.path.insert(0, str(DATA / 'lipsync/packages'))
    import cv2
    import numpy as np
    model = DATA / 'lipsync/models/face_detection_yunet_2023mar.onnx'
    if not model.is_file():
        raise RuntimeError('Existing YuNet face detector not found.')
    image = cv2.imdecode(np.fromfile(str(path), dtype=np.uint8), cv2.IMREAD_COLOR)
    if image is None:
        return 'Cannot read portrait image.'
    h, w = image.shape[:2]
    if max(h, w) > 1024:
        scale = 1024 / max(h, w)
        image = cv2.resize(image, (round(w * scale), round(h * scale)))
    h, w = image.shape[:2]
    detector = cv2.FaceDetectorYN.create(str(model), '', (w, h), .65, .3, 500)
    _, faces = detector.detect(image)
    return portrait_geometry(faces, w, h)


def portrait_issue(path):
    # Reuse the already installed MuseTalk OpenCV runtime, not the Studio venv.
    script = ('import sys,json; sys.path.insert(0,sys.argv[1]); '
              'from media import inspect_portrait_local; '
              'print(json.dumps(inspect_portrait_local(sys.argv[2])))')
    result = run(COMFY_ROOT / 'python_embeded/python.exe', '-c', script, ROOT, path)
    return json.loads(result.decode().strip().splitlines()[-1])


def require_portrait(path):
    issue = portrait_issue(path)
    if issue:
        raise ValueError('Invalid character reference: ' + issue + ' Open Character Studio and generate a new reference.')


def generate_portrait(prompt, folder):
    errors = []
    for attempt in range(2):
        candidate = folder / f'portrait-{attempt}'
        candidate.mkdir()
        comfy_frames(prompt, candidate, portrait=True)
        path = candidate / '0000.png'
        issue = portrait_issue(path)
        if not issue:
            return path
        errors.append(issue)
    raise ValueError('No valid single-face portrait after two attempts: ' + ' / '.join(errors))

# Scene composition: image conditioning is independent of the video engine.
SCENE_ADAPTER = 'ip-adapter-plus-face_sd15.safetensors'
SCENE_VISION = 'CLIP-ViT-H-14-laion2B-s32B-b79K.safetensors'


def scene_workflow(prompt, character_image, location_image, quality, seed, *, directed=False, anchored=False, composition_retry=False):
    width, height, _ = WAN_PROFILES[quality]
    def node(kind, **inputs):
        return {'class_type': kind, 'inputs': inputs}
    fresh = directed and composition_retry and not anchored
    graph = workflow(prompt, None if fresh else location_image, seed=seed)
    graph['5' if fresh else '4']['inputs'].update(width=width, height=height)
    graph['8']['inputs']['text'] += ', cropped head, cropped chin, extreme close-up, collage, split screen, duplicate faces, multiple people, plain studio backdrop'
    graph.update({
        '20': node('LoadImage', image=character_image),
        '21': node('IPAdapterModelLoader', ipadapter_file=SCENE_ADAPTER),
        '22': node('CLIPVisionLoader', clip_name=SCENE_VISION),
        '23': node('IPAdapterAdvanced', model=['1', 0], ipadapter=['21', 0], image=['20', 0],
                   clip_vision=['22', 0], weight=.8, weight_type='linear', combine_embeds='concat',
                   start_at=0.0, end_at=1.0, embeds_scaling='V only'),
    })
    graph['11']['inputs'].update(model=['23', 0], denoise=.55 if anchored else .85, steps=30)
    if directed and 'look directly into the camera' not in prompt.casefold():
        graph['8']['inputs']['text'] += ', posed portrait, fashion pose, looking at viewer, direct eye contact, publicity photograph, beauty retouch, glossy plastic skin'
        graph['23']['inputs'].update(weight=.80, start_at=0.0, end_at=1.0)
        graph['11']['inputs']['denoise'] = .55 if anchored else (1.0 if fresh else .85)
        graph['8']['inputs']['text'] += ', empty room, absent actor, distant person, tiny face, back of head, full body, wide establishing shot'
    if fresh:
        graph['11']['inputs']['denoise'] = 1.0
    graph['13']['inputs']['filename_prefix'] = 'cinema/scene_' + uuid4().hex
    return graph


def scene_geometry(faces, width, height):
    if faces is None or len(faces) != 1:
        return 'Scene must contain exactly one detected face.'
    x, y, w, h = map(float, faces[0][:4])
    if min(w,h) < 96 or not .25 <= h / height <= .65:
        return 'Face size unsuitable for a dialogue medium close-up.'
    if x < .04 * width or x+w > .96*width or y < .08*height or y+h > .86*height:
        return 'Face too close to frame edge.'
    return ''


def framing_crop(faces, width, height):
    """Find a modest aspect-preserving crop; never invent missing pixels."""
    if faces is None or len(faces) != 1:
        return None
    x,y,w,h = map(float, faces[0][:4])
    if not (w > 0 and h > 0 and x >= 0 and y >= 0 and x+w <= width and y+h <= height):
        return None
    # A crop cannot restore missing headroom. Reserve estimated hair and shoulders.
    for scale in (.90, .85, .80, .75):
        cw, ch = round(width*scale), round(height*scale)
        left = max(0, min(width-cw, round(x+w/2-cw/2)))
        top = max(0, min(height-ch, round(y+h/2-.43*ch)))
        if y-top < .30*h or top+ch-(y+h) < .40*h:
            continue
        sx, sy = width/cw, height/ch
        face = [[(x-left)*sx,(y-top)*sy,w*sx,h*sy]]
        if not scene_geometry(face,width,height):
            return left,top,cw,ch
    return None


def inspect_scene_local(path, corrected=None):
    import sys
    sys.path.insert(0, str(DATA / 'lipsync/packages'))
    import cv2
    import numpy as np
    image = cv2.imdecode(np.fromfile(str(path), dtype=np.uint8), cv2.IMREAD_COLOR)
    if image is None:
        return 'Cannot read scene image.'
    h, w = image.shape[:2]
    detector = cv2.FaceDetectorYN.create(str(DATA / 'lipsync/models/face_detection_yunet_2023mar.onnx'), '', (w,h), .65,.3,500)
    _, faces = detector.detect(image)
    issue = scene_geometry(faces,w,h)
    if not issue or corrected is None:
        return issue
    crop = framing_crop(faces,w,h)
    if crop is None:
        return issue
    x,y,cw,ch = crop
    candidate = cv2.resize(image[y:y+ch,x:x+cw],(w,h),interpolation=cv2.INTER_CUBIC)
    _, detected = detector.detect(candidate)
    if scene_geometry(detected,w,h):
        return issue
    # Keep the original ComfyUI PNG metadata and record the actual crop.
    from PIL import Image, PngImagePlugin
    metadata = PngImagePlugin.PngInfo()
    with Image.open(path) as original:
        for key, value in original.info.items():
            if isinstance(value, str):
                metadata.add_text(key, value)
    metadata.add_text('cinema_framing_crop', json.dumps({'x':x,'y':y,'width':cw,'height':ch,'output_width':w,'output_height':h}))
    Image.fromarray(cv2.cvtColor(candidate, cv2.COLOR_BGR2RGB)).save(corrected, pnginfo=metadata)
    return ''


def _generate_scene_once(prompt, character_path, location_path, folder, quality, seed, *, directed=False, anchored=False, composition_retry=False):
    require_portrait(character_path)
    cool_gpu()
    queue = request(COMFY, '/queue')
    if queue.get('queue_running') or queue.get('queue_pending'):
        raise RuntimeError('ComfyUI is busy.')
    for kind, key, expected in [('IPAdapterModelLoader','ipadapter_file',SCENE_ADAPTER), ('CLIPVisionLoader','clip_name',SCENE_VISION)]:
        info = request(COMFY, '/object_info/' + kind).get(kind, {})
        choices = info.get('input', {}).get('required', {}).get(key, [[]])[0]
        if expected not in choices:
            raise RuntimeError(f'{kind}: model not visible: {expected}. Restart ComfyUI with scene model paths.')
    if not request(COMFY, '/object_info/IPAdapterAdvanced').get('IPAdapterAdvanced'):
        raise RuntimeError('IPAdapterAdvanced missing. Check ComfyUI startup.')
    inputs = DATA / 'comfy/input'
    inputs.mkdir(parents=True, exist_ok=True)
    names = [uuid4().hex + '.png' for _ in range(2)]
    task = None
    finished = False
    try:
        for path, name in zip((character_path, location_path), names):
            ffmpeg('-i', path, '-frames:v', 1, inputs / name)
        graph = scene_workflow(prompt, *names, quality, seed, directed=directed, anchored=anchored, composition_retry=composition_retry)
        task = request(COMFY, '/prompt', {'prompt': graph})['prompt_id']
        deadline = time.monotonic() + 3600
        while time.monotonic() < deadline:
            history = request(COMFY, '/history/' + task).get(task)
            if not history:
                time.sleep(2)
                continue
            finished = True
            if history.get('status', {}).get('status_str') != 'success':
                raise RuntimeError('Scene composition failed: ' + str(history.get('status'))[-2500:])
            images = history['outputs']['13']['images']
            if len(images) != 1:
                raise RuntimeError('Expected one scene image.')
            item = images[0]
            target = folder / 'scene.png'
            target.write_bytes(request(COMFY, '/view?' + urlencode({k:item[k] for k in ('filename','subfolder','type')}), raw=True))
            script = ('import sys,json; sys.path.insert(0,sys.argv[1]); from media import inspect_scene_local; print(json.dumps(inspect_scene_local(sys.argv[2],sys.argv[3])))')
            args = (ROOT, target, folder / 'framed.png')
            issue = json.loads(run(COMFY_ROOT / 'python_embeded/python.exe', '-c', script, *args).decode().strip().splitlines()[-1])
            if issue:
                raise SceneFramingError(issue)
            return folder / 'framed.png' if (folder / 'framed.png').is_file() else target
        raise RuntimeError(f'Scene job {task} timed out. Inspect ComfyUI before retrying.')
    finally:
        if task is None or finished:
            for name in names:
                (inputs / name).unlink(missing_ok=True)


class SceneFramingError(ValueError):
    pass


def generate_scene(prompt, character_path, location_path, folder, quality, seed, *, directed=False, anchor_path=None):
    issues = []
    for attempt in range(2):
        destination = folder / f'scene-attempt-{attempt+1}'
        destination.mkdir()
        instruction = prompt if not attempt or directed else prompt + ', single centered head-and-shoulders composition, generous headroom, entire chin visible, face occupies one third of frame height, medium close-up, camera at eye level'
        if directed and attempt:
            reason = issues[-1]
            correction = ('Exactly one prominent actor in the central third of the image, chest-up foreground composition, visible three-quarter face, both eyes visible, mouth unobstructed, generous headroom, no distant figure or empty room. ' if 'exactly one' in reason else
                          'Recompose with the actor in the central third, move away from all frame edges, leave generous headroom and side margins, full head and chin visible, chest-up three-quarter view, face about one third of image height. ' if 'frame edge' in reason else
                          'Chest-up foreground framing, face occupies about one third of frame height, neither distant nor extreme close-up, entire chin and head visible, actor in central third. ')
            instruction = correction + prompt
        try:
            return _generate_scene_once(instruction, character_path, anchor_path or location_path, destination, quality, (seed+attempt) % 2**32, directed=directed, anchored=bool(anchor_path), composition_retry=bool(directed and attempt))
        except SceneFramingError as exc:
            issues.append(str(exc))
    raise ValueError('Scene reference not replaced after two attempts: ' + ' / '.join(issues) + '. Inspect ComfyUI output.')


def inspect_object_still_local(path):
    import sys
    sys.path.insert(0, str(DATA / 'lipsync/packages'))
    import cv2
    import numpy as np
    image = cv2.imdecode(np.fromfile(str(path), dtype=np.uint8), cv2.IMREAD_COLOR)
    if image is None:
        return 'Cannot read object reference.'
    h, w = image.shape[:2]
    detector = cv2.FaceDetectorYN.create(str(DATA / 'lipsync/models/face_detection_yunet_2023mar.onnx'), '', (w,h), .65,.3,500)
    _, faces = detector.detect(image)
    return 'Unexpected detected face in object reference.' if faces is not None and len(faces) else ''


def generate_object_reference(prompt, location_path, folder, quality, seed, *, framing="insert", anchor_path=None):
    width, height, _ = WAN_PROFILES[quality]
    for attempt in range(2):
        destination = folder / f'object-attempt-{attempt+1}'
        destination.mkdir()
        reference = anchor_path or (location_path if framing == 'wide' else None)
        comfy_frames(prompt, destination, reference=reference, seed=(seed+attempt) % 2**32,
                     still_composition=(width,height), still_denoise=.45, still_framing=framing)
        candidate = destination / '0000.png'
        script = ('import sys,json; sys.path.insert(0,sys.argv[1]); from media import inspect_object_still_local; '
                  'print(json.dumps(inspect_object_still_local(sys.argv[2])))')
        issue = json.loads(run(COMFY_ROOT / 'python_embeded/python.exe', '-c', script, ROOT, candidate).decode().strip().splitlines()[-1])
        if not issue:
            return candidate
    raise ValueError('Object reference not replaced after two attempts: ' + issue)
