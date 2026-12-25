"""Runs a small conversion through the terminal UI and the desktop GUI.

Skipped without ffmpeg, Textual, or (GUI) a screen.
"""
import asyncio
import sys
import time
import unittest
import unittest.mock
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
sys.path.insert(0, str(Path(__file__).resolve().parent))
import core  # noqa: E402
import treeconv  # noqa: E402
from test_core import HAVE_FFMPEG, Base  # noqa: E402

try:
    import textual  # noqa: F401
    HAVE_TEXTUAL = True
except ImportError:
    HAVE_TEXTUAL = False


@unittest.skipUnless(HAVE_FFMPEG, "needs ffmpeg")
class Ui(Base):
    def settings(self, **kw):
        return core.Settings([self.src], self.out, preset="ultrafast", **kw)

    @unittest.skipUnless(HAVE_TEXTUAL, "needs textual")
    def test_tui(self):
        self.video("a [b].avi")

        async def go():
            app = treeconv.build_app(self.settings())
            async with app.run_test(size=(150, 60)) as pilot:
                await pilot.pause()
                self.assertTrue(app.query_one("#opt_lossless").disabled)
                app.query_one("#codec").value = "flac"
                await pilot.pause()
                self.assertFalse(app.query_one("#opt_lossless").disabled)
                self.assertTrue(app.query_one("#depth").disabled)
                app.query_one("#opt_lossless").value = True
                self.assertTrue(app._collect().lossless_only)
                app.query_one("#codec").value = "x264"
                await pilot.pause()
                app.action_scan()
                app.action_start()
                end = time.time() + 60
                while app.converter and time.time() < end:
                    await pilot.pause(0.1)
                self.assertIsNone(app.converter)
        asyncio.run(go())
        self.assertEqual(self.names(), ["a [b].mkv"])

    @unittest.skipUnless(HAVE_TEXTUAL, "needs textual")
    def test_tui_quit_while_running(self):
        self.video("long.mkv", 120, "1280x720")

        async def go():
            app = treeconv.build_app(self.settings())
            async with app.run_test(size=(150, 60)) as pilot:
                await pilot.pause()
                app.action_start()
                end = time.time() + 20
                while not list(self.out.rglob("*tmp*")) and time.time() < end:
                    await pilot.pause(0.05)
                await app.action_quit()
                self.assertIsNone(app.converter)
        asyncio.run(go())
        self.assertEqual(self.names(), [])

    def gui(self, step):
        """Run the GUI, calling step(app) every 0.1 s until it returns True."""
        if sys.platform == "darwin":
            self.skipTest("not tried on macOS")
        try:
            import tkinter as tk
            import gui
            root = tk.Tk()
        except (ImportError, RuntimeError) as exc:
            self.skipTest(str(exc))
        except tk.TclError as exc:
            self.skipTest(str(exc))
        for name in ("showinfo", "showwarning", "showerror"):
            p = unittest.mock.patch.object(gui.messagebox, name)
            p.start()
            self.addCleanup(p.stop)
        app = gui.TreeConvGui(root, self.settings())
        end = time.time() + 60

        def poll():
            if step(app) or time.time() > end:
                app.stop()
            else:
                root.after(100, poll)
        root.after(100, poll)
        root.mainloop()
        self.assertLess(time.time(), end)

    def test_gui(self):
        self.video("a.avi")
        started = []

        def step(app):
            if not started:
                self.assertEqual(str(app.chk_lossless["state"]), "disabled")
                app.scan()
                app.start()
                started.append(1)
            return app.converter is None
        self.gui(step)
        self.assertEqual(self.names(), ["a.mkv"])

    def test_gui_stop_while_running(self):
        self.video("long.mkv", 120, "1280x720")
        started = []

        def step(app):
            if not started:
                app.start()
                started.append(1)
            return bool(list(self.out.rglob("*tmp*")))
        self.gui(step)
        self.assertEqual(self.names(), [])


if __name__ == "__main__":
    unittest.main()
