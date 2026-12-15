# Contributing

Thanks for helping. Bug reports with a session recording are the most valuable thing you can send: see the bug report template.

## Running it without the game

Everything except reading live data from Assetto Corsa runs on any OS with Python 3.11+ and no extra packages.

```
python coach.py --sim --laps 3                       # a simulated car on a test track, with a stand-in for Claude
python coach.py --replay data/sessions/<folder>      # replay a real session through the current code
python coach.py --compare <session> <replay>         # what changed between two runs
python tests/test_coach.py                           # coach tests (sim-based)
python tests/test_llm.py                             # AI coach tests (local fake API, no key needed)
python tests/test_providers.py                       # OpenAI-style providers and saved connections
python tests/test_track_sense.py                     # flag posts from a track model, line cues, call checks
python tests/test_gui.py                             # the window (needs a display; xvfb-run on Linux)
python "AC Coach.pyw" --demo                         # the window, driving a simulated car
python -m pyflakes coach.py accoach tests            # lint
```

Replays are deterministic: a recorded session played through the code gives the same calls at the same moments. That's the way to check a change against real driving: replay a session before and after, and compare.

## How it fits together

| File | What it does |
|---|---|
| `shm.py` | Reads AC's shared memory (physics, graphics, static pages) |
| `track.py` | Loads the AI line, finds corners, locates the car on the lap |
| `trackinfo/` | Official corner names per track |
| `dynamics.py`, `envelope.py` | Live vehicle state, and the car's grip learned per speed band |
| `profile.py` | The ideal lap at a push level (quasi-steady-state lap model) |
| `brakecall.py` | Live braking calls: brake point, timing, sizes, approach lines |
| `livecues.py`, `reactions.py` | "Gas!", and the reactions Claude plans for each corner |
| `assess.py`, `balance.py` | What happened in each corner, and understeer/oversteer |
| `curriculum.py` | The session plan: skill picture, one theme at a time, test laps, fading |
| `language.py` | Which coaching styles and reactions work for this driver |
| `llm.py`, `debrief.py` | The AI coach's instructions and requests, and the end-of-session debrief |
| `providers.py`, `keystore.py` | AI providers (Anthropic and OpenAI-style APIs), saved connections, encrypted keys |
| `gui.py`, `setupsteps.py` | The window (getting ready, connecting a coach, live status) and the start-up steps |
| `audio.py`, `voices.py` | Voice clips, the real-time scheduler, Piper and Windows voices |
| `recorder.py`, `replay.py`, `sim.py` | Recording, replay, and the simulated car |
| `app.py` | Wires it all together |

## Corner names for a new track

Copy `accoach/trackinfo/lilski_calabogie__full.json` to `accoach/trackinfo/<track folder>__<layout>.json`. Positions are metres from the start line along the AI line; the coach log lists its corners with their positions at the start of each session. Pull requests with corner-name files are welcome.

## Pull requests

- Keep the tests passing and add one for what you changed.
- For anything that changes what the coach says or when, include a before/after replay of a real session if you can.
- Don't commit anything from `data/` (recordings, learned cars, your API key). `.gitignore` already excludes it.
