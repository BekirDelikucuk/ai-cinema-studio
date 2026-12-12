"""Install the pinned offline lip-sync runtime inside the studio data directory."""
from concurrent.futures import ThreadPoolExecutor
import hashlib
from pathlib import Path
import subprocess

from media import COMFY_ROOT, DATA

ROOT = DATA / 'lipsync'
MODELS = ROOT / 'models'
PYTHON = COMFY_ROOT / 'python_embeded/python.exe'
PACKAGES = ('diffusers==0.38.0', 'opencv-python-headless==4.13.0.92')
REPOSITORIES = {
    'TMElyralab/MuseTalk': ('c9ac4cdcedcae22c186fbbf67261961e246c4760', {
        'musetalkV15/musetalk.json': '5b6923aee04d71692e0e9846c471e0a4ea07a4f686d39545e472bd4ba17e1b47',
        'musetalkV15/unet.pth': '7ebf6c98c181e20838e4c0054e96e944ac60d5d692cc01db42839fe11b787007',
    }),
    'openai/whisper-tiny': ('169d4a4341b33bc18d8881c4b69c2e104e1cc0af', {
        'config.json': 'ffdccec4f3211f4c63310f2b7098f309fe70f3952cedc5e4d11e43f5b2379b98',
        'preprocessor_config.json': '9b5cd03a36fbb8a627c64d98a5b5b126ead95a77720723944487311f0110b666',
        'model.safetensors': '7ebd0e69e78190ffe1438491fa05cc1f5c1aa3a4c4db3bc1723adbb551ea2395',
    }),
    'stabilityai/sd-vae-ft-mse': ('31f26fdeee1355a5c34592e401dd41e45d25a493', {
        'config.json': '92d3dfb746fca211a2c9e019e285f8597412211728dce3c5bcf4eda0f2d62e7e',
        'diffusion_pytorch_model.safetensors': 'a1d993488569e928462932c8c38a0760b874d166399b14414135bd9c42df5815',
    }),
}
YUNET_REVISION = '48b10fa505aeb51fbd127fc60a5c660040e823b7'
YUNET_FILE = 'face_detection_yunet_2023mar.onnx'
YUNET_SHA256 = '8f2383e4dd3cfbb4553ea8718107fc0423210dc964f9f4280604804ed2552fa4'


def digest(path):
    with path.open('rb') as stream:
        return hashlib.file_digest(stream, 'sha256').hexdigest()


def fetch(job):
    url, path, expected = job
    if path.is_file():
        if digest(path) != expected:
            raise RuntimeError(f'Existing file does not match the pinned checksum: {path}')
        return
    path.parent.mkdir(parents=True, exist_ok=True)
    partial = path.with_suffix(path.suffix + '.part')
    subprocess.run(['curl.exe', '--fail', '--location', '--show-error', '--silent',
                    '--continue-at', '-', '--retry', '2', '--output', str(partial), url], check=True)
    if digest(partial) != expected:
        raise RuntimeError(f'Download does not match the pinned checksum: {partial}')
    partial.replace(path)


def main():
    overlay = ROOT / 'packages'
    subprocess.run(['uv', 'pip', 'install', '--target', str(overlay), '--python', str(PYTHON),
                    '--no-deps', *PACKAGES], check=True)
    jobs = [(f'https://huggingface.co/{repository}/resolve/{revision}/{filename}',
             MODELS / repository.split('/')[1] / filename, checksum)
            for repository, (revision, files) in REPOSITORIES.items()
            for filename, checksum in files.items()]
    jobs.append((f'https://media.githubusercontent.com/media/opencv/opencv_zoo/{YUNET_REVISION}'
                 f'/models/face_detection_yunet/{YUNET_FILE}', MODELS / YUNET_FILE, YUNET_SHA256))
    with ThreadPoolExecutor(max_workers=4) as pool:
        list(pool.map(fetch, jobs))
    (MODELS / 'verified.txt').write_text('MuseTalk 1.5 and pinned companion weights verified.\n', encoding='utf-8')
    print('MuseTalk runtime verified.', flush=True)


if __name__ == '__main__':
    main()
