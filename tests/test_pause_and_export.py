"""
Global Acquisition Pause/Resume & MATLAB/CSV/JSON Telemetry Exporter regression tests:
  - MATLAB identifier sanitization & time-at-X interpolation (core/telemetry_export.py)
  - SciPy (.mat) AND pure-Python Level-5 (.mat) binary writer round-trip verification via
    scipy.io.loadmat, including 64-bit unsigned integer preservation (> 2^53), trigger T=0
    relative timestamps (t0_s), Free-plot Mark: overlays, and bitfield structs
  - Header-first wide CSV (.csv) and strict RFC-8259 JSON (.json) export verification
  - Mocked CustomTkinter GUI integration suite verifying Bar 3 CAPTURE controls,
    non-destructive Pause/Resume across standalone Auto widgets and Align Plots groups,
    stale pre-pause auto-worker generation dropping, Single-trigger timestamp capture,
    workspace export while paused, and auto-clear on disable_all_auto_poll()
"""
import csv
import json
import math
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

from core.telemetry_export import (
    export_telemetry_snapshot,
    interpolate_time_at_x,
    sanitize_matlab_field,
)


class _MockOCDSession:
    """Deterministic in-memory OpenOCD TCL responder for mocked GUI polling & pause tests."""

    def __init__(self, words32: dict = None):
        self.words32 = dict(words32 or {})
        self.send_count = 0

    def __enter__(self):
        return self

    def __exit__(self, exc_type, exc_val, exc_tb):
        return False

    def send(self, cmd: str) -> str:
        self.send_count += 1
        c = cmd.strip()
        if "curstate" in c:
            return "running"
        if c in ("halt; wait_halt", "resume"):
            return ""
        parts = c.split()
        if parts and parts[0] in ("mdw", "mdh", "mdb"):
            addr = int(parts[1], 16)
            cnt = int(parts[2]) if len(parts) >= 3 else 1
            step = 1 if parts[0] == "mdb" else (2 if parts[0] == "mdh" else 4)
            vals = []
            for i in range(cnt):
                a = addr + i * step
                w = self.words32.get(a, 0)
                if parts[0] == "mdb":
                    vals.append(f"{w & 0xFF:02x}")
                elif parts[0] == "mdh":
                    vals.append(f"{w & 0xFFFF:04x}")
                else:
                    vals.append(f"{w & 0xFFFFFFFF:08x}")
            return f"0x{addr:08x}: " + " ".join(vals)
        return ""


