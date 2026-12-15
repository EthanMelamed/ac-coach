"""Sound output: pre-rendered clips played at precise times.

On Windows, voice clips are rendered once with the built-in speech engine
(System.Speech via PowerShell, no installs), leading silence is trimmed so a
clip's sound starts the instant it's played, and playback uses winsound.
Everywhere else (and in --sim) a console backend prints what would be heard.
"""

import array
import hashlib
import logging
import math
import os
import subprocess
import sys
import threading
import time
import wave

IS_WIN = sys.platform == "win32"


class Clip:
    def __init__(self, path, duration, label):
        self.path, self.duration, self.label = path, duration, label


def _wav_duration(path):
    with wave.open(path, "rb") as w:
        return w.getnframes() / float(w.getframerate())


def write_tone(path, freq, dur, rate=44100, vol=0.5):
    n = int(rate * dur)
    fade = int(rate * 0.005)
    data = array.array("h")
    for i in range(n):
        env = min(1.0, i / fade, (n - 1 - i) / fade) if fade else 1.0
        data.append(int(32767 * vol * env * math.sin(2 * math.pi * freq * i / rate)))
    with wave.open(path, "wb") as w:
        w.setnchannels(1)
        w.setsampwidth(2)
        w.setframerate(rate)
        w.writeframes(data.tobytes())


