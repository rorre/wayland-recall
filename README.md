# wayland-recall

A lightweight Linux/Wayland activity recorder: a background daemon captures the
screen at **1 fps** through the `org.freedesktop.portal.ScreenCast` portal,
keeps only frames that actually changed (perceptual hashing), and an on-demand
local web app turns those frames into a **recall**: a list of
`(datetime, concise summary of what you were doing)` pairs produced by an
OpenAI-compatible vision model (local Ollama by default, any cloud API if you
prefer).

Nothing else runs: no X11 tools, no screenshot CLI in a loop, no OpenCV, no
PyTorch, no ML stack in the daemon.

## How it works

```mermaid
flowchart LR
  portal["ScreenCast portal<br/>persist_mode=2 + restore token"] --> pw["pipewiresrc"]
  pw --> rat["videorate<br/>drops to 1 fps"]
  rat --> sca["videoscale<br/>downscales in C"]
  sca --> sink["appsink"]
  sink --> py["Python: dhash dedup"]
  py --> webp["WebP only when changed"]
  py --> db[("SQLite<br/>frames")]
  power["logind PrepareForSleep<br/>LockedHint / IdleHint<br/>ScreenSaver.ActiveChanged"] --> daemon
  daemon["daemon (one GLib loop)"] --> pw
  notify["notifications with click actions"] --> web["localhost review server<br/>starts on demand, exits when idle"]
  web --> db
  web --> vlm["VLM contact sheets<br/>-&gt; summaries"]
  vlm --> db
```

* **Capture.** `pipewiresrc path=<node> ! queue(leaky) ! videorate ! videoscale !
  capsfilter(width, height, framerate) ! videoconvert ! capsfilter(RGB) !
  appsink`. Rate limiting and scaling happen in GStreamer (C) *before* the frame
  reaches Python, pulled by the `appsink` callback — no extra threads, no polling
  loop. Both dimensions are pinned from the stream `size` the portal reports
  (2560×1440 → 1280×720): a width-only caps filter makes `videoscale` overflow
  while computing the height, and `videorate` sits before the scaling elements so
  the expensive parts only ever see `fps` frames per second.
* **Dedup.** Each frame is hashed with `imagehash.dhash(hash_size=16)`; a frame
  is written only when its Hamming distance from the last stored frame exceeds
  `hash_threshold` (default 8), plus one heartbeat frame every
  `heartbeat_seconds` (default 15 min) so the timeline never has silent holes.
  Frames are stored as WebP next to their timestamp in SQLite.
* **Continuity.** The portal session is opened with `persist_mode=2`; the
  returned `restore_token` is rotated and saved to `state.json` after every
  negotiation, so wake/unlock restarts the stream **without asking again**.
  `org.freedesktop.login1.PrepareForSleep`, the session `LockedHint`/`IdleHint`
  and `org.freedesktop.ScreenSaver.ActiveChanged` tear the pipeline and the
  portal session down *before* the machine sleeps or the screen locks; a
  GStreamer watchdog (no frame for `watchdog_seconds`) and the portal
  `Session.Closed` signal restart it afterwards with backoff.
* **Notifications.** `org.freedesktop.Notifications.Notify` with actions on
  startup, on the daily review timer and on `SIGUSR1`. Clicking any of them
  starts the web server if it is not running and opens
  `http://127.0.0.1:8765/` in the default browser; they also carry a
  *Pause 30 min* / *Resume* action.