class TestPauseAndExport(unittest.TestCase):
    def test_sanitize_matlab_field_and_interpolation(self):
        used = set()
        self.assertEqual(sanitize_matlab_field("cfg.pid.kp", used), "cfg_pid_kp")
        self.assertEqual(sanitize_matlab_field("cfg->pid.kp", used), "cfg_pid_kp_2")
        self.assertEqual(sanitize_matlab_field("0x60000000", used), "addr_0x60000000")
        self.assertEqual(sanitize_matlab_field("123_bad", used, prefix="plot"), "plot_123_bad")
        long_id = sanitize_matlab_field("a" * 90, used)
        self.assertEqual(len(long_id), 63)

        xs = [10, 11, 12, 13]
        ts = [0.0, 0.2, 0.5, 0.9]
        self.assertAlmostEqual(interpolate_time_at_x(xs, ts, 11), 0.2, places=6)
        self.assertAlmostEqual(interpolate_time_at_x(xs, ts, 11.5), 0.35, places=6)
        self.assertTrue(math.isnan(interpolate_time_at_x([], [], 1.0)))

    def test_exporters_mat_scipy_purepython_csv_and_json(self):
        # Include exact 64-bit unsigned words > 2^53 that float64 would corrupt!
        w64_a = 0xDEADBEEFCAFEBABE  # 16045690984833335038
        w64_b = 0x0123456789ABCDEF  # 81985529216486895
        w64_c = 0xFFFFFFFFFFFFFFFF  # 18446744073709551615

        snapshot = {
            "meta": {
                "exported_at": "2026-12-21T15:00:00",
                "app": "RISC-V Live Tuner & Telemetry Dashboard",
                "paused": True,
                "elf_path": "C:/fw/test.elf",
                "map_path": "",
                "lst_path": "",
                "target_hart": "mpfs.hart0_e51",
            },
            "plots": [
                {
                    "expr": "cfg.pid.out",
                    "var_type": "int32",
                    "display_fmt": "Dec",
                    "frac_bits": 0,
                    "poll_ms": 100,
                    "aligned": True,
                    "x": [4, 5, 6, 7],
                    "t_s": [0.0, 0.102, 0.205, 0.309],
                    "y": [-10.0, 25.0, 80.0, 75.0],
                    "dt_est_ms": 103.0,
                    "trig_mode": "Single",
                    "trig_state": "CAPTURED",
                    "trig_cond": "Rising ↗",
                    "trig_level": "20",
                    "trig_src": "Self",
                    "trig_x": 5,
                    "t0_s": 0.102,
                    "overlay_marks": [],
                },
                {
                    "expr": "bus_mv",
                    "var_type": "uint32",
                    "display_fmt": "Dec",
                    "frac_bits": 0,
                    "poll_ms": 100,
                    "aligned": False,
                    "x": [0, 1, 2],
                    "t_s": [0.0, 0.1, 0.2],
                    "y": [3300.0, 3295.0, float("nan")],
                    "dt_est_ms": 100.0,
                    "trig_mode": "Free",
                    "trig_state": "IDLE",
                    "trig_cond": "Rising ↗",
                    "trig_level": "1",
                    "trig_src": "Self",
                    "trig_x": None,
                    "t0_s": None,
                    "overlay_marks": [
                        {"x_pos": 1.25, "t_s": 0.125, "label": "cfg.pid.out"},
                    ],
                },
            ],
            "mem_blocks": [
                {
                    "expr": "dma_buf64",
                    "resolved_addr": "0x60000000",
                    "var_type": "uint64",
                    "display_fmt": "Hex",
                    "plot_type": "Bar",
                    "word_bits": 64,
                    "byte_offsets": [0, 8, 16],
                    "addrs": [0x60000000, 0x60000008, 0x60000010],
                    "addrs_hex": ["0x60000000", "0x60000008", "0x60000010"],
                    "values": [w64_a, w64_b, w64_c],
                    "raw_words": [w64_a, w64_b, w64_c],
                    "raw_words_dec": [str(w64_a), str(w64_b), str(w64_c)],
                    "raw_words_hex": [f"0x{w64_a:016X}", f"0x{w64_b:016X}", f"0x{w64_c:016X}"],
                }
            ],
            "scalars": [
                {
                    "widget_type": "ReadMonitor",
                    "expr": "status_reg",
                    "var_type": "uint64",
                    "display_fmt": "Hex",
                    "frac_bits": 0,
                    "has_value": True,
                    "value": float(w64_a),
                    "raw_word": w64_a,
                    "raw_word_dec": str(w64_a),
                    "raw_hex": f"0x{w64_a:016X}",
                    "formatted": f"0x{w64_a:016X}",
                    "bitfields": [
                        {"name": "enable", "range": "0", "raw": 0, "raw_hex": "0x0", "formatted": "0"},
                        {"name": "top_nibble", "range": "63:60", "raw": 0xD, "raw_hex": "0xD", "formatted": "13 (0xD)"},
                    ],
                }
            ],
        }

        with tempfile.TemporaryDirectory() as tmpdir:
            # 1. Verify BOTH SciPy savemat and Pure-Python Level-5 MAT writers via scipy.io.loadmat!
            for force_pure, expected_writer in ((False, "scipy.io.savemat"), (True, "pure_python_mat_v5")):
                mat_path = os.path.join(tmpdir, f"cap_{'pure' if force_pure else 'scipy'}.mat")
                res = export_telemetry_snapshot(snapshot, mat_path, force_pure_python_mat=force_pure)
                self.assertEqual(res["format"], "mat")
                self.assertEqual(res["writer"], expected_writer)
                self.assertTrue(os.path.isfile(mat_path))

                loaded = loadmat(mat_path, squeeze_me=True, struct_as_record=False)
                self.assertEqual(loaded["meta"].target_hart, "mpfs.hart0_e51")
                self.assertEqual(int(loaded["meta"].paused), 1)

                ch_pid = loaded["plots"].cfg_pid_out
                self.assertEqual(ch_pid.expr, "cfg.pid.out")
                np.testing.assert_allclose(ch_pid.t_s, [0.0, 0.102, 0.205, 0.309])
                np.testing.assert_allclose(ch_pid.y, [-10.0, 25.0, 80.0, 75.0])
                self.assertAlmostEqual(float(ch_pid.trig_x), 5.0)
                self.assertAlmostEqual(float(ch_pid.t0_s), 0.102)

                ch_free = loaded["plots"].bus_mv
                self.assertAlmostEqual(float(ch_free.mark_x), 1.25)
                self.assertAlmostEqual(float(ch_free.mark_t_s), 0.125)
                lbl_val = ch_free.mark_labels
                lbl_str = str(lbl_val[0]) if isinstance(lbl_val, (list, np.ndarray)) else str(lbl_val)
                self.assertEqual(lbl_str, "cfg.pid.out")

                mb = loaded["mem_blocks"].dma_buf64
                self.assertEqual(mb.raw_words.dtype, np.uint64)
                self.assertEqual(int(mb.raw_words[0]), w64_a)
                self.assertEqual(int(mb.raw_words[1]), w64_b)
                self.assertEqual(int(mb.raw_words[2]), w64_c)
                self.assertEqual(mb.values.dtype, np.uint64)
                self.assertEqual(int(mb.values[0]), w64_a)

                sc = loaded["scalars"].status_reg
                self.assertEqual(int(sc.raw_word), w64_a)
                self.assertEqual(int(sc.bitfields.top_nibble.raw), 0xD)

            # 2. Verify CSV export (header-first for MATLAB readtable / pandas)
            csv_path = os.path.join(tmpdir, "cap.csv")
            res_csv = export_telemetry_snapshot(snapshot, csv_path)
            self.assertEqual(res_csv["format"], "csv")
            with open(csv_path, "r", encoding="utf-8", newline="") as f:
                rows = list(csv.DictReader(f))
            self.assertEqual(len(rows), 4)
            self.assertEqual(rows[1]["cfg_pid_out_is_t0"], "1")
            self.assertEqual(rows[0]["dma_buf64_raw_hex"], "0xDEADBEEFCAFEBABE")
            self.assertEqual(rows[2]["bus_mv_y"], "NaN")
            self.assertEqual(rows[3]["bus_mv_y"], "")

            # 3. Verify strict RFC-8259 JSON export (NaN -> null for MATLAB jsondecode)
            json_path = os.path.join(tmpdir, "cap.json")
            res_json = export_telemetry_snapshot(snapshot, json_path)
            self.assertEqual(res_json["format"], "json")
            with open(json_path, "r", encoding="utf-8") as f:
                raw_txt = f.read()
            self.assertNotIn("NaN", raw_txt)
            parsed = json.loads(raw_txt)
            self.assertIsNone(parsed["plots"][1]["y"][2])
            self.assertEqual(parsed["mem_blocks"][0]["raw_words_hex"][0], "0xDEADBEEFCAFEBABE")
            self.assertEqual(parsed["mem_blocks"][0]["raw_words_dec"][2], str(w64_c))

    def test_gui_pause_resume_inflight_drop_and_export(self):
        """Runs the mocked CustomTkinter GUI Pause/Resume + Export test in a clean process (1 CTk root/process)."""
        proc = subprocess.run(
            [
                sys.executable,
                "-c",
                "from tests.test_pause_and_export import TestPauseAndExport; "
                "TestPauseAndExport('_isolated_gui_check')._isolated_gui_check()",
            ],
            cwd=REPO_ROOT,
            capture_output=True,
            text=True,
            timeout=45,
        )
        if proc.returncode != 0:
            self.fail(
                f"Isolated GUI Pause/Export check failed (rc={proc.returncode}):\n"
                f"STDOUT:\n{proc.stdout}\nSTDERR:\n{proc.stderr}"
            )

    def _isolated_gui_check(self):
        import gui.app as app_mod
        from widgets.widgets_read_monitor import ReadMonitor
        from widgets.widgets_telemetry import AliveLightWidget, MemBlockPlotter

        orig_cfg = app_mod.SESSION_CONFIG_PATH
        fd, tmp_cfg = tempfile.mkstemp(suffix=".json")
        os.close(fd)
        os.remove(tmp_cfg)
        app_mod.SESSION_CONFIG_PATH = tmp_cfg

        mock_ocd = _MockOCDSession(
            words32={
                0x0A001054: 10,          # motor_rpm
                0x0A001058: 3300,        # bus_mv
                0x0A001060: 1,           # heartbeat (uint8 non-zero)
                0x60000000: 0xCAFEBABE,  # 64-bit word[0] lo
                0x60000004: 0xDEADBEEF,  # 64-bit word[0] hi -> 0xDEADBEEFCAFEBABE
                0x60000008: 0x89ABCDEF,  # 64-bit word[1] lo
                0x6000000C: 0x01234567,  # 64-bit word[1] hi -> 0x0123456789ABCDEF
            }
        )

        with patch("gui.gui_session_hart.probe_openocd_targets", lambda **kw: {"ok": False}), \
             patch("core.ocd_backend.OpenOCDSession", lambda *a, **k: mock_ocd), \
             patch("widgets.widgets_read_monitor.OpenOCDSession", lambda *a, **k: mock_ocd), \
             patch("widgets.widgets_telemetry.OpenOCDSession", lambda *a, **k: mock_ocd), \
             patch("gui.gui_polling_sync.OpenOCDSession", lambda *a, **k: mock_ocd):
            app = app_mod.ModernOpenOCD_GUI()
            app.withdraw()
            errs = []

            def _exercise_gui():
                # 1. Verify Bar 3 CAPTURE capsule controls exist in initial live state
                self.assertFalse(app.acquisition_paused)
                self.assertEqual(app.btn_pause_acq.cget("text"), "⏸ Pause")
                self.assertEqual(app.btn_export_data.cget("text"), "📥 Export")

                app.var_symbols = {
                    "motor_rpm": "0x0A001054",
                    "bus_mv": "0x0A001058",
                    "heartbeat": "0x0A001060",
                }
                app.symbol_table = dict(app.var_symbols)

                # 2. Spawn ReadMonitor (Single trigger), ReadMonitor (Free), MemBlockPlotter (64b), AliveLight
                w_trig = ReadMonitor(app.scrollable_frame, app)
                w_trig.on_symbol_files_updated()
                w_trig.var_name.set("motor_rpm")
                w_trig.sym_ctrl.revalidate()
                w_trig.show_plot.set(True)
                w_trig.toggle_plot()
                w_trig.plot_buffer_size.set("10")
                w_trig.trig_mode.set("Single")
                w_trig.trig_cond.set("Rising ↗")
                w_trig.trig_level.set("50")
                w_trig.trig_pre_pct.set("25%")
                w_trig._on_trig_mode_changed()
                w_trig._arm_trigger_state(clear_display=True)
                w_trig.auto_poll.set(True)

                w_free = ReadMonitor(app.scrollable_frame, app)
                w_free.on_symbol_files_updated()
                w_free.var_name.set("bus_mv")
                w_free.sym_ctrl.revalidate()
                w_free.show_plot.set(True)
                w_free.toggle_plot()
                w_free.set_mark_source(w_trig)
                w_free.auto_poll.set(True)

                w_mem = MemBlockPlotter(app.scrollable_frame, app)
                w_mem.base_addr.set("0x60000000")
                w_mem.var_type.set("uint64")
                w_mem._sync_word_size_from_type()
                w_mem.word_count.set("2")
                w_mem.sym_ctrl.revalidate()
                w_mem.auto_poll.set(True)

                w_alive = AliveLightWidget(app.scrollable_frame, app)
                w_alive.on_symbol_files_updated()
                w_alive.var_name.set("heartbeat")
                w_alive.sym_ctrl.revalidate()
                w_alive.auto_poll.set(True)

                # Feed deterministic samples into Single-triggered plot + Free plot + MemPlotter + AliveLight
                clock_now = [100.0]
                with patch("widgets.widgets_read_monitor.time.monotonic", side_effect=lambda: clock_now[0]):
                    for val in (10, 20, 60, 70):
                        w_trig.process_read_result(f"0x0a001054: {val:08x}")
                        w_free.process_read_result("0x0a001058: 00000ce4")
                        clock_now[0] += 0.1

                # Single trigger is currently in POST state with real _x_timestamps recorded!
                self.assertEqual(w_trig._trig_state, "POST")
                self.assertEqual(len(w_trig._x_timestamps), len(w_trig.y_data))
                self.assertEqual(len(w_free._overlay_marks), 1)

                w_mem._last_resolved_addr = "0x60000000"
                w_mem.process_dump("0x60000000: cafebabe deadbeef 89abcdef 01234567")
                self.assertEqual(w_mem.last_raw_words, [0xDEADBEEFCAFEBABE, 0x0123456789ABCDEF])

                w_alive.process_read("0x0a001060: 01")
                self.assertEqual(w_alive._last_raw_val, 1)
                self.assertIn("TRUE", w_alive.status_lbl.cget("text"))

                # Schedule fake active timers on each widget (via widget.after, matching production)
                w_trig._poll_timer = w_trig.after(5000, lambda: None)
                w_free._poll_timer = w_free.after(5000, lambda: None)
                w_mem._poll_timer = w_mem.after(5000, lambda: None)
                w_alive._poll_timer = w_alive.after(5000, lambda: None)

                # 3. Click '⏸ Pause' -> freezes timers, preserves Auto switches, AliveLight state & POST trigger state
                app.toggle_pause_acquisition()
                self.assertTrue(app.acquisition_paused)
                self.assertEqual(app.btn_pause_acq.cget("text"), "▶ Resume")
                self.assertIsNone(w_trig._poll_timer)
                self.assertIsNone(w_free._poll_timer)
                self.assertIsNone(w_mem._poll_timer)
                self.assertIsNone(w_alive._poll_timer)
                self.assertTrue(w_trig.auto_poll.get())
                self.assertTrue(w_free.auto_poll.get())
                self.assertTrue(w_mem.auto_poll.get())
                self.assertTrue(w_alive.auto_poll.get())
                self.assertEqual(w_alive._last_raw_val, 1)
                self.assertIn("TRUE", w_alive.status_lbl.cget("text"))
                self.assertIn("⏸", w_trig.lbl_trig_status.cget("text"))
                self.assertEqual(w_free.lbl_trig_status.cget("text"), "⏸ Paused")

                # Auto-timer reads invoked while paused must be ignored completely (zero JTAG sends)
                prev_sends = mock_ocd.send_count
                prev_len = len(w_free.y_data)
                w_free.execute_read(from_auto=True)
                w_mem.execute_dump(from_auto=True)
                w_alive.execute_read(from_auto=True)
                app._run_read_all_auto_tick()
                app._run_synced_plot_tick()
                self.assertEqual(mock_ocd.send_count, prev_sends)
                self.assertEqual(len(w_free.y_data), prev_len)

                # 4. Export workspace while paused to .mat, .csv, and .json and verify contents
                with tempfile.TemporaryDirectory() as tmpdir:
                    mat_p = os.path.join(tmpdir, "gui_paused.mat")
                    csv_p = os.path.join(tmpdir, "gui_paused.csv")
                    json_p = os.path.join(tmpdir, "gui_paused.json")

                    info_mat = app.export_workspace_data(filepath=mat_p)
                    info_csv = app.export_workspace_data(filepath=csv_p)
                    info_json = app.export_workspace_data(filepath=json_p)

                    self.assertEqual(info_mat["num_plots"], 2)
                    self.assertEqual(info_mat["num_mem_blocks"], 1)
                    self.assertEqual(info_mat["num_scalars"], 3)
                    self.assertTrue(os.path.isfile(csv_p))
                    self.assertTrue(os.path.isfile(json_p))

                    mat_data = loadmat(mat_p, squeeze_me=True, struct_as_record=False)
                    self.assertEqual(int(mat_data["meta"].paused), 1)
                    np.testing.assert_allclose(mat_data["plots"].motor_rpm.t_s, [0.0, 0.1, 0.2, 0.3])
                    self.assertAlmostEqual(float(mat_data["plots"].motor_rpm.t0_s), 0.2)
                    self.assertEqual(
                        int(mat_data["mem_blocks"].addr_0x60000000.raw_words[0]),
                        0xDEADBEEFCAFEBABE,
                    )
                    self.assertEqual(int(mat_data["scalars"].heartbeat.value), 1)

                # 5. Click '▶ Resume' -> restores polling topology and resets _last_sample_ts baseline
                with patch.object(w_trig, "execute_read") as m_trig_rd, \
                     patch.object(w_free, "execute_read") as m_free_rd, \
                     patch.object(w_mem, "execute_dump") as m_mem_dp, \
                     patch.object(w_alive, "execute_read") as m_alive_rd:
                    app.toggle_pause_acquisition()
                    self.assertFalse(app.acquisition_paused)
                    self.assertEqual(app.btn_pause_acq.cget("text"), "⏸ Pause")
                    self.assertIsNone(w_trig._last_sample_ts)
                    self.assertIsNone(w_free._last_sample_ts)
                    m_trig_rd.assert_called_once_with(from_auto=True)
                    m_free_rd.assert_called_once_with(from_auto=True)
                    m_mem_dp.assert_called_once_with(from_auto=True)
                    m_alive_rd.assert_called_once_with(from_auto=True)

                # 6. Verify Pause -> Resume on an 'Align Plots' synced group + auto-clear on disable_all_auto_poll()
                w_trig.trig_mode.set("Free")
                w_trig._on_trig_mode_changed()
                w_mem.auto_poll.set(False)
                w_alive.auto_poll.set(False)
                with patch.object(app, "_run_synced_plot_tick") as m_sync_tick:
                    app.align_read_plots()
                    self.assertEqual(m_sync_tick.call_count, 1)
                    self.assertTrue(w_trig._plot_synced)
                    self.assertTrue(w_free._plot_synced)

                    app.pause_all_acquisition()
                    self.assertTrue(app.acquisition_paused)
                    self.assertTrue(w_trig._plot_synced)
                    self.assertTrue(w_free._plot_synced)

                    app.resume_all_acquisition()
                    self.assertFalse(app.acquisition_paused)
                    self.assertEqual(m_sync_tick.call_count, 2)

                    # Pausing again and then hitting disable_all_auto_poll() must auto-clear pause state
                    app.pause_all_acquisition()
                    self.assertTrue(app.acquisition_paused)
                    app.disable_all_auto_poll()
                    self.assertFalse(app.acquisition_paused)
                    self.assertEqual(app.btn_pause_acq.cget("text"), "⏸ Pause")

                app.update_idletasks()

            def _driver():
                if not getattr(app, "_window_exists", True):
                    app.after(20, _driver)
                    return
                try:
                    _exercise_gui()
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
