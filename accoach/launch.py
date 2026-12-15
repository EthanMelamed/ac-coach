"""Start the AC Coach window without a console (used by Start AC Coach.bat)."""
import os
import subprocess
import sys

here = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
pyw = os.path.join(os.path.dirname(sys.executable), "pythonw.exe")
exe = pyw if os.path.isfile(pyw) else sys.executable
flags = 0x00000008 | 0x00000200 if os.name == "nt" else 0        # DETACHED_PROCESS | CREATE_NEW_PROCESS_GROUP
subprocess.Popen([exe, os.path.join(here, "AC Coach.pyw")] + sys.argv[1:], cwd=here, creationflags=flags,
                 close_fds=True)
