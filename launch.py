from pathlib import Path
import subprocess
import sys
import time
import webbrowser

from media import COMFY, DATA, ROOT, request

COMFY_ROOT = Path("C:/AI/tools/ComfyUI_ipadapter_research")
STUDIO = "http://127.0.0.1:8765"


def online(base, path):
    try:
        request(base, path, timeout=2)
        return True
    except OSError:
        return False


def launch(args, name):
    with (DATA / f"{name}.log").open("ab") as log:
        return subprocess.Popen(args, cwd=ROOT, stdout=log, stderr=log,
                                creationflags=subprocess.CREATE_NO_WINDOW)


def main():
    if not (ROOT / "dist/index.html").exists():
        raise SystemExit("Studio frontend build is missing.")
    comfy_dir = DATA / "comfy"
    comfy_dir.mkdir(exist_ok=True)
    if not online(COMFY, "/system_stats"):
        configs = [ROOT / "comfy-paths.yaml"]
        if (ROOT / "wan22-paths.yaml").is_file():
            configs.append(ROOT / "wan22-paths.yaml")
        launch([COMFY_ROOT / "python_embeded/python.exe", "-s", COMFY_ROOT / "ComfyUI/main.py",
                "--listen", "127.0.0.1", "--port", "8189", "--base-directory", comfy_dir,
                "--extra-model-paths-config", *configs, "--lowvram",
                "--disable-api-nodes", "--disable-auto-launch"], "comfy")
    if not online(STUDIO, "/openapi.json"):
        launch([sys.executable, "-m", "uvicorn", "app:app", "--host", "127.0.0.1",
                "--port", "8765"], "studio")
    for _ in range(30):
        if online(STUDIO, "/openapi.json"):
            webbrowser.open(STUDIO)
            return
        time.sleep(1)
    raise SystemExit("Studio startup timed out. Inspect data/studio.log.")


if __name__ == "__main__":
    main()
