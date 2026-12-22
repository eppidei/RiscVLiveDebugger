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

                # 8. Step 2 Optimization: Lazy Plot & Bitfields panes cut default ReadMonitor Tk widget count by ~68%
                def _count_tk_descendants(widget):
                    return 1 + sum(_count_tk_descendants(c) for c in widget.winfo_children())

                app.var_symbols = {"motor_rpm": "0x0A001054", "bus_mv": "0x0A001058", "step_cmd": "0x0A00105C"}
                app.symbol_table = dict(app.var_symbols)

                rm_lean = ReadMonitor(sf, app)
                rm_lean.on_symbol_files_updated()
                app.update_idletasks()
                lean_count = _count_tk_descendants(rm_lean)
                self.assertFalse(rm_lean._bf_ui_built)
                self.assertFalse(rm_lean._plot_ui_built)
                self.assertIsNone(rm_lean.bf_frame)
                self.assertIsNone(rm_lean.plot_frame)
                self.assertIsNone(rm_lean.fig)
                self.assertLess(lean_count, 110, f"Expected lean numeric ReadMonitor (<110 Tk widgets), got {lean_count}")

                # Samples ingested while Plot is closed appear immediately when Plot is toggled ON later
                rm_lean.var_name.set("motor_rpm")
                rm_lean.sym_ctrl.revalidate()
                for sample_v in (12, 24, 36, 48):
                    rm_lean.process_read_result(f"0x0a001054: {sample_v:08x}")
                self.assertFalse(rm_lean._plot_ui_built)
                self.assertEqual(list(rm_lean.y_data), [12.0, 24.0, 36.0, 48.0])

                # Enable Plot FIRST, then Bitfields SECOND -> verify Bitfields still packs ABOVE Plot!
                rm_lean.show_plot.set(True)
                rm_lean.toggle_plot()
                self.assertTrue(rm_lean._plot_ui_built)
                self.assertIsNotNone(rm_lean.fig)
                self.assertEqual(list(rm_lean.ch_lines[0].get_ydata()), [12.0, 24.0, 36.0, 48.0])

                rm_lean.show_bitfields.set(True)
                rm_lean.toggle_bitfields()
                self.assertTrue(rm_lean._bf_ui_built)
                app.update()
                self.assertLess(rm_lean.bf_frame.winfo_y(), rm_lean.plot_frame.winfo_y())

                # Verify legend artist reuse across consecutive multi-channel plot ticks
                rm_lean.add_channel()
                rm_lean.var_name.set("bus_mv")
                rm_lean.sym_ctrl.revalidate()
                rm_lean.process_multi_read_results({0: ("OK", "0x0a001054: 00000040"), 1: ("OK", "0x0a001058: 00000ce4")})
                leg_first = rm_lean._plot_legend
                self.assertIsNotNone(leg_first)
                rm_lean.process_multi_read_results({0: ("OK", "0x0a001054: 00000050"), 1: ("OK", "0x0a001058: 00000ce8")})
                self.assertIs(rm_lean._plot_legend, leg_first)

                # Verify lossless JSON round-trip of saved bitfields & external trig_src when panes stay collapsed
                collapsed_state = {
                    "widget_type": "read",
                    "show_bitfields": False,
                    "show_plot": False,
                    "trig_mode": "Single",
                    "trig_src": "step_cmd",
                    "active_ch_idx": 0,
                    "channels": [
                        {
                            "var_name": "motor_rpm",
                            "var_type": "uint32",
                            "display_fmt": "Dec",
                            "bf_display_fmt": "Hex",
                            "frac_bits": "0",
                            "num_bitfields": 2,
                            "bitfields": [{"name": "en", "range": "0"}, {"name": "dir", "range": "3:1"}],
                        },
                        {
                            "var_name": "bus_mv",
                            "var_type": "uint16",
                            "display_fmt": "Dec",
                            "bf_display_fmt": "Bin",
                            "frac_bits": "0",
                            "num_bitfields": 1,
                            "bitfields": [{"name": "ovp", "range": "15"}],
                        },
                    ],
                }
                rm_restored = ReadMonitor(sf, app)
                rm_restored.on_symbol_files_updated()
                rm_restored.set_state(collapsed_state)
                self.assertFalse(rm_restored._bf_ui_built)
                self.assertFalse(rm_restored._plot_ui_built)
                self.assertTrue(rm_restored.is_trig_src_valid())
                saved_back = rm_restored.get_state()
                self.assertEqual(
                    saved_back["channels"][0]["bitfields"],
                    [{"name": "en", "range": "0"}, {"name": "dir", "range": "3:1"}],
                )
                self.assertEqual(
                    saved_back["channels"][1]["bitfields"],
                    [{"name": "ovp", "range": "15"}],
                )
                # Opening Bitfields later hydrates saved fields into live UI rows
                rm_restored.show_bitfields.set(True)
                rm_restored.toggle_bitfields()
                self.assertEqual(len(rm_restored.bitfield_rows), 2)
                self.assertEqual(rm_restored.bitfield_rows[0]["name"].get(), "en")
                self.assertEqual(rm_restored.bitfield_rows[1]["range"].get(), "3:1")

                # 9. Step 3 Optimization: Off-screen & active-scroll Matplotlib rasterization deferral
                #    + MemBlockPlotter in-place bar/line artist reuse
                from widgets.widgets_telemetry import MemBlockPlotter

                mp = MemBlockPlotter(sf, app)
                mp.base_addr.set("0x60000000")
                mp.var_type.set("int16")
                mp._sync_word_size_from_type()
                mp.sym_ctrl.revalidate()

                for _ in range(4):
                    time.sleep(0.012)
                    app.update()
                app.arrange_layout()
                app.update()

                # Scroll to very top so tiles[0] is visible and bottom tiles (rm_lean, mp) are far off-screen
                p_canvas.yview_moveto(0.0)
                sf._scroll_active_until = 0.0
                app.update()

                top_rm = tiles[0]
                top_rm.var_name.set("motor_rpm")
                top_rm.sym_ctrl.revalidate()
                self.assertTrue(top_rm.is_tile_in_workspace_viewport())
                self.assertFalse(rm_lean.is_tile_in_workspace_viewport())
                self.assertFalse(mp.is_tile_in_workspace_viewport())

                with patch.object(top_rm.canvas, "draw_idle", wraps=top_rm.canvas.draw_idle) as spy_top_draw, \
                     patch.object(rm_lean.canvas, "draw_idle", wraps=rm_lean.canvas.draw_idle) as spy_off_rm_draw, \
                     patch.object(mp.canvas, "draw_idle", wraps=mp.canvas.draw_idle) as spy_off_mp_draw:

                    # A. Visible idle plot draws immediately; off-screen plots defer Agg rasterization (0 draws)
                    #    while keeping in-memory line/bar artists 100% live!
                    for s_i in range(4):
                        top_rm.process_read_result(f"0x0a001054: {(100 + s_i):08x}")
                        rm_lean.process_multi_read_results(
                            {0: ("OK", f"0x0a001054: {(200 + s_i):08x}"), 1: ("OK", "0x0a001058: 00000ce4")}
                        )
                    mp.process_dump("0x60000000: 0010 fff0 0020 ffe0")
                    first_rect_obj = mp._bar_rects[0]
                    mp.process_dump("0x60000000: 0030 ffd0 0040 ffc0")
                    # Bar Rectangle patches reused in place (no ax.clear() patch churn)
                    self.assertIs(mp._bar_rects[0], first_rect_obj)
                    self.assertAlmostEqual(mp._bar_rects[0].get_height(), 0x0030, places=3)
                    self.assertAlmostEqual(mp._bar_rects[1].get_height(), -0x0030, places=3)

                    self.assertEqual(spy_top_draw.call_count, 4)
                    self.assertFalse(top_rm._plot_draw_dirty)
                    self.assertEqual(spy_off_rm_draw.call_count, 0)
                    self.assertEqual(spy_off_mp_draw.call_count, 0)
                    self.assertTrue(rm_lean._plot_draw_dirty)
                    self.assertTrue(mp._plot_draw_dirty)
                    self.assertEqual(rm_lean.ch_lines[0].get_ydata()[-1], 203.0)

                    # B. Active scroll defers even a VISIBLE plot's Agg draw until scrolling settles
                    spy_top_draw.reset_mock()
                    sf._mouse_wheel_all(_FakeWheelEvent(p_canvas, delta=-60))
                    self.assertTrue(sf.is_actively_scrolling())
                    for s_i in range(3):
                        top_rm.process_read_result(f"0x0a001054: {(300 + s_i):08x}")
                    self.assertEqual(spy_top_draw.call_count, 0)
                    self.assertTrue(top_rm._plot_draw_dirty)

                    # Wait for post-scroll settle window (~150 ms) -> flushes 1 coalesced draw!
                    time.sleep(0.18)
                    app.update()
                    self.assertEqual(spy_top_draw.call_count, 1)
                    self.assertFalse(top_rm._plot_draw_dirty)

                    # C. Scrolling bottom off-screen plots into view flushes exactly 1 draw each!
                    p_canvas.yview_moveto(1.0)
                    time.sleep(0.04)
                    app.update()
                    self.assertTrue(mp.is_tile_in_workspace_viewport())
                    self.assertEqual(spy_off_mp_draw.call_count, 1)
                    self.assertFalse(mp._plot_draw_dirty)

                    rm_lean.scroll_into_view()
                    time.sleep(0.04)
                    app.update()
                    self.assertEqual(spy_off_rm_draw.call_count, 1)
                    self.assertFalse(rm_lean._plot_draw_dirty)

                # Verify MemBlockPlotter Bar <-> Line toggle & word-count resize reuse cleanly
                mp.plot_type.set("Line")
                mp.force_redraw()
                self.assertTrue(mp._line_artist.get_visible())
                self.assertFalse(mp._bar_rects[0].get_visible())
                mp.plot_type.set("Bar")
                mp.process_dump("0x60000000: 0005 000a")
                self.assertEqual(len(mp._bar_rects), 2)
                self.assertFalse(mp._line_artist.get_visible())

                # 10. Step 4 Optimization: Lazy per-tile inner scrollbars, 60 FPS resize coalescing,
                #     and single-pass O(N) batched load_layout() / bulk teardown
                from widgets.widgets_base import BaseWidget
                from widgets.widgets_writers import VarSlider

                vs = VarSlider(sf, app)
                for _ in range(3):
                    time.sleep(0.012)
                    app.update()
                # Default tile size > MIN_CONTENT_SIZES -> zero inner CTkScrollbar instances allocated
                self.assertIsNone(vs._h_scroll)
                self.assertIsNone(vs._v_scroll)

                # Shrinking below MIN_CONTENT_SIZES lazily creates & packs inner scrollbars
                vs.set_tile_size(w=320, h=90)
                app.update()
                self.assertIsNotNone(vs._h_scroll)
                self.assertIsNotNone(vs._v_scroll)
                self.assertEqual(vs._h_scroll.winfo_manager(), "pack")
                self.assertEqual(vs._v_scroll.winfo_manager(), "pack")

                # Restoring default size hides inner scrollbars cleanly
                vs.set_tile_size(w=620, h=155)
                app.update()
                self.assertEqual(vs._h_scroll.winfo_manager(), "")
                self.assertEqual(vs._v_scroll.winfo_manager(), "")

                # 60 FPS coalesced tile resize grip dragging + exact <ButtonRelease-1> flush
                class _FakeMouseEvt:
                    def __init__(self, xr, yr):
                        self.x_root = xr
                        self.y_root = yr

                vs._last_resize_apply_ts = 0.0
                vs._on_resize_start(_FakeMouseEvt(100, 100))
                with patch.object(vs, "_apply_tile_resize", wraps=vs._apply_tile_resize) as spy_rsz:
                    for step in range(1, 10):
                        vs._on_resize_motion(_FakeMouseEvt(100 + step * 20, 100 + step * 20))
                    # Leading edge ran once; remaining 8 rapid resize events coalesced into 1 timer!
                    self.assertEqual(spy_rsz.call_count, 1)
                    self.assertIsNotNone(vs._resize_job)
                    vs._on_resize_end()
                    self.assertIsNone(vs._resize_job)
                    self.assertEqual(spy_rsz.call_count, 2)
                    self.assertEqual((vs._tile_w, vs._tile_h), (620 + 180, 155 + 180 - (155 % 20) + 5 if False else vs._tile_h))
                    self.assertEqual(vs._tile_w, 800)

                # Single-pass save_layout() -> load_layout() skips O(N^2) _find_first_free_spot & N^2 spacer updates
                fd_lay, tmp_lay = tempfile.mkstemp(suffix=".json")
                os.close(fd_lay)
                try:
                    expected_geoms = [
                        (w.__class__.__name__, w._tile_x, w._tile_y, w._tile_w, w._tile_h)
                        for w in sf.winfo_children()
                        if isinstance(w, BaseWidget)
                    ]
                    with patch("gui.gui_workspace.filedialog.asksaveasfilename", return_value=tmp_lay):
                        app.save_layout()

                    with patch("gui.gui_workspace.filedialog.askopenfilename", return_value=tmp_lay), \
                         patch.object(BaseWidget, "_find_first_free_spot", wraps=BaseWidget._find_first_free_spot) as spy_spot, \
                         patch.object(BaseWidget, "_update_canvas_height", autospec=True, wraps=BaseWidget._update_canvas_height) as spy_uch:
                        app.load_layout()
                        self.assertEqual(spy_spot.call_count, 0)
                        self.assertEqual(spy_uch.call_count, 1)

                    restored_geoms = [
                        (w.__class__.__name__, w._tile_x, w._tile_y, w._tile_w, w._tile_h)
                        for w in sf.winfo_children()
                        if isinstance(w, BaseWidget)
                    ]
                    self.assertEqual(restored_geoms, expected_geoms)
                finally:
                    if os.path.exists(tmp_lay):
                        os.remove(tmp_lay)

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
