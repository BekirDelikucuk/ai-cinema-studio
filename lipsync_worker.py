"""Offline, single-face MuseTalk 1.5 inference with bounded GPU memory."""
import math
import os
from pathlib import Path
import subprocess
import sys
import wave

RUNTIME = Path(__file__).resolve().parent / 'data/lipsync'
sys.path.insert(0, str(RUNTIME / 'packages'))
os.environ['HF_HUB_OFFLINE'] = '1'
os.environ['TRANSFORMERS_OFFLINE'] = '1'

import cv2
import numpy as np
import torch
from diffusers import AutoencoderKL, UNet2DConditionModel
from transformers import WhisperFeatureExtractor, WhisperModel

FPS = 24
RATE = 16000
SIZE = 256
MODELS = RUNTIME / 'models'


def audio_context(path, device):
    with wave.open(str(path), 'rb') as wav:
        if (wav.getframerate(), wav.getnchannels(), wav.getsampwidth()) != (RATE, 1, 2):
            raise ValueError('Expected mono signed 16-bit PCM at 16 kHz.')
        audio = np.frombuffer(wav.readframes(wav.getnframes()), dtype='<i2').astype(np.float32) / 32768
    if not 0.2 <= len(audio) / RATE <= 15:
        raise ValueError('Use 0.2–15 seconds of dialogue per shot.')
    path = MODELS / 'whisper-tiny'
    extractor = WhisperFeatureExtractor.from_pretrained(path, local_files_only=True)
    whisper = WhisperModel.from_pretrained(path, local_files_only=True, dtype=torch.float16).eval().to(device)
    features = extractor(audio, sampling_rate=RATE, return_tensors='pt').input_features
    states = whisper.encoder(features.to(device=device, dtype=torch.float16), output_hidden_states=True).hidden_states
    sequence = torch.stack(states, dim=2)[0, :math.ceil(len(audio) / RATE * 50)].cpu()
    blank = torch.zeros_like(sequence[:1])
    sequence = torch.cat((blank.repeat(4, 1, 1), sequence, blank.repeat(10, 1, 1)))
    return sequence, speaking_frame_count(len(audio))


def speaking_frame_count(samples):
    return (samples * FPS + RATE - 1) // RATE


def audio_offset(frame):
    # Whisper features run at 50 Hz; do not assume two features per video frame.
    return frame * 50 // FPS


def mouth_mask(crop, mouth_x, mouth_y, face_width, face_height, corners=None):
    x1, y1, x2, y2 = crop
    sx, sy = SIZE / (x2 - x1), SIZE / (y2 - y1)
    cx = (mouth_x - x1) * sx
    cy = (mouth_y - y1 + face_height * .025) * sy
    rx = face_width * .29 * sx
    ry = face_height * .16 * sy
    angle = 0.0
    if corners is not None:
        left, right = sorted(corners, key=lambda pt: pt[0])
        dx, dy = (right[0]-left[0])*sx, (right[1]-left[1])*sy
        angle = math.degrees(math.atan2(dy, dx))
        rx = max(rx, math.hypot(dx, dy)*.72)
    # Smooth compact support; fully opaque mouth core and no changes outside.
    yy, xx = np.mgrid[:SIZE, :SIZE].astype(np.float32)
    theta = math.radians(angle)
    u = (xx-cx)*math.cos(theta)+(yy-cy)*math.sin(theta)
    v = -(xx-cx)*math.sin(theta)+(yy-cy)*math.cos(theta)
    radius = np.sqrt((u/max(8,rx))**2+(v/max(8,ry))**2)
    fade = np.clip((1.25-radius)/.55, 0, 1)
    return (fade*fade*(3-2*fade)).astype(np.float32)


def blend_mouth(frame, prediction, crop, mask):
    x1, y1, x2, y2 = crop
    original = frame[y1:y2, x1:x2]
    size = (x2-x1, y2-y1)
    base = original.astype(np.float32)
    color = cv2.resize(prediction, size, interpolation=cv2.INTER_CUBIC).astype(np.float32)
    alpha = np.clip(cv2.resize(mask, size, interpolation=cv2.INTER_LINEAR), 0, 1)
    # Match modest skin-tone offsets using only the feathered boundary.
    # Never copy original lip texture into the generated mouth core.
    ring = (alpha > .15) & (alpha < .45)
    if np.count_nonzero(ring) >= 24:
        offset = np.clip(np.median((base-color)[ring], axis=0), -12, 12)
        color += offset
    # Restore a bounded amount of original fine texture only at the seam.
    detail = np.clip(base-cv2.GaussianBlur(base, (0,0), 1.0), -10, 10)
    seam = (4*alpha*(1-alpha))[:, :, None]
    alpha = alpha[:, :, None]
    blended = color*alpha+base*(1-alpha)+.35*detail*seam
    original[:] = np.rint(np.clip(blended, 0, 255)).astype(np.uint8)


