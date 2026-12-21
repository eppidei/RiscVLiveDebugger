"""
Multi-Channel ReadMonitor (1..4 Coherent Channels, Option A Pill Switcher, Color-Coded
Numerical Column, and Y: Shared | Norm Overlapping Plot) regression tests:
  - 1-channel default compactness -> adding up to 4 channels (+ Ch) & removing (− Ch)
  - Independent per-channel Type (uint32, int16, uint8), Fmt (Dec, Hex), Q-format Frac,
    and per-channel Bitfields preservation across channel switches
  - Color-coded stacked numerical column matching CHANNEL_COLORS[0..3] & partial-validity
    behavior (adding an empty channel does not lock already-valid channels)
  - Overlapping plot traces in Shared vs. Norm (0..100%) Y-axis modes + legend [min..max]
    labels & Landscape/Portrait reflow
  - Internal CH2/CH3 oscilloscope Single trigger capturing all channels synchronously
  - Integration with Read All, Breakpoint '+ Tiles' watchlist import, layout JSON
    round-trip (multi-channel + legacy 1-channel), and MATLAB .mat export
"""
import os
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import patch

import numpy as np
from scipy.io import loadmat

REPO_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if REPO_ROOT not in sys.path:
    sys.path.insert(0, REPO_ROOT)

from widgets.read_monitor_channels import CHANNEL_COLORS, MAX_READ_CHANNELS


class _MultiChMockOCD:
    def __init__(self, mem_words: dict):
        self.mem_words = dict(mem_words)
        self.halt_count = 0

    def __enter__(self):
        return self

    def __exit__(self, exc_type, exc_val, exc_tb):
        return False

    def send(self, cmd: str) -> str:
        c = cmd.strip()
        if "curstate" in c:
            return "running"
        if c == "halt; wait_halt":
            self.halt_count += 1
            return ""
        if c == "resume":
            return ""
        parts = c.split()
        if parts and parts[0] in ("mdw", "mdh", "mdb"):
            addr = int(parts[1], 16)
            cnt = int(parts[2]) if len(parts) >= 3 else 1
            step = 1 if parts[0] == "mdb" else (2 if parts[0] == "mdh" else 4)
            out = []
            for i in range(cnt):
                v = self.mem_words.get(addr + i * step, 0)
                if parts[0] == "mdb":
                    out.append(f"{v & 0xFF:02x}")
                elif parts[0] == "mdh":
                    out.append(f"{v & 0xFFFF:04x}")
                else:
                    out.append(f"{v & 0xFFFFFFFF:08x}")
            return f"0x{addr:08x}: " + " ".join(out)
        return ""


