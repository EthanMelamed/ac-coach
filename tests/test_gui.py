"""Window test: start-up steps, connecting a coach (against a local fake
server), saving it, starting and stopping a (simulated) coaching session.
Needs tkinter and a display; skipped otherwise. On Linux CI it runs under
xvfb-run.  Run:  python tests/test_gui.py"""

import json
import os
import shutil
import sys
import tempfile
import time

HERE = os.path.dirname(os.path.abspath(__file__))
ROOT = os.path.dirname(HERE)
sys.path.insert(0, ROOT)
sys.path.insert(0, HERE)

try:
    import tkinter as tk
except ImportError:
    tk = None


def _wait(root, cond, timeout=20.0):
    t0 = time.time()
    while time.time() - t0 < timeout:
        root.update()
        if cond():
            return True
        time.sleep(0.02)
    return False


def test_window_flow():
    if tk is None or (sys.platform != "win32" and not os.environ.get("DISPLAY")):
        print("SKIP test_window_flow (no tkinter or display)")
        return
    from accoach import providers as pv
    from accoach.gui import CoachWindow
    from test_providers import FakeOpenAI
    here = tempfile.mkdtemp()
    data = os.path.join(here, "data")
    ac = os.path.join(here, "assettocorsa")
    os.makedirs(os.path.join(ac, "content", "tracks", "some_track"))
    os.makedirs(data)
    shutil.copy(os.path.join(ROOT, "config.json"), here)
    with open(os.path.join(data, "settings.json"), "w") as f:
        json.dump({"ac_root": ac, "voice_engine": "windows"}, f)       # no voice install in tests
    api = FakeOpenAI()
    root = tk.Tk()
    try:
        w = CoachWindow(root, here, data, demo=True)
        assert _wait(root, lambda: w.page == "connect"), "setup didn't finish"
        icon, _t, detail = w.step_rows["ac"]
        assert icon.cget("text") == "✓" and ac in detail.cget("text")
        assert "disabled" in w.go.state()                                  # nothing tested yet

        w.v["provider"].set(pv.PROVIDERS["custom"]["label"])
        _wait(root, lambda: False, 0.1)
        assert w.url_entry.winfo_ismapped()                                # custom: server address shown
        w.v["base_url"].set(api.base)
        w.load_models()
        assert _wait(root, lambda: w.model_box.cget("values")), "models didn't load"
        assert w.v["model"].get() == "gpt-6-luna"                          # fastest-looking first
        w.test()
        assert _wait(root, lambda: "Connected" in w.result.cget("text")), w.result.cget("text")
        assert "disabled" not in w.go.state()
        assert len(w.store.profiles) == 1 and w.store.profiles[0]["verified"]

        w.v["model"].set("something-else")                                 # an edit needs a new test
        _wait(root, lambda: False, 0.1)
        assert "disabled" in w.go.state()
        w.v["model"].set("gpt-6-luna")
        _wait(root, lambda: False, 0.1)
        assert "disabled" not in w.go.state()

        root2 = tk.Toplevel(root)                                           # a fresh window remembers it
        root2.destroy()
        w2 = CoachWindow(tk.Toplevel(root), here, data, demo=True)
        assert _wait(root, lambda: w2.page == "connect")
        assert w2.v["model"].get() == "gpt-6-luna" and "disabled" not in w2.go.state()

        w.start()
        assert w.page == "live"
        assert _wait(root, lambda: w.stop_btn.cget("text") == "Back", 120), "demo session didn't finish"
        assert w.live_said.cget("text") != "—"                              # it said something
        w.stop()
        assert w.page == "connect"
    finally:
        api.close()
        root.destroy()
        shutil.rmtree(here, ignore_errors=True)
    print("PASS test_window_flow")


if __name__ == "__main__":
    try:
        test_window_flow()
    except Exception:
        import traceback
        traceback.print_exc()
        print("FAIL test_window_flow")
        sys.exit(1)
