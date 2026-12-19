"""Tests for Ramelis. Run from the repo folder:

    python3 -m unittest discover -s tests -v

No screen needed: the slideshow tests use SDL's dummy video driver."""

import datetime
import io
import json
import os
import random
import shutil
import sys
import tempfile
import unittest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

import app  # noqa: E402
from PIL import Image  # noqa: E402


def jpeg_bytes(size=(4032, 3024), orientation=None, left=(200, 40, 40), right=(40, 40, 200)):
    """A phone-like JPEG: left half one colour, right half another."""
    img = Image.new("RGB", size, left)
    img.paste(right, (size[0] // 2, 0, size[0], size[1]))
    buf = io.BytesIO()
    kwargs = {}
    if orientation:
        exif = Image.Exif()
        exif[0x0112] = orientation
        kwargs["exif"] = exif
    img.save(buf, "JPEG", quality=90, **kwargs)
    buf.seek(0)
    return buf


def close(c1, c2, tol=30):
    return all(abs(a - b) <= tol for a, b in zip(c1, c2))


class TempDataMixin:
    def setUp(self):
        self.dir = tempfile.mkdtemp(prefix="ramelis-test-")
        self.state = app.State(self.dir)

    def tearDown(self):
        shutil.rmtree(self.dir, ignore_errors=True)

    def add(self, **kw):
        name = app.process_upload(jpeg_bytes(**kw), self.state.photos_dir, self.state.thumbs_dir)
        self.state.add_photo(name, show=False)
        return name


class ImageProcessingTest(TempDataMixin, unittest.TestCase):
    def test_landscape_fills_screen_and_makes_thumbnail(self):
        name = app.process_upload(jpeg_bytes(size=(1600, 900)), self.state.photos_dir,
                                  self.state.thumbs_dir)
        self.assertTrue(app.is_valid_name(name))
        with Image.open(os.path.join(self.state.photos_dir, name)) as img:
            self.assertEqual(img.size, (1024, 600))
            self.assertEqual(img.format, "JPEG")
        with Image.open(os.path.join(self.state.thumbs_dir, name)) as thumb:
            self.assertEqual(thumb.size, (app.THUMB_SIZE, app.THUMB_SIZE))

    def test_exif_orientation_is_applied(self):
        # Orientation 6 = rotate 90 degrees clockwise: the left half ends up on top.
        name = app.process_upload(jpeg_bytes(orientation=6), self.state.photos_dir,
                                  self.state.thumbs_dir)
        with Image.open(os.path.join(self.state.photos_dir, name)) as img:
            self.assertTrue(close(img.getpixel((512, 100)), (200, 40, 40)))
            self.assertTrue(close(img.getpixel((512, 500)), (40, 40, 200)))

    def test_portrait_is_not_cropped_and_sides_are_blurred_and_darker(self):
        frame, fitted = app.compose_frame(Image.new("RGB", (3000, 4000), (220, 200, 60)))
        self.assertEqual(frame.size, (1024, 600))
        self.assertEqual(fitted.size, (450, 600))  # whole photo, full height
        centre = frame.getpixel((512, 300))
        side = frame.getpixel((40, 300))
        self.assertTrue(close(centre, (220, 200, 60), tol=5))
        self.assertLess(sum(side), sum(centre) * 0.6)
        self.assertGreater(sum(side), 0)  # not plain black

    def test_png_with_alpha_is_accepted(self):
        buf = io.BytesIO()
        Image.new("RGBA", (800, 800), (10, 200, 10, 128)).save(buf, "PNG")
        buf.seek(0)
        name = app.process_upload(buf, self.state.photos_dir, self.state.thumbs_dir)
        self.assertTrue(os.path.exists(os.path.join(self.state.photos_dir, name)))

    def test_not_an_image_is_rejected_and_leaves_no_files(self):
        for data in (b"", b"hello world", b"\xff\xd8\xff\xe0 truncated jpeg"):
            with self.assertRaises(app.NotAnImage):
                app.process_upload(io.BytesIO(data), self.state.photos_dir, self.state.thumbs_dir)
        self.assertEqual(os.listdir(self.state.photos_dir), [])
        self.assertEqual(os.listdir(self.state.thumbs_dir), [])


class NameValidationTest(unittest.TestCase):
    def test_names(self):
        self.assertTrue(app.is_valid_name(app.new_photo_name()))
        for bad in ("", None, "../app.py", "..", "a.jpg", "1797672861340_65a35ec7.png",
                    "1797672861340_65a35ec7.jpg/../../x", "/etc/passwd",
                    "1797672861340_65A35EC7.jpg", "1797672861340_65a35ec7.jpg\n"):
            self.assertFalse(app.is_valid_name(bad), bad)


class StateTest(TempDataMixin, unittest.TestCase):
    def test_settings_survive_restart(self):
        self.state.update_settings({"interval": 300, "shuffle": True, "screen_on": False})
        self.state.update_settings({"night_off": True, "night_from": "23:30", "power_off": "usb"})
        again = app.State(self.dir)
        self.assertEqual(again.settings, dict(app.DEFAULT_SETTINGS, interval=300, shuffle=True,
                                              screen_on=False, night_off=True,
                                              night_from="23:30", power_off="usb"))

    def test_bad_settings_are_rejected(self):
        for patch in ({"interval": 7}, {"interval": True}, {"interval": "30"},
                      {"shuffle": 1}, {"volume": 3}, [], None,
                      {"night_from": "24:00"}, {"night_to": "6:00"}, {"night_from": 2200},
                      {"night_from": "06:00"},  # same as night_to
                      {"power_off": "hdmi"}, {"night_off": "yes"}):
            with self.assertRaises(ValueError, msg=repr(patch)):
                self.state.update_settings(patch)

    def test_broken_settings_file_falls_back_to_defaults(self):
        with open(self.state.settings_path, "w") as f:
            f.write('{"interval": 5, "shuffle": true, "junk')
        self.assertEqual(app.State(self.dir).settings, app.DEFAULT_SETTINGS)
        with open(self.state.settings_path, "w") as f:
            json.dump({"interval": 5, "shuffle": True}, f)
        self.assertEqual(app.State(self.dir).settings["shuffle"], True)
        self.assertEqual(app.State(self.dir).settings["interval"], 30)

    def test_photos_survive_restart_in_upload_order(self):
        names = [self.add() for _ in range(3)]
        self.assertEqual(app.State(self.dir).photos, sorted(names))

    def test_repair_data(self):
        keep = self.add()
        lost_thumb = self.add()
        os.remove(os.path.join(self.state.thumbs_dir, lost_thumb))
        orphan = app.new_photo_name()
        shutil.copy(os.path.join(self.state.thumbs_dir, keep),
                    os.path.join(self.state.thumbs_dir, orphan))
        open(os.path.join(self.state.photos_dir, "x.jpg.tmp"), "w").close()
        app.repair_data(self.state)
        self.assertEqual(sorted(os.listdir(self.state.thumbs_dir)), sorted([keep, lost_thumb]))
        self.assertNotIn("x.jpg.tmp", os.listdir(self.state.photos_dir))


class Clock:
    """A settable clock for night mode tests."""

    def __init__(self, hhmm):
        self.set(hhmm)

    def set(self, hhmm):
        h, m = map(int, hhmm.split(":"))
        self.now = datetime.datetime(2026, 12, 19, h, m)

    def __call__(self):
        return self.now


class NightModeTest(unittest.TestCase):
    def setUp(self):
        self.dir = tempfile.mkdtemp(prefix="ramelis-test-")
        self.clock = Clock("12:00")
        self.state = app.State(self.dir, clock=self.clock)
        self.state.update_settings({"night_off": True})  # 22:00-06:00

    def tearDown(self):
        shutil.rmtree(self.dir, ignore_errors=True)

    def screen(self, hhmm):
        self.clock.set(hhmm)
        return self.state.take_commands()["screen_on"]

    def test_window(self):
        m = app.minutes
        self.assertTrue(app.in_window(m("23:00"), m("22:00"), m("06:00")))
        self.assertTrue(app.in_window(m("00:30"), m("22:00"), m("06:00")))
        self.assertFalse(app.in_window(m("06:00"), m("22:00"), m("06:00")))
        self.assertTrue(app.in_window(m("01:00"), m("01:00"), m("07:00")))
        self.assertFalse(app.in_window(m("12:00"), m("01:00"), m("07:00")))

    def test_off_at_night_on_in_the_morning(self):
        self.assertTrue(self.screen("21:59"))
        self.assertFalse(self.screen("22:00"))
        self.assertFalse(self.screen("03:00"))
        self.assertTrue(self.screen("06:00"))
        self.assertTrue(self.state.settings["screen_on"])  # night mode never touched it

    def test_disabled_night_mode_does_nothing(self):
        self.state.update_settings({"night_off": False})
        self.assertTrue(self.screen("23:00"))

    def test_button_at_night_wakes_until_morning(self):
        self.clock.set("23:00")
        result = self.state.update_settings({"screen_on": True})
        self.assertTrue(result["status"]["screen_on"])
        self.assertTrue(result["status"]["night"])
        self.assertTrue(self.screen("23:30"))
        self.state.update_settings({"screen_on": False})  # off again at night...
        self.assertFalse(self.screen("23:40"))
        self.assertTrue(self.state.settings["screen_on"])  # ...is not a permanent off
        self.assertTrue(self.screen("07:00"))
        self.state.update_settings({"screen_on": True})
        self.assertFalse(self.screen("22:30"))  # yesterday's wake-up does not carry over

    def test_manual_off_in_the_daytime_survives_the_night(self):
        self.clock.set("15:00")
        self.state.update_settings({"screen_on": False})
        self.assertFalse(self.screen("23:00"))
        self.assertFalse(self.screen("08:00"))
        self.assertFalse(app.State(self.dir, clock=self.clock).settings["screen_on"])


class PlaylistTest(unittest.TestCase):
    photos = ["a", "b", "c", "d"]

    def test_sequential_wraps_around(self):
        p = app.Playlist()
        self.assertEqual(p.next(self.photos, None, False), "a")
        self.assertEqual(p.next(self.photos, "b", False), "c")
        self.assertEqual(p.next(self.photos, "d", False), "a")
        self.assertEqual(p.next(["a", "c", "d"], "b", False), "c")  # b was deleted
        self.assertIsNone(p.next([], "a", False))
        self.assertEqual(p.next(["a"], "a", True), "a")

    def test_shuffle_shows_all_before_repeating_and_never_twice_in_a_row(self):
        p = app.Playlist(random.Random(1))
        current, seen = "a", []
        for _ in range(30):
            nxt = p.next(self.photos, current, True)
            self.assertNotEqual(nxt, current)
            seen.append(nxt)
            current = nxt
        self.assertEqual(set(seen[:3]), {"b", "c", "d"})  # first round skips the one on screen
        self.assertEqual(set(seen), set(self.photos))


class WebTest(TempDataMixin, unittest.TestCase):
    def setUp(self):
        super().setUp()
        self.client = app.create_app(self.state).test_client()

    def upload(self, *files):
        data = {"photos": [(f, n) for f, n in files]}
        return self.client.post("/api/upload", data=data, content_type="multipart/form-data")

    def test_index_is_lithuanian_html(self):
        res = self.client.get("/")
        self.assertEqual(res.status_code, 200)
        self.assertIn("text/html", res.content_type)
        page = res.get_data(as_text=True)
        self.assertIn('lang="lt"', page)
        self.assertIn('accept="image/*" multiple', page)
        self.assertIn("Kita nuotrauka", page)

    def test_upload_several_shows_newest_and_rejects_non_images(self):
        res = self.upload((jpeg_bytes(), "a.jpg"), (io.BytesIO(b"nope"), "notes.txt"),
                          (jpeg_bytes(orientation=6), "b.jpg"))
        self.assertEqual(res.status_code, 200)
        body = res.get_json()
        self.assertEqual(len(body["saved"]), 2)
        self.assertEqual(len(body["errors"]), 1)
        self.assertIn("notes.txt", body["errors"][0])
        cmd = self.state.take_commands()
        self.assertEqual(cmd["show"], body["saved"][-1])
        state = self.client.get("/api/state").get_json()
        self.assertEqual(state["photos"], body["saved"][::-1])  # newest first

    def test_upload_only_garbage_fails(self):
        res = self.upload((io.BytesIO(b"nope"), "notes.txt"))
        self.assertEqual(res.status_code, 415)
        self.assertTrue(res.get_json()["error"])
        self.assertEqual(self.client.post("/api/upload").status_code, 400)

    def test_thumbnail_and_delete(self):
        name = self.upload((jpeg_bytes(), "a.jpg")).get_json()["saved"][0]
        res = self.client.get("/thumbs/" + name)
        self.assertEqual(res.status_code, 200)
        self.assertEqual(res.mimetype, "image/jpeg")
        res.close()
        self.assertEqual(self.client.delete("/api/photos/" + name).status_code, 200)
        self.assertEqual(self.client.delete("/api/photos/" + name).status_code, 404)
        self.assertEqual(self.client.get("/thumbs/" + name).status_code, 404)
        self.assertEqual(os.listdir(self.state.photos_dir), [])
        self.assertEqual(os.listdir(self.state.thumbs_dir), [])

    def test_path_traversal_is_refused(self):
        secret = os.path.join(self.dir, "settings.json")
        self.state.update_settings({"interval": 60})
        for bad in ("..%2Fsettings.json", "..%2F..%2Fapp.py", "%2E%2E", "settings.json",
                    "..\\settings.json"):
            self.assertEqual(self.client.get("/thumbs/" + bad).status_code, 404, bad)
            self.assertIn(self.client.delete("/api/photos/" + bad).status_code, (404, 405), bad)
            self.assertIn(self.client.post("/api/photos/%s/show" % bad).status_code, (404, 405))
        self.assertTrue(os.path.exists(secret))

    def test_controls(self):
        name = self.upload((jpeg_bytes(), "a.jpg")).get_json()["saved"][0]
        self.state.take_commands()
        self.assertEqual(self.client.post("/api/next").status_code, 200)
        self.assertTrue(self.state.take_commands()["next"])
        self.assertEqual(self.client.post("/api/photos/%s/show" % name).status_code, 200)
        self.assertEqual(self.state.take_commands()["show"], name)

        res = self.client.post("/api/settings", json={"screen_on": False, "interval": 3600})
        body = res.get_json()
        self.assertEqual(body["settings"],
                         dict(app.DEFAULT_SETTINGS, screen_on=False, interval=3600))
        self.assertFalse(body["status"]["screen_on"])
        res = self.client.post("/api/settings", json={"night_off": True, "night_from": "21:30",
                                                      "night_to": "07:15", "power_off": "usb"})
        self.assertEqual(res.status_code, 200)
        state = self.client.get("/api/state").get_json()
        self.assertEqual(state["settings"]["night_from"], "21:30")
        self.assertIn("night", state["status"])
        self.assertRegex(state["status"]["time"], r"^\d\d:\d\d$")
        self.assertIs(state["usb_power_available"], False)
        self.assertEqual(self.client.post("/api/settings", json={"interval": 5}).status_code, 400)
        self.assertEqual(self.client.post("/api/settings", data="x").status_code, 400)


class FakePower:
    available = True

    def __init__(self):
        self.calls = []

    def set(self, on):
        self.calls.append(on)
        return True


class UsbPowerTest(TempDataMixin, unittest.TestCase):
    def setUp(self):
        super().setUp()
        os.environ["SDL_VIDEODRIVER"] = "dummy"
        self._fade, app.FADE_SECONDS = app.FADE_SECONDS, 0.05
        self.power = FakePower()
        self.show = app.Slideshow(self.state, windowed=True, power=self.power)

    def tearDown(self):
        app.pygame.quit()
        app.FADE_SECONDS = self._fade
        super().tearDown()

    def test_black_mode_never_touches_usb(self):
        self.add()
        self.show.step(0)
        self.state.update_settings({"screen_on": False})
        self.show.step(0)
        self.state.update_settings({"screen_on": True})
        self.show.step(0)
        self.assertEqual(self.power.calls, [])

    def test_usb_mode_cuts_power_after_fade_and_restores_before(self):
        self.add()
        self.state.update_settings({"power_off": "usb"})
        self.show.step(0)
        self.assertEqual(self.power.calls, [])
        self.state.update_settings({"screen_on": False})
        self.show.step(0)
        self.assertEqual(self.show.shown_key, ("off",))
        self.assertEqual(self.power.calls, [False])
        self.show.step(0)
        self.assertEqual(self.power.calls, [False])  # no repeated calls
        self.state.update_settings({"screen_on": True})
        self.show.step(0)
        self.assertEqual(self.power.calls, [False, True])
        self.assertEqual(self.show.shown_key[0], "photo")
        self.assertEqual(len(self.show._repaint_at), 2)
        self.show._repaint_at = [0, 0]
        self.show.step(0)
        self.show.step(0)
        self.assertEqual(self.show._repaint_at, [])

    def test_switching_mode_while_off(self):
        self.add()
        self.state.update_settings({"screen_on": False})
        self.show.step(0)
        self.state.update_settings({"power_off": "usb"})
        self.show.step(0)
        self.assertEqual(self.power.calls, [False])
        self.state.update_settings({"power_off": "black"})
        self.show.step(0)
        self.assertEqual(self.power.calls, [False, True])  # still black, but powered

    def test_stop_restores_power(self):
        self.add()
        self.state.update_settings({"power_off": "usb", "screen_on": False})
        self.show.step(0)
        self.assertEqual(self.power.calls, [False])
        self.show.stop()
        self.show.run()
        self.assertEqual(self.power.calls, [False, True])
        self.assertFalse(self.show.usb_off)


@unittest.skipIf(os.environ.get("RAMELIS_SKIP_DISPLAY"), "display tests disabled")
class SlideshowTest(TempDataMixin, unittest.TestCase):
    def setUp(self):
        super().setUp()
        os.environ["SDL_VIDEODRIVER"] = "dummy"
        self._fade, app.FADE_SECONDS = app.FADE_SECONDS, 0.05
        self.show = app.Slideshow(self.state, windowed=True)

    def tearDown(self):
        app.pygame.quit()
        app.FADE_SECONDS = self._fade
        super().tearDown()

    def test_message_then_photos_next_off_on(self):
        self.show.step(0)
        self.assertEqual(self.show.shown_key[0], "message")
        self.assertIn(":8080", self.show.shown_key[1])

        first, second = sorted([self.add(), self.add()])
        self.show.step(0)
        self.assertEqual(self.show.shown_key, ("photo", first))
        self.assertEqual(self.state.snapshot()["current"], first)

        self.state.request_next()
        self.show.step(0)
        self.assertEqual(self.show.shown_key, ("photo", second))

        self.state.update_settings({"screen_on": False})
        self.show.step(0)
        self.assertEqual(self.show.shown_key, ("off",))
        self.assertEqual(self.show.screen.get_at((512, 300))[:3], (0, 0, 0))

        self.state.update_settings({"screen_on": True})
        self.show.step(0)
        self.assertEqual(self.show.shown_key, ("photo", second))  # resumes, no jump

    def test_interval_advances_and_upload_shows_at_once(self):
        a, b = sorted([self.add(), self.add()])
        self.show.step(0)
        self.assertEqual(self.show.shown_key, ("photo", a))
        self.show.step(0)
        self.assertEqual(self.show.shown_key, ("photo", a))  # interval not over yet
        self.show.last_switch -= 31
        self.show.step(0)
        self.assertEqual(self.show.shown_key, ("photo", b))

        new = app.process_upload(jpeg_bytes(), self.state.photos_dir, self.state.thumbs_dir)
        self.state.add_photo(new, show=True)
        self.show.step(0)
        self.assertEqual(self.show.shown_key, ("photo", new))

    def test_deleting_the_photo_on_screen_moves_on(self):
        a, b = sorted([self.add(), self.add()])
        self.show.step(0)
        self.state.delete_photo(a)
        self.show.step(0)
        self.assertEqual(self.show.shown_key, ("photo", b))
        self.state.delete_photo(b)
        self.show.step(0)
        self.assertEqual(self.show.shown_key[0], "message")


class FramebufferTest(unittest.TestCase):
    """The /dev/fb0 fallback, with a bytearray standing in for the mmap."""

    def test_rgb565_with_padded_stride(self):
        w, h, stride = 8, 4, 20  # 16 bytes of pixels + 4 bytes padding per line
        buf = bytearray(b"\xaa" * (stride * h + 8))
        fb = app.Framebuffer(buf, (w, h), 16, (0xF800, 0x07E0, 0x001F, 0), stride, offset=8)
        frame = app.pygame.Surface((w, h))
        frame.fill((255, 0, 0))
        frame.fill((0, 0, 255), (0, h - 1, w, 1))  # last line blue
        fb.show(frame)
        self.assertEqual(buf[:8], b"\xaa" * 8)                      # before the offset: untouched
        self.assertEqual(buf[8:10], b"\x00\xf8")                    # red, little-endian RGB565
        self.assertEqual(buf[8 + 16:8 + 20], b"\xaa" * 4)           # line padding untouched
        last = 8 + stride * (h - 1)
        self.assertEqual(buf[last:last + 2], b"\x1f\x00")           # blue

    def test_xrgb8888(self):
        w, h = 4, 2
        buf = bytearray(w * 4 * h)
        fb = app.Framebuffer(buf, (w, h), 32, (0xFF0000, 0xFF00, 0xFF, 0), w * 4)
        frame = app.pygame.Surface((w, h))
        frame.fill((10, 20, 30))
        fb.show(frame)
        self.assertEqual(buf[:3], bytes([30, 20, 10]))  # B, G, R in memory


class FramebufferOutputTest(TempDataMixin, unittest.TestCase):
    """Full screen mode draws into the framebuffer (a bytearray stands in for /dev/fb0)."""

    def setUp(self):
        super().setUp()
        self.buf = bytearray(1024 * 600 * 2)
        fake = app.Framebuffer(self.buf, (1024, 600), 16, (0xF800, 0x07E0, 0x001F, 0), 2048)
        self._saved = (app.Framebuffer.open, app.quiet_console,
                       os.environ.get("SDL_VIDEODRIVER"), os.environ.pop("RAMELIS_OUTPUT", None))
        app.Framebuffer.open = classmethod(lambda cls, path="/dev/fb0": fake)
        app.quiet_console = lambda tty="/dev/tty1": None
        self._fade, app.FADE_SECONDS = app.FADE_SECONDS, 0.05

    def tearDown(self):
        app.pygame.quit()
        app.Framebuffer.open, app.quiet_console, driver, output = self._saved
        os.environ["SDL_VIDEODRIVER"] = driver or "dummy"
        if output is not None:
            os.environ["RAMELIS_OUTPUT"] = output
        app.FADE_SECONDS = self._fade
        super().tearDown()

    def test_draws_into_framebuffer_by_default(self):
        os.environ["SDL_VIDEODRIVER"] = "kmsdrm"  # as in the service: must not be used
        show = app.Slideshow(self.state, windowed=False)
        self.assertIsNotNone(show.fb)
        self.assertEqual(app.pygame.display.get_driver(), "dummy")
        self.assertEqual(show.size, (1024, 600))
        show.step(0)  # help message: text on black
        self.assertTrue(any(self.buf))
        self.add()
        show.step(0)
        self.assertEqual(show.shown_key[0], "photo")
        # The 4:3 test photo spans x=112..911 and is red on the left: check x=300
        px = int.from_bytes(self.buf[(300 * 1024 + 300) * 2:(300 * 1024 + 300) * 2 + 2], "little")
        self.assertGreater(px >> 11, 20)          # lots of red
        self.assertLess(px & 0x1F, 10)            # little blue

    def test_without_framebuffer_tries_kms(self):
        def missing(cls, path="/dev/fb0"):
            raise FileNotFoundError(path)
        app.Framebuffer.open = classmethod(missing)
        with self.assertRaises(app.pygame.error):  # no DRM device in the test machine either
            app.Slideshow(self.state, windowed=False)
        self.assertEqual(os.environ["SDL_VIDEODRIVER"], "kmsdrm")


if __name__ == "__main__":
    unittest.main()
