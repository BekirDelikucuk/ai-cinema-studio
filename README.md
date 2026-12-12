# AI Cinema Studio

Double-click **Start Studio.cmd**. The launcher opens the local studio at http://127.0.0.1:8765 and starts the existing offline ComfyUI installation on port 8189. Ollama uses the existing local server on port 11434.

The application reuses the FastAPI environment and approved AnimateDiff and Kokoro files from the adjacent ai-film-studio installation. No package or model installation is part of startup. React and TypeScript source is in src. To rebuild on this computer, run npm.cmd run build using the existing dashboard dependencies linked at node_modules. The browser loads the bundled assets from dist.

## Edit and produce

1. Choose or create a series in **Series Manager**. Edit the story, target counts, format, language and series bible there.
2. Create cast and locations in their studios. Upload references or generate them using the installed SD 1.5 checkpoint. Reopen the editor with **Refresh** to select a generated reference.
3. Add seasons and episodes. Type a screenplay in **Script Studio**, or draft a scene with Ollama. Ollama receives the current project bible, cast and locations, season arc and up to 12 preceding episode records. Review the generated scene and save its continuity updates.
4. In **Storyboard Editor**, assign a scene label, character, location, dialogue and movement prompt to each shot. In **Video Generation**, queue a shot, scene or episode. Multiple episodes in a season can be selected in **Seasons & Episodes**.
5. In **Voice & Lip Sync**, select an English-speaking character with a Kokoro voice and generate dialogue. With a generated or imported moving clip and the speech track saved, choose **Synchronize lips with MuseTalk**. Use a single front-facing close-up, with dialogue short enough to fit inside the clip. A synchronized clip with its dialogue track can also be imported.
6. Import music, ambience and effects in **Audio Studio**. Change shot order and replace media in **Timeline Editor**.
7. Queue an export in **Export Studio**. The exporter checks for missing shot media and refuses to drop speaking shots or omit their dialogue. It produces H.264/AAC MP4 and a separate SRT when dialogue is present. The SRT uses shot-level timing.

**Production Queue** records the next item to run. Pause and cancel are cooperative at item boundaries. Interrupted jobs are paused when the studio restarts. Refresh the workspace after a job completes to load changed records. Episode video jobs retain existing clips. The explicit shot regeneration action creates a new clip.

Projects, clips, job progress and exports live in data. The built-in demonstration is editable data loaded from demo.json. The first launch seeds the project, and later launches preserve edits.

On this machine, **The Last Transmission → Season 1 → Dead Air — cold open** contains eight generated four-second shots and three original sound stems. Its 32.02-second 1080p/24 FPS stereo export passed full FFmpeg decode. Native motion generation and transfer took about ten minutes for the eight shots. The sequence contains visible temporal instability and no spoken dialogue.

**Dead Air - spoken pilot** adds Emma's synchronized close-up as a ninth editable shot. Its 36.02-second 1080p/24 FPS stereo export passed full FFmpeg decode and includes a separate English SRT file.

## Validated environment and limits

- Windows 11, RTX 3050 Ti Laptop, 4,096 MiB VRAM and about 15.3 GiB system RAM.
- AnimateDiff uses the installed SD 1.5 models and produces 512 x 288 at 8 native FPS. A three-second reference-based benchmark took 67.91 seconds including fetching and encoding. The preview is 24 FPS. The generated sequence shows modest motion and some background instability.
- Kokoro produced 3.6 seconds of English dialogue. The installed voices are af_heart and am_michael.
- Wan 2.1 1.3B and LTX-Video 2B are candidates for separate evaluation. Their compatible weights were absent on this machine. Wan reports 8.19 GB VRAM for its reference run, and LTX-Video publishes an 8 GB GPU example. [Wan 2.1](https://github.com/Wan-Video/Wan2.1) · [LTX-Video](https://github.com/Lightricks/LTX-Video)
- MuseTalk 1.5 uses batch size one in fp16 with Whisper-tiny, a local VAE and OpenCV YuNet face detection. The worker adjusts the mouth area of an existing moving clip, then the studio adds the speech track. Use shots between 0.2 and 15 seconds. Turned, obscured, very small or multiple prominent faces can fail. [MuseTalk reference implementation](https://github.com/TMElyralab/MuseTalk)
- The local close-up test synchronized 2.425 seconds of English dialogue into a four-second moving clip in 50.22 seconds. Sampled GPU usage peaked at 2,481 MiB. The output decoded fully and showed different mouth shapes during the line.
- Reference-conditioned generation is available for individual shots. Review each shot for identity preservation, prompt adherence and movement before export.
- Multi-minute production throughput, sustained visual quality and lipsync reliability over a variety of face angles remain unverified.

### Reinstall the local lip-sync runtime

Run `python setup_lipsync.py` from the project directory. The setup reuses ComfyUI's Python and CUDA-enabled PyTorch, installs two pinned package versions in data/lipsync/packages, and verifies the pinned model files by SHA-256. Downloads use the upstream repositories and require internet access. The inference worker runs offline.
