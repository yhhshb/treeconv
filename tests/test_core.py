"""Regression tests (standard library only):  python -m unittest discover -s tests -v

Tests that convert something need ffmpeg and are skipped without it, unless
TREECONV_REQUIRE_FFMPEG is set (as it is on GitHub).
"""
import io
import json
import os
import shutil
import signal
import subprocess
import sys
import tempfile
import time
import unittest
from contextlib import redirect_stdout
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
import core  # noqa: E402
import treeconv  # noqa: E402

HAVE_FFMPEG = bool(shutil.which("ffmpeg") and shutil.which("ffprobe") or os.environ.get("TREECONV_REQUIRE_FFMPEG"))
ROOT = Path(__file__).resolve().parent.parent


class Log(core.Callbacks):
    def __init__(self):
        self.lines = []

    def log(self, msg, level="info"):
        self.lines.append((level, msg))

    def text(self):
        return "\n".join(m for _, m in self.lines)


class Base(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.dir = Path(tmp.name).resolve()
        self.src = self.dir / "in"
        self.src.mkdir()
        self.out = self.dir / "out"

    def ffmpeg(self, *args):
        subprocess.run(["ffmpeg", "-loglevel", "error", "-y", *map(str, args)], check=True)

    def video(self, name, secs=2, size="320x240", codec="mpeg4", extra=()):
        path = self.src / name
        self.ffmpeg("-f", "lavfi", "-i", f"testsrc=d={secs}:s={size}", "-f", "lavfi", "-i", f"sine=d={secs}",
                    "-c:v", codec, *extra, path)
        return path

    def convert(self, codec="x264", **kw):
        c = core.CODECS[codec]
        preset = c.default_preset if c.is_audio else "12" if codec == "av1" else "ultrafast"
        s = core.Settings([self.src], self.out, codec=codec, **{"crf": c.default_crf, "preset": preset, **kw})
        self.log = Log()
        return core.Converter(s, core.scan(s.inputs, s.output, codec), self.log).run()

    def names(self):
        return sorted(p.name for p in (self.out / "in").rglob("*"))

    def stream(self, name):
        return core.main_video_streams(core.probe(self.out / "in" / name))[0]


@unittest.skipUnless(HAVE_FFMPEG, "needs ffmpeg")
class CheckResult(Base):
    def cut(self, name="cut.mkv", secs=20):
        full = self.video("full.mkv", secs, "640x480", extra=("-b:v", "2M"))
        data = full.read_bytes()
        full.unlink()
        (self.src / name).write_bytes(data[:len(data) // 2])

    def test_cut_source_is_incomplete_and_retried(self):
        self.cut()
        for _ in range(2):
            r = self.convert()
            self.assertEqual((r["incomplete"], r["converted"], r["skipped"]), (1, 0, 0), self.log.text())
        self.assertTrue(core.has_problems(r))
        self.assertIn("INCOMPLETE", self.log.text())
        self.assertIn("cut.mkv", self.names())

    def test_good_output_survives_a_damaged_source(self):
        self.video("cut.mkv", 20)
        self.convert()
        before = (self.out / "in" / "cut.mkv").read_bytes()
        self.cut()
        self.assertEqual(self.convert()["failed"], 1)
        self.assertEqual((self.out / "in" / "cut.mkv").read_bytes(), before)

    def test_no_false_alarm(self):
        for name, extra in (("a.mkv", ()), ("b.mp4", ()), ("c.avi", ()), ("d.mov", ()),
                            ("e.ts", ()), ("f.mpg", ())):
            self.video(name, 5, codec="mpeg2video" if name[0] in "ef" else "mpeg4", extra=extra)
        self.ffmpeg("-f", "lavfi", "-i", "testsrc=d=6:r=1", "-c:v", "mpeg4", self.src / "slow.mp4")
        # video starts 5 s after the audio
        self.ffmpeg("-f", "lavfi", "-i", "sine=d=12", "-itsoffset", "5", "-f", "lavfi", "-i", "testsrc=d=7",
                    "-c:v", "mpeg4", self.src / "late.mkv")
        # whole file starts at 30 s
        self.ffmpeg("-f", "lavfi", "-i", "testsrc=d=4", "-c:v", "mpeg4", "-output_ts_offset", "30",
                    self.src / "offset.mkv")
        for codec in ("x264", "x265"):
            r = self.convert(codec)
            self.assertEqual((r["converted"], r["incomplete"], r["failed"]), (9, 0, 0), self.log.text())
            self.assertNotIn("estimate", self.log.text())

    def test_audio(self):
        for n in ("a.flac", "b.wav", "c.opus", "d.m4a", "e.aac"):
            self.ffmpeg("-f", "lavfi", "-i", "sine=d=8", self.src / n)
        self.assertEqual(self.convert("mp3")["converted"], 5, self.log.text())
        self.assertNotIn("estimate", self.log.text())
        (self.src / "cut.flac").write_bytes((self.src / "a.flac").read_bytes()[:20000])
        self.assertEqual(self.convert("mp3")["incomplete"], 1, self.log.text())


@unittest.skipUnless(HAVE_FFMPEG, "needs ffmpeg")
class NameClashes(Base):
    def test_original_encoding_is_added(self):
        self.video("E01.avi")
        self.video("E01.mkv", 3)
        self.video("E01.wmv", codec="msmpeg4")
        self.video("E01.flv", codec="flv")
        r = self.convert()
        self.assertEqual((r["converted"], r["skipped"]), (4, 0), self.log.text())
        self.assertEqual(self.names(), ["E01.mkv", "E01_flv1.mkv", "E01_mpeg4.mkv", "E01_msmpeg4v3.mkv"])
        self.assertAlmostEqual(core._format_duration(core.probe(self.out / "in" / "E01.mkv")), 3, delta=.3)
        self.assertEqual(self.convert()["skipped"], 4)       # names are the same next time

    def test_same_encoding_twice(self):
        for n in ("E01.avi", "E01.divx", "E01.mkv"):
            self.video(n, extra=("-f", "matroska" if n.endswith("mkv") else "avi"))
        self.convert()
        self.assertEqual(self.names(), ["E01.mkv", "E01_mpeg4.mkv", "E01_mpeg4_2.mkv"])

    def test_audio(self):
        for n in ("s.flac", "s.wav", "s.mp3"):
            self.ffmpeg("-f", "lavfi", "-i", "sine=d=2", self.src / n)
        self.convert("mp3")
        self.assertEqual(self.names(), ["s.mp3", "s_flac.mp3", "s_pcm_s16le.mp3"])
        self.assertEqual((self.out / "in" / "s.mp3").read_bytes(), (self.src / "s.mp3").read_bytes())


class Links(Base):
    def setUp(self):
        super().setUp()
        self.real = self.dir / "elsewhere"
        self.real.mkdir()
        (self.real / "x.txt").write_text("x")
        try:
            (self.src / "linked").symlink_to(self.real, target_is_directory=True)
        except OSError:
            self.skipTest("links are not allowed here")

    def test_followed(self):
        (self.src / "nowhere.txt").symlink_to(self.dir / "missing")
        (self.src / "sub").mkdir()
        (self.src / "sub" / "loop").symlink_to(self.src, target_is_directory=True)
        (self.real / "back").symlink_to(self.src, target_is_directory=True)
        self.out.mkdir()
        (self.src / "to_out").symlink_to(self.out, target_is_directory=True)
        r = self.convert()
        self.assertEqual((r["copied"], r["failed"]), (1, 0), self.log.text())
        self.assertEqual((self.out / "in" / "linked" / "x.txt").read_text(), "x")
        for text in ("broken link", "link loop", "link to the output"):
            self.assertIn(text, self.log.text())
        self.assertEqual(self.log.text().count("link loop"), 2)

    def test_unreadable_folder_is_a_failure(self):
        real = os.scandir

        def scandir(p):
            if Path(p).name == "linked":
                raise PermissionError(13, "Permission denied")
            return real(p)
        with mock.patch("core.os.scandir", scandir):
            r = self.convert()
        self.assertEqual(r["failed"], 1)
        self.assertIn("NOT INCLUDED", self.log.text())


@unittest.skipUnless(HAVE_FFMPEG, "needs ffmpeg")
class Resume(Base):
    def test_changes_are_noticed(self):
        self.video("v.mkv")
        self.assertEqual(self.convert()["converted"], 1)
        self.assertEqual(self.convert()["skipped"], 1)
        self.assertEqual(self.convert(priority="normal", resolution="1080p")["skipped"], 1)   # no effect
        self.assertEqual(self.convert(crf=35)["converted"], 1)
        self.assertEqual(self.convert("x265")["converted"], 1)
        self.assertEqual(self.stream("v.mkv")["codec_name"], "hevc")
        self.video("v.mkv", 3)
        self.assertEqual(self.convert("x265")["converted"], 1)
        self.assertIn("source changed", self.log.text())
        self.assertEqual(self.convert("x265")["skipped"], 1)
        self.assertEqual(self.convert("x265", skip_existing=False)["converted"], 1)

    def test_converted_then_copied_then_converted(self):
        self.video("v.mkv", codec="libx264")
        self.assertEqual(self.convert("x265")["converted"], 1)
        self.assertEqual(self.convert("x264")["already"], 1)
        self.assertEqual(self.stream("v.mkv")["codec_name"], "h264")
        self.assertEqual(self.convert("x264")["skipped"], 1)
        self.assertEqual(self.convert("x265")["converted"], 1)

    def test_output_of_older_versions(self):
        src = self.video("v.mkv")
        self.convert()
        state = self.out / core.STATE_NAME
        state.unlink()
        self.assertEqual(self.convert()["skipped"], 1)              # recognised by its time
        self.assertEqual(self.convert("x265")["converted"], 1)
        state.unlink()
        later = time.time() + 100
        os.utime(src, (later, later))
        self.assertEqual(self.convert("x265")["skipped"], 1)        # unknown file: never replaced...
        self.assertIn("kept", self.log.text())                      # ...but mentioned

    def test_older_version_clash_is_repaired(self):
        a, b = self.video("E.avi"), self.video("E.mkv", 4)
        os.utime(a, (1e9, 1e9))
        (self.out / "in").mkdir(parents=True)
        self.ffmpeg("-i", a, self.out / "in" / "E.mkv")
        os.utime(self.out / "in" / "E.mkv", (1e9, 1e9))
        self.assertEqual(self.convert()["converted"], 2, self.log.text())
        self.assertAlmostEqual(core._format_duration(core.probe(self.out / "in" / "E.mkv")), 4, delta=.3)
        self.assertTrue(b.exists())

    def test_damaged_record(self):
        self.video("v.mkv")
        self.convert()
        with open(self.out / core.STATE_NAME, "a") as f:
            f.write('{"out": "in/v.m')
        self.assertEqual(self.convert()["skipped"], 1)
        self.assertEqual(self.convert(crf=40)["converted"], 1)
        self.assertEqual(self.convert(crf=40)["skipped"], 1)
        for line in (self.out / core.STATE_NAME).read_text().splitlines():
            json.loads(line)


@unittest.skipUnless(HAVE_FFMPEG, "needs ffmpeg")
class Hdr(Base):
    def hdr(self, name="h.mkv", tags="colorprim=bt2020:transfer=smpte2084:colormatrix=bt2020nc"):
        self.ffmpeg("-f", "lavfi", "-i", "testsrc2=d=1:s=640x360", "-pix_fmt", "yuv420p10le", "-c:v", "libx265",
                    "-x265-params", "log-level=error:" + tags, self.src / name)

    def test_kept_for_x265_and_av1(self):
        self.hdr()
        for codec in ("av1", "x265"):
            self.convert(codec, copy_if_same_codec=False)
            v = self.stream("h.mkv")
            self.assertEqual((v["pix_fmt"], v["color_transfer"], v["color_primaries"]),
                             ("yuv420p10le", "smpte2084", "bt2020"), codec)

    def test_tone_mapped_for_8bit(self):
        if not core.can_tonemap():
            self.skipTest("no zscale")
        self.hdr()
        self.hdr("partly_tagged.mkv", "transfer=arib-std-b67")
        for codec, depth in (("x264", "auto"), ("x265", "8bit")):
            r = self.convert(codec, depth=depth, resolution="480p", copy_if_same_codec=False)
            self.assertEqual(r["converted"], 2, self.log.text())
            for n in self.names():
                v = self.stream(n)
                self.assertEqual((v["pix_fmt"], v["color_transfer"], v["color_primaries"], v["color_space"]),
                                 ("yuv420p", "bt709", "bt709", "bt709"))

    def test_warns_without_zscale(self):
        self.hdr()
        with mock.patch("core.can_tonemap", lambda: False):
            self.assertEqual(self.convert()["converted"], 1)
        self.assertIn("washed out", self.log.text())

    def test_sdr(self):
        self.video("v.mkv", codec="ffv1", extra=("-pix_fmt", "yuv444p"))
        for codec in ("x264", "x265"):
            self.convert(codec)
            self.assertEqual(self.stream("v.mkv")["pix_fmt"], "yuv420p")
        self.convert("x265", depth="source")
        self.assertEqual(self.stream("v.mkv")["pix_fmt"], "yuv444p")


class Platform(Base):
    TITLE = "いろは Ář"

    @unittest.skipUnless(HAVE_FFMPEG, "needs ffmpeg")
    def test_foreign_titles_and_names(self):
        # Decoding with the system's encoding is what broke on Windows; force such an encoding.
        self.video(self.TITLE + ".mkv", extra=("-metadata", "title=" + self.TITLE))
        with mock.patch("locale.getpreferredencoding", lambda *_: "cp1252"), \
                mock.patch("locale.getencoding", lambda: "cp1252", create=True):
            self.assertEqual(self.convert()["converted"], 1, self.log.text())
        info = core.probe(self.out / "in" / (self.TITLE + ".mkv"))
        self.assertEqual(info["format"]["tags"]["title"], self.TITLE)

    @unittest.skipUnless(HAVE_FFMPEG, "needs ffmpeg")
    def test_console_that_cannot_show_a_name(self):
        self.video(self.TITLE + ".mkv")
        r = subprocess.run([sys.executable, str(ROOT / "treeconv.py"), "-i", str(self.src), "-o", str(self.out),
                            "--preset", "ultrafast"], capture_output=True, env={**os.environ, "PYTHONIOENCODING": "cp1252"})
        self.assertEqual(r.returncode, 0, r.stderr)

    def test_no_console_window_on_windows(self):
        flags = {"CREATE_NO_WINDOW": 0x08000000, "IDLE_PRIORITY_CLASS": 0x40, "BELOW_NORMAL_PRIORITY_CLASS": 0x4000}
        with mock.patch("core.sys.platform", "win32"), \
                mock.patch("core._has_console", lambda: False), \
                mock.patch.multiple("core.subprocess", create=True, **flags):
            for prio in core.PRIORITIES:
                _, kw = core.priority_wrap(["ffmpeg"], prio)
                self.assertTrue(kw["creationflags"] & 0x08000000, prio)
            with mock.patch("core.subprocess.run") as run:
                core._query(["ffprobe"])
            self.assertTrue(run.call_args.kwargs["creationflags"] & 0x08000000)
            self.assertEqual(run.call_args.kwargs["encoding"], "utf-8")
            with mock.patch("core._has_console", lambda: True):     # share ours, so both close together
                self.assertEqual(core.priority_wrap(["ffmpeg"], "normal")[1], {})

    def test_depth_options(self):
        p = treeconv.build_parser()
        self.assertEqual([p.parse_args(a).depth for a in ([], ["--8bit"], ["--keep-bit-depth"])],
                         [None, "8bit", "source"])

    def test_help(self):
        with redirect_stdout(io.StringIO()) as o, self.assertRaises(SystemExit):
            treeconv.main(["--help"])
        self.assertIn("--8bit", o.getvalue())


@unittest.skipUnless(HAVE_FFMPEG, "needs ffmpeg")
class DifficultInputs(Base):
    def test_odd_size(self):
        self.video("odd.mkv", 1, "321x241", "ffv1", ("-pix_fmt", "yuv420p"))
        self.video("wide.mkv", 1, "321x240", "ffv1", ("-pix_fmt", "yuv444p"))
        for codec in ("x264", "x265", "av1"):
            self.assertEqual(self.convert(codec)["converted"], 2, self.log.text())
            for n in self.names():
                v = self.stream(n)
                self.assertEqual((v["width"], v["height"]), (320, 240))

    def test_opus_layouts(self):
        want = {"5.1(side)": 6, "5.0(side)": 5, "quad(side)": 4, "2.1": 6, "4.0": 5, "7.1(wide)": 8, "5.1": 6,
                "stereo": 2}
        for i, layout in enumerate(want):
            self.ffmpeg("-f", "lavfi", "-i", f"anoisesrc=d=1,aformat=channel_layouts={layout}", self.src / f"{i}.wav")
        self.assertEqual(self.convert("opus")["converted"], len(want), self.log.text())
        got = [core.probe(self.out / "in" / f"{i}.opus")["streams"][0]["channels"] for i in range(len(want))]
        self.assertEqual(got, list(want.values()))

    def test_motion_jpeg(self):
        self.video("cam.avi", codec="mjpeg", extra=("-c:a", "pcm_s16le"))
        self.assertEqual(self.convert()["converted"], 1, self.log.text())
        self.assertEqual(self.stream("cam.mkv")["codec_name"], "h264")
        self.assertEqual(self.convert()["skipped"], 1)

    def test_covers_are_not_video(self):
        pic, wav = self.dir / "c.jpg", self.dir / "a.wav"
        self.ffmpeg("-f", "lavfi", "-i", "testsrc=s=64x64", "-frames:v", "1", pic)
        self.ffmpeg("-f", "lavfi", "-i", "sine=d=2", wav)
        self.ffmpeg("-i", wav, "-i", pic, "-map", 0, "-map", 1, "-c:v", "copy", "-disposition:v", "attached_pic",
                    self.src / "song.flac")
        self.ffmpeg("-i", wav, "-i", pic, "-map", 0, "-map", 1, "-c:v", "copy", self.src / "unmarked.mka")
        self.assertEqual(self.convert("mp3")["converted"], 2, self.log.text())
        for n in ("song.mp3", "unmarked.mp3"):
            streams = core.probe(self.out / "in" / n)["streams"]
            self.assertEqual([s["codec_type"] for s in streams], ["audio", "video"], n)
            self.assertTrue(core._is_cover(streams[1]))
        self.video("film.mkv", 1)
        self.ffmpeg("-i", self.src / "film.mkv", "-i", pic, "-map", 0, "-map", 1, "-c", "copy",
                    self.src / "with_cover.mkv")
        self.assertEqual(self.convert()["converted"], 2, self.log.text())

    def test_teletext_does_not_block_av1(self):
        streams = [{"index": 0, "codec_type": "video", "codec_name": "mpeg2video"},
                   {"index": 1, "codec_type": "subtitle", "codec_name": "dvb_teletext"},
                   {"index": 2, "codec_type": "audio", "codec_name": "mp2"}]
        sp = core.plan_streams({"streams": streams}, ".ts", "same", "av1")
        self.assertEqual((sp.ext, [k for _, k, _ in sp.maps]), (".mkv", ["video", "audio"]))
        self.assertEqual(len(sp.dropped), 1)

    @unittest.skipUnless(sys.platform.startswith("linux"), "such names only exist on Linux")
    def test_name_that_is_not_text(self):
        self.video("v.mkv", 1)
        os.rename(self.src / "v.mkv", os.fsencode(self.src) + b"/b\xe9.mkv")
        for expected in ("1 converted", "1 skipped"):
            r = subprocess.run([sys.executable, str(ROOT / "treeconv.py"), "-i", str(self.src), "-o", str(self.out)],
                               capture_output=True, text=True)
            self.assertEqual(r.returncode, 0, r.stderr)
            self.assertIn(expected, r.stdout)
        self.assertEqual(os.listdir(os.fsencode(self.out / "in")), [b"b\xe9.mkv"])


@unittest.skipUnless(HAVE_FFMPEG, "needs ffmpeg")
class PhoneMetadata(Base):
    TAGS = {"com.apple.quicktime.location.ISO6709": "+48.8500+002.3500/", "com.apple.quicktime.model": "iPhone",
            "title": "Hi"}

    def test_kept(self):
        self.video("p.mov", extra=("-movflags", "use_metadata_tags", *(
            x for k, v in self.TAGS.items() for x in ("-metadata", f"{k}={v}"))))
        for container, ext in (("same", "mov"), (".mp4", "mp4"), (".mkv", "mkv")):
            self.assertEqual(self.convert(container=container)["converted"], 1, self.log.text())
            tags = {k.lower(): v for k, v in core.probe(self.out / "in" / f"p.{ext}")["format"]["tags"].items()}
            for k, v in self.TAGS.items():
                self.assertEqual(tags.get(k.lower()), v, (ext, k))
            if ext == "mp4":
                self.assertNotEqual(tags["major_brand"], "qt  ")

    def test_ordinary_files_keep_ordinary_tags(self):
        self.assertFalse(core._needs_custom_tags({"format": {"tags": {"title": "x", "creation_time": "y"}}}))


@unittest.skipUnless(HAVE_FFMPEG, "needs ffmpeg")
class LossySources(Base):
    def setUp(self):
        super().setUp()
        for n in ("a.mp3", "b.mp3", "c.wav", "d.flac"):
            self.ffmpeg("-f", "lavfi", "-i", "sine=d=2", self.src / n)

    def test_warned_once(self):
        self.assertEqual(self.convert("alac")["converted"], 4)
        self.assertEqual(self.log.text().count("is lossy"), 1)
        self.convert("opus")
        self.assertNotIn("is lossy", self.log.text())

    def test_lossless_only(self):
        r = self.convert("aac", lossless_only=True)
        self.assertEqual((r["converted"], r["copied"]), (2, 2), self.log.text())
        self.assertEqual(self.names(), ["a.mp3", "b.mp3", "c.m4a", "d.m4a"])

    def test_which_codecs(self):
        for name, profile, expected in (("pcm_s24le", "", True), ("pcm_mulaw", "", False), ("dts", "DTS", False),
                                        ("dts", "DTS-HD MA", True), ("dsd_lsbf", "", True), ("vorbis", "", False)):
            self.assertEqual(core.is_lossless({"codec_name": name, "profile": profile}), expected, name)


class Stopping(Base):
    @unittest.skipUnless(HAVE_FFMPEG and os.name == "posix", "needs ffmpeg and signals")
    def test_signals(self):
        self.video("long.mkv", 120, "1280x720")
        for sig, code in ((signal.SIGTERM, 143), (signal.SIGHUP, 129), (signal.SIGINT, 130)):
            p = subprocess.Popen([sys.executable, str(ROOT / "treeconv.py"), "-i", str(self.src), "-o", str(self.out)],
                                 stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
            end = time.time() + 20
            while not (self.out / "in" / ".long.treeconv-tmp.mkv").exists() and time.time() < end:
                time.sleep(0.02)
            self.assertLess(time.time(), end, "encoding did not start")
            p.send_signal(sig)
            self.assertEqual(p.wait(10), code)
            self.assertEqual(self.names(), [])
            running = subprocess.run(["ps", "-A", "-o", "args"], capture_output=True, text=True).stdout
            self.assertNotIn(str(self.src), running)

    def test_leftovers(self):
        d = self.out / "in"
        d.mkdir(parents=True)
        for n in (".old.treeconv-tmp.mkv", ".new.treeconv-tmp.mkv", "my.treeconv-tmp.mkv"):
            (d / n).write_text("x")
            if "new" not in n:
                os.utime(d / n, (1e9, 1e9))
        self.convert()
        self.assertEqual(self.names(), [".new.treeconv-tmp.mkv", "my.treeconv-tmp.mkv"])


class Eta(unittest.TestCase):
    def test_kinds_of_work(self):
        now = [0.0]
        mb = 1_000_000
        jobs = [core.Job("video", Path(f"{i}.mkv"), Path("x"), 100 * mb) for i in range(4)] + \
               [core.Job("other", Path("big.iso"), Path("x"), 4000 * mb)]
        p = core.Progress(core.Plan(jobs), clock=lambda: now[0])
        p.start(jobs[0])
        self.assertIsNone(p.now(0.0)[1])
        self.assertIsNotNone(p.finish(skipped=True))        # takes no time and says nothing about speed
        p.start(jobs[1])
        now[0] += 50
        frac, eta = p.now(0.5)                              # 1 MB/s: 50 + 200 s, + 40 s of copying
        self.assertAlmostEqual(eta, 290, delta=1)
        now[0] += 50
        self.assertAlmostEqual(p.finish(skipped=False)[1], 240, delta=1)
        for j in jobs[2:4]:
            p.start(j)
            now[0] += 100
            p.finish(skipped=False)
        p.start(jobs[4])
        now[0] += 10
        frac, eta = p.now(0.5)
        self.assertAlmostEqual(eta, 10, delta=.1)
        self.assertLess(frac, 1)
        frac, eta = p.finish(skipped=False)
        self.assertAlmostEqual(frac, 1)
        self.assertAlmostEqual(eta, 0)

    def test_nothing_to_do(self):
        self.assertEqual(core.Progress(core.Plan()).now(0), (1.0, 0.0))

    def test_text(self):
        self.assertEqual([core.eta_text(s) for s in (None, 5, 300, 3900)], ["", "ETA under 1 min", "ETA 5 min", "ETA 1h05m"])


if __name__ == "__main__":
    unittest.main()