class TestMultiChannelReadMonitor(unittest.TestCase):
    def test_multichannel_read_monitor_end_to_end(self):
        """Runs the mocked CustomTkinter multi-channel ReadMonitor suite in a dedicated process."""
        proc = subprocess.run(
            [
                sys.executable,
                "-c",
                "from tests.test_multichannel_read_monitor import TestMultiChannelReadMonitor; "
                "TestMultiChannelReadMonitor('_isolated_gui_suite')._isolated_gui_suite()",
            ],
            cwd=REPO_ROOT,
            capture_output=True,
            text=True,
            timeout=45,
        )
        if proc.returncode != 0:
            self.fail(
                f"Multi-channel ReadMonitor GUI suite failed (rc={proc.returncode}):\n"
                f"STDOUT:\n{proc.stdout}\nSTDERR:\n{proc.stderr}"
            )

    def _isolated_gui_suite(self):
        import gui.app as app_mod
        from widgets.widgets_breakpoints import BreakOnFuncWidget
        from widgets.widgets_read_monitor import ReadMonitor

        orig_cfg = app_mod.SESSION_CONFIG_PATH
        fd, tmp_cfg = tempfile.mkstemp(suffix=".json")
        os.close(fd)
        os.remove(tmp_cfg)
        app_mod.SESSION_CONFIG_PATH = tmp_cfg

        mock_ocd = _MultiChMockOCD(
            {
                0x0A001000: 1500,    # motor_rpm (uint32)
                0x0A001004: 0xFFEC,  # err_i16 (int16 = -20)
                0x0A001008: 1,       # enable_flag (uint8 = 1)
                0x0A00100C: 0x00A5,  # status_reg (uint16 = 0x00A5)
            }
        )

        with patch("gui.gui_session_hart.probe_openocd_targets", lambda **kw: {"ok": False}), \
             patch("core.ocd_backend.OpenOCDSession", lambda *a, **k: mock_ocd), \
             patch("widgets.widgets_read_monitor.OpenOCDSession", lambda *a, **k: mock_ocd), \
             patch("gui.gui_polling_sync.OpenOCDSession", lambda *a, **k: mock_ocd):
            app = app_mod.ModernOpenOCD_GUI()
            app.withdraw()
            errs = []

            def _exercise():
                app.func_symbols = {"main": "0x08000100"}
                app.var_symbols = {
                    "motor_rpm": "0x0A001000",
                    "err_i16": "0x0A001004",
                    "enable_flag": "0x0A001008",
                    "status_reg": "0x0A00100C",
                }
                app.symbol_table = {**app.func_symbols, **app.var_symbols}

                # 1. Spawn 1-channel ReadMonitor -> verify compact 1-channel mode
                w = ReadMonitor(app.scrollable_frame, app)
                w.on_symbol_files_updated()
                self.assertEqual(len(w.channels), 1)
                self.assertFalse(w.is_multichannel())

                w.var_name.set("motor_rpm")
                w.var_type.set("uint32")
                w.display_fmt.set("Dec")
                w.sym_ctrl.revalidate()
                self.assertTrue(w.is_var_valid())

                # Configure CH1 bitfields to verify per-channel bitfield isolation
                w.show_bitfields.set(True)
                w.toggle_bitfields()
                w.bitfield_rows[0]["name"].set("rpm_lsb")
                w.bitfield_rows[0]["range"].set("3:0")

                # 2. Add CH2 (err_i16, int16, Dec) and CH3 (enable_flag, uint8, Hex)
                w.add_channel()
                self.assertEqual(len(w.channels), 2)
                self.assertEqual(w.active_ch_idx, 1)
                self.assertTrue(w.is_multichannel())
                # Even while CH2 is still empty, overall widget stays valid because CH1 is valid!
                self.assertTrue(w.is_var_valid())

                w.var_name.set("err_i16")
                w.var_type.set("int16")
                w.display_fmt.set("Dec")
                w.sym_ctrl.revalidate()
                w.bitfield_rows[0]["name"].set("err_sign")
                w.bitfield_rows[0]["range"].set("15")

                w.add_channel()
                self.assertEqual(len(w.channels), 3)
                self.assertEqual(w.active_ch_idx, 2)
                w.var_name.set("enable_flag")
                w.var_type.set("uint8")
                w.display_fmt.set("Hex")
                w.sym_ctrl.revalidate()

                # Add 4th channel & verify MAX_CHANNELS=4 cap, then remove 4th channel back to 3
                w.add_channel()
                self.assertEqual(len(w.channels), MAX_CHANNELS_EXPECTED := MAX_READ_CHANNELS)
                w.add_channel()  # Must be no-op at 4
                self.assertEqual(len(w.channels), MAX_CHANNELS_EXPECTED)
                w.remove_channel()
                self.assertEqual(len(w.channels), 3)

                # Verify switching back to CH1 & CH2 restores each channel's exact Type/Fmt/Bitfields
                w.select_channel(0)
                self.assertEqual(w.var_name.get(), "motor_rpm")
                self.assertEqual(w.var_type.get(), "uint32")
                self.assertEqual(w.display_fmt.get(), "Dec")
                self.assertEqual(w.bitfield_rows[0]["name"].get(), "rpm_lsb")
                self.assertEqual(w.bitfield_rows[0]["range"].get(), "3:0")

                w.select_channel(1)
                self.assertEqual(w.var_name.get(), "err_i16")
                self.assertEqual(w.var_type.get(), "int16")
                self.assertEqual(w.bitfield_rows[0]["name"].get(), "err_sign")
                self.assertEqual(w.bitfield_rows[0]["range"].get(), "15")

                w.select_channel(2)
                self.assertEqual(w.var_name.get(), "enable_flag")
                self.assertEqual(w.var_type.get(), "uint8")
                self.assertEqual(w.display_fmt.get(), "Hex")

                # 3. Enable Plot & feed 4 coherent multi-channel ticks; verify colors & Shared vs Norm Y-axis
                w.show_plot.set(True)
                w.toggle_plot()

                ticks = [
                    (1000, 0xFFEC, 0),  # 1000, -20, 0x00
                    (1500, 0xFFF6, 0),  # 1500, -10, 0x00
                    (2000, 0x0000, 1),  # 2000,   0, 0x01
                    (3000, 0x000A, 1),  # 3000, +10, 0x01
                ]
                t_clock = [50.0]
                with patch("widgets.widgets_read_monitor.time.monotonic", side_effect=lambda: t_clock[0]):
                    for rpm_v, err_u16, en_u8 in ticks:
                        w.process_multi_read_results(
                            {
                                0: ("OK", f"0x0a001000: {rpm_v:08x}"),
                                1: ("OK", f"0x0a001004: {err_u16:04x}"),
                                2: ("OK", f"0x0a001008: {en_u8:02x}"),
                            }
                        )
                        t_clock[0] += 0.1

                # Verify stacked numerical readout column texts and matching channel colors!
                self.assertEqual(len(w._multi_row_widgets), 3)
                r0, r1, r2 = w._multi_row_widgets
                self.assertEqual(r0["lbl_val"].cget("text"), "3000")
                self.assertEqual(r0["lbl_val"].cget("text_color"), CHANNEL_COLORS[0])
                self.assertEqual(r0["lbl_var"].cget("text_color"), CHANNEL_COLORS[0])

                self.assertEqual(r1["lbl_val"].cget("text"), "10")
                self.assertEqual(r1["lbl_val"].cget("text_color"), CHANNEL_COLORS[1])
                self.assertEqual(r1["lbl_var"].cget("text_color"), CHANNEL_COLORS[1])

                self.assertEqual(r2["lbl_val"].cget("text"), "0x01")
                self.assertEqual(r2["lbl_val"].cget("text_color"), CHANNEL_COLORS[2])
                self.assertEqual(r2["lbl_var"].cget("text_color"), CHANNEL_COLORS[2])

                # Shared Y-axis mode: raw engineering units plotted on ch_lines[0..2]
                self.assertEqual(w.y_axis_mode.get(), "Shared")
                np.testing.assert_allclose(w.ch_lines[0].get_ydata(), [1000.0, 1500.0, 2000.0, 3000.0])
                np.testing.assert_allclose(w.ch_lines[1].get_ydata(), [-20.0, -10.0, 0.0, 10.0])
                np.testing.assert_allclose(w.ch_lines[2].get_ydata(), [0.0, 0.0, 1.0, 1.0])
                self.assertFalse(w.ch_lines[3].get_visible())
                self.assertIsNotNone(w._plot_legend)

                # Switch to Norm (0..100%) Y-axis mode!
                w.y_axis_mode.set("Norm")
                w._on_y_axis_mode_changed()
                np.testing.assert_allclose(w.ch_lines[0].get_ydata(), [0.0, 25.0, 50.0, 100.0])
                np.testing.assert_allclose(w.ch_lines[1].get_ydata(), [0.0, 100.0 / 3.0, 200.0 / 3.0, 100.0])
                np.testing.assert_allclose(w.ch_lines[2].get_ydata(), [0.0, 0.0, 100.0, 100.0])
                self.assertEqual(w.ax.get_ylim(), (-6.0, 106.0))
                leg_texts = [t.get_text() for t in w._plot_legend.get_texts()]
                self.assertTrue(any("[1000..3000]" in s for s in leg_texts))
                self.assertTrue(any("[-20..10]" in s for s in leg_texts))

                # Test Portrait orientation reflow and back to Landscape
                w._is_vertical = True
                w._apply_orientation(True)
                w._is_vertical = False
                w._apply_orientation(False)

                # 4. Internal CH3 Single Trigger: firing on CH3 (0 -> 1) captures all 3 channels synchronously!
                w.y_axis_mode.set("Shared")
                w._on_y_axis_mode_changed()
                w.plot_buffer_size.set("12")  # get_buffer_capacity() floor is 10; 25% of 12 -> n_pre=3, T=0=1, post=8
                w.trig_mode.set("Single")
                # Out-of-range CH4 on a 3-channel tile must validate False natively in src_sym_ctrl
                w.trig_src.set("CH4")
                w.src_sym_ctrl.revalidate()
                self.assertFalse(w.src_sym_ctrl.is_valid)
                self.assertIn("CH4", w.src_sym_ctrl.validation_reason)

                # Prefix 'ch' in Src: must suggest CH1, CH2, and CH3 in autocomplete candidates!
                w.trig_src.set("ch")
                _hdr_c, src_cands = w.src_sym_ctrl._build_candidates()
                cand_inserts = [c["insert"] for c in src_cands]
                self.assertIn("CH2", cand_inserts)
                self.assertIn("CH3", cand_inserts)

                # Valid internal CH3 must validate True in src_sym_ctrl with accurate tooltip!
                w.trig_src.set("ch3")
                w._on_trig_src_committed("ch3", None, "return")
                self.assertEqual(w.trig_src.get(), "CH3")
                self.assertTrue(w.src_sym_ctrl.is_valid)
                self.assertIn("✔ Internal Trigger CH3: enable_flag", w.src_sym_ctrl._tip_obj.text)

                w.trig_cond.set("Rising ↗")
                w.trig_level.set("0.5")
                w.trig_pre_pct.set("25%")
                w._on_trig_mode_changed()
                self.assertFalse(w.has_external_trig_src())
                self.assertTrue(w.is_trig_src_valid())
                w._arm_trigger_state(clear_display=True)

                trig_seq = [
                    (1000, 0xFFF0, 0),  # discarded older pre
                    (1100, 0xFFF6, 0),  # pre[-3]
                    (1150, 0xFFF8, 0),  # pre[-2]
                    (1200, 0xFFFB, 0),  # pre[-1]
                    (2500, 0x0005, 1),  # T=0! CH3 rises 0 -> 1
                    (2600, 0x0006, 1),  # post 1
                    (2700, 0x0007, 1),  # post 2
                    (2800, 0x0008, 1),  # post 3
                    (2900, 0x0009, 1),  # post 4
                    (3000, 0x000A, 1),  # post 5
                    (3050, 0x000B, 1),  # post 6
                    (3100, 0x000C, 1),  # post 7
                    (3200, 0x000D, 1),  # post 8 -> CAPTURED (12 samples)!
                ]
                with patch("widgets.widgets_read_monitor.time.monotonic", side_effect=lambda: t_clock[0]):
                    for rpm_v, err_u16, en_u8 in trig_seq:
                        w.process_multi_read_results(
                            {
                                0: ("OK", f"0x0a001000: {rpm_v:08x}"),
                                1: ("OK", f"0x0a001004: {err_u16:04x}"),
                                2: ("OK", f"0x0a001008: {en_u8:02x}"),
                            }
                        )
                        t_clock[0] += 0.1

                expected_ch0 = [1100.0, 1150.0, 1200.0, 2500.0, 2600.0, 2700.0, 2800.0, 2900.0, 3000.0, 3050.0, 3100.0, 3200.0]
                expected_ch1 = [-10.0, -8.0, -5.0, 5.0, 6.0, 7.0, 8.0, 9.0, 10.0, 11.0, 12.0, 13.0]
                expected_ch2 = [0.0, 0.0, 0.0, 1.0, 1.0, 1.0, 1.0, 1.0, 1.0, 1.0, 1.0, 1.0]

                self.assertEqual(w._trig_state, "CAPTURED")
                self.assertEqual(list(w.channels[0]["y_data"]), expected_ch0)
                self.assertEqual(list(w.channels[1]["y_data"]), expected_ch1)
                self.assertEqual(list(w.channels[2]["y_data"]), expected_ch2)

                # 5. Breakpoint '+ Tiles' watchlist import must pull ALL 3 channels from ReadMonitor!
                bp = BreakOnFuncWidget(app.scrollable_frame, app)
                bp.on_symbol_files_updated()
                bp.add_workspace_tile_vars()
                for expected_var in ("motor_rpm", "err_i16", "enable_flag"):
                    self.assertIn(expected_var, bp.watched_vars)
                bp.destroy()

                # 6. Layout JSON get_state/set_state round-trip + legacy 1-channel backward compatibility
                saved_state = w.get_state()
                self.assertEqual(len(saved_state["channels"]), 3)

                w_restored = ReadMonitor(app.scrollable_frame, app)
                w_restored.on_symbol_files_updated()
                w_restored.set_state(saved_state)
                self.assertEqual(len(w_restored.channels), 3)
                self.assertEqual(w_restored.get_active_var_names(), ["motor_rpm", "err_i16", "enable_flag"])
                w_restored.destroy()

                w_legacy = ReadMonitor(app.scrollable_frame, app)
                w_legacy.on_symbol_files_updated()
                w_legacy.set_state({"widget_type": "read", "var_name": "status_reg", "var_type": "uint16", "display_fmt": "Hex"})
                self.assertEqual(len(w_legacy.channels), 1)
                self.assertEqual(w_legacy.var_name.get(), "status_reg")
                w_legacy.destroy()

                # 7. Verify per-channel BF Fmt isolation on inactive channels during Export + .map array stride
                w.select_channel(0)
                w.bf_display_fmt.set("Hex")
                w.select_channel(1)
                w.bf_display_fmt.set("Bin")
                snap_now = app.collect_workspace_export_snapshot()
                # Even while CH2 ('Bin') is active, CH1 ('Hex') must format rpm_lsb (3:0 of 3200=0xC80) as '0x0'!
                self.assertEqual(snap_now["scalars"][0]["bitfields"][0]["formatted"], "0x0")
                self.assertEqual(snap_now["scalars"][1]["bitfields"][0]["formatted"], "0b0")

                # Verify .map-only array stride on an inactive uint16 channel after on_symbol_files_updated()
                app.var_symbols["lut_u16"] = "0x0A002000"
                app.symbol_table["lut_u16"] = "0x0A002000"
                w_arr = ReadMonitor(app.scrollable_frame, app)
                w_arr.var_name.set("lut_u16[3]")
                w_arr.var_type.set("uint16")
                w_arr.sym_ctrl.revalidate()
                w_arr.add_channel()  # Now CH1 ('lut_u16[3]', uint16) is inactive (active_ch_idx == 1)
                w_arr.var_name.set("motor_rpm")
                w_arr.sym_ctrl.revalidate()
                w_arr.on_symbol_files_updated()
                self.assertEqual(w_arr.channels[0]["plan"]["static_addr"], "0x0A002006")
                w_arr.destroy()

                # 8. Export multi-channel ReadMonitor to MATLAB .mat and verify all 3 coherent channel structs
                with tempfile.TemporaryDirectory() as tmpdir:
                    mat_p = os.path.join(tmpdir, "multich.mat")
                    info = app.export_workspace_data(filepath=mat_p)
                    self.assertEqual(info["num_plots"], 3)
                    self.assertEqual(info["num_scalars"], 3)
                    loaded = loadmat(mat_p, squeeze_me=True, struct_as_record=False)
                    np.testing.assert_allclose(loaded["plots"].motor_rpm.y, expected_ch0)
                    np.testing.assert_allclose(loaded["plots"].err_i16.y, expected_ch1)
                    np.testing.assert_allclose(loaded["plots"].enable_flag.y, expected_ch2)
                    # Shared timestamps & trigger T=0 across all 3 channels!
                    np.testing.assert_allclose(loaded["plots"].motor_rpm.t_s, loaded["plots"].err_i16.t_s)
                    self.assertAlmostEqual(
                        float(loaded["plots"].motor_rpm.t0_s),
                        float(loaded["plots"].enable_flag.t0_s),
                    )

                # 9. Real Mapped Window Geometry Check (off-screen 1280x880 to verify zero toolbar/tile clipping)
                app.geometry("1280x880+3200+3200")
                app.deiconify()
                app.update_idletasks()
                app.update()

                cap_box = app.btn_pause_acq.master  # CAPTURE capsule on palette_bar
                palette_bar = cap_box.master
                left_capsules = [c for c in palette_bar.winfo_children() if c is not cap_box]
                max_left_edge = max(c.winfo_x() + c.winfo_width() for c in left_capsules)
                self.assertGreater(cap_box.winfo_width(), 140)
                self.assertLess(
                    max_left_edge,
                    cap_box.winfo_x(),
                    f"Bar 3 overlap: left capsules end at {max_left_edge}px >= CAPTURE x={cap_box.winfo_x()}px",
                )

                self.assertGreater(w.ch_bar_frame.winfo_height(), 20)
                self.assertGreater(w.multi_readout_frame.winfo_height(), 75)
                self.assertGreater(w.plot_ctrl_frame.winfo_height(), 22)
                self.assertLess(
                    w.ch_bar_frame.winfo_y() + w.ch_bar_frame.winfo_height(),
                    w.config_frame.winfo_y() + 4,
                )
                app.withdraw()
                app.update_idletasks()

            def _driver():
                if not getattr(app, "_window_exists", True):
                    app.after(20, _driver)
                    return
                try:
                    _exercise()
                except BaseException as exc:
                    errs.append(exc)
                finally:
                    app.quit()

            try:
                app.after(20, _driver)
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
