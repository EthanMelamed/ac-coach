# AC Coach — real-time voice coaching for Assetto Corsa

[![tests](https://github.com/EthanMelamed/ac-coach/actions/workflows/tests.yml/badge.svg)](https://github.com/EthanMelamed/ac-coach/actions/workflows/tests.yml)
[![license: MIT](https://img.shields.io/badge/license-MIT-blue.svg)](LICENSE)

**[Download the latest release](https://github.com/EthanMelamed/ac-coach/releases/latest)** · [Changelog](CHANGELOG.md) · [Contributing](CONTRIBUTING.md)

AC Coach reads Assetto Corsa's live telemetry and talks to you like a coach in the passenger seat. It measures your driving against what the car can physically do, not against your own best laps. Claude (an LLM) does the coaching on top of that.

- **"Start braking… now."** Each braking point is worked out live from your current speed and the car's grip. "Now" plays a little early, by your own reaction time, so your foot lands on the brake point.
- **The coach plans each braking call ahead of time:** whether to call a corner at all, the words ("Big stop… now"), and whether to move the brake point later or earlier as you improve. It can never move it later than the car's estimated limit.
- **On the next straight, the coach tells you how it went** and what to try next, for example: *"Timing was spot on. Hit the brake harder at the start and release slower. Turn 4 next, same again."* It sees how hard you braked in the first second, how you released the brake, your speed against the ideal, grip used, coasting, track width, slides and lock-ups. It keeps notes on your driving across the session.
- **Lap and session:** a lap message, a focus for the session, the push level, and a written debrief at the end.
- **Push level:** targets start at 90% of the car's estimated limit. The coach raises them as you hit them cleanly. Any lap with two or more over-the-limit moments (slides, lock-ups, offs) lowers them by 3%.

It works with Claude, OpenAI, Gemini, GitHub Copilot, OpenRouter, local models (Ollama, LM Studio) or any OpenAI-compatible endpoint.

It doesn't need CSP or any in-game app. It works with mod cars, including encrypted ones, because it learns the car from how it behaves.

## Setup (Windows)

AC Coach is a separate program that runs alongside the game. It isn't a mod or a plugin, and nothing gets installed into Assetto Corsa.

1. Download the zip from the [latest release](https://github.com/EthanMelamed/ac-coach/releases/latest) and unzip it somewhere you can write to, such as Documents (not Program Files; preferably not a OneDrive-synced folder, since recordings take about 90 MB per hour).
2. Double-click **`Start AC Coach.bat`**. That's the only thing you ever run.
   - **No Python?** It offers to install it for you (free, from python.org through Windows' own installer, about 2 minutes).
   - **First start** finds your Assetto Corsa folder and installs the natural voice. That takes a minute or two; after that, starting takes about a second.
3. **Connect your coach** in the window that opens: pick an AI provider, paste its key (or point at a local server), press **Load models**, then **Test connection**. Tested connections are saved, with the key encrypted so only your Windows account can read it, and filled in next time.
4. Press **🏁 Drop the flag**, then start a Practice or Hotlap session in AC (either order works). Use headphones or a headset. **Stop coaching** ends the session and writes your debrief.

### Which AI?

| Provider | What you need | Notes |
|---|---|---|
| Anthropic (Claude) | API key from the [Claude Console](https://platform.claude.com/settings/keys) | Tested most. Haiku for coaching, Sonnet for debriefs. |
| OpenAI | API key from the [OpenAI platform](https://platform.openai.com/api-keys) | Pick a fast "mini"/"luna" model for coaching. |
| Google Gemini | API key from [Google AI Studio](https://aistudio.google.com/apikey) | Free tier available. "Flash" models are fast. |
| GitHub Copilot | A Copilot plan and the [GitHub CLI](https://cli.github.com/) (`gh auth login` once) | Experimental: uses Copilot's chat API the way other third-party tools do. |
| OpenRouter | API key from [OpenRouter](https://openrouter.ai/keys) | Hundreds of models with one key. |
| Ollama / LM Studio | The app running on your PC, with a model loaded | Free and private, but it shares your graphics card with the game, and small models coach less well. |
| Anything else | Its base URL (and key, if it needs one) | Any OpenAI-compatible service or server. |

A ChatGPT, Claude.ai or Gemini app subscription isn't the same as API access: the services above bill API use separately (Gemini and local models can be free). The connection test tells you how fast the model answers: under about 2.5 seconds is great for live coaching.

To try it without the game, double-click **`try_demo.bat`**. It drives a simulated car around a test track with a built-in stand-in for the AI and prints everything the coach would say. For advanced use, `python coach.py --help` lists the command-line options (replays, setup check, debriefs).

## What to expect

- **First time in a car:** the coach spends the first lap learning how much grip it has, with no braking calls, then says roughly how many g it found and starts calling. That matters most for cars far from the 1.0 g default, like downforce race cars. `learning_lap` turns it off.
- **Use a solo Practice or Hotlap session.** When other cars are in the session (online, AI opponents, or any race), braking calls are switched off, because they're worked out for an empty track. Tips on the straights still come. `calls_in_traffic` changes this.
- **Out-lap and cold tyres:** on the first lap and while the tyres are cold, the coach gives only safety and balance tips, no "carry more speed". Until the tyres reach about 50 °C (`cold_tyre_c`), it also assumes about 8% less grip, so braking calls come early. It doesn't learn the car's grip from cold-tyre driving.
- **When you quit to the AC menu,** the coach saves the session and writes the debrief, then waits for your next session. You don't need to close it between sessions.

- **At session start** the coach loads the track's AI line (`content/tracks/<track>/ai/fast_lane.ai`). It gives the shape of the racing line and where the track edges are. It then prints each corner with its distance from the start line, for example `Turn 3 at 1240 m, left, tightest radius 45 m`. The turn numbers are the coach's own, so use those distances to match them to the real corners.
- **First few braking zones:** the timing self-calibrates. After each "now", the coach measures how long you took to hit the brake and adjusts. Within a lap or two the cue lands on the brake point.
- **No AI line for a track?** The coach maps the track from your first full lap and starts coaching after that. Without edge data there are no track-width tips.
- **An AI line that runs backwards** (it happens on some mod tracks) is detected in the first few seconds and flipped automatically.

## Corner names

The coach finds corners itself from the curves in the AI line and counts them from the start line. Bends in the same direction that run together become one corner (one braking zone), and kinks you take flat don't count, so its count rarely matches the official map. A corner-names file fixes that: it maps the coach's corners to the official turn numbers and nicknames, so you hear "Turns 10 to 12", not "Turn 8". Calabogie (full circuit) comes with one. For another track, copy `accoach/trackinfo/lilski_calabogie__full.json` to `data/trackinfo/<track folder>__<layout>.json` and edit it; the coach log lists its corners with positions at the start of every session. If the lap length doesn't match (a different AI line), it falls back to its own numbers.

## How the coaching is organised

The coach works on you as a driver, one skill at a time, the way a good driving coach does, instead of reacting to whatever went wrong in the last corner.

1. **Baseline (2 laps; 1 if it knows the track from last time).** It mostly watches. Braking calls and the default reactions stay on, but corner instructions are held back.
2. **Skill picture.** Every corner is broken into skills: braking point, first brake pressure, brake release, minimum speed, throttle, track use and balance, each with an estimate of the time it cost. The estimates include what comes after the corner: a slow exit onto a long straight costs far more than one onto a short one. They're capped at the time you actually lost in that corner.
3. **One job at a time.** The coach picks the skill costing the most time per lap and the 2 or 3 corners where it costs the most, and tells you: *"Next few laps, one job: getting back on the gas sooner, at Turn 2, Turn 6 and Turn 9. Worth about 0.4 seconds a lap."* For 3 to 5 laps, the coaching at those corners is about that skill. Other corners go quiet apart from braking calls and safety.
4. **Consistency before speed.** If your brake point at two or more corners wanders by more than about 8 m from lap to lap, the first job is the same point every lap, before any pace.
5. **Test lap.** One lap with no help at the focus corners: no braking call, no approach line, no reactions except "Bit more brake". If the skill holds, the coach says so and moves to the next job. If not, two more laps on it, explained a different way, then another test.
6. **Fading.** At a focus corner that's inside the tolerance twice running, the coach stops correcting and only confirms. At any corner where you've braked within 4 m of the point three times running, the braking call stops ("you're on your own there"). It comes back if you drift by more than 8 m twice.

Plan changes are spoken by the app word for word, so they can't get lost, and wait for a gap long enough to say them. Claude adds a sentence on how to do it. The plan and how each job went are in the debrief. `session_plan: false` turns this off and goes back to corner-by-corner coaching.

## What you hear at a corner

1. **Approach line** (when the coach has something for this corner): just before the braking call, the one thing to do here, at the moment you can act on it. For example: *"Turn 8. One firm stop, then hard on the gas."* On a short gap between corners there isn't room, so it's skipped.
2. **The braking call, sized to the stop:** *"Lift… now"* when lifting off is enough, *"Just a dab… now"* (or the coach's own words, like *"Tiny brake, just blip it"*) for a light touch, *"Brake… now"* for a normal stop, and *"Big stop… now"* for a heavy one. The size comes from how much speed you need to lose from the speed you're carrying today, so a slow approach gets a lighter call.
3. **"Gas!"** at the end of braking, where the throttle should come back in, when the coach turns it on for a corner (usually one where you coast or pick up the throttle late). It only fires when the car is settled and not carrying too much speed.
4. **Reactions, the instant something happens.** With each corner's plan, Claude picks up to four things to react to and the words for each: a soft first hit on the brake → *"Harder!"*, a stop that won't make the corner → *"Bit more brake"*, about to over-slow → *"Ease off"*, coasting → *"Gas now"*, understeer → *"Patience"*, a clean corner on target → *"That's the one"*. The physics engine spots the moment and plays the words straight away (they're voiced in advance). At most two per corner, never over a braking or gas call. *"Bit more brake"* is always on (calm on purpose: a shouted "More brake!" made drivers stamp on the brake and stop short). Without Claude, a default set is used: Bit more brake, Ease off, Too much brake, Too fast in (you carried more speed than the corner allows), Better. The full list of conditions is in `accoach/reactions.py`.
5. **Line cues** (`line_cues`), measured against the AI racing line, so you can turn the racing line off in AC (*Settings → Assists → Ideal line: off*) and still be told where to be: 2 m or more inside the line just before turn-in → *"Stay wide left"*; 2 m outside it at the apex → *"Tighter"*; 2.5 m inside it on the exit → *"Let it run right"*. Left and right are the actual edge of the road for that corner. Your offsets at entry, apex and exit also go to the coach and into the debrief.
6. **"Flag post left/right"** (`marshal_cues`), about 3 seconds before each marshal post, so glancing at the flag stations becomes a habit before a real track day. Every post on the first two laps, then every other lap, then every third. It waits for a gap and never talks over a braking or gas call. The posts are found in the track's 3D model (objects named like flag stands or marshal posts) and saved to `data/tracks/<track>__<layout>_posts.json`. Calabogie has 12. If a track's model has none, write that file yourself: `{"posts": [[x, z], ...]}` in AC world metres (the `pos_x`/`pos_z` columns of a session's `telemetry.csv` at that spot).
7. **A short comment** from the coach on the next straight. The fix for a corner goes in that corner's approach line next lap rather than here, so you hear it when it's useful.

**The brake point follows your braking.** After each real stop, the coach compares how much road you took with what the model needed for the same speed drop. The call is then placed for braking about 8% firmer than yours, so a soft braker gets an earlier call, and as your braking gets stronger the call moves later, up to the car's limit at the current push level. When it moves noticeably, the coach tells you. This is saved per car and track.

**"Brake!"** only comes when you're past the point where even the car's full grip can't make the corner, and only for a real stop (a brake or big stop, not a lift or a dab: a few km/h too fast costs a wide line, not a crash). It never comes once you're already braking, or in the last 30 m before turn-in.

**Who was right?** When you don't follow a call (no brake, braking more than 10 m after "now", or the "Brake!" shout), the coach checks how the corner went. Over the car's limit, or over the target and it washed out, slid or went off: the call was right. At or under the target, or over it but clean: you were, and the call was cautious. It's in the coach log, the coach can mention it, and the debrief has a table.

**It learns your language.** Each approach line is tagged with a style (technical, feel, reference points, numbers, short commands, encouragement) and what it should change. The next time through, the coach checks whether that thing actually changed, and keeps a score per style in `data/driver.json` across sessions. It leans on what works for you, and changes how it says things when a style isn't landing. Reactions are scored too: a reaction worked if its problem didn't come back the next time through that corner.

## How it judges you

1. **Grip envelope.** This is how much cornering, braking and drive grip the car has at each speed. It starts from `tyre_grip_g` and rises whenever you go beyond it without sliding. It drops when the car slides below it. It's saved per car in `data/cars/`.
2. **Ideal speed along the racing line.** A standard lap-time model combines the corner curvature with the grip envelope at the current push level. It sets the fastest speed through each corner, where braking has to start, and where you can get back on the throttle.
   - **Speeds you've already shown:** the model uses the AI line's curves, and your line can be wider. So each corner's target is never below the fastest minimum speed you've carried through it cleanly (no slide, lock-up, understeer or off). That stops the coach calling for braking you don't need. These are saved per car and track in `data/tracks/`.
   - **Speeds you haven't driven yet** take the nearest grip the coach has measured, instead of the starting guess.
3. **Live state, calculated every frame:** speed, acceleration, cornering g, body slip angle (is the rear stepping out?), wheel slip (lock-ups, wheelspin), and where the car sits on the track relative to both edges.

## Car balance

Every frame, the coach checks whether the car is **understeering** (turning less than your steering asks for) or **oversteering** (the rear rotating more than the car's path, or you having to counter-steer). It reports which phase it happened in: entry, mid-corner or exit.

- **How it knows what "normal" is:** in ordinary driving (the out-lap is ideal), it learns how much each bit of steering turns this car at each speed, including the car's own natural understeer. It saves that per car. Until it has learned, it still catches obvious understeer: winding on more lock without the car turning any tighter.
- **In the coaching:** balance comes right after safety. A corner that wasn't neutral gets a driving fix for that phase. For example, mid-corner understeer gets *"don't add more lock, ease the entry speed"*, and exit oversteer gets *"squeeze the throttle on as the wheel straightens"*. Claude is told to always address it, and to note when the same problem keeps happening in the same place.
- **Elsewhere:** the debrief has a balance section. Understeer moments also count as reaching the grip limit, so they keep the grip estimate honest, and laps with balance problems in two or more corners don't raise the push level.
- **Setup changes** aren't suggested yet. The debrief points out corners where a balance problem repeats, as a lead for later.

## Voice

The coach speaks with **Piper**, a natural-sounding neural voice that runs on your PC: no account, no cost, and it works offline. It makes a full sentence in a fraction of a second on a typical desktop, and the setup check times it on yours. If Piper isn't installed or fails, the coach switches to the Windows voice by itself.

To change the voice, set `piper_voice` in `config.json` and restart AC Coach (it downloads the new voice). Good English voices: `en_US-lessac-medium` (default, clear and neutral), `en_US-ryan-medium` (American male), `en_GB-alan-medium` (British male), `en_US-amy-medium` (American female). Samples are at rhasspy.github.io/piper-samples. `voice_speed` makes it talk faster or slower.

## The LLM coach

**How the work is split**

| How often | Who | What |
|---|---|---|
| Every frame | Physics | Measures everything, fires "lead… now" at the exact moment, enforces the limits |
| After each corner (~1 s) | Your coach model (e.g. Claude Haiku) | Gets that corner's measurements, its recent history, the next corners' targets and how long until the next braking call. Replies with what to say (sized to fit the straight), plans for the next braking calls, and updated notes on you |
| After each lap | Your coach model | Lap message, session focus, push level |
| After the session | Your debrief model (e.g. Claude Sonnet) | Written debrief, saved as `debrief.md` in the session folder |

**What a plan can change:** call or no call (once you nail a corner three times, the coach may let you brake on your own), the lead words (up to 6 words) and "now" word, the approach line, whether to call "Gas!" and its words, the reactions, and a brake-point shift. If today's stop is a different size from the one the coach planned for, the physics engine uses its own words for that size. The shift is capped at 30 m earlier and 15 m later, and never later than the brake point at 100% of the car's estimated grip. If you pass that limit point on an uncalled corner, you still get "Brake!".

**If the coach is slow or offline:** a plan that hasn't arrived yet leaves the previous plan in place, and a message that no longer fits before the next braking call is dropped. If a request fails (no internet, API error, timeout), that corner gets the built-in rule tip instead. Requests that pile up behind a slow answer are merged into one.

**What's sent:** summaries of each corner and lap (numbers like speeds, distances and pedal use), the car and track names, and the coach's own notes. Raw telemetry isn't sent. Every request and answer is saved in the session's `llm.jsonl`.

**Cost:** a few hundred short requests per hour on Haiku 5.5, plus one debrief on Sonnet 5.5. At current list prices that's cents per hour. Check the Claude pricing page for your account.

## Settings (`config.json`)

| Setting | Default | Meaning |
|---|---|---|
| `ac_root` | Steam default | Your Assetto Corsa folder |
| `cue_mode` | `"voice"` | `"voice"` says "Start braking… now". `"beep"` plays beep, beep, BEEP with the high one on the brake point |
| `lead_text` / `now_text` | `"Start braking"` / `"Now"` | Words for the brake cue |
| `cue_offset_s` | `0.30` | Starting lead time (reaction + audio delay). It's then learned and saved |
| `auto_calibrate` | `true` | Keep learning your reaction time |
| `push_level` | `0.90` | Starting fraction of the grip limit the targets use |
| `auto_push` | `true` | Raise or lower the push level lap by lap |
| `tyre_grip_g` | `1.0` | Starting guess for cornering grip in g. Road tyres ≈ 0.9–1.0, semi-slicks ≈ 1.1–1.2, slicks ≈ 1.3+ |
| `brake_grip_g` | `null` | Braking grip in g. `null` means 95% of `tyre_grip_g` |
| `min_brake_drop_kmh` | `10` | Ignore braking zones smaller than this on the ideal lap |
| `approach_lines` | `true` | The coach's line for a corner, just before its braking call |
| `gas_calls` | `true` | Allow "Gas!" calls where the coach turns them on |
| `session_plan` | `true` | Baseline, then one skill at a time with test laps and fading guidance |
| `instant_feedback` | `true` | Reactions the moment something happens in a corner ("Harder!", "Bit more brake", "That's the one") |
| `line_cues` | `true` | "Stay wide left", "Tighter", "Let it run right": where you are against the AI racing line, for driving with the racing line hidden |
| `marshal_cues` | `true` | "Flag post left/right" before each marshal post, fading over the session |
| `push_min` | `0.85` | The lowest the push level is lowered to automatically |
| `feedback` | `"normal"` | `"off"` = brake cues only. `"normal"` = at most one tip every 10 s, repeats every other lap. `"chatty"` = every corner |
| `voice_engine` | `"auto"` | `"auto"` uses the natural voice when it's set up, otherwise Windows. `"piper"` or `"windows"` to force one |
| `piper_voice` | `"en_US-lessac-medium"` | Which natural voice. Restart AC Coach after changing it |
| `voice_speed` | `1.1` | Natural voice speed (1.0 is normal) |
| `voice` / `voice_rate` | `""` / `2` | Windows voice name (blank = default) and speed (−10 to 10), used as the fallback |
| `ai_spline_override` | `""` | Path to a specific `fast_lane.ai`, if auto-detection picks the wrong one |
| `record_sessions` | `true` | Save a session folder for every session (see *Sessions, replay and compare*) |
| `record_frames` | `true` | Include the full-rate replayable recording in it (about 60 MB per hour, plus about 30 MB for the analysis table) |
| `telemetry_hz` | `50` | Rows per second in the analysis table `telemetry.csv` |
| `llm_mode` | `"auto"` | `"auto"` uses Claude when an API key is found, otherwise the rules. `"live"`, `"mock"` (built-in stand-in, no API calls) or `"off"` |
| `llm_model` | `"claude-haiku-5-5"` | Model for in-session coaching. Keep it fast |
| `llm_debrief_model` | `"claude-sonnet-5-5"` | Model for the end-of-session debrief |
| `llm_timeout_s` | `6.0` | Give up on an answer after this long and use the rule tip |
| `auto_debrief` | `true` | Write a debrief when you close the coach (live mode, 2+ laps) |
| `speech_words_per_s` | `2.6` | Used to size messages to the time left before the next braking call |
| `learning_lap` | `true` | In a car the coach doesn't know yet, learn its grip on the first lap before giving braking calls |
| `calls_in_traffic` | `false` | Give braking calls even with other cars in the session |
| `cold_tyre_c` | `50` | Average tyre core temperature (°C) below which tyres count as cold |
| `cold_push_drop` | `0.08` | How much less grip is assumed while the tyres are cold |

## Known limits (version 1)

- The model treats the track as flat. It ignores elevation, camber and banking, so downhill braking zones and banked corners will be slightly off.
- Accuracy depends on the track's AI line. A poor AI line on a mod track gives poor targets. Noisy points are filtered.
- The coach stays quiet while you're braking or cornering hard, and while a brake cue is coming up. A tip it can't fit in within 20 s is dropped.
- Corner targets come from physics. On a corner where the right line is a compromise to set up the next one, use your judgement.

## Sessions, replay and compare

Every session gets its own folder in `data/sessions/<date>_<time>_<car>_<track>/`:

| File | What's in it |
|---|---|
| `frames.csv.gz` | Every telemetry reading the coach used, at full rate. This is what makes a session replayable |
| `events.jsonl` | One line per decision, in order: brake zone picked, cue scheduled, moved, played (with timing error in ms), cancelled; brake onset with distance from the brake point; reaction time and cue-offset change; brake dabs; every corner result with all its numbers and why a tip was or wasn't spoken; tips queued, spoken or dropped; laps; grip-estimate and push-level changes; pit, teleport and restart events |
| `telemetry.csv` | 50 Hz analysis table you can open in Excel: speed vs ideal speed and brake curve, space to each edge, g-forces vs grip limit, slip angle, wheel slip, slide/lock-up/spin flags, cue state and countdown |
| `profile_vN.csv` / `.json` | The ideal lap each time it was rebuilt: speed, brake curve, corner limit and curvature per 2 m, plus braking zones, corners and the grip estimate used |
| `llm.jsonl` | Every request sent to the coach and its answer, with response time and token use |
| `llm_system_prompt.txt` | The coach's instructions for this session, including the track description |
| `debrief.md` | The end-of-session debrief |
| `meta.json` | App version, settings (never the API key), car and track, the starting state, voice clip lengths |
| `envelope_start.json` / `envelope_end.json` | The grip estimate before and after |
| `fast_lane.ai` | Copy of the track's AI line, so the folder replays on any computer |
| `coach.log` | Everything printed in the console, plus warnings and errors. `data/coach.log` keeps a running log across sessions, including crashes |

**Replay** runs a recorded session through the current code, starting from exactly the state the session started with:

```
python coach.py --replay latest
python coach.py --replay "data/sessions/20261213_201500_rx8_hk51_ks_nordschleife"
python coach.py --replay latest --set push_level=0.95 --set feedback=chatty
```

The output goes to `data/replays/` in the same format. A replay of a 30-minute session takes about a minute.

**Compare** two runs. It shows changed settings, timing differences for "now" calls, ideal lap times, every corner where the judgement changed (tip, brake distance, grip use, target speed), and tips spoken by only one run:

```
python coach.py --compare "data/sessions/<session>" "data/replays/<replay>"
```

By default, a replay reuses the coach's recorded answers, so it repeats exactly. To try prompt changes on a real session, use `--set llm_mode=live`, which makes new API calls. `--set llm_mode=off` replays with the rule tips only.

**Debrief** any session (written by Claude if you have a key, otherwise a numbers table):

```
python coach.py --debrief latest
```

Three things to know about replays:
- The recorded driver can't react to new calls. A replay shows what the coach would have **said and judged**, not how you'd have driven.
- If you change settings, learning your reaction time is switched off for that replay, because you reacted to the original calls. Add `--set auto_calibrate=true` to keep it on.
- With `llm_mode=live`, the coach's answers take real time, so a replay runs slower and its plans can differ from the original.

Live sessions use a real-time sound thread, so a replay of a live session matches it to within a few milliseconds rather than exactly. Replays of replays, and replays of `--sim` runs, match exactly.

## Other files

- `data/state.json`: learned cue offset and push level per car and track
- `data/cars/<car>.json`: learned grip envelope
- `data/voice/`: cached voice clips. Delete this folder after changing the voice
- `data/sim/`: sessions from `--sim` runs (these replay too)

Session folders aren't deleted automatically. Delete old ones from `data/sessions/` when you no longer need them.

## Troubleshooting

- **No voice, only beeps:** Windows speech failed to render. Run `powershell -Command "Add-Type -AssemblyName System.Speech"` to check it's available, or set `cue_mode` to `"beep"`.
- **"No AI line found":** check `ac_root`, or set `ai_spline_override` to the track's `ai/fast_lane.ai`.
- **Cue feels early or late:** it adapts within a few corners. To tune it by hand, set `auto_calibrate` to `false` and adjust `cue_offset_s` in steps of 0.05.
- **The connection test fails:** the message says why (a refused key, a wrong model name, a local server that isn't running, no credit). For local models, start Ollama or LM Studio's server first. An Anthropic key in `data/anthropic_api_key.txt` from an older version is picked up automatically as a saved connection.
- **The window doesn't open:** the error is saved in `data/startup_error.txt`.
- **Coach goes quiet or uses the rule tips:** look for `llm_error` lines in the session's `events.jsonl`. The `error` field shows the API's reason, such as an invalid key or no internet.
- **Something went wrong:** the details are in `data/coach.log`. The session folder has the full recording, so the problem can be replayed.
- **Run the tests:** `python tests/test_coach.py`, `python tests/test_llm.py` and `python tests/test_providers.py`. None needs a key or internet.

## License and credits

AC Coach is MIT-licensed (see [LICENSE](LICENSE)). It isn't affiliated with Kunos Simulazioni, Assetto Corsa, Anthropic or any track.

- The natural voice uses [Piper](https://github.com/OHF-Voice/piper1-gpl) (GPL-3.0-or-later) and a Piper voice, both downloaded on first start from their own sources and not included here.
- The coach uses the AI provider you connect, with your own key or local server; any usage is billed by that provider.
- No game files, track files or AI lines are included. The coach reads them from your own Assetto Corsa install.

