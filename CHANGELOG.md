# Changelog

## 2.8
- Line cues for driving with the racing line hidden: "Stay wide left" (turning in from too far inside), "Tighter" (missed the apex), "Let it run right" (road left on the exit), measured against the AI line. Offsets go to the coach and the debrief.
- Marshal posts: found in the track's 3D model (12 at Calabogie) and called out ("Flag post left") about 3 s ahead, fading over the session, never over a call.
- Who was right: when you skip or delay a braking call, the coach checks how the corner went and says whether the call was needed. In the log, to the coach, and in the debrief.
- From the first 2.7 session: "Brake!" no longer fires for a lift or a dab; "Too hot" is now "Too fast in" (it was about entry speed, not the tyres) and needs the front to wash out in that corner for a moment, faster than the target and faster than you've managed; braking carried over from the corner before no longer counts as braking 50-200 m early; second slow-downs in corner complexes get the corner's name and plan; the default "More brake!" is now a calmer "Bit more brake".

## 2.7
- One double-click to start: `Start AC Coach.bat` finds Python (or offers to install it), then opens the AC Coach window. No terminal, no separate setup step.
- Start-up runs every time and only does work when something's missing: finding the Assetto Corsa folder (Steam libraries included), installing the natural voice and downloading it on first start.
- Connect any AI: Anthropic, OpenAI, Google Gemini, GitHub Copilot (experimental), OpenRouter, Ollama, LM Studio, or any OpenAI-compatible endpoint. Load the models, test the connection (with its real speed), and it's saved with the key encrypted by Windows. The last one is filled in next time.
- "Drop the flag" starts coaching; the window shows what's happening and the last tip, and "Stop coaching" ends the session and writes the debrief.
- An Anthropic key from an older version is picked up automatically.

## 2.6.1
- Official corner names. The coach finds corners from the AI line itself, so its numbering rarely matched the track map. A corner-names file now maps them to the official turn numbers and nicknames ("Turns 10 to 12", "Big Rock"). Calabogie (full circuit) is included; other tracks can be added in `data/trackinfo/`.

## 2.6
- Session plan: a baseline, then one skill at a time (the one costing the most time per lap, at the 2-3 corners where it costs most), a test lap with no help, and the next skill. Consistency comes before pace.
- Skill picture: each corner pass is broken into braking point, brake pressure, release, minimum speed, throttle, track use and balance, with time estimates that include the straight that follows.
- Fading guidance: corrections stop once a skill is inside its tolerance, and braking calls drop out at corners hit within 4 m three times running.

## 2.5
- Brake points follow your own braking: each corner's call is placed for braking a little firmer than yours, moving later as you get stronger, up to the car's limit.
- Reactions: Claude plans, per corner, what to say the moment something happens ("Harder!", "More brake!", "That's the one"). The physics engine detects it and plays the words instantly. Reactions are scored on whether the problem came back.

## 2.4
- Braking calls sized to the stop: lift, dab, brake or big stop.
- Approach lines: the instruction for a corner is spoken just before it, next lap.
- "Gas!" calls, "Ease off", and short verdicts on the way out of a corner.
- Learns which coaching language works for you, across sessions.
- Fixes from the first real session: each braking zone only looks at its own stretch of track; "Brake!" only past the car's true limit; corner targets never below speeds you've already carried cleanly; unseen speed bands take the nearest measured grip.

## 2.3
- Learning lap in a car the coach doesn't know yet. Lossless recordings. Clearer setup check.

## 2.2
- Car balance (understeer and oversteer per corner phase) is part of every assessment. Natural voice (Piper).

## 2.1
- Sanity and innovation pass: cold tyres, traffic muting, reversed AI lines, automatic session end and debrief.

## 2.0
- Claude in the loop: plans each braking call ahead of time and coaches on the straights.

## 1.x
- Live "start braking… now" calls timed to your reaction, physics-based reference lap, session recording and replay.
