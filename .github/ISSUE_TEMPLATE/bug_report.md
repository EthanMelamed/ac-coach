---
name: Bug report
about: Something the coach did wrong, or an error
labels: bug
---

**What happened**
For example: "It called a brake point 50 m too early at Turn 8 every lap", or the error message.

**What you expected**

**Car, track and layout**
(as the coach log shows them, e.g. `ks_mazda_mx5_cup at ks_brands_hatch indy`)

**Version**
(the first line of `data/coach.log`, or `accoach/__init__.py`)

**Logs**
Attach `data/coach.log`. For coaching problems, the session folder from `data/sessions/` is the most useful thing you can share: it's a full recording, so the problem can be replayed exactly. Zip it (it can be large) and attach it or link to it.
Session folders hold telemetry only, no personal data. Your API key is never written to them.

**Output of `check_setup.bat`** (for setup problems)
