"""Get-ready steps run every time the app starts.

Each step checks first and only does work when something's missing, so the
first start takes a few minutes (installing the natural voice) and every
start after that takes about a second.
"""

import importlib
import json
import os
import re
import subprocess
import sys

IS_WIN = os.name == "nt"
OK, WARN, FAIL, RUNNING = "ok", "warn", "fail", "running"


def settings_path(data_dir):
    return os.path.join(data_dir, "settings.json")


def load_settings(data_dir):
    """Settings made in the app (they survive updates, unlike config.json)."""
    try:
        with open(settings_path(data_dir), encoding="utf-8") as f:
            return json.load(f)
    except (OSError, ValueError):
        return {}


def save_settings(data_dir, **changes):
    s = load_settings(data_dir)
    s.update(changes)
    os.makedirs(data_dir, exist_ok=True)
    with open(settings_path(data_dir), "w", encoding="utf-8") as f:
        json.dump(s, f, indent=2)
    return s


# ---------- Assetto Corsa folder ----------
def is_ac_folder(path):
    return bool(path) and os.path.isdir(os.path.join(path, "content", "tracks"))


def steam_libraries():
    """Steam library folders on this PC (Windows registry + libraryfolders.vdf)."""
    roots = []
    if IS_WIN:
        try:
            import winreg
            for hive, key, val in ((winreg.HKEY_CURRENT_USER, r"Software\Valve\Steam", "SteamPath"),
                                   (winreg.HKEY_LOCAL_MACHINE, r"SOFTWARE\WOW6432Node\Valve\Steam", "InstallPath")):
                try:
                    with winreg.OpenKey(hive, key) as k:
                        roots.append(winreg.QueryValueEx(k, val)[0])
                except OSError:
                    pass
        except ImportError:
            pass
        roots += [r"C:\Program Files (x86)\Steam", r"C:\Program Files\Steam"]
    libs = []
    for r in roots:
        r = os.path.normpath(r)
        if r not in libs:
            libs.append(r)
        vdf = os.path.join(r, "steamapps", "libraryfolders.vdf")
        try:
            with open(vdf, encoding="utf-8", errors="replace") as f:
                for p in re.findall(r'"path"\s+"([^"]+)"', f.read()):
                    p = os.path.normpath(p.replace("\\\\", "\\"))
                    if p not in libs:
                        libs.append(p)
        except OSError:
            pass
    return libs


def find_ac_folder(configured=None):
    if is_ac_folder(configured):
        return configured
    for lib in steam_libraries():
        p = os.path.join(lib, "steamapps", "common", "assettocorsa")
        if is_ac_folder(p):
            return p
    return None


# ---------- natural voice ----------
def piper_installed():
    importlib.invalidate_caches()
    for name in ("piper_tts", "piper"):
        try:
            importlib.import_module(name)
            return True
        except ImportError:
            continue
    return False


def console_python():
    """python.exe next to pythonw.exe, so pip runs normally even from the windowed app."""
    exe = sys.executable
    if IS_WIN and exe.lower().endswith("pythonw.exe"):
        alt = exe[:-len("pythonw.exe")] + "python.exe"
        if os.path.isfile(alt):
            return alt
    return exe


def pip_install(package, log=lambda line: None):
    flags = 0x08000000 if IS_WIN else 0          # CREATE_NO_WINDOW
    for extra in ([], ["--user"]):
        cmd = [console_python(), "-m", "pip", "install", "--upgrade", "--disable-pip-version-check", package] + extra
        try:
            p = subprocess.Popen(cmd, stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True,
                                 creationflags=flags)
        except OSError as e:
            log(f"Couldn't start pip: {e}")
            return False
        for line in p.stdout:
            log(line.rstrip())
        if p.wait() == 0:
            return True
        if extra:
            break
        log("Retrying as a per-user install...")
    return False


def voice_ready(data_dir, voice):
    return os.path.isfile(os.path.join(data_dir, "voices", voice + ".onnx"))


# ---------- the steps ----------
class Step:
    def __init__(self, key, title):
        self.key, self.title = key, title
        self.state, self.detail = RUNNING, ""


def run_steps(cfg, data_dir, update, log=lambda line: None):
    """Runs every step, calling update(step) as each changes. Returns the steps."""
    steps = {k: Step(k, t) for k, t in (("python", "Python"), ("ac", "Assetto Corsa folder"),
                                         ("engine", "Natural voice engine"), ("voice", "Natural voice"))}
    for s in steps.values():
        update(s)

    def done(key, state, detail):
        steps[key].state, steps[key].detail = state, detail
        update(steps[key])

    v = sys.version_info
    done("python", OK if v >= (3, 11) else FAIL,
         f"{v.major}.{v.minor}.{v.micro}" + ("" if v >= (3, 11) else ": AC Coach needs 3.11 or newer"))

    settings = load_settings(data_dir)
    ac = find_ac_folder(settings.get("ac_root") or cfg.get("ac_root"))
    if ac:
        if ac != settings.get("ac_root"):
            save_settings(data_dir, ac_root=ac)
        tracks = os.listdir(os.path.join(ac, "content", "tracks"))
        done("ac", OK, f"{ac} ({len(tracks)} tracks)")
    else:
        done("ac", FAIL, "Not found automatically. Choose your assettocorsa folder.")

    voice = cfg.get("piper_voice") or "en_US-lessac-medium"
    if cfg.get("voice_engine") == "windows":
        done("engine", OK, "Using the Windows voice (set in config)")
        done("voice", OK, "Not needed")
        return steps
    if piper_installed():
        done("engine", OK, "Installed")
    else:
        steps["engine"].detail = "Installing (first start only, about a minute)..."
        update(steps["engine"])
        ok = pip_install("piper-tts", log) and piper_installed()
        done("engine", OK if ok else WARN,
             "Installed" if ok else "Couldn't install it; the coach will use the Windows voice")
    if voice_ready(data_dir, voice):
        done("voice", OK, voice)
    elif steps["engine"].state != OK:
        done("voice", WARN, "Skipped (no voice engine)")
    else:
        steps["voice"].detail = f"Downloading {voice} (about 60 MB, first start only)..."
        update(steps["voice"])
        try:
            from .voices import download_voice
            download_voice(voice, os.path.join(data_dir, "voices"))
            done("voice", OK, voice)
        except Exception as e:          # network, disk, a changed voice library
            log(f"Voice download failed: {e}")
            done("voice", WARN, "Couldn't download it; the coach will use the Windows voice")
    return steps