* **Web UI.** `wayland-recall serve` is a Starlette app served by Uvicorn that exits
  after `server_idle_seconds` (default 900 s) without a request, so an idle
  machine runs **no** web server. The timeline browses thumbnails lazily;
  *Summarize* groups uncovered frames into activity blocks (gap split at
  `sheet_gap_seconds`, hard cap 15 min), samples up to `summary_max_frames`
  frames uniformly, renders them as timestamped contact sheets (each tile
  labelled `HH:MM:SS`, default 3×3 tiles of 640 px), and sends one block per VLM
  request together with the previous summary texts as context. The prompt tells
  the model to describe guest activity when a VM is foreground and the
  high-level purpose when a terminal is foreground. Each summary stores up to
  `samples_per_summary` VLM-selected sample screenshots; the Recall tab previews
  them, supports inline text edits, and deletes single summaries, selected
  summaries, a day, or any overlapping time range. The *Config* tab edits
  `config.json` in place and shows a placeholder-only live preview of how the
  model receives the prompt, history, and contact sheets (see
  [Configuration](#configuration)).

## Install

PyGObject, GLib, GStreamer (`pipewiresrc`) and PipeWire come from the system
packages; the venv only needs to *see* them:

```bash
uv venv --system-site-packages --python 3.15 .venv
uv sync                       # Pillow, imagehash, Starlette, Uvicorn and the OpenAI SDK
```

Or let the Makefile do it — `make help` lists every target, and nothing is
installed, enabled or started unless you ask for it:

```bash
make dev                          # venv + dependencies, ready to run
make check                        # byte-compile, layer-check, test and smoke-test the CLI
make build                        # compile: wheel + sdist into dist/
make install                      # wheel + systemd unit into PREFIX (~/.local)
make install DESTDIR=/tmp/stage    # staged install: inspect it without touching your system
make run | serve | status | recall # run from the checkout
make selftest                     # capture, dedup, lock/sleep and watchdog harness
```

`make install` puts the package in `~/.local/lib/wayland-recall/venv` (created
with `--system-site-packages`, so PyGObject stays the system's), links
`~/.local/bin/wayland-recall`, installs the systemd unit with its `ExecStart`
rewritten to `%h/.local/bin/wayland-recall`, and reloads systemd. Your recordings
in `~/.local/share/wayland-recall` are never touched by install or uninstall.

Runtime requirements: a Wayland compositor with the ScreenCast portal, a running
PipeWire, `gstreamer1-plugins-base` (videorate, videoscale, videoconvert,
appsink) and `gstreamer1-plugin-pipewire` (`pipewiresrc`).

## Use

```bash
.venv/bin/wayland-recall daemon        # record (one screen-share prompt on first run)
.venv/bin/wayland-recall status        # daemon, capture, store and VLM state
.venv/bin/wayland-recall open          # start the review server if needed + open it
.venv/bin/wayland-recall recall        # the recall: datetime + summary pairs
.venv/bin/wayland-recall summarize --days 1
.venv/bin/wayland-recall selftest      # end-to-end check without the portal
.venv/bin/wayland-recall --help
```

`recall` prints exactly the structure the daemon stores:

```
2026-12-15 18:04  Writing Python tests in Konsole
2026-12-15 18:12  Reading Wayland portal docs in Firefox
```

### Autostart

```bash
make install && make enable        # installs the unit, then enables and starts it
```

From a checkout without installing, the same thing by hand:

```bash
mkdir -p ~/.config/systemd/user
cp systemd/wayland-recall.service ~/.config/systemd/user/
systemctl --user daemon-reload
systemctl --user enable --now wayland-recall.service
```

The unit is bound to `graphical-session.target` and stops with the session.
`make disable` stops it, `make uninstall` removes it (your recordings survive)
and `make purge-data` deletes those too.

## Configuration

`~/.local/share/wayland-recall/config.json` is written on first run; every key
below can be edited there, overridden with `RECALL_*` environment variables
(`RECALL_VLM_BASE_URL`, `RECALL_VLM_MODEL`, `RECALL_VLM_API_KEY`,
`RECALL_PORT`, `RECALL_DATA_DIR`, `RECALL_SOURCE`, `RECALL_RETENTION_DAYS`), or
changed from the **Config** tab of the review UI — the same table below, as a
form.

| Key | Default | Meaning |
| --- | --- | --- |
| `capture_width` | 1280 | target width; height follows the source aspect ratio |
| `fps` | 1 | frames per second after `videorate` |
| `webp_quality` / `webp_method` | 72 / 2 | WebP quality and libwebp effort (0 = fastest, 6 = smallest) |
| `hash_size` / `hash_threshold` | 16 / 8 | dhash size and "changed" distance |
| `heartbeat_seconds` | 900 | store an unchanged frame at least this often |
| `watchdog_seconds` | 25 | no frame for this long → restart the stream |
| `pause_on_sleep` / `pause_on_lock` / `pause_on_screensaver` | true | suspend capture on those events |
| `pause_on_idle` / `idle_stop_delay_seconds` | true / 120 | stop recording a bit after logind reports idle |
| `retention_days` | 14 | frames (and contact sheets) older than this are deleted |
| `daily_review` | `18:00` | daily notification time, empty disables it |
| `server_port` / `server_idle_seconds` | 8765 / 900 | review server port and lazy auto-exit |
| `vlm_base_url` / `vlm_model` / `vlm_api_key` | `http://127.0.0.1:11434/v1` / `qwen2.5vl:7b` / empty | OpenAI-compatible endpoint |
| `vlm_max_tokens` | 8192 | output budget per request — a reasoning model spends it on its trace before the JSON |
| `summary_max_frames` | 27 | max frames sampled per activity block (uniform across the block, first and last included) |
| `history_count` / `history_max_age_minutes` | 5 / 60 | prior summaries sent as text context (count and maximum age) |
| `samples_per_summary` | 3 | VLM-selected sample screenshots kept and previewed per summary |
| `sheet_columns` / `sheet_tile_width` / `sheet_gap_seconds` | 3 / 640 / 300 | contact-sheet layout and block grouping |

`capture_source: "testsrc"` swaps the portal for `videotestsrc` — useful to
debug without a screen-share prompt (`selftest` uses it).

A model that reasons before answering (DeepSeek-R, o-series, …) spends
`vlm_max_tokens` on its trace *first*, so a short budget comes back empty. When a
request is cut off, *Summarize* retries that block with the trace disabled
(`"reasoning": {"enabled": false}`, OpenRouter-style); a block that still fails
is skipped and counted so one stubborn block never discards the rest of the
recall. `wayland-recall summarize --force` replaces existing summaries in its
range (and their sample copies) with fresh block summaries, overwriting manual
edits there by design; ordinary *Summarize* skips covered frames, so edits
persist.

Data lives in `$XDG_DATA_HOME/wayland-recall`: `recall.db`, `frames/YYYY/MM/DD/`,
`sheets/`, `samples/YYYY/MM/` (durable sample screenshots, outliving frame
retention), `cache/thumbs/`, `state.json` (restore token, live state),
`server.json`, `config.json`. Opening a writable database upgrades older schemas
in place, keyed by `PRAGMA user_version`, after writing a
`recall.db.bak-v<old>-<timestamp>` copy next to it; old summaries remain valid
and visible with no sample previews.

### The Config tab

`http://127.0.0.1:8765/#config` (the third tab of the review UI, `wayland-recall
open`) renders every setting above as a form: `GET /api/config` describes the
fields — type, value, default, help, choices and the restart each one needs —
and `POST /api/config` validates a whole save before storing any of it, so a
bad value never leaves a half-applied config. The page disables the rows it
cannot change: `data_dir` is decided by `--data-dir`/`RECALL_DATA_DIR` when the
process starts, and any field named by a `RECALL_*` variable is marked
"set by …" (the file would not change what runs).

A save lands in `config.json`; the running web server re-reads it immediately, so
the VLM, summarization and contact-sheet settings apply to the next *Summarize*.
The same tab renders a live placeholder-only model-input preview (prompt,
history text, sheet grid count/layout) driven by the current form values; it
never loads real screenshots or calls the VLM. Settings the daemon reads at
startup (capture, power, retention, notifications) and the port and idle timeout
the server bound at startup need a restart — `systemctl --user restart
wayland-recall` for the daemon — which each row says.

The Recall tab edits summaries inline and deletes them individually, by
checkbox selection, by day, or by a `[from, to)` range (overlapping summaries;
presets for 15 min, 1 h, today, current filter). Deleting a summary removes its
sample copies and leaves its frames in the timeline uncovered, so a later
*Summarize* can regenerate it; confirmations show the match count and time span.

## Measured footprint

Live capture of a 2560×1440 output, 1280×720 frames at 1 fps, 50 s window
(Fedora 45, KDE Plasma, 16 threads):

| Metric | Value |
| --- | --- |
| daemon RSS / PSS while recording | 90 MB / 66 MB |
| — of which `numpy` (arrives with `imagehash`) | ~24 MB |
| — of which GLib/GIO/GStreamer, Pillow, sqlite | ~30 MB |
| CPU, main loop only (capture disabled: D-Bus, timers, state file) | 0.00 % of one core |
| CPU, recording a window with an animation (≈80 buffers/s from PipeWire) | 1.7 % |
| CPU, recording while the screen changes once per second (one WebP per frame) | 2.9 % |
| per incoming buffer: PipeWire delivery + queue + `videorate` drop | ~0.2 ms |
| per delivered frame: `map` 0.3 ms + `frombuffer` 0.7 ms + `dhash16` on a quarter-size copy 0.9 ms | ~2 ms |
| per changed frame: WebP encode | 17 ms (`method=2`), 11 ms (`method=0`, ~20 % bigger files), 40 ms (`method=4`) |
| stored frame | 1280×720 WebP, ~41 KB (`quality=72`, `method=2`) |

The bulk of the floor is the compositor's own stream, not Python: PipeWire
delivered up to ~80 buffers/s of 2560×1440 (~14.7 MB each) in the measurement
above, which costs ~0.2 ms per buffer in `pipewiresrc`/`videorate` alone. That
rate is damage-driven and bounded by the output's refresh rate, and it cannot be
lowered from our side — asking `pipewiresrc` for a smaller size or a lower
framerate fails negotiation with *no more input formats*, because the producer
only offers its native format. `videorate` therefore sits directly behind the
source: nothing downstream of it ever sees more than `fps` frames.

The synthetic `videotestsrc` source used by `selftest` is a 1080p60 generator
and costs ~50 % of one core — that is the test source, not the daemon's work.
The web server is a separate process and does not exist while nobody reviews.

## Layout

The package is split by layer, with one arrow each: **core** knows nothing else,
**recording** and **webserver** both sit on core, and `cli.py` wires the three
together. `scripts/check_layers.py` re-derives that from the imports and fails
`make check` if the split is crossed.

| Module | Role |
| --- | --- |
| `cli.py`, `__main__.py` | argument parsing and commands; wires the folders together |
| `core/config.py` | settings, the config-page schema, data-directory layout, the daemon's `state.json` |
| `core/db.py` | SQLite schema, queries and writes — SQL only, no filesystem |
| `core/retention.py` | rolling retention, summary/sample deletion and empty-directory pruning |
| `core/launch.py` | start the lazy review server, probe it, open the browser |
| `recording/daemon.py` | GLib main loop, state machine, frame handler, `selftest` |
| `recording/portal.py` | async ScreenCast negotiation, restore token |
| `recording/capture.py` | GStreamer pipeline, appsink callback, watchdog |
| `recording/power.py` | logind/screen-saver/idle signals |
| `recording/notifications.py` | notifications with click actions |
| `webserver/server.py` | Starlette/Uvicorn lazy review server: routes, thumbnails, background jobs, config |
| `webserver/ui.py` | single-page timeline + recall edit/delete + config preview UI |
| `webserver/summarize.py` | activity blocks, contact sheets, sample copies + OpenAI SDK VLM client |
