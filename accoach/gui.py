"""The AC Coach window: get ready, connect a coach, drive.

Three screens, one window:
1. Getting ready: the start-up steps (finding Assetto Corsa, installing the
   natural voice on first start). Fast after the first time.
2. Connect your coach: choose an AI provider, enter its key (or point at a
   local server), pick a model and test it. Tested connections are saved, keys
   encrypted, and filled in automatically next time.
3. Coaching: live status while you drive, and a button to stop.

All AI and coaching work runs on background threads; the window only ever
updates from its own thread (tkinter isn't thread-safe), through a queue.
"""

import logging
import os
import queue
import subprocess
import sys
import threading
import time
import tkinter as tk
import webbrowser
from tkinter import filedialog, ttk

from . import __version__
from . import providers as pv
from . import setupsteps as ss

log = logging.getLogger("accoach")

BG, CARD, FIELD, FG, MUTED = "#14161b", "#1d2028", "#262a34", "#eceef2", "#9aa1ad"
RED, GREEN, AMBER, BLUE = "#e5484d", "#30a46c", "#f5a524", "#5b9cf5"
ICON = {ss.OK: ("✓", GREEN), ss.WARN: ("!", AMBER), ss.FAIL: ("✕", RED), ss.RUNNING: ("…", MUTED)}


class QueueHandler(logging.Handler):
    def __init__(self, q):
        super().__init__(logging.INFO)
        self.q = q
        self.setFormatter(logging.Formatter("%(message)s"))

    def emit(self, record):
        try:
            self.q.put(("log", self.format(record), record.levelno))
        except Exception:          # never let logging break the coach
            pass


