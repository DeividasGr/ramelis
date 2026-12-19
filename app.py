#!/usr/bin/env python3
"""Ramelis - a DIY digital photo frame for a Raspberry Pi.

One process, two threads:
  * main thread: pygame slideshow (on the Pi straight to the screen via DRM/KMS),
  * background thread: Flask web control page on port 8080.
Everything the two threads share lives in `State` and is guarded by its lock.
"""

import argparse
import bisect
import json
import logging
import os
import random
import re
import signal
import socket
import sys
import threading
import time
import uuid

os.environ.setdefault("PYGAME_HIDE_SUPPORT_PROMPT", "1")

import pygame  # noqa: E402
from PIL import Image, ImageEnhance, ImageFilter, ImageOps  # noqa: E402

SCREEN_W, SCREEN_H = 1024, 600
THUMB_SIZE = 240
PHOTO_QUALITY = 88
THUMB_QUALITY = 80
INTERVALS = (10, 30, 60, 300, 900, 3600)  # seconds
DEFAULT_SETTINGS = {"interval": 30, "screen_on": True, "shuffle": False}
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
        elif key in ("screen_on", "shuffle"):
            if type(value) is not bool:
                raise ValueError("%s must be true or false" % key)
        else:
            raise ValueError("unknown setting: %s" % key)
        clean[key] = value
    return clean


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

    def __init__(self, data_dir):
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

    def snapshot(self):
        with self.lock:
            return {"settings": dict(self.settings), "photos": list(self.photos),
                    "current": self.current}

    def update_settings(self, patch):
        clean = validate_settings(patch)
        with self.lock:
            self.settings.update(clean)
            self._save_settings()
            result = dict(self.settings)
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


class Slideshow:
    """Draws photos full screen and crossfades between them.

    Must run in the main thread (SDL requirement). Call step() in a loop, or run()."""

    def __init__(self, state, port=DEFAULT_PORT, windowed=False):
        self.state = state
        self.port = port
        if not windowed:
            # Raspberry Pi without a desktop: draw straight to the screen via DRM/KMS.
            os.environ.setdefault("SDL_VIDEODRIVER", "kmsdrm")
        # Only the parts we need: no audio, no joystick.
        pygame.display.init()
        pygame.font.init()
        if windowed:
            pygame.display.set_caption("Ramelis")
            self.screen = pygame.display.set_mode((SCREEN_W, SCREEN_H))
        else:
            self.screen = pygame.display.set_mode((0, 0), pygame.FULLSCREEN)
        pygame.mouse.set_visible(False)
        self.size = self.screen.get_size()
        log.info("Display %dx%d, SDL video driver %s", self.size[0], self.size[1],
                 pygame.display.get_driver())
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

    def stop(self, *_):
        self.running = False
        self.state.wake.set()

    def run(self):
        try:
            while self.running:
                self.step()
        finally:
            pygame.quit()

    def step(self, wait=IDLE_WAIT):
        """One pass of the display loop: sleep until woken or `wait` passes,
        then work out what should be on screen and fade to it if it changed."""
        self.state.wake.wait(wait)
        self.state.wake.clear()
        self._handle_events()
        cmd = self.state.take_commands()
        settings, photos = cmd["settings"], cmd["photos"]
        now = time.monotonic()

        if not settings["screen_on"]:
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

        if key == self.shown_key:
            return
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
                pygame.display.flip()
                pygame.event.pump()  # keep SDL responsive during the fade
                clock.tick(FADE_FPS)
            new.set_alpha(None)
        self.screen.blit(new, (0, 0))
        pygame.display.flip()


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
    state = State(args.data)
    repair_data(state)

    show = Slideshow(state, port=args.port, windowed=args.windowed)
    signal.signal(signal.SIGTERM, show.stop)  # systemctl stop: exit cleanly
    try:
        show.run()
    except KeyboardInterrupt:
        pass
    log.info("Bye")


if __name__ == "__main__":
    main()
