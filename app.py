#!/usr/bin/env python3
"""Ramelis - a DIY digital photo frame for a Raspberry Pi.

One process, two threads:
  * main thread: pygame slideshow (on the Pi straight to the screen via DRM/KMS),
  * background thread: Flask web control page on port 8080.
Everything the two threads share lives in `State` and is guarded by its lock.
"""

import argparse
import bisect
import datetime
import json
import logging
import mmap
import os
import random
import re
import shutil
import signal
import socket
import struct
import subprocess
import sys
import tempfile
import threading
import time
import uuid

os.environ.setdefault("PYGAME_HIDE_SUPPORT_PROMPT", "1")

import pygame  # noqa: E402
from flask import Flask, Response, abort, jsonify, request, send_from_directory  # noqa: E402
from PIL import Image, ImageEnhance, ImageFilter, ImageOps  # noqa: E402
from werkzeug.exceptions import HTTPException  # noqa: E402
from werkzeug.serving import make_server  # noqa: E402

SCREEN_W, SCREEN_H = 1024, 600
THUMB_SIZE = 240
PHOTO_QUALITY = 88
THUMB_QUALITY = 80
INTERVALS = (10, 30, 60, 300, 900, 3600)  # seconds
DEFAULT_SETTINGS = {
    "interval": 30, "screen_on": True, "shuffle": False,
    # Night mode: screen off from night_from to night_to (local time, may wrap past midnight).
    "night_off": False, "night_from": "22:00", "night_to": "06:00",
    # How "off" is done: "black" screen, or "usb" = cut power to the Pi's USB ports.
    "power_off": "black",
}
POWER_MODES = ("black", "usb")
TIME_RE = re.compile(r"([01]\d|2[0-3]):[0-5]\d")
DEFAULT_PORT = 8080
FADE_SECONDS = 1.0
FADE_FPS = 30
IDLE_WAIT = 0.25  # seconds; how often the idle display loop looks at events
IP_RECHECK_SECONDS = 30

BASE_DIR = os.path.dirname(os.path.abspath(__file__))
# We generate every name ourselves: <ms timestamp>_<random hex>.jpg, so sorting
# by name is sorting by upload time. Anything else is rejected (no path traversal).
NAME_RE = re.compile(r"\d{13}_[0-9a-f]{8}\.jpg")

log = logging.getLogger("ramelis")


# --- Image processing ---------------------------------------------------------

class NotAnImage(ValueError):
    """The uploaded file could not be decoded as an image."""


def is_valid_name(name):
    return isinstance(name, str) and NAME_RE.fullmatch(name) is not None


def new_photo_name():
    return "%013d_%s.jpg" % (int(time.time() * 1000), uuid.uuid4().hex[:8])


def fit_size(w, h, box_w, box_h):
    """Largest size with the w:h aspect ratio that fits into box_w x box_h."""
    scale = min(box_w / w, box_h / h)
    return max(1, round(w * scale)), max(1, round(h * scale))


def load_oriented(src):
    """Open an image (path or file object), apply its EXIF orientation, return RGB.

    Raises NotAnImage if Pillow cannot decode it."""
    try:
        img = Image.open(src)
        # JPEG only (a no-op for other formats): let libjpeg decode at 1/2, 1/4
        # or 1/8 scale. Much faster and far less memory for 12+ MP phone photos.
        # The result is still at least this big on both sides, so it is enough
        # whichever way the photo is rotated afterwards.
        side = max(SCREEN_W, SCREEN_H)
        img.draft("RGB", (side, side))
        img.load()
    except Exception as exc:  # Pillow raises many different exception types
        raise NotAnImage(str(exc)) from exc
    try:
        img = ImageOps.exif_transpose(img)
    except Exception as exc:
        log.warning("Ignoring broken EXIF orientation: %s", exc)
    if img.mode != "RGB":
        img = img.convert("RGB")
    return img


