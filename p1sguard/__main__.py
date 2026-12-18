"""p1s-guard: watch a Bambu P1S/P1P/A1/A1 mini camera for print failures and push an alert.

    python -m p1sguard run            # the service
    python -m p1sguard check          # test printer, camera, models (sends nothing)
    python -m p1sguard snapshot [out] # save one camera frame (for choosing a crop)
    python -m p1sguard score IMG...   # score saved images with both models
    python -m p1sguard test-notify    # send a test notification with a live frame
"""

import argparse
import io
import logging
import os
import sys
import threading
import time
from datetime import datetime
from pathlib import Path

from PIL import Image

from . import config as C
from .camera import Camera, grab_frame
from .detectors import ObicoModel, ObicoRule, PrintGuardModel, PrintGuardRule, crop
from .discovery import Discovery
from .notify import Ntfy
from .printer import Printer, read_serial
from . import web
from .web import Shared

log = logging.getLogger("p1sguard")

ACTIVE_STATES = {"PREPARE", "RUNNING", "PAUSE"}  # a print job exists
STATUS_GRACE_S = 90  # how long without printer status before falling back to always-on


def load_models(cfg):
    d = cfg["detection"]
    pg = PrintGuardModel(C.PRINTGUARD_DIR, d["threads"], d["printguard_blur_px"])
    ob = None
    if d["obico_enabled"]:
        if C.OBICO_MODEL.exists():
            ob = ObicoModel(C.OBICO_MODEL, d["threads"])
        else:
            log.error("Obico model missing at %s (run install.sh); continuing with PrintGuard only", C.OBICO_MODEL)
    return pg, ob


def save_frame(jpg: bytes, pg: float, ob: float | None, limit: int):
    hits = C.DATA_DIR / "frames"
    hits.mkdir(parents=True, exist_ok=True)
    name = datetime.now().strftime("%Y%m%d-%H%M%S.%f")[:-3] + f"_pg{pg:.2f}" + ("" if ob is None else f"_ob{ob:.2f}") + ".jpg"
    (hits / name).write_bytes(jpg)
    files = sorted(hits.glob("*.jpg"))
    for old in files[: max(0, len(files) - limit)]:
        old.unlink(missing_ok=True)


def _cached_serial() -> tuple[str, str]:
    """(ip, serial) last read from the printer, or ("", "")."""
    cache = C.DATA_DIR / "serial"
    cached = cache.read_text().split() if cache.is_file() else []
    return (cached[0], cached[1]) if len(cached) == 2 else ("", "")


