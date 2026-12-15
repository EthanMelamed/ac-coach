"""Natural-sounding voice: Piper, a neural text-to-speech engine that runs on
your PC (no account, no cost, works offline once the voice is downloaded).

Start AC Coach installs it (pip install piper-tts) and downloads the voice set in
config.json (piper_voice). If Piper isn't available the coach falls back to
the Windows voice automatically.

Voices to try (set piper_voice, then restart AC Coach):
  en_US-lessac-medium   clear, neutral American (default)
  en_US-ryan-medium     American male
  en_GB-alan-medium     British male
  en_US-amy-medium      American female
More at https://rhasspy.github.io/piper-samples/
"""

import logging
import os
import threading
import wave

from .audio import trim_leading_silence

log = logging.getLogger("accoach")
DEFAULT_VOICE = "en_US-lessac-medium"


def _piper():
    try:
        import piper_tts as mod            # piper-tts 1.9+
    except ImportError:
        import piper as mod                # older releases
    return mod


def piper_installed():
    try:
        _piper()
        return True
    except ImportError:
        return False


def voice_path(voices_dir, voice):
    return os.path.join(voices_dir, voice + ".onnx")


def download_voice(voice, voices_dir):
    """Downloads the voice model (about 60 MB) from the Piper voice library."""
    os.makedirs(voices_dir, exist_ok=True)
    try:
        from piper_tts.download_voices import download_voice as dl
    except ImportError:
        from piper.download_voices import download_voice as dl
    from pathlib import Path
    name = dl(voice, Path(voices_dir))
    return name


class PiperEngine:
    name = "piper"

    def __init__(self, voice, voices_dir, speed=1.1):
        mod = _piper()
        path = voice_path(voices_dir, voice)
        if not os.path.isfile(path):
            raise FileNotFoundError(f"voice {voice} isn't downloaded")
        self.voice_name = voice
        self.voice = mod.PiperVoice.load(path)
        self.syn = None
        cls = getattr(mod, "SynthesisConfig", None)
        if cls is not None:
            self.syn = cls(length_scale=1.0 / max(0.5, min(2.0, speed)))
        self.speed = speed
        self.lock = threading.Lock()

    def render(self, text, path):
        with self.lock:
            with wave.open(path, "wb") as wf:
                if hasattr(self.voice, "synthesize_wav"):
                    self.voice.synthesize_wav(text, wf, syn_config=self.syn)
                else:                                   # piper-tts 1.2 interface
                    self.voice.synthesize(text, wf, length_scale=1.0 / self.speed)
        trim_leading_silence(path)


def make_engine(cfg, data_dir):
    """The configured natural voice, or None to use the Windows voice."""
    mode = cfg.get("voice_engine", "auto")
    if mode == "windows":
        return None
    voice = cfg.get("piper_voice") or DEFAULT_VOICE
    try:
        engine = PiperEngine(voice, os.path.join(data_dir, "voices"), cfg.get("voice_speed", 1.1))
        log.info("Voice: %s (natural voice)", voice)
        return engine
    except ImportError:
        msg = "The natural voice isn't installed yet (restart AC Coach to set it up). Using the Windows voice."
    except FileNotFoundError:
        msg = f"The natural voice {voice} isn't downloaded yet (restart AC Coach to set it up). Using the Windows voice."
    except Exception as e:                              # a broken model file, missing runtime, ...
        msg = f"The natural voice couldn't start ({e}). Using the Windows voice."
    (log.warning if mode == "piper" else log.info)(msg)
    return None