class CoachWindow:
    def __init__(self, root, here, data_dir, demo=False):
        self.root, self.here, self.data_dir, self.demo = root, here, data_dir, demo
        self.q = queue.Queue()
        self.store = pv.ProfileStore(data_dir)
        self.coach = self.thread = None
        self.ready = False
        self.verified_sig = None
        self.stopping = False
        self._style()
        root.title("AC Coach")
        root.configure(bg=BG)
        root.geometry("640x820")
        root.minsize(560, 640)
        root.protocol("WM_DELETE_WINDOW", self.on_close)
        self._header()
        self.body = tk.Frame(root, bg=BG)
        self.body.pack(fill="both", expand=True, padx=22, pady=(4, 18))
        self.pages = {"ready": self._page_ready(), "connect": self._page_connect(), "live": self._page_live()}
        self.show("ready")
        logging.getLogger("accoach").addHandler(QueueHandler(self.q))
        root.after(100, self._pump)
        threading.Thread(target=self._run_setup, name="setup", daemon=True).start()

    # ---------- look ----------
    def _style(self):
        st = ttk.Style(self.root)
        st.theme_use("clam")
        base = ("Segoe UI", 10) if sys.platform == "win32" else ("Helvetica", 10)
        self.font = base
        self.font_b = (base[0], 10, "bold")
        self.font_h = (base[0], 13, "bold")
        self.font_title = (base[0], 20, "bold")
        st.configure(".", background=BG, foreground=FG, fieldbackground=FIELD, font=base, bordercolor=CARD)
        st.configure("Card.TFrame", background=CARD)
        st.configure("TLabel", background=BG, foreground=FG)
        st.configure("Card.TLabel", background=CARD, foreground=FG)
        st.configure("Muted.TLabel", background=CARD, foreground=MUTED)
        flat = dict(bordercolor=FIELD, lightcolor=FIELD, darkcolor=FIELD)
        st.configure("TCombobox", fieldbackground=FIELD, background=FIELD, foreground=FG, arrowcolor=FG,
                     selectbackground=FIELD, selectforeground=FG, padding=5, **flat)
        st.map("TCombobox", fieldbackground=[("readonly", FIELD)], foreground=[("readonly", FG)])
        st.configure("TEntry", fieldbackground=FIELD, foreground=FG, insertcolor=FG, padding=5, **flat)
        st.map("TEntry", bordercolor=[("focus", BLUE)], lightcolor=[("focus", BLUE)])
        st.map("TCombobox", bordercolor=[("focus", BLUE)], lightcolor=[("focus", BLUE)])
        st.configure("TButton", background=FIELD, foreground=FG, borderwidth=0, padding=(12, 7))
        st.map("TButton", background=[("disabled", CARD), ("active", "#313644")],
               foreground=[("disabled", "#5c6270")])
        st.configure("Go.TButton", background=GREEN, foreground="#0b1a12", font=(base[0], 14, "bold"),
                     padding=(18, 14))
        st.map("Go.TButton", background=[("disabled", "#253128"), ("active", "#3bbf7c")],
               foreground=[("disabled", "#557a62")])
        st.configure("Stop.TButton", background=RED, foreground="#200607", font=(base[0], 13, "bold"),
                     padding=(16, 12))
        st.map("Stop.TButton", background=[("active", "#f0676b"), ("disabled", "#3a2426")])
        st.configure("Link.TButton", background=CARD, foreground=BLUE, padding=(0, 0), borderwidth=0)
        st.map("Link.TButton", background=[("active", CARD)])
        st.configure("TCheckbutton", background=CARD, foreground=MUTED)
        self.root.option_add("*TCombobox*Listbox.background", FIELD)
        self.root.option_add("*TCombobox*Listbox.foreground", FG)
        self.root.option_add("*TCombobox*Listbox.font", base)

    def _header(self):
        h = tk.Frame(self.root, bg=BG)
        h.pack(fill="x", padx=22, pady=(18, 6))
        flag = tk.Canvas(h, width=34, height=34, bg=BG, highlightthickness=0)
        for r in range(4):
            for c in range(4):
                flag.create_rectangle(3 + c * 7, 3 + r * 7, 10 + c * 7, 10 + r * 7,
                                      fill=FG if (r + c) % 2 == 0 else BG, width=0)
        flag.pack(side="left", padx=(0, 10))
        t = tk.Frame(h, bg=BG)
        t.pack(side="left")
        tk.Label(t, text="AC Coach", font=self.font_title, bg=BG, fg=FG).pack(anchor="w")
        tk.Label(t, text="Real-time voice coaching for Assetto Corsa", font=self.font, bg=BG, fg=MUTED).pack(anchor="w")
        tk.Label(h, text=f"v{__version__}", font=self.font, bg=BG, fg=MUTED).pack(side="right", anchor="n")

    def _card(self, parent, title=None):
        f = ttk.Frame(parent, style="Card.TFrame", padding=14)
        f.pack(fill="x", pady=(10, 0))
        if title:
            ttk.Label(f, text=title, style="Card.TLabel", font=self.font_h).pack(anchor="w", pady=(0, 8))
        return f

    def show(self, name):
        for n, p in self.pages.items():
            if n == name:
                p.pack(fill="both", expand=True)
            else:
                p.pack_forget()
        self.page = name

    # ---------- page 1: getting ready ----------
    def _page_ready(self):
        page = tk.Frame(self.body, bg=BG)
        card = self._card(page, "Getting ready")
        self.step_rows = {}
        for key in ("python", "ac", "engine", "voice"):
            row = tk.Frame(card, bg=CARD)
            row.pack(fill="x", pady=3)
            icon = tk.Label(row, text="…", width=2, font=self.font_b, bg=CARD, fg=MUTED)
            icon.pack(side="left")
            txt = tk.Frame(row, bg=CARD)
            txt.pack(side="left", fill="x", expand=True)
            title = tk.Label(txt, text="", font=self.font_b, bg=CARD, fg=FG, anchor="w")
            title.pack(anchor="w")
            detail = tk.Label(txt, text="", font=self.font, bg=CARD, fg=MUTED, anchor="w", justify="left",
                              wraplength=480)
            detail.pack(anchor="w")
            self.step_rows[key] = (icon, title, detail)
        self.ac_pick = ttk.Button(card, text="Choose the Assetto Corsa folder…", command=self.pick_ac)
        self.ready_note = ttk.Label(page, text="First start installs the natural voice. That takes a minute or two; "
                                               "after that, starting up takes about a second.",
                                    foreground=MUTED, wraplength=560, justify="left")
        self.ready_note.pack(anchor="w", pady=(10, 0))
        self.ready_log = tk.Text(page, height=8, bg=CARD, fg=MUTED, relief="flat", font=("Consolas", 8),
                                 wrap="word", state="disabled", highlightthickness=0, bd=0, padx=10, pady=8)
        return page

    def _run_setup(self):
        from .app import load_config
        try:
            cfg = dict(load_config(os.path.join(self.here, "config.json")), **ss.load_settings(self.data_dir))
            steps = ss.run_steps(cfg, self.data_dir, lambda s: self.q.put(("step", s.key, s.title, s.state, s.detail)),
                                 log=lambda line: self.q.put(("setuplog", line)))
        except Exception as e:                   # a broken step must never block the app
            log.exception("Setup step failed")
            self.q.put(("setuplog", f"Setup problem: {e}"))
            steps = {}
        ok = all(s.state != ss.FAIL for s in steps.values()) if steps else False
        self.q.put(("setup_done", ok))

    def pick_ac(self):
        path = filedialog.askdirectory(title="Choose your assettocorsa folder")
        if not path:
            return
        if not ss.is_ac_folder(path):
            self._set_step("ac", "Assetto Corsa folder", ss.FAIL,
                           f"{path} isn't it: it should contain content\\tracks. Usually it's "
                           r"...\steamapps\common\assettocorsa")
            return
        ss.save_settings(self.data_dir, ac_root=path)
        self._set_step("ac", "Assetto Corsa folder", ss.OK, path)
        self.ac_pick.pack_forget()
        self.ready = True
        self._enter_connect()

    def _set_step(self, key, title, state, detail):
        icon, t, d = self.step_rows[key]
        sym, col = ICON[state]
        icon.configure(text=sym, fg=col)
        t.configure(text=title)
        d.configure(text=detail)
        if key == "ac" and state == ss.FAIL:
            self.ac_pick.pack(anchor="w", pady=(8, 0))

    # ---------- page 2: connect ----------
    def _page_connect(self):
        page = tk.Frame(self.body, bg=BG)
        form = self._card(page, "Your coach")
        r = tk.Frame(form, bg=CARD)
        r.pack(fill="x", pady=(0, 10))
        self.saved_var = tk.StringVar()
        self.saved_box = ttk.Combobox(r, textvariable=self.saved_var, state="readonly")
        self.saved_box.pack(side="left", fill="x", expand=True)
        self.saved_box.bind("<<ComboboxSelected>>", lambda e: self.load_saved())
        ttk.Button(r, text="New", command=self.new_profile).pack(side="left", padx=(8, 0))
        ttk.Button(r, text="Forget", command=self.delete_profile).pack(side="left", padx=(6, 0))

        grid = tk.Frame(form, bg=CARD)
        grid.pack(fill="x")
        grid.columnconfigure(0, minsize=150)
        grid.columnconfigure(1, weight=1)
        self.wrapped = []
        grid.bind("<Configure>", lambda e: [w.configure(wraplength=max(200, e.width - 165)) for w in self.wrapped])
        self.v = {k: tk.StringVar() for k in ("provider", "base_url", "api_key", "model", "debrief_model")}
        labels = [p["label"] for p in pv.PROVIDERS.values()]
        self._row(grid, 0, "AI provider", ttk.Combobox(grid, textvariable=self.v["provider"], values=labels,
                                                       state="readonly"))
        self.v["provider"].trace_add("write", lambda *a: self.provider_changed())
        self.note = tk.Label(grid, text="", bg=CARD, fg=MUTED, font=self.font, justify="left", wraplength=420,
                             anchor="w")
        self.wrapped.append(self.note)
        self.note.grid(row=1, column=1, sticky="w", pady=(0, 4))
        self.key_link = ttk.Button(grid, text="", style="Link.TButton", command=self.open_key_page)
        self.key_link.grid(row=2, column=1, sticky="w", pady=(0, 6))
        self.url_label, self.url_entry = self._row(grid, 3, "Server address", ttk.Entry(grid, textvariable=self.v["base_url"]))
        keyrow = tk.Frame(grid, bg=CARD)
        self.key_entry = ttk.Entry(keyrow, textvariable=self.v["api_key"], show="•")
        self.key_entry.pack(side="left", fill="x", expand=True)
        self.show_key = tk.BooleanVar()
        ttk.Checkbutton(keyrow, text="Show", variable=self.show_key,
                        command=lambda: self.key_entry.configure(show="" if self.show_key.get() else "•")).pack(side="left", padx=6)
        self.key_label, self.key_row = self._row(grid, 4, "API key", keyrow)
        self.gh_button = ttk.Button(grid, text="Use GitHub CLI sign-in", command=self.use_gh_token)
        self.gh_button.grid(row=5, column=1, sticky="w", pady=(0, 4))
        self.gh_button.grid_remove()
        mrow = tk.Frame(grid, bg=CARD)
        self.model_box = ttk.Combobox(mrow, textvariable=self.v["model"])
        self.model_box.pack(side="left", fill="x", expand=True)
        self.load_btn = ttk.Button(mrow, text="Load models", command=self.load_models)
        self.load_btn.pack(side="left", padx=(8, 0))
        self._row(grid, 6, "Coach model", mrow)
        self.debrief_box = ttk.Combobox(grid, textvariable=self.v["debrief_model"])
        self._row(grid, 7, "Debrief model", self.debrief_box)
        help_ = tk.Label(grid, text="The coach model answers during the lap, so it needs to be fast. The debrief "
                                    "model writes the end-of-session report and can be bigger; leave it empty to "
                                    "use the coach model.",
                         bg=CARD, fg=MUTED, font=self.font, justify="left", wraplength=420, anchor="w")
        help_.grid(row=8, column=1, sticky="w")
        self.wrapped.append(help_)
        for k in ("base_url", "api_key", "model", "debrief_model"):
            self.v[k].trace_add("write", lambda *a: self._refresh_go())
        trow = tk.Frame(form, bg=CARD)
        trow.pack(fill="x", pady=(12, 0))
        self.test_btn = ttk.Button(trow, text="Test connection", command=self.test)
        self.test_btn.pack(side="left")
        self.result = tk.Label(trow, text="", bg=CARD, fg=MUTED, font=self.font, justify="left", wraplength=400,
                               anchor="w")
        self.result.pack(side="left", padx=12, fill="x", expand=True)

        self.go = ttk.Button(page, text="🏁  Drop the flag", style="Go.TButton", command=self.start)
        self.go.pack(fill="x", pady=(16, 4))
        self.go_hint = ttk.Label(page, text="", foreground=MUTED, wraplength=560, justify="center")
        self.go_hint.pack()
        return page

    def _row(self, grid, r, label, widget):
        lab = tk.Label(grid, text=label, bg=CARD, fg=FG, font=self.font_b, anchor="w")
        lab.grid(row=r, column=0, sticky="nw", padx=(0, 12), pady=5)
        widget.grid(row=r, column=1, sticky="ew", pady=5)
        return lab, widget

    def _provider_id(self):
        label = self.v["provider"].get()
        return next((k for k, p in pv.PROVIDERS.items() if p["label"] == label), "anthropic")

    def provider_changed(self, keep_fields=False):
        pid = self._provider_id()
        p = pv.PROVIDERS[pid]
        self.note.configure(text=p["note"])
        self.key_link.configure(text={"copilot": "Get the GitHub CLI ↗", "ollama": "Get Ollama ↗",
                                      "lmstudio": "Get LM Studio ↗"}.get(pid, "Get an API key ↗"))
        if p.get("key_url"):
            self.key_link.grid()
        else:
            self.key_link.grid_remove()
        show_url = p.get("local") or pid == "custom"
        for w in (self.url_label, self.url_entry):
            (w.grid if show_url else w.grid_remove)()
        show_key = bool(p.get("key")) or p.get("optional_key")
        for w in (self.key_label, self.key_row):
            (w.grid if show_key else w.grid_remove)()
        self.key_label.configure(text=p.get("key") or "API key")
        if pid == "copilot":
            self.gh_button.grid()
        else:
            self.gh_button.grid_remove()
        if not keep_fields:
            self.v["api_key"].set("")            # a key never carries over to another provider
            self.v["base_url"].set(p["base_url"])
            self.v["model"].set("")
            self.v["debrief_model"].set("")
            self.model_box.configure(values=[])
            self.debrief_box.configure(values=[])
            self.result.configure(text="")
        self._refresh_go()

    def open_key_page(self):
        url = pv.PROVIDERS[self._provider_id()].get("key_url")
        if url:
            webbrowser.open(url)

    def use_gh_token(self):
        try:
            out = subprocess.run(["gh", "auth", "token"], capture_output=True, text=True, timeout=15,
                                 creationflags=0x08000000 if os.name == "nt" else 0)
        except (OSError, subprocess.TimeoutExpired):
            self._result("The GitHub CLI isn't installed. Get it from cli.github.com, run 'gh auth login' "
                         "once, then press this again.", AMBER)
            return
        token = out.stdout.strip()
        if out.returncode != 0 or not token:
            self._result("The GitHub CLI isn't signed in. Run 'gh auth login' in a terminal, then press this again.",
                         AMBER)
            return
        self.v["api_key"].set(token)
        self._result("Got your GitHub sign-in. Now load the models.", GREEN)

    def _form(self):
        pid = self._provider_id()
        return {"provider": pid, "base_url": self.v["base_url"].get().strip() or pv.PROVIDERS[pid]["base_url"],
                "api_key": self.v["api_key"].get().strip(), "model": self.v["model"].get().strip(),
                "debrief_model": self.v["debrief_model"].get().strip()}

    def _sig(self, f):
        return (f["provider"], f["base_url"].rstrip("/"), f["api_key"], f["model"], f["debrief_model"])

    def _result(self, text, color=MUTED):
        self.result.configure(text=text, fg=color)

    def load_models(self):
        f = self._form()
        p = pv.PROVIDERS[f["provider"]]
        if p.get("key") and not p.get("optional_key") and not f["api_key"]:
            self._result(f"Enter your {p['key']} first.", AMBER)
            return
        self.load_btn.state(["disabled"])
        self._result("Loading models…")

        def work():
            try:
                models = pv.make_client(f).list_models()
                self.q.put(("models", f["provider"], models, None))
            except Exception as e:
                self.q.put(("models", f["provider"], [], pv.explain_error(f, e)))
        threading.Thread(target=work, name="models", daemon=True).start()

    def _got_models(self, provider, models, err):
        self.load_btn.state(["!disabled"])
        if err:
            self._result(err, RED)
            return
        if not models:
            self._result("The service listed no models. Type the model name yourself.", AMBER)
            return
        fast = pv.rank_models(provider, models, "fast")
        smart = pv.rank_models(provider, models, "smart")
        self.model_box.configure(values=fast)
        self.debrief_box.configure(values=[""] + smart)
        if not self.v["model"].get():
            self.v["model"].set(fast[0])
        self._result(f"{len(models)} models. The fastest-looking one is selected; "
                     "smaller 'mini', 'flash', 'haiku' or 'luna' models suit live coaching best.", MUTED)

    def test(self):
        f = self._form()
        p = pv.PROVIDERS[f["provider"]]
        if p.get("key") and not p.get("optional_key") and not f["api_key"]:
            self._result(f"Enter your {p['key']} first.", AMBER)
            return
        if not f["model"]:
            self._result("Choose a model first (press Load models).", AMBER)
            return
        self.test_btn.state(["disabled"])
        self.go.state(["disabled"])
        self._result("Testing…")

        def work():
            res = pv.verify(f, progress=lambda m: self.q.put(("progress", m)))
            self.q.put(("tested", f, res))
        threading.Thread(target=work, name="verify", daemon=True).start()

    def _tested(self, f, res):
        self.test_btn.state(["!disabled"])
        if not res["ok"]:
            self._result(res["error"], RED)
            self._refresh_go()
            return
        t = res["times"]
        verified = {"at": time.strftime("%Y-%m-%d %H:%M"), "first_s": round(t[0], 2), "second_s": round(t[1], 2)}
        current = getattr(self, "_current_id", None)
        loaded = self.store.get(current, with_key=False) if current else None
        if loaded and loaded.get("provider") == f["provider"]:
            f["id"] = current                    # an edit of the loaded connection, not a new one
        self._current_id = self.store.put(f, verified)
        self._loaded_sig = self.verified_sig = self._sig(f)
        msg = f"✓ Connected. Answers in {min(t):.1f} s: {res['speed']}.\nSample tip: \"{res['sample']}\""
        if res.get("debrief_ok") is False:
            msg += f"\nThe debrief model didn't answer ({res.get('debrief_error')}). The coach model will write it."
        self._result(msg, GREEN if min(t) < 4.5 else AMBER)
        self._fill_saved()
        self._refresh_go()

    def _fill_saved(self):
        items = []
        for p in self.store.profiles:
            tag = " ✓" if p.get("verified") else "  (not tested yet)"
            items.append(pv.describe(p) + tag)
        self.saved_box.configure(values=items)
        idx = next((i for i, p in enumerate(self.store.profiles) if p["id"] == self.store.active), None)
        if idx is not None:
            self.saved_box.current(idx)
        else:
            self.saved_var.set("No saved connection yet" if not items else "")

    def load_saved(self):
        i = self.saved_box.current()
        if i < 0 or i >= len(self.store.profiles):
            return
        prof = self.store.get(self.store.profiles[i]["id"])
        self.store.active = prof["id"]
        self.store.save()
        self._load_profile(prof)

    def _load_profile(self, prof):
        self.v["provider"].set(pv.PROVIDERS.get(prof["provider"], pv.PROVIDERS["custom"])["label"])
        self.provider_changed(keep_fields=True)
        self.v["base_url"].set(prof.get("base_url") or "")
        self.v["api_key"].set(prof.get("api_key") or "")
        self.v["model"].set(prof.get("model") or "")
        self.v["debrief_model"].set(prof.get("debrief_model") or "")
        self._current_id = prof["id"]
        self._loaded_sig = self._sig(self._form())
        self.verified_sig = self._loaded_sig if prof.get("verified") else None
        v = prof.get("verified")
        self._result(f"Tested {v['at']}: answers in {min(v['first_s'], v['second_s']):.1f} s." if v else
                     "Press Test connection to check it before driving.", GREEN if v else MUTED)
        self._refresh_go()

    def new_profile(self):
        self._current_id = None
        self._loaded_sig = None
        self.verified_sig = None
        self.v["api_key"].set("")
        self.v["provider"].set(pv.PROVIDERS["anthropic"]["label"])
        self.provider_changed()
        self.saved_var.set("New connection")

    def delete_profile(self):
        pid = getattr(self, "_current_id", None)
        if not pid:
            return
        self.store.delete(pid)
        self._fill_saved()
        if self.store.active:
            self._load_profile(self.store.get(self.store.active))
        else:
            self.new_profile()

    def _refresh_go(self):
        if not hasattr(self, "go"):
            return
        verified = self.verified_sig is not None and self._sig(self._form()) == self.verified_sig
        if verified and self.ready:
            self.go.state(["!disabled"])
            self.go_hint.configure(text="Starts the coaching agent. Then start a Practice or Hotlap session in "
                                        "Assetto Corsa, in either order.")
        else:
            self.go.state(["disabled"])
            self.go_hint.configure(text="Test the connection first." if self.ready else "Finishing setup…")

    def _enter_connect(self):
        self.show("connect")
        if not self.store.profiles:
            from .app import load_config
            cfg = load_config(os.path.join(self.here, "config.json"))
            pv.import_legacy_key(self.store, self.data_dir, cfg)
        self._fill_saved()
        prof = self.store.active_profile()
        if prof:
            self._load_profile(prof)
        else:
            self.new_profile()

    # ---------- page 3: live ----------
    def _page_live(self):
        page = tk.Frame(self.body, bg=BG)
        card = self._card(page)
        self.live_title = tk.Label(card, text="", font=(self.font[0], 16, "bold"), bg=CARD, fg=FG, anchor="w",
                                   justify="left", wraplength=540)
        self.live_title.pack(anchor="w")
        self.live_sub = tk.Label(card, text="", font=self.font, bg=CARD, fg=MUTED, anchor="w", justify="left",
                                 wraplength=540)
        self.live_sub.pack(anchor="w", pady=(4, 0))
        said = self._card(page, "Last tip")
        self.live_said = tk.Label(said, text="—", font=(self.font[0], 12), bg=CARD, fg=FG, anchor="w",
                                  justify="left", wraplength=540)
        self.live_said.pack(anchor="w")
        self.live_log = tk.Text(page, height=12, bg=CARD, fg=MUTED, relief="flat", font=("Consolas", 9),
                                wrap="word", state="disabled", highlightthickness=0, bd=0, padx=10, pady=8)
        self.live_log.pack(fill="both", expand=True, pady=(10, 0))
        row = tk.Frame(page, bg=BG)
        row.pack(fill="x", pady=(12, 0))
        self.stop_btn = ttk.Button(row, text="■  Stop coaching", style="Stop.TButton", command=self.stop)
        self.stop_btn.pack(side="left")
        ttk.Button(row, text="Sessions folder", command=self.open_sessions).pack(side="right")
        ttk.Button(row, text="Last debrief", command=self.open_debrief).pack(side="right", padx=8)
        return page

    def start(self):
        from .app import Coach, load_config
        prof = self.store.get(self._current_id) if getattr(self, "_current_id", None) else None
        if not prof:
            return
        cfg = dict(load_config(os.path.join(self.here, "config.json")), **ss.load_settings(self.data_dir))
        cfg.update(llm_mode="live", llm_profile=prof)
        self._clear(self.live_log)
        self.live_said.configure(text="—")
        self.live_title.configure(text="Waiting for Assetto Corsa…")
        self.live_sub.configure(text=f"Coach: {pv.describe(prof)}. Start a Practice or Hotlap session and drive out.")
        self.stop_btn.state(["!disabled"])
        self.stop_btn.configure(text="■  Stop coaching")
        self.stopping = False
        self.show("live")

        def work():
            try:
                if self.demo:
                    import tempfile
                    from coach import run_sim
                    self.coach, _ = run_sim(dict(cfg, llm_mode="mock"), 2, tempfile.mkdtemp(), quiet=False)
                else:
                    from .shm import LiveSource
                    self.coach = Coach(cfg, LiveSource(), self.data_dir)
                    self.coach.run()
            except Exception as e:
                log.exception("The coach stopped because of an error")
                self.q.put(("crashed", str(e)))
            self.q.put(("stopped",))
        self.thread = threading.Thread(target=work, name="coach", daemon=True)
        self.thread.start()

    def stop(self):
        if self.coach and not self.stopping:
            self.stopping = True
            self.stop_btn.state(["disabled"])
            self.stop_btn.configure(text="Stopping… writing your debrief")
            self.coach.request_stop()
        elif not self.thread or not self.thread.is_alive():
            self._back_to_connect()

    def _back_to_connect(self):
        self.coach = self.thread = None
        self.stopping = False
        self.show("connect")
        self._refresh_go()

    def _status(self):
        c = self.coach
        if not c or self.stopping:
            return
        if not c.session:
            self.live_title.configure(text="Waiting for Assetto Corsa…")
            return
        car, track, _layout = c.session
        title = f"Coaching: {car.replace('_', ' ')} at {track.replace('_', ' ')}"
        bits = [f"Lap {c.lap_no}"]
        if getattr(c, "learning", False):
            bits.append("learning the car's grip (no braking calls this lap)")
        elif getattr(c, "cold", False):
            bits.append("tyres cold")
        plan = getattr(c, "plan", None)
        if plan and plan.enabled:
            if plan.phase == "baseline":
                bits.append("watching your driving first")
            elif plan.phase in ("focus", "test") and plan.theme:
                names = [plan.geo[n].corner.name for n in plan.focus if n in plan.geo]
                bits.append(("test lap: " if plan.phase == "test" else "focus: ")
                            + plan._short(plan.theme) + (f" at {', '.join(names)}" if names else ""))
        self.live_title.configure(text=title)
        self.live_sub.configure(text=" · ".join(bits))

    def open_sessions(self):
        self._open(os.path.join(self.data_dir, "sessions"))

    def open_debrief(self):
        root = os.path.join(self.data_dir, "sessions")
        try:
            runs = sorted(d for d in os.listdir(root) if os.path.isfile(os.path.join(root, d, "debrief.md")))
        except OSError:
            runs = []
        if runs:
            self._open(os.path.join(root, runs[-1], "debrief.md"))

    @staticmethod
    def _open(path):
        if not os.path.splitext(path)[1]:
            os.makedirs(path, exist_ok=True)
        if os.name == "nt":
            os.startfile(path)                  # noqa: S606 - opens the user's own folder/file
        else:
            webbrowser.open("file://" + path)

    # ---------- plumbing ----------
    @staticmethod
    def _clear(text):
        text.configure(state="normal")
        text.delete("1.0", "end")
        text.configure(state="disabled")

    @staticmethod
    def _append(text, line, limit=400):
        text.configure(state="normal")
        text.insert("end", line + "\n")
        n = int(text.index("end-1c").split(".")[0])
        if n > limit:
            text.delete("1.0", f"{n - limit}.0")
        text.see("end")
        text.configure(state="disabled")

    def _pump(self):
        try:
            while True:
                msg = self.q.get_nowait()
                kind = msg[0]
                if kind == "step":
                    self._set_step(*msg[1:])
                elif kind == "setuplog":
                    if not self.ready_log.winfo_ismapped():
                        self.ready_log.pack(fill="both", expand=True, pady=(10, 0))
                    self._append(self.ready_log, msg[1])
                elif kind == "setup_done":
                    self.ready = msg[1]
                    if self.ready:
                        self._enter_connect()
                elif kind == "models":
                    self._got_models(*msg[1:])
                elif kind == "progress":
                    self._result(msg[1])
                elif kind == "tested":
                    self._tested(*msg[1:])
                elif kind == "log":
                    line = msg[1]
                    if self.page == "live":
                        if "SAY:" in line:
                            text = line.split("SAY:", 1)[1].strip()
                            if len(text.split()) >= 3:          # tips, not the short "Now" / "Gas!" calls
                                self.live_said.configure(text=text)
                        self._append(self.live_log, line.strip())
                elif kind == "crashed":
                    self.live_title.configure(text="The coach stopped because of an error")
                    self.live_sub.configure(text=msg[1] + "\nDetails are in data/coach.log.")
                elif kind == "stopped":
                    if self.page == "live" and not self.stopping:
                        self.stop_btn.state(["!disabled"])
                        self.stop_btn.configure(text="Back")
                        self.coach = None
                    else:
                        self._back_to_connect()
                    if getattr(self, "_closing", False):
                        self.root.destroy()
                        return
        except queue.Empty:
            pass
        if self.page == "live":
            self._status()
        self.root.after(100, self._pump)

    def on_close(self):
        if self.thread and self.thread.is_alive():
            self._closing = True
            self.stop()
            self.live_sub.configure(text="Closing after the debrief is written…")
            self.root.after(90_000, self.root.destroy)        # never hang forever
            return
        self.root.destroy()


def main(here, demo=False):
    if sys.stdout is None:                      # pythonw: no console
        sys.stdout = sys.stderr = open(os.devnull, "w")
    data_dir = os.path.join(here, "data")
    from .recorder import setup_logging
    setup_logging(data_dir, quiet=False)
    log.info("AC Coach %s started (window)", __version__)
    if sys.platform == "win32":
        try:
            import ctypes
            ctypes.windll.shcore.SetProcessDpiAwareness(1)      # crisp text on high-DPI screens
        except (AttributeError, OSError):
            pass
    root = tk.Tk()
    CoachWindow(root, here, data_dir, demo=demo)
    root.mainloop()
