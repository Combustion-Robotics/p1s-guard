# p1s-guard

Watches a Bambu Lab P1S, P1P, A1 or A1 mini camera from a Raspberry Pi 5, runs two local
print-failure models on every frame, and sends one push notification (with the
snapshot) to your phone through [ntfy](https://ntfy.sh) when a print looks failed.
A small page at `http://<pi>:8080/` shows the live camera, printer and detector status,
score history, alerts sent, saved high-scoring frames and the log, and lets you change
every setting. No printer control, no cloud inference.

The A1 and A1 mini use the same camera stream and MQTT status as the P1 series, so they
work the same way. The detection settings below were tuned on a P1S only; the A1's
open-frame view is different, so watch the saved frames and retune for your printer.
X1 printers are not supported (their camera is RTSP).

## How it works

- **Camera**: the printer's LAN stream (TLS, port 6000, LAN access code), ~0.8 fps at 1280x720 on a P1S.
- **Printer IP changes**: if the printer goes silent for a minute and announces its serial
  (SSDP, UDP 2021) from a new IP, p1s-guard saves the new IP, restarts on it and sends a
  low-priority notification. A DHCP reservation in your router is still the better fix.
- **Printer state**: read-only local MQTT (port 8883). This works in normal cloud mode;
  the firmware only blocks *commands*. Frames are scored only while the printer is
  `RUNNING` on layer 1 or higher, so homing, bed levelling and the purge line are skipped.
  If status is unavailable for 90 s it falls back to scoring continuously.
- **Detectors** (either one can trigger the alert):
  - [PrintGuard](https://github.com/oliverbravery/PrintGuard) *Standard* (ConvNeXt-Atto
    classifier, 13 MB, ~120 ms/frame on a Pi 5). The frame is blurred slightly
    (`printguard_blur_px`), then scored as two overlapping 720x720 squares; the alert
    fires after `printguard_consecutive` frames in a row reach `printguard_threshold`.
  - [Obico](https://github.com/TheSpaghettiDetective/obico-server) first-gen detector
    (YOLOv2, 193 MB, ~0.5 s/frame on a Pi 5) every `obico_interval_s`, with Obico's own
    smoothing (EWM plus a long-term per-camera baseline kept in `data/obico_baseline.json`).
    **Off by default**: on the P1S chamber camera it scored 0.00 on every frame of a real
    print, including an obvious filament tangle. Its training views (front-facing webcams)
    don't match this wide-angle close-up.

### Why the blur

On a P1S the bed sits right under the camera early in a print and fills most of the
frame. PrintGuard reads the sparkle of a textured/glitter PEI plate as failure: on a
clean print it scored up to 0.93 per frame (and alerted at the old 0.6 threshold),
while a real tangle scored 0.99. Blur (at 720p) suppresses the sparkle, but it also
hides small failures: at 3.5 px a filament coil dropped on the bed fell from 0.96 to
0.75 and never alerted. At 2.5 px with threshold 0.85 and 2 frames in a row, replaying
474 clean frames gave no alerts while both staged failures (a large tangle and a
small coil) alerted. Measured on one print and a few staged failures, so treat it as
a starting point.
- **Alerts**: at most one failure alert per print, plus one alert if the camera goes
  silent for 5 minutes during a print.

No open model is good at this. On PrintGuard's benchmark the best models catch about
half of failed prints: spaghetti and detachments well, first-layer problems poorly,
blobs not at all. Tune the thresholds on your own footage (below).

## Install (Raspberry Pi OS 64-bit)

```bash
git clone <this repo> ~/p1s-guard && cd ~/p1s-guard
./install.sh                 # creates config.toml with a random ntfy topic, starts the service
```

![First-run setup: pick a printer found on the network, enter its access code and an ntfy topic](docs/setup.png)

Open `http://<pi-ip>:8080/`. Until the printer is set up the service runs in setup mode
(web UI only). Under **Settings**, click your printer in "Printers on this network" (or type
its IP), enter the access code (printer screen: Settings > WLAN/Network > Access Code) and
press **Save and restart**. On your phone, install the ntfy app and subscribe to the
`ntfy.topic` shown in Settings (server `ntfy.sh`), then press "Send test notification".

```bash
journalctl --user-unit p1s-guard -f        # live log
```

## Web UI

`http://<pi-ip>:8080/`: live camera, printer/connection status, both models' latest
scores and history, alerts sent, the saved high-scoring frames, the log, a "send test
notification" button, a "Re-arm alerts" button that appears after an alert so the same
print can alert again, and **Settings**: every setting in `config.toml`, a list of Bambu
printers found on the network (they announce themselves on UDP 2021), and a save button
that rewrites `config.toml` and restarts the service. The access code and ntfy token are
never shown; leave them blank to keep the current ones.

![Settings: printer and notifications up top, detection, alerts, web page and debug under Advanced](docs/settings.png)

**LAN only.** There is no login and no HTTPS: anyone who can reach the page can watch the
camera and change every setting, including the access code. Keep it on your home network,
or reach it from outside over a VPN such as WireGuard or Tailscale (you can set `web.bind`
to the Pi's VPN address). Never port-forward it. Set `[web] enabled = false` to turn it off.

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

- **False alarms**: look at what scored high. Raise `printguard_threshold` or
  `printguard_consecutive` first; more `printguard_blur_px` also helps but hides small
  failures (a coil was missed at 3.5).
- **Missed failures**: lower `printguard_threshold`, or reduce the blur.
- `python -m p1sguard score data/frames/*.jpg` re-scores saved frames with the current
  config, so you can try settings against past prints before restarting.

Change settings in the web UI, or edit `config.toml` and run `systemctl --user restart p1s-guard`.

## Licence and credits

AGPL-3.0 (see `LICENSE`), because both model weights are AGPL-3.0:

- PrintGuard detection model weights, Copyright (C) 2026 Oliver Bravery, used under
  AGPL-3.0-only with attribution as required by its section 7(b): see
  `models/printguard-standard/LICENSE.md`. This project contains no PrintGuard source
  code; the preprocessing is reimplemented from the model's `metadata.json`.
- Obico first-gen failure detection model and post-processing/smoothing logic
  (ported from `ml_api/lib/onnx.py` and `backend/lib/prediction.py`), Copyright the
  Obico / The Spaghetti Detective authors, AGPL-3.0.