def trim_leading_silence(path, threshold=600, keep_s=0.005):
    with wave.open(path, "rb") as w:
        params = w.getparams()
        frames = w.readframes(w.getnframes())
    if params.sampwidth != 2:
        return
    samples = array.array("h")
    samples.frombytes(frames)
    ch = params.nchannels
    first = next((i for i, s in enumerate(samples) if abs(s) > threshold), 0)
    first = max(0, first // ch - int(keep_s * params.framerate)) * ch
    last = len(samples) - next((i for i, s in enumerate(reversed(samples)) if abs(s) > threshold), 0)
    last = min(len(samples), last + int(0.05 * params.framerate) * ch)
    with wave.open(path, "wb") as w:
        w.setparams(params)
        w.writeframes(samples[first:last].tobytes())


def _ps_quote(text):
    return "'" + text.replace("'", "''") + "'"


def render_speech(items, rate=2, voice=None):
    """items: list of (text, wav_path). Renders all in one PowerShell call."""
    if not IS_WIN or not items:
        return False
    lines = ["Add-Type -AssemblyName System.Speech",
             "$s = New-Object System.Speech.Synthesis.SpeechSynthesizer",
             f"$s.Rate = {int(rate)}"]
    if voice:
        lines.append(f"try {{ $s.SelectVoice({_ps_quote(voice)}) }} catch {{}}")
    for text, path in items:
        lines.append(f"$s.SetOutputToWaveFile({_ps_quote(path)}); $s.Speak({_ps_quote(text)}); $s.SetOutputToNull()")
    lines.append("$s.Dispose()")
    try:
        res = subprocess.run(["powershell", "-NoProfile", "-NonInteractive", "-Command", "; ".join(lines)],
                             capture_output=True, timeout=60,
                             creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
    except (OSError, subprocess.SubprocessError) as e:
        logging.getLogger("accoach").warning("Speech rendering failed: %s", e)
        return False
    ok = True
    for _, path in items:
        if os.path.isfile(path) and os.path.getsize(path) > 100:
            trim_leading_silence(path)
        else:
            ok = False
    if not ok:
        err = (res.stderr or b"").decode(errors="replace").strip()[:800]
        logging.getLogger("accoach").warning("Speech rendering produced no audio. PowerShell said: %s", err or "(nothing)")
    return ok


# One line, single quotes only: Windows passes it to PowerShell without any
# escaping, so nothing in it can be mangled on the way.
_SERVER_SCRIPT = "; ".join([
    "Add-Type -AssemblyName System.Speech",
    "$s = New-Object System.Speech.Synthesis.SpeechSynthesizer",
    "$s.Rate = __RATE__",
    "__VOICE__",
    "try { [Console]::InputEncoding = [System.Text.Encoding]::UTF8 } catch {}",
    "[Console]::Out.WriteLine('READY')",
    "[Console]::Out.Flush()",
    "while ($true) { $line = [Console]::In.ReadLine(); if ($line -eq $null) { break }; "
    "$parts = $line.Split([char]9, 2); "
    "try { $s.SetOutputToWaveFile($parts[0]); $s.Speak($parts[1]); $s.SetOutputToNull(); "
    "[Console]::Out.WriteLine('OK') } "
    "catch { $s.SetOutputToNull(); [Console]::Out.WriteLine('ERR ' + $_.Exception.Message) }; "
    "[Console]::Out.Flush() }",
])


class SpeechServer:
    """One PowerShell process kept running, so a new phrase renders in a
    fraction of a second instead of the ~1 s it takes to start PowerShell."""

    def __init__(self, rate=2, voice=None):
        script = _SERVER_SCRIPT.replace("__RATE__", str(int(rate)))
        script = script.replace("__VOICE__", f"try {{ $s.SelectVoice({_ps_quote(voice)}) }} catch {{}}" if voice else "$null")
        self.proc = subprocess.Popen(
            ["powershell", "-NoProfile", "-NonInteractive", "-Command", script],
            stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
            text=True, encoding="utf-8", bufsize=1, creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
        self._lock = threading.Lock()
        if self._readline(20.0) != "READY":
            self.close()
            raise OSError("speech server didn't start")

    def _readline(self, timeout):
        box = []
        th = threading.Thread(target=lambda: box.append(self.proc.stdout.readline()), daemon=True)
        th.start()
        th.join(timeout)
        return box[0].strip() if box else None

    def render(self, text, path):
        clean = text.replace("\t", " ").replace("\n", " ")
        with self._lock:
            if self.proc.poll() is not None:
                raise OSError("speech server stopped")
            self.proc.stdin.write(f"{path}\t{clean}\n")
            self.proc.stdin.flush()
            reply = self._readline(15.0)
        if reply != "OK":
            raise OSError(f"speech server: {reply}")
        trim_leading_silence(path)

    def close(self):
        try:
            self.proc.stdin.close()
            self.proc.terminate()
        except OSError:
            pass


class ClipLibrary:
    """Voice and beep clips, cached on disk by text."""

    def __init__(self, folder, rate=2, voice=None, render=True, engine=None):
        self.folder, self.rate, self.voice, self.render = folder, rate, voice, render
        self.engine = engine          # natural voice (Piper) if set, else the Windows voice
        self._server, self._server_failed = None, False
        os.makedirs(folder, exist_ok=True)
        self._clips = {}
        self._lock = threading.Lock()

    def _path(self, text):
        who = f"piper:{self.engine.voice_name}:{self.engine.speed}" if self.engine else f"win:{self.rate}:{self.voice}"
        h = hashlib.sha1(f"{text}|{who}".encode()).hexdigest()[:12]
        return os.path.join(self.folder, f"v_{h}.wav")

    def get(self, text):
        with self._lock:
            return self._clips.get(text)

    def ensure(self, texts):
        """Make sure clips exist for these texts (renders missing ones)."""
        todo, ready = [], []
        for text in texts:
            if self.get(text):
                continue
            path = self._path(text)
            if os.path.isfile(path):
                ready.append((text, path))
            else:
                todo.append((text, path))
        if todo and self.render:
            self._render_items(todo)
            ready.extend((t, p) for t, p in todo if os.path.isfile(p))
        with self._lock:
            for text, path in ready:
                try:
                    self._clips[text] = Clip(path, _wav_duration(path), text)
                except (OSError, wave.Error, EOFError):
                    pass
        for text in texts:
            if not self.get(text):
                # console / fallback: estimated speaking time
                with self._lock:
                    self._clips[text] = Clip(None, 0.08 * len(text.split()) + 0.25, text)

    def _render_items(self, todo):
        if self.engine is not None:
            left = []
            for text, path in todo:
                try:
                    self.engine.render(text, path)
                except Exception as e:
                    logging.getLogger("accoach").warning("Natural voice failed for %r (%s); using the Windows voice.",
                                                         text, e)
                    left.append((text, path))
            todo = left
            if not todo:
                return
        if IS_WIN and self._server is None and not self._server_failed:
            try:
                self._server = SpeechServer(self.rate, self.voice)
            except (OSError, ValueError) as e:
                self._server_failed = True
                logging.getLogger("accoach").warning("Fast speech renderer unavailable (%s); using the slow one.", e)
        if self._server is not None:
            left = []
            for text, path in todo:
                try:
                    self._server.render(text, path)
                except OSError as e:
                    logging.getLogger("accoach").warning("Speech render failed for %r: %s", text, e)
                    left.append((text, path))
            todo = left
            if left:
                self._server.close()
                self._server, self._server_failed = None, True
        if todo:
            render_speech(todo, self.rate, self.voice)

    def usable(self, text):
        """The clip for this text if it can be played now: rendered audio on
        Windows, or a timed placeholder in console runs (sims, replays, tests)."""
        clip = self.get(text) if text else None
        if clip is None:
            return None
        if clip.path or not (IS_WIN and self.render):
            return clip
        return None

    def preset(self, durations):
        """Use known clip lengths without audio files (replays)."""
        with self._lock:
            for text, dur in durations.items():
                self._clips[text] = Clip(None, dur, text)

    def durations(self, names):
        return {n: self.get(n).duration for n in names if self.get(n)}

    def beeps(self):
        specs = {"beep_low": (880, 0.08), "beep_high": (1320, 0.16)}
        for name, (freq, dur) in specs.items():
            path = os.path.join(self.folder, f"{name}.wav")
            if not os.path.isfile(path):
                write_tone(path, freq, dur)
            with self._lock:
                self._clips[name] = Clip(path, dur, name)


class ConsoleOut:
    def __init__(self, clock=time.perf_counter, quiet=False):
        self.clock, self.quiet, self.log = clock, quiet, []
        self.listeners = []

    def play(self, clip):
        now = self.clock()
        self.log.append((now, clip.label))
        for fn in self.listeners:
            fn(now, clip.label)
        if not self.quiet:
            logging.getLogger("accoach").info(f"  [{now:9.2f}s] SAY: {clip.label}")


class WinOut(ConsoleOut):
    def play(self, clip):
        import winsound
        super().play(clip)
        if clip.path:
            winsound.PlaySound(clip.path, winsound.SND_FILENAME | winsound.SND_ASYNC | winsound.SND_NODEFAULT)


class Scheduler:
    """Plays clips at exact times. Events can be moved or cancelled until they fire.
    Live mode runs a timing thread; sim mode calls pump(now) every frame."""

    def __init__(self, out, clock=time.perf_counter):
        self.out, self.clock = out, clock
        self._events = {}      # tag -> [time, clip, priority]
        self._lock = threading.Condition()
        self.busy_until = 0.0
        self.fired = []        # (tag, time) of fired events
        self._thread = None
        self._stop = False
        self.events = lambda *a, **k: None

    def schedule(self, tag, when, clip, priority=1):
        with self._lock:
            self._events[tag] = [when, clip, priority]
            self._lock.notify()

    def move(self, tag, when):
        with self._lock:
            ev = self._events.get(tag)
            if ev:
                ev[0] = when
                self._lock.notify()

    def cancel(self, prefix):
        with self._lock:
            for tag in [t for t in self._events if t.startswith(prefix)]:
                del self._events[tag]

    def pending(self, prefix=""):
        with self._lock:
            return any(t.startswith(prefix) for t in self._events)

    def next_time(self, prefix=""):
        with self._lock:
            times = [e[0] for t, e in self._events.items() if t.startswith(prefix)]
        return min(times) if times else None

    def play_now(self, clip, priority=0):
        """Low-priority immediate playback (skipped if the channel is busy)."""
        now = self.clock()
        if priority == 0 and now < self.busy_until:
            return False
        self._fire("now_" + clip.label, now, clip)
        return True

    def _fire(self, tag, now, clip, when=None):
        self.busy_until = now + clip.duration
        self.fired.append((tag, now))
        self.out.play(clip)
        self.events("sound", t=now, tag=tag, label=clip.label, due=when,
                    late_ms=None if when is None else round((now - when) * 1000, 2))

    def pump(self, now=None):
        now = self.clock() if now is None else now
        due = []
        with self._lock:
            for tag, (when, clip, _p) in list(self._events.items()):
                if when <= now:
                    due.append((when, tag, clip))
                    del self._events[tag]
        for when, tag, clip in sorted(due, key=lambda d: d[0]):
            self._fire(tag, now, clip, when)

    def start(self):
        self._thread = threading.Thread(target=self._run, daemon=True)
        self._thread.start()

    def stop(self):
        self._stop = True
        with self._lock:
            self._lock.notify()

    def _run(self):
        while not self._stop:
            with self._lock:
                nxt = min((e[0] for e in self._events.values()), default=None)
                now = self.clock()
                wait = 0.05 if nxt is None else nxt - now
                if wait > 0.02:
                    self._lock.wait(min(wait - 0.015, 0.05))
                    continue
            while nxt is not None and self.clock() < nxt:
                pass                      # spin the last ~15 ms for accuracy
            self.pump()


class Speaker:
    """Non-urgent coaching messages. Rendered in the background, then played
    when no brake cue is due soon."""

    def __init__(self, clips, scheduler, clock=time.perf_counter, realtime=True, next_cue=None):
        self.clips, self.sched, self.clock = clips, scheduler, clock
        self.next_cue = next_cue or (lambda: None)
        self.events = lambda *a, **k: None
        self.queue = []           # (created, text)
        self.realtime = realtime
        self._render = []
        self._lock = threading.Lock()
        if realtime:
            threading.Thread(target=self._renderer, daemon=True).start()

    def say(self, text, max_age=20.0, deadline=None, source="rules"):
        """Queue a message. It's dropped if it can't be spoken within max_age
        seconds or before `deadline` (a clock time)."""
        with self._lock:
            self.queue.append((self.clock(), text, max_age, deadline))
            self._render.append(text)
        self.events("tip_queued", text=text, source=source, max_age=max_age, deadline=deadline)
        if not self.realtime:
            self.clips.ensure([text])

    def prerender(self, texts):
        """Render clips in the background without queueing them."""
        with self._lock:
            self._render.extend(texts)
        if not self.realtime:
            self.clips.ensure(list(texts))

    def _renderer(self):
        while True:
            with self._lock:
                batch, self._render = self._render, []
            if batch:
                self.clips.ensure(batch)
            time.sleep(0.1)

    def tick(self, now, calm=True, quiet_needed=0.4):
        """Call often. Plays the oldest message if the channel is free, the
        driver isn't braking or cornering hard (calm), and no brake cue is due
        within quiet_needed seconds."""
        if not calm:
            return
        with self._lock:
            def alive(item):
                c, _t, age, dl = item
                return now - c < age and (dl is None or now <= dl)
            stale = [q for q in self.queue if not alive(q)]
            self.queue = [q for q in self.queue if alive(q)]
        for c, t, _age, dl in stale:
            self.events("tip_dropped", t=now, text=t, age_s=round(now - c, 2),
                        reason="deadline" if dl is not None and now > dl else "too old")
        with self._lock:
            if not self.queue:
                return
            created, text, _age, _dl = self.queue[0]
        clip = self.clips.get(text)
        if not clip:
            return
        for nxt in (self.sched.next_time("brake"), self.next_cue()):
            if nxt is not None and nxt - now < quiet_needed + clip.duration:
                return
        if now < self.sched.busy_until:
            return
        with self._lock:
            if self.queue and self.queue[0][1] == text:
                self.queue.pop(0)
        self.events("tip_spoken", t=now, text=text, waited_s=round(now - created, 2))
        self.sched.play_now(clip)