def face_geometry(face):
    """Approximate landmark-based MuseTalk crop using installed YuNet only.

    YuNet has five landmarks, not a full jaw contour; this is not the
    official dense-landmark detector. Use the box bottom as chin proxy.
    """
    x, y, w, h = map(float, face[:4])
    nose_y = float(face[9])
    mouth_y = float((face[11]+face[13])/2)
    middle = nose_y - .04*h
    chin = y+h
    if not (y < middle < mouth_y < chin):
        raise ValueError('Unreliable face landmarks for lip synchronization.')
    top = 2*middle-chin
    bottom = chin+.06*h
    # Keep the detector's horizontal extent rather than centering a square
    # on the mouth; avoid including ears and excess background.
    return np.array([x-.02*w, top, x+1.02*w, bottom], dtype=np.float64)


class FaceCrop:
    def __init__(self):
        self.detector = cv2.FaceDetectorYN.create(str(MODELS / 'face_detection_yunet_2023mar.onnx'),
                                                '', (320, 320), 0.75, 0.3, 200)
        self.previous = None
        self.previous_mouth = None

    def locate(self, frame):
        height, width = frame.shape[:2]
        self.detector.setInputSize((width, height))
        _, faces = self.detector.detect(frame)
        if faces is None:
            raise ValueError('No clear face in a dialogue frame. Use a front-facing close-up.')
        ranked = sorted(faces, key=lambda row: row[2] * row[3], reverse=True)
        face = ranked[0]
        if len(ranked) > 1 and ranked[1][2] * ranked[1][3] > .30 * face[2] * face[3]:
            raise ValueError('Multiple prominent faces detected. Use a single-speaker shot.')
        x, y, w, h = face[:4]
        if min(w, h) < 45:
            raise ValueError('Face is too small for lip synchronization. Use a closer shot.')
        detection = face_geometry(face)
        if self.previous is not None:
            # Do not lag behind large head movements.
            if np.max(np.abs(detection-self.previous)) < .12*h:
                detection = .85*detection + .15*self.previous
        self.previous = detection
        crop = tuple(int(round(v)) for v in detection)
        if crop[0] < 0 or crop[1] < 0 or crop[2] > width or crop[3] > height:
            raise ValueError('Face crop crosses the frame boundary. Use safe headroom.')
        if crop[2]-crop[0] < 45 or crop[3]-crop[1] < 45:
            raise ValueError('Invalid face crop. Use a closer shot.')
        # Filter landmarks in source coordinates, not across moving crop pixels.
        landmarks = np.array([face[10:12], face[12:14]], dtype=np.float32)
        if self.previous_mouth is not None:
            if np.max(np.linalg.norm(landmarks-self.previous_mouth, axis=1)) < .12*w:
                landmarks = .8*landmarks + .2*self.previous_mouth
        self.previous_mouth = landmarks
        mx, my = landmarks.mean(axis=0)
        return crop, mouth_mask(crop, mx, my, w, h, landmarks)


def preflight(source, speaking_frames):
    """Check every speaking frame on CPU before loading neural networks."""
    video = cv2.VideoCapture(str(source))
    tracker = FaceCrop()
    results = []
    try:
        if not video.isOpened():
            raise ValueError('Unable to open source video.')
        for index in range(speaking_frames):
            ok, frame = video.read()
            if not ok:
                raise ValueError('Video ends before dialogue. Use a longer clip.')
            try:
                results.append(tracker.locate(frame))
            except ValueError as error:
                raise ValueError(f'Face preflight at {index/FPS:.2f}s (frame {index+1}): {error}') from error
    finally:
        video.release()
    return results


def positional_encoding(device):
    positions = torch.arange(50, device=device).unsqueeze(1)
    exponent = torch.arange(0, 384, 2, device=device) * (-math.log(10000) / 384)
    angles = positions * exponent.exp()
    return torch.stack((angles.sin(), angles.cos()), dim=-1).flatten(1).half()