def printer_serial(ip: str, check_moved=lambda: None) -> str:
    """Serial from the cache (if it is for this IP), else from the printer (waiting while it is off).

    check_moved() is called every few seconds while waiting; it may restart the service.
    """
    cached_ip, cached = _cached_serial()
    if cached_ip == ip:
        return cached
    delay = 15
    while True:
        try:
            serial = read_serial(ip)
            C.DATA_DIR.mkdir(exist_ok=True)
            (C.DATA_DIR / "serial").write_text(f"{ip} {serial}\n")
            return serial
        except OSError as e:
            log.warning("printer %s unreachable (%s); retrying in %d s", ip, e, delay)
            for _ in range(delay // 5):
                check_moved()
                time.sleep(5)
            delay = min(delay * 2, 300)


def setup_mode(cfg, logbuf, config_path, restart):
    """Not configured yet: serve only the web UI so the printer and ntfy can be set up there."""
    w = cfg["web"]
    if not w["enabled"]:
        raise SystemExit(f"{config_path}: set printer.ip, printer.access_code and ntfy.topic")
    log.warning("not configured yet: open the web UI on port %d to set printer.ip, printer.access_code and ntfy.topic", w["port"])
    shared = Shared()
    shared.update(mode="setup needed", config=C.redacted(cfg), setup=True)
    web.start(w["bind"], w["port"], shared, None, logbuf or web.LogBuffer(), C.DATA_DIR / "frames",
              lambda: log.warning("finish setup before sending a test notification"), lambda: None, config_path, restart)
    while True:
        time.sleep(3600)


def run(cfg, logbuf=None, config_path=None, restart=None):
    if not C.configured(cfg):
        return setup_mode(cfg, logbuf, config_path, restart)
    p, d, a, dbg, w = cfg["printer"], cfg["detection"], cfg["alerts"], cfg["debug"], cfg["web"]
    notifier = Ntfy(**cfg["ntfy"])
    pg, ob = load_models(cfg)
    pg_rule = PrintGuardRule(d["printguard_threshold"], d["printguard_consecutive"])
    ob_rule = ObicoRule(d["obico_sensitivity"], C.DATA_DIR / "obico_baseline.json") if ob else None

    camera = Camera(p["ip"], p["access_code"])
    camera.start()

    shared = Shared()
    shared.update(
        mode="connecting",
        printer_ip=p["ip"],
        config=C.redacted(cfg),
        pg_threshold=d["printguard_threshold"],
        pg_needed=d["printguard_consecutive"],
        ob_enabled=ob is not None,
        ob_low=ObicoRule.THRESHOLD_LOW,
        ob_high=ObicoRule.THRESHOLD_HIGH,
        ob_safe_frames=ObicoRule.INIT_SAFE_FRAME_NUM,
    )

    def alert(title, message, jpg=None, **kw):
        sent = notifier.send(title, message, jpg=jpg, **kw)
        shared.add_alert(title, message, sent)

    def send_test():
        alert("p1s-guard test", "Test from the web UI. If you see a camera snapshot, alerts work.", jpg=camera.latest(), priority="default", tags="white_check_mark")

    # Follow the printer when DHCP gives it a new IP: it announces its serial and IP over SSDP.
    discovery = Discovery()
    discovery.start()
    known_serial = p["serial"] or _cached_serial()[1]

    def follow_printer():
        """If our printer is announcing itself at a different IP, switch to it (saves config, restarts)."""
        new_ip = discovery.find(known_serial) if known_serial and config_path and restart else None
        if not new_ip or new_ip == p["ip"]:
            return
        log.warning("printer %s moved from %s to %s; switching to the new IP", known_serial, p["ip"], new_ip)
        C.apply_update(config_path, {"printer": {"ip": new_ip}})
        alert("Printer IP changed", f"Printer moved from {p['ip']} to {new_ip}. p1s-guard switched to the new IP automatically. "
              "A DHCP reservation in your router stops this happening.", priority="low", tags="arrows_counterclockwise")
        restart()

    rearm_requested = threading.Event()
    # Web UI before the serial lookup, which waits for the printer: a wrong IP must stay fixable.
    if w["enabled"]:
        web.start(w["bind"], w["port"], shared, camera, logbuf or web.LogBuffer(), C.DATA_DIR / "frames", send_test, rearm_requested.set, config_path, restart, discovery)

    serial = p["serial"] or printer_serial(p["ip"], follow_printer)
    log.info("printer %s serial %s", p["ip"], serial)
    shared.update(serial=serial)
    printer = Printer(p["ip"], p["access_code"], serial)
    printer.start()

    started = time.monotonic()
    seq = 0
    in_print = False  # inside a print job (by printer status, or fallback mode)
    print_started_at = 0.0
    alerted = camera_alerted = False
    alerted_at = 0.0
    last_obico = 0.0
    fallback = False
    frames_scored = 0
    status_seen_at = time.monotonic()
    window = {"frames": 0, "pg_max": 0.0, "ob_max": 0.0, "since": time.monotonic()}

    def new_print(reason):
        nonlocal in_print, print_started_at, alerted, camera_alerted, frames_scored
        in_print, print_started_at, alerted, camera_alerted, frames_scored = True, time.monotonic(), False, False, 0
        pg_rule.reset()
        if ob_rule:
            ob_rule.reset()
        shared.update(pg=None, ob=None, ob_smoothed=None, print_started=time.time())
        log.info("monitoring started: %s", reason)

    while True:
        now = time.monotonic()
        if rearm_requested.is_set():
            rearm_requested.clear()
            alerted = camera_alerted = False
            pg_rule.reset()  # need a fresh streak; Obico's smoothing is kept (no new warm-up)
            log.info("alerts re-armed from the web UI")
        printer.maybe_pushall()
        st = printer.status()

        # --- work out whether a print is in progress --------------------------------
        if st is not None:
            status_seen_at = now
            if fallback:
                log.info("printer status is back; leaving always-on fallback")
                fallback, in_print = False, False
            if st["gcode_state"] in ACTIVE_STATES and not in_print:
                new_print(f"{st['job'] or 'print'} ({st['gcode_state']})")
            elif st["gcode_state"] not in ACTIVE_STATES and in_print:
                in_print = False
                log.info("monitoring stopped: printer is %s", st["gcode_state"])
                if ob_rule:
                    ob_rule.save()
            # Only score frames while actually laying down plastic: skips homing, bed
            # levelling, the purge line and paused/parked states.
            scoring = in_print and st["gcode_state"] == "RUNNING" and st["layer"] >= 1
        else:
            # Neither status nor camera for a minute: maybe DHCP moved the printer.
            camera_silent = now - (camera.last_frame_at or started)
            if camera_silent > 60 and now - max(status_seen_at, started) > 60:
                follow_printer()
            if not fallback and now - max(status_seen_at, started) > STATUS_GRACE_S:
                log.warning("no printer status for %ds; detecting continuously until it returns", STATUS_GRACE_S)
                fallback = True
                new_print("always-on fallback")
            if fallback and alerted and now - alerted_at > a["fallback_rearm_h"] * 3600:
                new_print("always-on fallback re-armed")
            scoring = fallback

        if fallback:
            mode = "always-on (no printer status)"
        elif scoring:
            mode = "watching"
        elif in_print:
            mode = "waiting for layer 1" if st and st["gcode_state"] != "PAUSE" else "paused"
        elif st is None:
            mode = "connecting"
        else:
            mode = "idle"
        shared.update(
            mode=mode, printer=st, mqtt_connected=printer.connected,
            camera_connected=camera.connected,
            camera_age=None if not camera.last_frame_at else round(now - camera.last_frame_at, 1),
            in_print=in_print, scoring=scoring, alerted=alerted, camera_alerted=camera_alerted,
            frames_scored=frames_scored, ob_frames=ob_rule.frames if ob_rule else 0,
        )

        # --- camera health -----------------------------------------------------------
        # Not in fallback: no status and no camera means the printer is off or unreachable, not a print.
        if in_print and not fallback and not camera_alerted:
            silent = now - max(camera.last_frame_at, print_started_at)
            if silent > a["camera_offline_s"]:
                camera_alerted = True
                alert("Printer camera offline", f"No camera frames for {int(silent // 60)} min during a print. Failure detection is not running.", priority="high", tags="no_entry_sign")

        got = camera.wait_frame(seq, timeout=2)
        if got is None:
            continue
        seq, jpg = got
        if not scoring:
            continue

        # --- score -------------------------------------------------------------------
        try:
            img = crop(Image.open(io.BytesIO(jpg)).convert("RGB"), d["crop"])
        except OSError as e:
            log.debug("undecodable frame: %s", e)
            continue
        pg_score = pg.score(img)
        pg_fire = pg_rule.update(pg_score)
        ob_score, ob_fire = None, False
        if ob and time.monotonic() - last_obico >= d["obico_interval_s"]:
            last_obico = time.monotonic()
            ob_score = ob.score(img)
            ob_fire = ob_rule.update(ob_score)
        frames_scored += 1
        log.debug("pg=%.3f streak=%d ob=%s", pg_score, pg_rule.streak, "-" if ob_score is None else f"{ob_score:.3f}/{ob_rule.adjusted:.3f}")
        shared.add_score(pg_score, ob_rule.adjusted if ob_rule and ob_rule.frames else None)
        shared.update(pg=pg_score, pg_streak=pg_rule.streak, last_scored=time.time(),
                      **({"ob": ob_score, "ob_smoothed": ob_rule.adjusted} if ob_score is not None else {}))

        window["frames"] += 1
        window["pg_max"] = max(window["pg_max"], pg_score)
        window["ob_max"] = max(window["ob_max"], ob_score or 0.0)
        if time.monotonic() - window["since"] >= dbg["log_every_s"]:
            where = f"layer {st['layer']} {st['percent']}%" if st else "fallback"
            log.info("%s: %d frames, PrintGuard max %.2f, Obico max %.2f (smoothed %.2f)", where, window["frames"], window["pg_max"], window["ob_max"], ob_rule.adjusted if ob_rule else 0.0)
            window.update(frames=0, pg_max=0.0, ob_max=0.0, since=time.monotonic())

        if pg_score >= dbg["save_frames_printguard"] or (ob_score is not None and ob_score >= dbg["save_frames_obico"]):
            save_frame(jpg, pg_score, ob_score, dbg["max_saved_frames"])

        # --- alert (once per print) --------------------------------------------------
        if (pg_fire or ob_fire) and not alerted:
            alerted, alerted_at = True, time.monotonic()
            who = []
            if pg_fire:
                who.append(f"PrintGuard {pg_score:.0%} ({pg_rule.streak} frames in a row)")
            if ob_fire:
                who.append(f"Obico {ob_rule.adjusted:.2f} (smoothed)")
            job = f"{st['job'] or 'Print'} at {st['percent']}%, layer {st['layer']}. " if st else ""
            log.warning("FAILURE DETECTED: %s", ", ".join(who))
            alert("Possible print failure", job + "Detected by " + " and ".join(who) + ". No more alerts this print.", jpg=jpg)


def check(cfg):
    p = cfg["printer"]
    ok = True
    try:
        serial = p["serial"] or read_serial(p["ip"])
        print(f"[ok] printer reachable, serial {serial}")
    except Exception as e:  # noqa: BLE001
        print(f"[FAIL] printer TLS on 8883: {e}")
        return 1
    printer = Printer(p["ip"], p["access_code"], serial)
    printer.start()
    t0 = time.monotonic()
    while printer.status() is None and time.monotonic() - t0 < 15:
        time.sleep(0.5)
    st = printer.status()
    print(f"[ok] printer status: {st}" if st else "[FAIL] no MQTT status within 15 s (will run in always-on fallback)")
    ok &= st is not None
    try:
        t0 = time.monotonic()
        jpg = grab_frame(p["ip"], p["access_code"])
        img = Image.open(io.BytesIO(jpg)).convert("RGB")
        print(f"[ok] camera frame {img.size[0]}x{img.size[1]} in {time.monotonic() - t0:.1f}s")
    except Exception as e:  # noqa: BLE001
        print(f"[FAIL] camera: {e}")
        return 1
    pg, ob = load_models(cfg)
    img = crop(img, cfg["detection"]["crop"])
    t0 = time.monotonic()
    s = pg.score(img)
    print(f"[ok] PrintGuard score {s:.3f} ({(time.monotonic() - t0) * 1000:.0f} ms)")
    if ob:
        t0 = time.monotonic()
        s = ob.score(img)
        print(f"[ok] Obico score {s:.3f} ({(time.monotonic() - t0) * 1000:.0f} ms)")
    else:
        ok = False
    print(f"[{'ok' if cfg['ntfy']['topic'] else 'FAIL'}] ntfy topic configured")
    return 0 if ok and cfg["ntfy"]["topic"] else 1


def main(argv=None):
    ap = argparse.ArgumentParser(prog="p1sguard", description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("-c", "--config", type=Path, default=C.ROOT / "config.toml")
    ap.add_argument("-v", "--verbose", action="store_true")
    sub = ap.add_subparsers(dest="cmd")
    sub.add_parser("run")
    sub.add_parser("check")
    snap = sub.add_parser("snapshot")
    snap.add_argument("out", nargs="?", type=Path, default=Path("snapshot.jpg"))
    sc = sub.add_parser("score")
    sc.add_argument("images", nargs="+", type=Path)
    sub.add_parser("test-notify")
    args = ap.parse_args(argv)

    logging.basicConfig(level=logging.DEBUG if args.verbose else logging.INFO, format="%(levelname)s %(name)s: %(message)s")
    logbuf = web.LogBuffer()
    logbuf.setLevel(logging.INFO)
    logging.getLogger().addHandler(logbuf)
    logging.getLogger("PIL").setLevel(logging.WARNING)
    config_path = args.config.resolve()
    cfg = C.load(config_path)
    cmd = args.cmd or "run"
    if cmd in ("check", "snapshot", "test-notify") and not C.configured(cfg):
        raise SystemExit(f"{config_path}: set printer.ip, printer.access_code and ntfy.topic first")

    def restart():
        """Re-exec ourselves so new settings apply (same PID, so systemd doesn't notice)."""
        os.chdir(C.ROOT)
        os.execv(sys.executable, [sys.executable, "-m", "p1sguard", "-c", str(config_path)] + (["-v"] if args.verbose else []) + ["run"])

    if cmd == "run":
        run(cfg, logbuf, config_path, restart)
    elif cmd == "check":
        return check(cfg)
    elif cmd == "snapshot":
        args.out.write_bytes(grab_frame(cfg["printer"]["ip"], cfg["printer"]["access_code"]))
        print(f"saved {args.out}")
    elif cmd == "score":
        pg, ob = load_models(cfg)
        for path in args.images:
            img = crop(Image.open(path).convert("RGB"), cfg["detection"]["crop"])
            print(f"{path}: PrintGuard {pg.score(img):.3f}" + (f"  Obico {ob.score(img):.3f}" if ob else ""))
    elif cmd == "test-notify":
        jpg = grab_frame(cfg["printer"]["ip"], cfg["printer"]["access_code"])
        sent = Ntfy(**cfg["ntfy"]).send("p1s-guard test", "If you can see this with a camera snapshot, alerts work.", jpg=jpg, priority="default", tags="white_check_mark")
        return 0 if sent else 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
