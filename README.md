# GestureGallery

[![tests](https://github.com/zhang2001b-droid/GestureGallery/actions/workflows/tests.yml/badge.svg)](https://github.com/zhang2001b-droid/GestureGallery/actions/workflows/tests.yml)

**Control the frontmost macOS app with hand gestures from a webcam.**
Pinch to zoom, swipe to turn pages, drag a fist to pan, thumb-up for fullscreen,
a V-sign to close a window. No cloud, no mouse.

Everything runs on-device. No network requests, no accounts, no telemetry.

---

## Gestures

| Gesture | Action | Default key |
|---|---|---|
| Pinch, then open wide (hold 0.35 s) | Zoom in | `⌘+` |
| Pinch, small open, pinch back | Zoom out | `⌘-` |
| Palm **toward the camera** / back of hand toward the camera, flex the four fingers twice | Previous / next page | `Page Up` / `Page Down` |
| Fist, hold still, then move | Pan (scroll or space+drag per app) | scroll wheel |
| Thumb up (four fingers curled), hold 0.5 s | Fullscreen toggle | `⌃⌘F` |
| Thumb up, then rotate the wrist horizontal | **Video** fullscreen (site-level) | `f` |
| V — index and middle apart, hold 0.5 s | Close window | `⌘W` |

Paging is orientation-based (config `swipe_by: "orient"`): keep the hand still and flex
the four fingers twice, then stop. **Palm toward the lens** = previous page; **back of
the hand toward the lens** = next page. The two postures are *not* mirror-symmetric in
what the camera sees — "palm up toward the ceiling" is edge-on and reads weakly, which
is why that wording was wrong. Turn the palm *toward the camera* (as if pressing a
handprint) and it reads as strongly as the reverse.

Three parts of this are less obvious than they look:

* **Zoom is translated into the target app's shortcuts**, because macOS has no
  public API to synthesize a native trackpad pinch. It works where the app has
  zoom shortcuts; it is not a fake touchpad.
* **Video fullscreen is a second layer.** Browser window fullscreen (`⌃⌘F`) and
  the *site's* video fullscreen are different things. The site-level one has no
  system-wide shortcut, so it is a configurable action (default `f`; switch to
  a double-click for players that want that).
* **Two hands close together = everything pauses.** Resting your other hand on
  the desk or holding a mug won't trigger anything.

See [`docs/README.zh-CN.md`](docs/README.zh-CN.md) for the full manual (Chinese),
including per-app mappings and troubleshooting.

---

## Requirements

* macOS on Apple Silicon (built and tested on arm64; Intel is untested)
* Any UVC webcam — a 640×480 feed is plenty
* **Accessibility permission** (to synthesize key events) and **Camera permission**
* Python 3.11 for the source install

Depth is **optional**. With an Orbbec Astra Pro the engine also knows *how far*
your hand is, which lets it tell "hand out of range" from "nobody at the desk"
and pause injection accordingly. Without depth it falls back to apparent hand
size. See [Hardware notes](#hardware-notes).

---

## Quick start (from source)

```bash
git clone https://github.com/zhang2001b-droid/GestureGallery.git
cd GestureGallery
python3.11 -m venv .venv
.venv/bin/pip install -r requirements.txt

# recognize only — nothing is sent to any app (start here)
.venv/bin/python gesture_daemon.py --debug

# actually inject, and bring Preview to the front
.venv/bin/python gesture_daemon.py --inject --activate Preview

# menu bar app (recommended for daily use)
.venv/bin/python menubar_app.py
```

Permissions belong to the process that starts the engine: run it from Terminal
and you must grant **Terminal** camera + accessibility access; run the packaged
`.app` and you grant **GestureGallery**. These are two separate grants — mixing
them up is the single most common "it doesn't work" cause.

## Build a standalone app

```bash
./tools/make_signing_cert.sh          # one-time: local self-signed cert
GG_SIGN_IDENTITY="GestureGallery Local Signing" ./build_app.sh
cp -R dist/GestureGallery.app /Applications/
```

A fixed signing identity matters: ad-hoc signing changes the code hash on every
rebuild, which invalidates both TCC grants. With a stable identity the grants
usually survive rebuilds.

---

## Why this might be worth reading

Most webcam-gesture projects stop at "landmark → threshold → keypress". A few
things here go further, and each one was forced by a real failure:

**1. Depth camera isolated in a subprocess.**
OpenNI2 is not safe to load into a long-running GUI process on Apple Silicon. The
depth worker runs in its own venv, speaks JSON lines over stdout, and can crash
and restart without taking the engine with it (exponential backoff, explicit
`failed` state, its own log file).

**2. Thresholds calibrated on real recordings, not guesses.**
`--record-landmarks` captures per-frame landmarks plus the metrics the state
machine used; `tools/analyze_corpus.py` reports, per labelled pose, the
min/median/max of each criterion *and which gate failed*. This is how two
non-obvious bugs were found in one afternoon:

* a 2D ratio (`idx`) that looked stable on synthetic hands was skewing to
  1.48–2.03 on a real hand whenever the palm turned sideways — every frame
  failed a `< 1.15` gate;
* "raising a fist starts a drag" turned out to be an **artifact of the test
  fixture** (stepped motion with idle frames between steps diluted the rolling
  average), not a real defect. The fixture was fixed, the "fix" was reverted,
  and a regression case now guards the real behaviour.

**3. A regression suite that runs without a camera.**
`Controller.update()` takes time as a *parameter*, never reads the wall clock,
so recorded input replays deterministically:

```bash
.venv/bin/python tests/run_all.py     # 66 checks, ~3 seconds, no camera
```

That covers config validation, the injection gate, engine lifecycle, the depth
state machine, and 26 replay cases (including 11 trimmed from real recordings).
Change a threshold and you find out immediately what it broke.

**4. Safety layers, each with an incident behind it.**
Re-checking the frontmost app immediately before injecting (a 0.5 s polling
window is enough to type into a terminal); a terminal blocklist; a face guard
for MediaPipe's habit of fitting a face as a hand; a vertical-motion gate so
raising your hand doesn't drag the canvas; a hard cooldown so holding a V-sign
can't close five windows in a row.

---

## Configuration

`profiles.json` holds per-app action mappings, shared presets, and the tuning
knobs. It hot-reloads within ~2 s; a typo degrades gracefully (the offending
entry falls back to `none` and is named in the log) instead of killing the
engine.

```jsonc
{
  "gestures": {             // feel parameters, written back by the settings window
    "zoom_open": 0.50, "zoom_out_peak": 0.10, "zoom_gap": 0.35,
    "pan_gain": 1.20, "pan_smooth": 0.12, "pan_deadzone": 0.0025,
    "static_hold": 0.50, "victory_gap": 0.22, "two_hand_gap": 2.5
  },
  "presets": {
    "viewer": {
      "zoom_in": {"type": "key", "key": "+", "mods": ["cmd"]},
      "fullscreen": {"type": "key", "key": "f", "mods": ["ctrl", "cmd"]},
      "video_fullscreen": {"type": "key", "key": "f"},
      "close": {"type": "key", "key": "w", "mods": ["cmd"]},
      "pan": {"type": "scroll", "gain": 1.2}
    }
  },
  "apps": {
    "com.apple.Safari": {"extends": "viewer"},
    "com.adobe.Photoshop": {"extends": "viewer",
                            "pan": {"type": "drag", "mods": ["space"]}}
  }
}
```

Layers resolve as **defaults < `gestures` < explicit CLI flag**. Out-of-range
values are reported and clamped rather than silently ignored.

---

## Architecture

```
webcam ──> MediaPipe Hands ──> Controller (state machine) ──> Engine ──> actions.py
   │                            (pure w.r.t. time)              │          CGEvent
   └─────────────┐                                              │
                 ▼                                              ▼
        DepthGate (subprocess, own venv) ──JSON lines──> gates: range / presence /
                                                          cover / zone / two-hands
```

* `gesture_daemon.py` — state machine + capture loop + CLI
* `config.py` — config loading, validation, write-back
* `recording.py` — labelled landmark recording
* `actions.py` — frontmost-app detection and event synthesis
* `depth_gate.py` / `astra_depth/` — optional depth worker
* `menubar_app.py` — menu bar UI and settings
* `tests/` — 66 checks, offline

---

## Known limitations

Stated plainly, because they are real:

* **Thresholds are tuned to one hand at one desk.** They were calibrated on
  ~4,000 labelled frames from one person, one camera, one lighting setup. If a
  gesture feels unreliable for you, run the recording workflow and re-tune;
  that is exactly what it exists for.
* **Structure debt.** `Controller.update()` is ~460 lines and `Engine.run()` is
  ~690 lines. They work and they are tested, but they are the product of one
  person iterating on live feedback, not of upfront design. `REVIEW-2026-11-27.md`
  documents the debt and the planned decomposition (in Chinese).
* **Video fullscreen depends on the site.** YouTube/Vimeo/Bilibili accept `f`;
  other players need the double-click mapping.
* **Terminals and IDEs are blocked by default** to avoid feeding commands into a
  shell. `--allow-terminal` overrides it if you know what you are doing.
* The Chinese documentation is the fuller one; the English docs are a subset.

---

## Hardware notes

The depth camera used during development is an **Orbbec Astra Pro**, an old and
inexpensive unit (discontinued, but common second-hand). It is deliberately a
"small thing used for something real": a cheap depth sensor is enough to tell
"hand too far" from "nobody at the desk", which is the main source of false
triggers on RGB-only setups.

Upgrade paths exist (Astra Pro Plus, Intel RealSense) and the depth worker is
isolated behind a JSON-line protocol, so swapping the sensor should mean
replacing that one subprocess rather than touching the gesture engine. This has
not been done yet — `astra_depth.py` talks to OpenNI2 directly.

Without any depth camera the project still works; the range/presence gates fall
back to apparent hand size.

---

## Documentation

* [`docs/README.zh-CN.md`](docs/README.zh-CN.md) — full Chinese manual (thresholds, per-app setup, troubleshooting)
* [`docs/使用说明.md`](docs/使用说明.md) — end-user manual (Chinese)
* [`REVIEW-2026-11-27.md`](REVIEW-2026-11-27.md) — external-style code review: known defects, structure debt, and a phased evolution plan
* [`tests/README.md`](tests/README.md) — how the offline regression suite works

---

## License

MIT for this repository's own code — see [LICENSE](LICENSE).
Bundled or derived third-party components (OpenNI2, MediaPipe, and the Apple
Silicon build work this project started from) are Apache-2.0; see
[NOTICE.md](NOTICE.md) and [THIRD-PARTY-LICENSES/](THIRD-PARTY-LICENSES/).