@torch.inference_mode()
def synchronize(source, speech, destination):
    if not torch.cuda.is_available():
        raise RuntimeError('CUDA must be available for local MuseTalk.')
    torch.set_num_threads(2)
    device = torch.device('cuda:0')
    with wave.open(str(speech), 'rb') as wav:
        if (wav.getframerate(), wav.getnchannels(), wav.getsampwidth()) != (RATE, 1, 2):
            raise ValueError('Expected mono signed 16-bit PCM at 16 kHz.')
        samples = wav.getnframes()
    if not .2 <= samples / RATE <= 15:
        raise ValueError('Use 0.2–15 seconds of dialogue per shot.')
    crops = preflight(source, speaking_frame_count(samples))
    print(f'FACE PREFLIGHT: PASS ({len(crops)} speaking frames)', flush=True)
    sequence, speaking_frames = audio_context(speech, device)
    torch.cuda.empty_cache()
    path = MODELS / 'MuseTalk/musetalkV15'
    weights = torch.load(path / 'unet.pth', map_location='cpu', weights_only=True, mmap=True)
    with torch.device('meta'):
        unet = UNet2DConditionModel.from_config(UNet2DConditionModel.load_config(path / 'musetalk.json'))
    unet.load_state_dict(weights, strict=True, assign=True)
    unet = unet.eval().to(device=device, dtype=torch.float16)
    del weights
    vae = AutoencoderKL.from_pretrained(MODELS / 'sd-vae-ft-mse', local_files_only=True,
                                        torch_dtype=torch.float16).eval().to(device)
    scale = vae.config.scaling_factor
    timestep = torch.zeros(1, dtype=torch.long, device=device)
    position = positional_encoding(device)
    video = cv2.VideoCapture(str(source))
    width = int(video.get(cv2.CAP_PROP_FRAME_WIDTH))
    height = int(video.get(cv2.CAP_PROP_FRAME_HEIGHT))
    if width <= 0 or height <= 0:
        video.release()
        raise ValueError('Unable to open the moving source clip.')
    command = ['ffmpeg', '-nostdin', '-v', 'error', '-y', '-f', 'rawvideo', '-pix_fmt', 'bgr24',
               '-s', f'{width}x{height}', '-r', str(FPS), '-i', '-', '-c:v', 'libx264',
               '-threads', '2', '-crf', '16', '-pix_fmt', 'yuv420p', str(destination)]
    frames = 0
    try:
        with subprocess.Popen(command, stdin=subprocess.PIPE) as encoder:
            try:
                while True:
                    ok, frame = video.read()
                    if not ok:
                        break
                    if frames < speaking_frames:
                        box, mask = crops[frames]
                        x1, y1, x2, y2 = box
                        crop = cv2.resize(frame[y1:y2, x1:x2], (SIZE, SIZE), interpolation=cv2.INTER_LANCZOS4)
                        img = torch.from_numpy(cv2.cvtColor(crop, cv2.COLOR_BGR2RGB))
                        img = img.permute(2, 0, 1).unsqueeze(0).to(device, torch.float16) / 127.5 - 1
                        masked = img.clone()
                        masked[:, :, SIZE // 2:, :] = -1
                        latent = vae.encode(torch.cat((masked, img))).latent_dist.mode() * scale
                        latent = latent.reshape(1, 8, SIZE // 8, SIZE // 8)
                        audio = sequence[audio_offset(frames):audio_offset(frames) + 10].reshape(1, 50, 384).to(device)
                        prediction = unet(latent, timestep, encoder_hidden_states=audio + position).sample
                        decoded = vae.decode(prediction / scale).sample
                        rgb = ((decoded[0].permute(1, 2, 0) + 1) * 127.5).clamp(0, 255).byte().cpu().numpy()
                        blend_mouth(frame, cv2.cvtColor(rgb, cv2.COLOR_RGB2BGR), box, mask)
                    encoder.stdin.write(frame.tobytes())
                    frames += 1
            finally:
                encoder.stdin.close()
            if encoder.wait() or frames < speaking_frames:
                raise RuntimeError('Lip sync could not encode every dialogue frame.')
    finally:
        video.release()


if __name__ == '__main__':
    synchronize(*(Path(argument) for argument in sys.argv[1:]))