def compose_frame(img, width=SCREEN_W, height=SCREEN_H):
    """Fit img into width x height without cropping and fill the empty space
    with a blurred, darkened copy of the same photo (like phones do).

    Returns (frame, fitted): the full screen image and the fitted photo alone."""
    fw, fh = fit_size(img.width, img.height, width, height)
    fitted = img.resize((fw, fh), Image.Resampling.LANCZOS, reducing_gap=2.0)
    if (fw, fh) == (width, height):
        return fitted, fitted
    # Blur a tiny copy (1/8 of the screen) and scale it up: blurring at full
    # size takes seconds on a Pi 3, this takes milliseconds and looks the same.
    small = ImageOps.fit(fitted, (max(1, width // 8), max(1, height // 8)),
                         Image.Resampling.BILINEAR)
    small = small.filter(ImageFilter.GaussianBlur(radius=5))
    small = ImageEnhance.Brightness(small).enhance(0.45)
    frame = small.resize((width, height), Image.Resampling.BICUBIC)
    frame.paste(fitted, ((width - fw) // 2, (height - fh) // 2))
    return frame, fitted


def make_thumbnail(img):
    return ImageOps.fit(img, (THUMB_SIZE, THUMB_SIZE), Image.Resampling.LANCZOS)


def save_jpeg(img, path, quality):
    """Write atomically, so a half-written file is never shown or served."""
    tmp = path + ".tmp"
    with open(tmp, "wb") as f:
        img.save(f, "JPEG", quality=quality, optimize=True)
        f.flush()
        os.fsync(f.fileno())
    os.replace(tmp, path)


def process_upload(src, photos_dir, thumbs_dir):
    """Turn an uploaded image into a screen-sized JPEG plus a square thumbnail.

    Returns the new file name. Raises NotAnImage for anything that is not an image."""
    img = load_oriented(src)
    frame, fitted = compose_frame(img)
    del img
    name = new_photo_name()
    # Thumbnail first: once the photo exists it shows up in the list.
    save_jpeg(make_thumbnail(fitted), os.path.join(thumbs_dir, name), THUMB_QUALITY)
    save_jpeg(frame, os.path.join(photos_dir, name), PHOTO_QUALITY)
    return name


# --- Shared state ---------------------------------------------------------------

def validate_settings(patch):
    """Check a (partial) settings dict. Returns a clean copy or raises ValueError."""
    if not isinstance(patch, dict):
        raise ValueError("settings must be an object")
    clean = {}
    for key, value in patch.items():
        if key == "interval":
            if type(value) is not int or value not in INTERVALS:
                raise ValueError("interval must be one of %s" % (INTERVALS,))
        elif key in ("screen_on", "shuffle", "night_off"):
            if type(value) is not bool:
                raise ValueError("%s must be true or false" % key)
        elif key in ("night_from", "night_to"):
            if not isinstance(value, str) or not TIME_RE.fullmatch(value):
                raise ValueError("%s must be a time like 22:00" % key)
        elif key == "power_off":
            if value not in POWER_MODES:
                raise ValueError("power_off must be one of %s" % (POWER_MODES,))
        else:
            raise ValueError("unknown setting: %s" % key)
        clean[key] = value
    return clean


def minutes(hhmm):
    hours, mins = hhmm.split(":")
    return int(hours) * 60 + int(mins)


def in_window(t, start, end):
    """Is minute-of-day t in [start, end)? The window may wrap past midnight."""
    if start == end:
        return False
    if start < end:
        return start <= t < end
    return t >= start or t < end


def _remove_quietly(path):
    try:
        os.remove(path)
    except FileNotFoundError:
        pass
    except OSError as exc:
        log.warning("Cannot remove %s: %s", path, exc)


class State:
    """Everything the web thread and the display thread share.

    The display thread only reads it through take_commands() and reports back
    with set_current(); the web thread changes it through the other methods."""

    def __init__(self, data_dir, clock=datetime.datetime.now):
        self.clock = clock  # local time, for night mode
        self.data_dir = os.path.abspath(data_dir)
        self.photos_dir = os.path.join(self.data_dir, "photos")
        self.thumbs_dir = os.path.join(self.data_dir, "thumbs")
        self.tmp_dir = os.path.join(self.data_dir, "tmp")
        self.settings_path = os.path.join(self.data_dir, "settings.json")
        for d in (self.photos_dir, self.thumbs_dir, self.tmp_dir):
            os.makedirs(d, exist_ok=True)

        self.lock = threading.Lock()
        self.wake = threading.Event()  # set to wake the display loop early
        self.settings = self._load_settings()
        self.photos = sorted(n for n in os.listdir(self.photos_dir) if is_valid_name(n))
        self.current = None  # name of the photo on screen
        self._next = False
        self._show = None
        # Screen switched on by hand during the night: stays on until the night ends.
        self._night_wake = False
        self.usb_power_available = False  # set by main() when uhubctl is installed

    def _load_settings(self):
        settings = dict(DEFAULT_SETTINGS)
        try:
            with open(self.settings_path, encoding="utf-8") as f:
                stored = json.load(f)
        except FileNotFoundError:
            return settings
        except (OSError, ValueError) as exc:
            log.warning("Cannot read %s (%s), using defaults", self.settings_path, exc)
            return settings
        if not isinstance(stored, dict):
            return settings
        for key, value in stored.items():
            try:
                settings.update(validate_settings({key: value}))
            except ValueError:
                log.warning("Ignoring bad setting %s=%r", key, value)
        return settings

    def _save_settings(self):  # caller holds the lock
        tmp = self.settings_path + ".tmp"
        with open(tmp, "w", encoding="utf-8") as f:
            json.dump(self.settings, f, indent=2)
            f.flush()
            os.fsync(f.fileno())
        os.replace(tmp, self.settings_path)

    def _status(self):  # caller holds the lock
        """Whether the screen should be on right now, with night mode applied.

        Night mode acts on its own and does not change settings["screen_on"],
        so a manual "off" in the daytime still survives a reboot."""
        s = self.settings
        now = self.clock()
        night = s["night_off"] and in_window(now.hour * 60 + now.minute,
                                             minutes(s["night_from"]), minutes(s["night_to"]))
        if not night:
            self._night_wake = False
        return {"screen_on": s["screen_on"] and (not night or self._night_wake),
                "night": night, "time": now.strftime("%H:%M")}

    def snapshot(self):
        with self.lock:
            return {"settings": dict(self.settings), "photos": list(self.photos),
                    "current": self.current, "status": self._status()}

    def update_settings(self, patch):
        clean = validate_settings(patch)
        with self.lock:
            merged = dict(self.settings, **clean)
            if merged["night_from"] == merged["night_to"]:
                raise ValueError("night_from and night_to must differ")
            screen = clean.pop("screen_on", None)
            self.settings.update(clean)
            if screen is not None:
                if self._status()["night"]:
                    # At night the button only wakes the screen until morning.
                    self._night_wake = screen
                    if screen:
                        self.settings["screen_on"] = True
                else:
                    self.settings["screen_on"] = screen
            self._save_settings()
            result = {"settings": dict(self.settings), "status": self._status()}
        self.wake.set()
        return result

    def add_photo(self, name, show=True):
        with self.lock:
            if name not in self.photos:
                bisect.insort(self.photos, name)
            if show:
                self._show = name
        self.wake.set()

    def delete_photo(self, name):
        with self.lock:
            if name not in self.photos:
                return False
            self.photos.remove(name)
            if self._show == name:
                self._show = None
        _remove_quietly(os.path.join(self.photos_dir, name))
        _remove_quietly(os.path.join(self.thumbs_dir, name))
        self.wake.set()
        return True

    def request_next(self):
        with self.lock:
            self._next = True
        self.wake.set()

    def request_show(self, name):
        with self.lock:
            if name not in self.photos:
                return False
            self._show = name
        self.wake.set()
        return True

    def take_commands(self):
        """For the display loop: settings and photos now, plus pending commands (cleared)."""
        with self.lock:
            cmd = {"settings": dict(self.settings), "photos": list(self.photos),
                   "screen_on": self._status()["screen_on"],
                   "next": self._next, "show": self._show}
            self._next = False
            self._show = None
        return cmd

    def set_current(self, name):
        with self.lock:
            self.current = name


def repair_data(state):
    """Clean up after a crash or power cut: drop half-written files and orphaned
    thumbnails, recreate missing thumbnails."""
    for d in (state.photos_dir, state.thumbs_dir):
        for n in os.listdir(d):
            if n.endswith(".tmp"):
                _remove_quietly(os.path.join(d, n))
    for n in os.listdir(state.tmp_dir):
        _remove_quietly(os.path.join(state.tmp_dir, n))
    photos = set(state.snapshot()["photos"])
    for n in os.listdir(state.thumbs_dir):
        if is_valid_name(n) and n not in photos:
            _remove_quietly(os.path.join(state.thumbs_dir, n))
    for n in sorted(photos):
        thumb = os.path.join(state.thumbs_dir, n)
        if os.path.exists(thumb):
            continue
        try:
            with Image.open(os.path.join(state.photos_dir, n)) as img:
                save_jpeg(make_thumbnail(img.convert("RGB")), thumb, THUMB_QUALITY)
            log.info("Recreated thumbnail %s", n)
        except Exception as exc:
            log.warning("Cannot recreate thumbnail %s: %s", n, exc)


class Playlist:
    """Decides which photo comes next."""

    def __init__(self, rng=None):
        self.rng = rng or random.Random()
        self._bag = []  # shuffle mode: photos not shown yet in this round

    def next(self, photos, current, shuffle):
        """photos: sorted names. current: name on screen now (may be gone already)."""
        if not photos:
            return None
        if len(photos) == 1:
            return photos[0]
        if shuffle:
            # Every photo once per round, in random order, never the same twice in a row.
            alive = set(photos)
            self._bag = [p for p in self._bag if p in alive]
            while True:
                if not self._bag:
                    self._bag = [p for p in photos if p != current]
                    self.rng.shuffle(self._bag)
                candidate = self._bag.pop()
                if candidate != current:
                    return candidate
        # In upload order, wrapping around. bisect also works if current was deleted.
        i = bisect.bisect_right(photos, current) if current else 0
        return photos[i % len(photos)]


# --- Web control page (background thread) -----------------------------------------

MAX_UPLOAD_BYTES = 200 * 1024 * 1024  # per request; the page sends one photo per request

ERROR_MESSAGES = {
    400: "Neteisinga užklausa.",
    404: "Nerasta.",
    405: "Neleistinas veiksmas.",
    413: "Failas per didelis.",
}


def create_app(state):
    app = Flask(__name__)
    app.config["MAX_CONTENT_LENGTH"] = MAX_UPLOAD_BYTES
    # One image at a time: decoding a big photo takes ~100 MB of RAM on the Pi.
    process_lock = threading.Lock()

    @app.errorhandler(HTTPException)
    def http_error(exc):
        return jsonify(error=ERROR_MESSAGES.get(exc.code, exc.name)), exc.code

    @app.errorhandler(Exception)
    def server_error(exc):
        log.exception("Request failed")
        return jsonify(error="Serverio klaida: %s" % exc), 500

    @app.get("/")
    def index():
        return Response(INDEX_HTML, mimetype="text/html")

    @app.get("/api/state")
    def api_state():
        snap = state.snapshot()
        return jsonify(photos=snap["photos"][::-1],  # newest first
                       current=snap["current"], settings=snap["settings"],
                       status=snap["status"], intervals=list(INTERVALS),
                       usb_power_available=state.usb_power_available)

    @app.post("/api/upload")
    def api_upload():
        files = [f for f in request.files.getlist("photos") if f.filename]
        if not files:
            return jsonify(error="Nepasirinktas joks failas.", saved=[], errors=[]), 400
        saved, errors = [], []
        for f in files:
            try:
                with process_lock:
                    name = process_upload(f.stream, state.photos_dir, state.thumbs_dir)
            except NotAnImage:
                log.info("Rejected %r: not an image", f.filename)
                errors.append("%s: tai ne nuotrauka arba failas sugadintas" % f.filename)
                continue
            finally:
                f.close()
            state.add_photo(name, show=True)  # newest upload goes on screen at once
            saved.append(name)
            log.info("Uploaded %r as %s", f.filename, name)
        if not saved:
            return jsonify(error="; ".join(errors), saved=saved, errors=errors), 415
        return jsonify(saved=saved, errors=errors)

    @app.delete("/api/photos/<name>")
    def api_delete(name):
        if not is_valid_name(name) or not state.delete_photo(name):
            abort(404)
        log.info("Deleted %s", name)
        return jsonify(ok=True)

    @app.post("/api/photos/<name>/show")
    def api_show(name):
        if not is_valid_name(name) or not state.request_show(name):
            abort(404)
        return jsonify(ok=True)

    @app.post("/api/next")
    def api_next():
        state.request_next()
        return jsonify(ok=True)

    @app.post("/api/settings")
    def api_settings():
        try:
            result = state.update_settings(request.get_json(silent=True))
        except ValueError as exc:
            return jsonify(error=str(exc)), 400
        return jsonify(result)

    @app.get("/thumbs/<name>")
    def thumb(name):
        if not is_valid_name(name):
            abort(404)
        # Names are unique and never reused, so the browser may cache forever.
        return send_from_directory(state.thumbs_dir, name, max_age=365 * 24 * 3600)

    return app


INDEX_HTML = """<!doctype html>
<html lang="lt">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<meta name="theme-color" content="#121212">
<title>Ramelis</title>
<style>
  :root { color-scheme: dark; --bg: #121212; --card: #1e1e1e; --line: #333; --fg: #eee;
          --muted: #999; --accent: #4f8cff; --danger: #ff6b61; }
  * { box-sizing: border-box; }
  body { margin: 0; background: var(--bg); color: var(--fg);
         font: 16px/1.4 system-ui, -apple-system, "Segoe UI", Roboto, sans-serif; }
  header { max-width: 720px; margin: 0 auto; padding: 16px 16px 8px;
           display: flex; justify-content: space-between; align-items: baseline; }
  h1 { margin: 0; font-size: 1.5rem; }
  h2 { margin: 0 0 12px; font-size: 1.05rem; color: var(--muted); font-weight: 500; }
  main { max-width: 720px; margin: 0 auto; padding: 0 12px 40px; }
  section { background: var(--card); border-radius: 14px; padding: 14px; margin-bottom: 12px; }
  button, select, input[type=time] { font: inherit; color: var(--fg); background: #2a2a2a; border: 1px solid var(--line);
                   border-radius: 10px; padding: 10px 14px; min-height: 48px; cursor: pointer; }
  button:disabled { opacity: .5; }
  .primary { background: var(--accent); border-color: var(--accent); color: #fff; font-weight: 600; }
  .off { color: var(--danger); }
  .wide { width: 100%; }
  .row { display: flex; gap: 10px; flex-wrap: wrap; align-items: center; }
  .row > * { flex: 1 1 150px; }
  .row + .row { margin-top: 10px; }
  .row + label { margin-top: 8px; }
  label { display: flex; align-items: center; gap: 10px; min-height: 48px; }
  label select, label input[type=time] { flex: 1; min-width: 0; }
  input[type=checkbox] { width: 24px; height: 24px; accent-color: var(--accent); }
  .muted { color: var(--muted); font-size: .9rem; }
  #msg { margin: 10px 2px 0; }
  #msg:empty { display: none; }
  #msg.error { color: var(--danger); }
  .grid { display: grid; grid-template-columns: repeat(auto-fill, minmax(104px, 1fr)); gap: 8px; }
  .tile { position: relative; aspect-ratio: 1; border-radius: 10px; overflow: hidden; background: #000; }
  .tile img { width: 100%; height: 100%; object-fit: cover; display: block; cursor: pointer; }
  .tile.current { outline: 3px solid var(--accent); outline-offset: -3px; }
  .tile .del { position: absolute; top: 4px; right: 4px; width: 36px; height: 36px; min-height: 0;
               padding: 0; border: 0; border-radius: 50%; background: rgba(0,0,0,.6); font-size: 18px; }
  .empty { grid-column: 1 / -1; text-align: center; color: var(--muted); padding: 24px 0; }
</style>
</head>
<body>
<header><h1>Ramelis</h1><span id="count" class="muted"></span></header>
<main>
  <section>
    <input id="file" type="file" accept="image/*" multiple hidden>
    <button id="upload" class="primary wide">Įkelti nuotraukas</button>
    <div id="msg" class="muted"></div>
  </section>

  <section>
    <div class="row">
      <button id="next">Kita nuotrauka &#9654;</button>
      <button id="screen">Ekranas</button>
    </div>
    <div class="row">
      <label>Keisti kas <select id="interval"></select></label>
      <label><input id="shuffle" type="checkbox"> Maišyti</label>
    </div>
  </section>

  <section>
    <h2>Naktinis režimas</h2>
    <label><input id="night" type="checkbox"> Išjungti ekraną naktį</label>
    <div class="row">
      <label>nuo <input id="night-from" type="time" required></label>
      <label>iki <input id="night-to" type="time" required></label>
    </div>
    <label>Išjungimo būdas <select id="power">
      <option value="black">Juodas ekranas</option>
      <option value="usb">Atjungti USB maitinimą</option>
    </select></label>
    <p id="power-note" class="muted"></p>
  </section>

  <section>
    <h2>Nuotraukos</h2>
    <div id="grid" class="grid"></div>
    <p class="muted">Paspauskite nuotrauką, kad ji iškart būtų parodyta ekrane.</p>
  </section>
</main>

<script>
const $ = (id) => document.getElementById(id);
const LABELS = {10: "10 s", 30: "30 s", 60: "1 min", 300: "5 min", 900: "15 min", 3600: "1 val."};
let state = null;
let gridKey = null;
let offline = false;  // last refresh failed: clear the message once it works again

function say(text, isError) {
  $("msg").textContent = text;
  $("msg").className = isError ? "error" : "muted";
}

async function api(method, url, body) {
  const opts = {method, headers: {}};
  if (body !== undefined) {
    opts.headers["Content-Type"] = "application/json";
    opts.body = JSON.stringify(body);
  }
  const res = await fetch(url, opts);
  const data = await res.json().catch(() => ({}));
  if (!res.ok) throw new Error(data.error || ("Klaida " + res.status));
  return data;
}

function renderSettings() {
  const s = state.settings;
  const sel = $("interval");
  if (!sel.options.length) {
    for (const sec of state.intervals) sel.add(new Option(LABELS[sec] || sec + " s", sec));
  }
  sel.value = String(s.interval);
  $("shuffle").checked = s.shuffle;
  const st = state.status;
  $("screen").textContent = st.screen_on ? "Ekranas: įjungtas"
    : (st.night ? "Ekranas: išjungtas (naktis)" : "Ekranas: išjungtas");
  $("screen").classList.toggle("off", !st.screen_on);

  $("night").checked = s.night_off;
  // Do not overwrite a time field while the user is editing it.
  if (document.activeElement !== $("night-from")) $("night-from").value = s.night_from;
  if (document.activeElement !== $("night-to")) $("night-to").value = s.night_to;
  $("power").value = s.power_off;
  $("power").options[1].disabled = !state.usb_power_available && s.power_off !== "usb";
  let note = "Rėmelio laikas dabar: " + st.time + ".";
  if (!state.usb_power_available) {
    note += " USB maitinimo valdymas nepasiekiamas (reikia uhubctl, žr. README).";
  } else if (s.power_off === "usb") {
    note += " Išjungiami visi Pi USB lizdai: apšvietimas užges, jei ekranas maitinamas iš Pi USB.";
  }
  $("power-note").textContent = note;
}

function renderGrid() {
  const key = state.photos.join(",");
  const grid = $("grid");
  if (key !== gridKey) {  // rebuild only when the photo list changed
    gridKey = key;
    grid.replaceChildren();
    if (!state.photos.length) {
      const p = document.createElement("p");
      p.className = "empty";
      p.textContent = "Nuotraukų dar nėra. Įkelkite pirmąją!";
      grid.append(p);
    }
    for (const name of state.photos) {
      const tile = document.createElement("div");
      tile.className = "tile";
      tile.dataset.name = name;
      const img = document.createElement("img");
      img.src = "/thumbs/" + name;
      img.loading = "lazy";
      img.alt = "";
      img.onclick = () => showPhoto(name);
      const del = document.createElement("button");
      del.className = "del";
      del.textContent = "\\u2715";
      del.title = "Ištrinti";
      del.setAttribute("aria-label", "Ištrinti");
      del.onclick = () => deletePhoto(name);
      tile.append(img, del);
      grid.append(tile);
    }
  }
  for (const tile of grid.querySelectorAll(".tile")) {
    tile.classList.toggle("current", tile.dataset.name === state.current);
  }
  $("count").textContent = state.photos.length ? state.photos.length + " nuotr." : "";
}

async function refresh() {
  try {
    state = await api("GET", "/api/state");
    renderSettings();
    renderGrid();
    if (offline) { offline = false; say(""); }
  } catch (e) {
    offline = true;
    say("Nepavyko pasiekti rėmelio (" + e.message + "). Bandoma iš naujo…", true);
  }
}

async function saveSettings(patch) {
  try {
    const data = await api("POST", "/api/settings", patch);
    state.settings = data.settings;
    state.status = data.status;
  } catch (e) {
    say(e.message, true);
  }
  renderSettings();
}

async function showPhoto(name) {
  try { await api("POST", "/api/photos/" + name + "/show"); setTimeout(refresh, 1500); }
  catch (e) { say(e.message, true); }
}

async function deletePhoto(name) {
  if (!confirm("Ištrinti šią nuotrauką?")) return;
  try { await api("DELETE", "/api/photos/" + name); say("Nuotrauka ištrinta."); }
  catch (e) { say(e.message, true); }
  refresh();
}

$("upload").onclick = () => $("file").click();

$("file").onchange = async (event) => {
  const files = [...event.target.files];
  event.target.value = "";
  if (!files.length) return;
  $("upload").disabled = true;
  let ok = 0;
  const errors = [];
  // One photo per request: less memory on the Pi, and each shows up as soon as it is done.
  for (let i = 0; i < files.length; i++) {
    say("Įkeliama " + (i + 1) + " iš " + files.length + "…");
    const form = new FormData();
    form.append("photos", files[i], files[i].name);
    try {
      const res = await fetch("/api/upload", {method: "POST", body: form});
      const data = await res.json().catch(() => ({}));
      ok += (data.saved || []).length;
      if (data.errors && data.errors.length) errors.push(...data.errors);
      else if (!res.ok) errors.push(files[i].name + ": " + (data.error || "klaida " + res.status));
    } catch (e) {
      errors.push(files[i].name + ": ryšio klaida");
    }
    await refresh();
  }
  $("upload").disabled = false;
  say("Įkelta: " + ok + (errors.length ? ". Nepavyko: " + errors.join("; ") : "."), errors.length > 0);
};

$("next").onclick = async () => {
  try { await api("POST", "/api/next"); setTimeout(refresh, 1500); }
  catch (e) { say(e.message, true); }
};
$("screen").onclick = () => saveSettings({screen_on: !state.status.screen_on});
$("night").onchange = (e) => saveSettings({night_off: e.target.checked});
for (const id of ["night-from", "night-to"]) {
  $(id).onchange = (e) => {
    const value = e.target.value.slice(0, 5);  // "HH:MM" (some browsers add seconds)
    if (value) saveSettings({[id === "night-from" ? "night_from" : "night_to"]: value});
  };
}
$("power").onchange = (e) => saveSettings({power_off: e.target.value});
$("interval").onchange = (e) => saveSettings({interval: Number(e.target.value)});
$("shuffle").onchange = (e) => saveSettings({shuffle: e.target.checked});

refresh();
setInterval(() => { if (!document.hidden) refresh(); }, 5000);
</script>
</body>
</html>
"""


# --- Slideshow (main thread) ------------------------------------------------------

def get_ip():
    """IP of the interface with the default route. Sends no packets."""
    s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    try:
        s.connect(("192.0.2.1", 80))  # TEST-NET address; connect() on UDP sends nothing
        return s.getsockname()[0]
    except OSError:
        return None
    finally:
        s.close()


def web_address(port):
    host = get_ip() or socket.gethostname() + ".local"
    return "http://%s:%d" % (host, port)


# Linux framebuffer ioctls (linux/fb.h)
FBIOGET_VSCREENINFO = 0x4600
FBIOGET_FSCREENINFO = 0x4602


class Framebuffer:
    """Default output on the Pi: copy finished frames straight into the Linux
    framebuffer (/dev/fb0). Needs no GPU, EGL or Mesa, only the `video` group."""

    def __init__(self, buf, size, bpp, masks, stride, offset=0):
        self.buf = buf            # writable buffer: the mmap'ed framebuffer memory
        self.size = size          # visible (width, height)
        self.stride = stride      # bytes per framebuffer line
        self.offset = offset      # byte offset of the visible area (panning)
        self.row_bytes = size[0] * (bpp // 8)
        # Frames are blitted into this surface, which has the framebuffer's own
        # pixel format (often RGB565), so SDL does the colour conversion in C.
        self.surface = pygame.Surface(size, 0, bpp, masks)

    @classmethod
    def open(cls, path="/dev/fb0"):
        import fcntl  # Linux only
        fd = os.open(path, os.O_RDWR)
        try:
            var = bytearray(160)  # struct fb_var_screeninfo
            fcntl.ioctl(fd, FBIOGET_VSCREENINFO, var, True)
            xres, yres, _, _, xoff, yoff, bpp, _ = struct.unpack_from("8I", var, 0)
            fields = struct.unpack_from("12I", var, 32)  # red, green, blue, transp bitfields
            fix = bytearray(128)  # struct fb_fix_screeninfo (native layout)
            fcntl.ioctl(fd, FBIOGET_FSCREENINFO, fix, True)
            fixed = struct.unpack_from("@16sLIIIIHHHI", fix, 0)
            smem_len, line_length = fixed[2], fixed[-1]
            if bpp not in (16, 24, 32):
                raise RuntimeError("%s: unsupported %d bits per pixel" % (path, bpp))
            masks = tuple(((1 << fields[i * 3 + 1]) - 1) << fields[i * 3] for i in range(3)) + (0,)
            buf = mmap.mmap(fd, smem_len, mmap.MAP_SHARED, mmap.PROT_READ | mmap.PROT_WRITE)
        finally:
            os.close(fd)  # the mapping stays valid
        log.info("Framebuffer %s: %dx%d, %d bpp, stride %d", path, xres, yres, bpp, line_length)
        return cls(buf, (xres, yres), bpp, masks, line_length,
                   yoff * line_length + xoff * (bpp // 8))

    def show(self, frame):
        self.surface.blit(frame, (0, 0))
        data = self.surface.get_buffer().raw
        pitch = self.surface.get_pitch()
        h = self.size[1]
        o = self.offset
        if pitch == self.stride:
            self.buf[o:o + pitch * h] = data[:pitch * h]
        else:
            n = self.row_bytes
            for y in range(h):
                self.buf[o + y * self.stride:o + y * self.stride + n] = data[y * pitch:y * pitch + n]


def quiet_console(tty="/dev/tty1"):
    """Framebuffer mode only: hide the text console's blinking cursor and turn off
    console blanking, so they do not draw over the photos. Needs the `tty` group."""
    try:
        with open(tty, "w") as f:
            f.write("\033[?25l\033[9;0]\033[14;0]\033[2J")  # cursor off, no blank, clear
    except OSError as exc:
        log.warning("Cannot quiet %s (%s): the console cursor may show", tty, exc)


class UsbPower:
    """Real "screen off": cut power to the Pi's USB ports with uhubctl, which
    also turns off the display (backlight included) if it is powered from them.

    Raspberry Pi 3B: all four ports switch together (hub 1-1, port 2); Wi-Fi
    and Ethernet are not affected. Other boards: set RAMELIS_UHUBCTL_ARGS.
    Runs `sudo -n uhubctl`; install.sh adds the sudoers rule for it."""

    def __init__(self, args=None):
        self.args = (args or os.environ.get("RAMELIS_UHUBCTL_ARGS") or "-l 1-1 -p 2").split()
        self.path = shutil.which("uhubctl") or next(
            (p for p in ("/usr/sbin/uhubctl", "/usr/bin/uhubctl") if os.path.exists(p)), None)

    @property
    def available(self):
        return self.path is not None

    def set(self, on):
        if not self.path:
            return False
        cmd = [self.path] + self.args + ["-a", "on" if on else "off"]
        if os.geteuid() != 0:
            cmd = ["sudo", "-n"] + cmd
        try:
            result = subprocess.run(cmd, capture_output=True, text=True, timeout=20)
        except (OSError, subprocess.TimeoutExpired) as exc:
            log.error("uhubctl failed: %s", exc)
            return False
        if result.returncode != 0:
            log.error("uhubctl failed (%d): %s", result.returncode,
                      (result.stderr or result.stdout).strip())
            return False
        log.info("USB power %s", "on" if on else "off")
        return True


class Slideshow:
    """Draws photos full screen and crossfades between them.

    Must run in the main thread (SDL requirement). Call step() in a loop, or run()."""

    def __init__(self, state, port=DEFAULT_PORT, windowed=False, power=None):
        self.state = state
        self.port = port
        self.power = power  # UsbPower, or None (dev mode: never touch USB power)
        self.usb_off = False
        self._repaint_at = []  # times to re-send the frame after the display powers up
        self.fb = None  # Framebuffer when drawing to /dev/fb0 instead of via SDL
        pygame.font.init()
        if windowed:
            pygame.display.init()
            pygame.display.set_caption("Ramelis")
            self.screen = pygame.display.set_mode((SCREEN_W, SCREEN_H))
        else:
            self.screen = self._open_fullscreen()
        pygame.mouse.set_visible(False)
        self.size = self.screen.get_size()
        log.info("Display %dx%d, output %s", self.size[0], self.size[1],
                 "framebuffer" if self.fb else "SDL " + pygame.display.get_driver())
        if self.size != (SCREEN_W, SCREEN_H):
            log.warning("Screen is not %dx%d, photos will be scaled", SCREEN_W, SCREEN_H)

        self.playlist = Playlist()
        self.running = True
        self.shown = None        # surface on screen now
        self.shown_key = None    # ("photo", name) | ("message", url) | ("off",)
        self.current_name = None  # last photo shown (kept while the screen is off)
        self.last_switch = time.monotonic()
        self._url = None
        self._url_checked = -IP_RECHECK_SECONDS

    def _open_fullscreen(self):
        """Raspberry Pi without a desktop. Default: draw into the Linux framebuffer
        (/dev/fb0), the same path the boot console uses. SDL's KMS/DRM driver is
        only used if the framebuffer is missing, or with RAMELIS_OUTPUT=kms: on a
        Pi 3 with vc4 it gave a black screen (and it needs the Mesa EGL stack)."""
        output = os.environ.get("RAMELIS_OUTPUT", "fbdev").strip().lower()
        if output != "kms":
            path = os.environ.get("RAMELIS_FBDEV", "/dev/fb0")
            try:
                self.fb = Framebuffer.open(path)
            except (OSError, RuntimeError) as exc:
                log.warning("Framebuffer %s not usable (%s), trying SDL KMS/DRM", path, exc)
            else:
                quiet_console()
                # SDL only draws off-screen here; _present() copies each frame to /dev/fb0.
                os.environ["SDL_VIDEODRIVER"] = "dummy"
                pygame.display.init()
                return pygame.display.set_mode(self.fb.size)
        os.environ["SDL_VIDEODRIVER"] = "kmsdrm"
        pygame.display.init()
        return pygame.display.set_mode((0, 0), pygame.FULLSCREEN)

    def _present(self):
        if self.fb:
            self.fb.show(self.screen)
        else:
            pygame.display.flip()

    def stop(self, *_):
        self.running = False
        self.state.wake.set()

    def run(self):
        try:
            if self.power and self.state.snapshot()["settings"]["power_off"] == "usb":
                self._set_usb_power(True)  # in case a crash left it off
            while self.running:
                self.step()
        finally:
            if self.usb_off:
                self.power.set(True)  # never leave the display unpowered when we stop
            pygame.quit()

    def _set_usb_power(self, on):
        self.power.set(on)  # failures are logged; do not retry every loop
        self.usb_off = not on
        if on:
            # The display needs a few seconds to wake up, and the console may
            # redraw over the framebuffer on HDMI hotplug: send the frame again.
            now = time.monotonic()
            self._repaint_at = [now + 3, now + 8]

    def step(self, wait=IDLE_WAIT):
        """One pass of the display loop: sleep until woken or `wait` passes,
        then work out what should be on screen and fade to it if it changed."""
        self.state.wake.wait(wait)
        self.state.wake.clear()
        self._handle_events()
        cmd = self.state.take_commands()
        settings, photos = cmd["settings"], cmd["photos"]
        now = time.monotonic()

        if not cmd["screen_on"]:
            key = ("off",)
        elif not photos:
            key = ("message", self._web_address(now))
        else:
            current = self.current_name if self.current_name in photos else None
            showing_photo = self.shown_key is not None and self.shown_key[0] == "photo"
            if cmd["show"] in photos:
                name = cmd["show"]
            elif (cmd["next"] or current is None
                  or (showing_photo and now - self.last_switch >= settings["interval"])):
                name = self.playlist.next(photos, self.current_name, settings["shuffle"])
            else:
                name = current  # e.g. screen switched back on: resume where we were
            key = ("photo", name)

        usb_off_wanted = (key == ("off",) and settings["power_off"] == "usb"
                          and self.power is not None and self.power.available)
        if self.usb_off and not usb_off_wanted:
            self._set_usb_power(True)  # power first, then fade in

        if key != self.shown_key:
            surface = self._render(key)
            if surface is None:  # photo could not be loaded: skip it at the next interval
                self.current_name = key[1]
                self.last_switch = now
                return
            self._crossfade(surface)
            self.shown, self.shown_key = surface, key
            if key[0] == "photo":
                self.current_name = key[1]
                self.last_switch = time.monotonic()
                self.state.set_current(key[1])
            else:
                self.state.set_current(None)
        elif self._repaint_at and now >= self._repaint_at[0]:
            self._repaint_at.pop(0)
            self._present()

        if usb_off_wanted and not self.usb_off:
            self._set_usb_power(False)  # after the fade to black

    def _web_address(self, now):
        if now - self._url_checked >= IP_RECHECK_SECONDS:  # the IP may change (DHCP)
            self._url = web_address(self.port)
            self._url_checked = now
        return self._url

    def _handle_events(self):
        for event in pygame.event.get():
            if event.type == pygame.QUIT:
                self.stop()
            elif event.type == pygame.KEYDOWN:
                if event.key in (pygame.K_ESCAPE, pygame.K_q):
                    self.stop()
                elif event.key in (pygame.K_RIGHT, pygame.K_SPACE):
                    self.state.request_next()

    def _render(self, key):
        if key[0] == "photo":
            return self._load_photo(key[1])
        surface = pygame.Surface(self.size)
        surface.fill((0, 0, 0))
        if key[0] == "message":
            self._draw_message(surface, key[1])
        return surface

    def _load_photo(self, name):
        try:
            img = pygame.image.load(os.path.join(self.state.photos_dir, name)).convert()
        except (pygame.error, OSError) as exc:
            log.error("Cannot load %s: %s", name, exc)
            return None
        if img.get_size() == self.size:
            return img
        # Another screen or mode than 1024x600: scale to fit, black bars.
        fw, fh = fit_size(img.get_width(), img.get_height(), *self.size)
        surface = pygame.Surface(self.size)
        surface.fill((0, 0, 0))
        surface.blit(pygame.transform.smoothscale(img, (fw, fh)),
                     ((self.size[0] - fw) // 2, (self.size[1] - fh) // 2))
        return surface

    def _draw_message(self, surface, url):
        # ASCII only: the default pygame font may lack Lithuanian letters.
        w, h = self.size
        lines = [
            (h // 8, "Ramelis", (255, 255, 255)),
            (h // 16, "Nuotrauku dar nera.", (170, 170, 170)),
            (h // 16, "Ikelkite jas telefonu (tame paciame Wi-Fi tinkle):", (170, 170, 170)),
            (h // 11, url, (120, 180, 255)),
        ]
        rendered = [pygame.font.Font(None, size).render(text, True, color)
                    for size, text, color in lines]
        gap = h // 25
        y = (h - sum(r.get_height() for r in rendered) - gap * (len(rendered) - 1)) // 2
        for r in rendered:
            surface.blit(r, ((w - r.get_width()) // 2, y))
            y += r.get_height() + gap

    def _crossfade(self, new):
        old = self.shown
        if old is not None:
            clock = pygame.time.Clock()
            start = time.monotonic()
            while True:
                t = (time.monotonic() - start) / FADE_SECONDS
                if t >= 1:
                    break
                self.screen.blit(old, (0, 0))
                new.set_alpha(int(255 * t))
                self.screen.blit(new, (0, 0))
                self._present()
                pygame.event.pump()  # keep SDL responsive during the fade
                clock.tick(FADE_FPS)
            new.set_alpha(None)
        self.screen.blit(new, (0, 0))
        self._present()


# --- Entry point --------------------------------------------------------------------

def env_flag(name):
    return os.environ.get(name, "").strip().lower() in ("1", "true", "yes", "on")


def parse_args(argv=None):
    p = argparse.ArgumentParser(description="Ramelis - DIY digital photo frame")
    p.add_argument("--windowed", action="store_true",
                   default=env_flag("RAMELIS_WINDOWED") or not sys.platform.startswith("linux"),
                   help="desktop dev mode: a normal 1024x600 window instead of full screen "
                        "via KMS (also RAMELIS_WINDOWED=1; default on Windows/macOS)")
    p.add_argument("--data", default=os.environ.get("RAMELIS_DATA") or os.path.join(BASE_DIR, "data"),
                   help="folder for photos, thumbnails and settings (default: ./data)")
    p.add_argument("--host", default="0.0.0.0", help="web server address (default: all)")
    p.add_argument("--port", type=int, default=int(os.environ.get("RAMELIS_PORT") or DEFAULT_PORT),
                   help="web server port (default: 8080)")
    return p.parse_args(argv)


def main(argv=None):
    args = parse_args(argv)
    logging.basicConfig(level=logging.INFO, format="%(levelname)s %(name)s: %(message)s")
    logging.getLogger("werkzeug").setLevel(logging.WARNING)  # no line per request
    state = State(args.data)
    # Big uploads are spooled to disk by Werkzeug. Keep them on the SD card:
    # on Debian 13 /tmp is a RAM disk, and the Pi only has 1 GB.
    tempfile.tempdir = state.tmp_dir
    repair_data(state)

    # Bind the port here, so a busy port stops the app (and systemd retries)
    # instead of leaving a slideshow without its control page.
    server = make_server(args.host, args.port, create_app(state), threaded=True)
    threading.Thread(target=server.serve_forever, name="web", daemon=True).start()
    log.info("Control page: %s", web_address(args.port))

    power = None if args.windowed else UsbPower()
    state.usb_power_available = bool(power and power.available)
    show = Slideshow(state, port=args.port, windowed=args.windowed, power=power)
    signal.signal(signal.SIGTERM, show.stop)  # systemctl stop: exit cleanly
    try:
        show.run()
    except KeyboardInterrupt:
        pass
    finally:
        server.shutdown()
    log.info("Bye")


if __name__ == "__main__":
    main()
