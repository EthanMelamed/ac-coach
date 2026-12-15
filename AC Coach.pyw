"""AC Coach window. Double-click "Start AC Coach.bat" (it checks Python first), or run: pyw -3 "AC Coach.pyw"."""
import os
import sys
import traceback

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, HERE)

try:
    from accoach.gui import main
    main(HERE, demo="--demo" in sys.argv)
except Exception:
    # there's no console in windowed mode: leave the error somewhere findable, and say so if possible
    err = traceback.format_exc()
    os.makedirs(os.path.join(HERE, "data"), exist_ok=True)
    with open(os.path.join(HERE, "data", "startup_error.txt"), "w", encoding="utf-8") as f:
        f.write(err)
    try:
        import tkinter.messagebox as mb
        mb.showerror("AC Coach couldn't start", err[-1500:] + "\n\nSaved to data\\startup_error.txt")
    except Exception:
        pass
    raise
