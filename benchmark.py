import argparse
from pathlib import Path

from media import DATA, motion, voice


def main():
    parser = argparse.ArgumentParser(description='Run a bounded local motion and speech benchmark.')
    parser.add_argument('reference', type=Path)
    parser.add_argument('prompt')
    parser.add_argument('--dialogue')
    parser.add_argument('--voice', default='af_heart')
    args = parser.parse_args()
    folder = DATA / 'benchmark'
    folder.mkdir(exist_ok=True)
    clip, seconds = motion(args.prompt, folder, args.reference)
    print(f'{clip}: {seconds:.2f} seconds', flush=True)
    if args.dialogue:
        target = folder / 'dialogue.wav'
        voice(args.dialogue, args.voice, target)
        print(target, flush=True)


if __name__ == '__main__':
    main()
