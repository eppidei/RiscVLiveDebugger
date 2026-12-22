#!/usr/bin/env python3
"""
Regression and coalescing behavior tests for SmoothScrollableFrame (60 FPS workspace scrolling).
"""
import os
import subprocess
import sys
import tempfile
import time
import unittest
from unittest.mock import patch

TESTS_DIR = os.path.dirname(os.path.abspath(__file__))
REPO_ROOT = os.path.dirname(TESTS_DIR)
if REPO_ROOT not in sys.path:
    sys.path.insert(0, REPO_ROOT)


class _FakeWheelEvent:
    def __init__(self, widget, delta=0, num=0):
        self.widget = widget
        self.delta = delta
        self.num = num


class TestWorkspaceScrollPerformance(unittest.TestCase):
    def test_smooth_scrollable_frame_coalescing_and_isolation(self):
        proc = subprocess.run(
            [
                sys.executable,
                "-c",
                "from tests.test_scroll_performance import TestWorkspaceScrollPerformance; "
                "TestWorkspaceScrollPerformance('_isolated_scroll_check')._isolated_scroll_check()",
            ],
            cwd=REPO_ROOT,
            capture_output=True,
            text=True,
            timeout=45,
        )
        if proc.returncode != 0:
            self.fail(
                f"Isolated SmoothScrollableFrame check failed (rc={proc.returncode}):\n"
                f"STDOUT:\n{proc.stdout}\nSTDERR:\n{proc.stderr}"
            )
        self.assertNotIn("TclError", proc.stderr)
        self.assertNotIn("bgerror", proc.stderr)

    def _isolated_scroll_check(self):
        import customtkinter as ctk
        import gui.app as app_mod
        from gui.gui_scroll_perf import SmoothScrollableFrame
        from widgets.widgets_breakpoints import BreakOnLineWidget
        from widgets.widgets_read_monitor import ReadMonitor

        orig_cfg = app_mod.SESSION_CONFIG_PATH
        fd, tmp_cfg = tempfile.mkstemp(suffix=".json")
        os.close(fd)
        os.remove(tmp_cfg)
        app_mod.SESSION_CONFIG_PATH = tmp_cfg

        with patch("gui.gui_session_hart.probe_openocd_targets", lambda **kw: {"ok": False}):
            app = app_mod.ModernOpenOCD_GUI()
            app.geometry("1280x880+3200+3200")
            app.deiconify()
            errs = []

            def _exercise():
                sf = app.scrollable_frame
                p_canvas = sf._parent_canvas
                self.assertIsInstance(sf, ctk.CTkScrollableFrame)
                self.assertIsInstance(sf, SmoothScrollableFrame)

                # Populate workspace tall enough to require vertical scrolling
                tiles = []
                for _ in range(6):
                    rm = ReadMonitor(sf, app)
                    rm.show_plot.set(True)
                    rm.toggle_plot()
                    tiles.append(rm)
                bp = BreakOnLineWidget(sf, app)
                tiles.append(bp)

                for _ in range(5):
                    time.sleep(0.012)
                    app.update()
                app.arrange_layout()
                app.update()

                total_h = float(getattr(sf, "_tile_spacer_h", 0))
                vp_h = float(p_canvas.winfo_height())
                self.assertGreater(total_h, vp_h + 400.0)
                self.assertAlmostEqual(p_canvas.yview()[0], 0.0, places=5)

                # 1. Leading-edge discrete wheel notch (-120 delta on Windows -> +20 px immediately, 0 ms lag)
                sf._last_wheel_flush_ts = 0.0
                flushes_before = sf._wheel_flush_count
                sf._mouse_wheel_all(_FakeWheelEvent(p_canvas, delta=-120))
                self.assertEqual(sf._wheel_flush_count, flushes_before + 1)
                self.assertIsNone(sf._wheel_flush_timer)
                px_after_notch = p_canvas.yview()[0] * total_h
                self.assertAlmostEqual(px_after_notch, 20.0, delta=1.5)

                # 2. High-frequency burst coalescing: 20 rapid wheel packets within <16 ms coalesce into 1 timer flush
                for _ in range(20):
                    sf._mouse_wheel_all(_FakeWheelEvent(p_canvas, delta=-24))  # +4 px each -> +80 px queued
                # Still no extra synchronous canvas flushes yet; exactly one 16 ms timer is armed!
                self.assertEqual(sf._wheel_flush_count, flushes_before + 1)
                self.assertIsNotNone(sf._wheel_flush_timer)

                time.sleep(0.025)
                app.update()
                self.assertEqual(sf._wheel_flush_count, flushes_before + 2)
                self.assertIsNone(sf._wheel_flush_timer)
                px_after_burst = p_canvas.yview()[0] * total_h
                self.assertAlmostEqual(px_after_burst, 100.0, delta=2.0)

                # 3. Sub-pixel Precision Touchpad micro-deltas (|delta| < 6) accumulate smoothly without dropping
                sf._last_wheel_flush_ts = 0.0
                for _ in range(6):
                    sf._mouse_wheel_all(_FakeWheelEvent(p_canvas, delta=-3))  # +0.5 px each -> +3.0 px total
                time.sleep(0.025)
                app.update()
                px_after_micro = p_canvas.yview()[0] * total_h
                self.assertAlmostEqual(px_after_micro, 103.0, delta=2.0)

                # 4. Scrollable tk.Listbox isolation: populated listbox does NOT scroll outer workspace,
                #    while empty/fitting listbox DOES allow outer workspace scrolling.
                bp.selector_listbox.delete(0, "end")
                self.assertTrue(sf._check_if_valid_scroll(bp.selector_listbox))
                for idx in range(50):
                    bp.selector_listbox.insert("end", f"main.c:{idx + 1}")
                app.update_idletasks()
                self.assertNotEqual(bp.selector_listbox.yview(), (0.0, 1.0))
                self.assertFalse(sf._check_if_valid_scroll(bp.selector_listbox))

                # 5. Coalesced scrollbar thumb drag ('moveto' burst) + exact final flush
                sb = sf._scrollbar
                raw_calls = []
                orig_raw = sf._raw_canvas_view

                def _spy_raw(action, *args):
                    raw_calls.append((action, args))
                    return orig_raw(action, *args)

                sf._raw_canvas_view = _spy_raw
                try:
                    sf._last_sb_flush_ts = 0.0
                    for step in range(1, 16):
                        sb._command("moveto", step * 0.02)
                    # Leading edge ran once immediately; remaining 14 drag motions coalesced into 1 timer!
                    self.assertEqual(len(raw_calls), 1)
                    self.assertIsNotNone(sf._sb_flush_timer)
                    sf._flush_sb_command()
                    self.assertEqual(len(raw_calls), 2)
                    self.assertAlmostEqual(raw_calls[-1][1][0], 0.30, places=5)
                finally:
                    sf._raw_canvas_view = orig_raw

                # 6. Pure Y-scroll <Configure> events (same width/height) do not invoke bbox('all')
                with patch.object(p_canvas, "bbox", wraps=p_canvas.bbox) as spy_bbox:
                    p_canvas.yview("scroll", 15, "units")
                    app.update()
                    self.assertEqual(spy_bbox.call_count, 0)

                # 7. Arrange layout cancels any queued scroll cleanly and resets to top
                sf._wheel_accum_y = 45.0
                sf._wheel_flush_timer = sf.after(16, sf._flush_wheel_scroll)
                app.arrange_layout()
                self.assertIsNone(sf._wheel_flush_timer)
                self.assertEqual(sf._wheel_accum_y, 0.0)
                self.assertAlmostEqual(p_canvas.yview()[0], 0.0, places=5)

            def _driver():
                try:
                    _exercise()
                except BaseException as exc:
                    errs.append(exc)
                finally:
                    app.quit()

            try:
                app.after(30, _driver)
                app.mainloop()
                if errs:
                    raise errs[0]
            finally:
                app._closing = True
                app.stop_all_activity()
                app.destroy()
                app_mod.SESSION_CONFIG_PATH = orig_cfg
                if os.path.exists(tmp_cfg):
                    os.remove(tmp_cfg)


if __name__ == "__main__":
    unittest.main()
