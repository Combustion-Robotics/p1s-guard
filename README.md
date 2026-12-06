# p1s-guard

Watches a Bambu Lab P1S chamber camera from a Raspberry Pi 5, runs two local
print-failure models on every frame, and sends one push notification (with the
snapshot) to your phone through [ntfy](https://ntfy.sh) when a print looks failed.
A small status page at `http://<pi>:8080/` shows the live camera, printer and
detector status, score history, alerts sent, saved high-scoring frames and the log.
No printer control, no cloud inference.

## How it works

- **Camera**: the P1S LAN stream (TLS, port 6000, LAN access code), ~0.8 fps at 1280x720.
- **Printer state**: read-only local MQTT (port 8883). This works in normal cloud mode;
  the firmware only blocks *commands*. Frames are scored only while the printer is
  `RUNNING` on layer 1 or higher, so homing, bed levelling and the purge line are skipped.
  If status is unavailable for 90 s it falls back to scoring continuously.
- **Detectors** (either one can trigger the alert):
  - [PrintGuard](https://github.com/oliverbravery/PrintGuard) *Standard* (ConvNeXt-Atto
    classifier, 13 MB, ~25 ms/frame). The frame is scored as two overlapping 720x720
    squares; the alert fires after `printguard_consecutive` frames in a row reach
    `printguard_threshold`.
  - [Obico](https://github.com/TheSpaghettiDetective/obico-server) first-gen detector
    (YOLOv2, 193 MB, ~1 s/frame on a Pi 5) every `obico_interval_s`, with Obico's own
    smoothing (EWM plus a long-term per-camera baseline kept in `data/obico_baseline.json`).
- **Alerts**: at most one failure alert per print, plus one alert if the camera goes
  silent for 5 minutes during a print.

No open model is good at this. On PrintGuard's benchmark the best models catch about
half of failed prints: spaghetti and detachments well, first-layer problems poorly,
blobs not at all. Tune the thresholds on your own footage (below).

## Install (Raspberry Pi OS 64-bit)

```bash
git clone <this repo> ~/p1s-guard && cd ~/p1s-guard
./install.sh                 # creates config.toml with a random ntfy topic
nano config.toml             # set printer.access_code (and ip)
./install.sh                 # runs the self-check, enables + starts the service
```

On your phone, install the ntfy app and subscribe to the topic in `config.toml`
(server `ntfy.sh`). Then:

```bash
.venv/bin/python -m p1sguard test-notify   # should arrive with a camera snapshot
journalctl --user-unit p1s-guard -f        # live log
```

## Web UI

`http://<pi-ip>:8080/`: live camera, printer/connection status, both models' latest
scores and history, alerts sent, the saved high-scoring frames, the log, the active
config (access code hidden) and a "send test notification" button. There is no login,
so keep it on your LAN (set `[web] enabled = false` to turn it off).

## Commands

```
python -m p1sguard run            # the service
python -m p1sguard check          # test printer, camera, models (sends nothing)
python -m p1sguard snapshot [out] # save one camera frame (for choosing a crop)
python -m p1sguard score IMG...   # score saved images with both models
python -m p1sguard test-notify    # send a test notification with a live frame
```

## Tuning

Every frame scoring above `save_frames_*` during a print is saved to `data/frames/`
with both scores in the filename, and the log prints a per-minute summary. After a
few prints:

- **False alarms**: look at what scored high. Raise `printguard_threshold` (PrintGuard's
  default is 0.75) or `printguard_consecutive` (default 3), or lower `obico_sensitivity`
  (1.0 = Obico default). Restricting `crop` to the build plate also helps.
- **Missed failures**: do the reverse.

`systemctl --user restart p1s-guard` after editing `config.toml`.

## Licence and credits

AGPL-3.0 (see `LICENSE`), because both model weights are AGPL-3.0:

- PrintGuard detection model weights, Copyright (C) 2026 Oliver Bravery, used under
  AGPL-3.0-only with attribution as required by its section 7(b): see
  `models/printguard-standard/LICENSE.md`. This project contains no PrintGuard source
  code; the preprocessing is reimplemented from the model's `metadata.json`.
- Obico first-gen failure detection model and post-processing/smoothing logic
  (ported from `ml_api/lib/onnx.py` and `backend/lib/prediction.py`), Copyright the
  Obico / The Spaghetti Detective authors, AGPL-3.0.
