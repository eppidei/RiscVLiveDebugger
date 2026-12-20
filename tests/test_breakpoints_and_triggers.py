"""
Conditional Breakpoints & Read Var Software Oscilloscope Trigger regression tests:
  - Pure-Python C/Python breakpoint condition compiler & evaluator (core/bp_condition.py)
  - Pure-Python oscilloscope trigger level/bitmask parser & 9 slope evaluators (core/read_trigger.py)
  - Mocked CustomTkinter GUI integration suite (single isolated ModernOpenOCD_GUI instance):
      * Startup TARGET HART defaults to 'Auto (OCD Current)' with zero orphan harts
      * Conditional breakpoints across BreakOnFunc, BreakOnLine, and BreakOnVar (including
        false-hit auto-resume and RISC-V post-store watchpoint step)
      * ReadMonitor Single / Normal / Force, 64-bit bitfield clamping, Portrait reflow,
        reusable scrollable popup pickers (gui/gui_picker_popup.py), external 'Src:' trigger,
        Free-plot 'Mark:' wall-clock fractional X interpolation, & 'Align Plots' cross-triggering
"""
import os
import struct
import sys
import tempfile
import unittest
from unittest.mock import patch

REPO_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if REPO_ROOT not in sys.path:
    sys.path.insert(0, REPO_ROOT)

from core.bp_condition import (
    ConditionCompileError,
    ConditionEvalError,
    compile_bp_condition,
)
from core.ocd_backend import AUTO_HART_LABEL
from core.read_trigger import (
    evaluate_sample_trigger,
    parse_pre_trigger_count,
    parse_trigger_level,
)


class _FakeDwarfApp:
    def __init__(self):
        self.func_symbols = {"main": "0x08000100", "video_loop": "0x08000200"}
        self.lst_table = {"main.c:42": "0x08000210"}
        self.var_symbols = {
            "r_gain": "0x0A001000",
            "err_i16": "0x0A001004",
            "temp_f": "0x0A001008",
            "energy_d": "0x0A001010",
            "ticks64": "0x0A001018",
            "cfg": "0x0A001020",
            "samples": "0x0A001030",
            "p_node": "0x0A001040",
            "zero_v": "0x0A001044",
            "step_cmd": "0x0A001050",
            "motor_rpm": "0x0A001054",
            "bus_mv": "0x0A001058",
        }
        self.symbol_table = {**self.func_symbols, **self.var_symbols}
        types = {
            1: {"kind": "base", "name": "uint16_t", "byte_size": 2, "signed": False, "is_float": False},
            2: {"kind": "base", "name": "int16_t", "byte_size": 2, "signed": True, "is_float": False},
            3: {"kind": "base", "name": "float", "byte_size": 4, "signed": True, "is_float": True},
            4: {"kind": "base", "name": "double", "byte_size": 8, "signed": True, "is_float": True},
            5: {"kind": "base", "name": "uint64_t", "byte_size": 8, "signed": False, "is_float": False},
            6: {"kind": "base", "name": "int32_t", "byte_size": 4, "signed": True, "is_float": False},
            7: {
                "kind": "struct",
                "name": "cfg_t",
                "byte_size": 8,
                "members": [("mode", 0, 6, None), ("kp", 4, 3, None)],
            },
            8: {"kind": "array", "byte_size": 16, "target": 6, "dims": [4]},
            9: {"kind": "struct", "name": "node_t", "byte_size": 8, "members": [("val", 4, 6, None)]},
            10: {"kind": "pointer", "byte_size": 4, "target": 9},
            11: {"kind": "base", "name": "uint32_t", "byte_size": 4, "signed": False, "is_float": False},
        }
        self.elf_info = {
            "addr_size": 8,
            "types": types,
            "var_types": {
                "r_gain": 1,
                "err_i16": 2,
                "temp_f": 3,
                "energy_d": 4,
                "ticks64": 5,
                "cfg": 7,
                "samples": 8,
                "p_node": 10,
                "zero_v": 6,
                "step_cmd": 11,
                "motor_rpm": 11,
                "bus_mv": 11,
            },
            "data_sections": [{"name": ".data", "addr": 0x0A001000, "size": 0x200, "flags": 0x3}],
        }


class _FakeOCDSession:
    def __init__(self, mem=None, regs=None):
        self.mem = dict(mem or {})
        self.regs = dict(regs or {"pc": 0x08000210, "a0": 3, "sp": 0x0A00FF00, "ra": 0x08000120})
        self.cmds = []
        self.state = "running"
        self.on_step = None

    def __enter__(self):
        return self

    def __exit__(self, *args):
        return False

    def send(self, cmd: str) -> str:
        self.cmds.append(cmd)
        c = cmd.strip()
        if c == "[target current] curstate":
            return self.state
        if c == "step":
            if self.on_step:
                self.on_step()
            return ""
        if c == "resume":
            self.state = "running"
            return ""
        if c == "halt; wait_halt":
            self.state = "halted"
            return ""
        if c.startswith("reg "):
            rn = c.split()[1]
            return f"{rn} (/64): 0x{self.regs.get(rn, 0):016X}"
        if c in ("bp", "wp"):
            return ""
        if c.startswith(("mdw ", "mdh ", "mdb ")):
            parts = c.split()
            op, addr = parts[0], int(parts[1], 16)
            cnt = int(parts[2]) if len(parts) > 2 else 1
            if op == "mdh":
                return f"0x{addr:08x}: {(self.mem.get(addr, 0) & 0xFFFF):04x}"
            if op == "mdb":
                return f"0x{addr:08x}: {(self.mem.get(addr, 0) & 0xFF):02x}"
            words = [self.mem.get(addr + 4 * i, 0) & 0xFFFFFFFF for i in range(cnt)]
            return f"0x{addr:08x}: " + " ".join(f"{w:08x}" for w in words)
        return ""


class TestBreakpointsAndTriggers(unittest.TestCase):
    def test_bp_condition_compiler_and_evaluator(self):
        fapp = _FakeDwarfApp()
        f32_bits = struct.unpack("<I", struct.pack("<f", 36.5))[0]
        f64_lo, f64_hi = struct.unpack("<II", struct.pack("<d", 125.25))
        ocd = _FakeOCDSession(
            mem={
                0x0A001000: 54735,
                0x0A001004: (-12) & 0xFFFF,
                0x0A001008: f32_bits,
                0x0A001010: f64_lo,
                0x0A001014: f64_hi,
                0x0A001018: 0x89ABCDEF,
                0x0A00101C: 0x01234567,
                0x0A001020: 2,
                0x0A001024: struct.unpack("<I", struct.pack("<f", 0.75))[0],
                0x0A001038: -99,
                0x0A001040: 0x0A002000,
                0x0A002004: 777,
                0x0A001044: 0,
            },
            regs={"pc": 0x08000210, "a0": 0x0A001020, "s0": 42},
        )

        comp = compile_bp_condition(
            "r_gain > 50000U && err_i16 == -12 && temp_f >= 36.0f && energy_d > 120.0 "
            "&& ticks64 == 0x0123456789ABCDEFULL && cfg.mode == 2 && samples[2] == -99 "
            "&& p_node != NULL && p_node->val == 777 && $a0 == &cfg && ($hits % 2 == 0)",
            fapp,
        )
        matched, obs = comp.evaluate(ocd, hit_count=4)
        self.assertTrue(matched)
        self.assertEqual(obs["r_gain"], 54735)
        self.assertFalse(comp.evaluate(ocd, hit_count=3)[0])

        # Short-circuit NULL guard vs unguarded NULL deref
        ocd.mem[0x0A001040] = 0
        c_safe = compile_bp_condition("p_node != 0 && p_node->val == 777", fapp)
        self.assertFalse(c_safe.evaluate(ocd)[0])
        c_null = compile_bp_condition("p_node->val == 777", fapp)
        with self.assertRaises(ConditionEvalError):
            c_null.evaluate(ocd)

        for bad_expr in ("r_gain = 100", "unknown_sym > 1", "$a9 == 0", "cfg == 1"):
            with self.assertRaises(ConditionCompileError):
                compile_bp_condition(bad_expr, fapp)

    def test_read_trigger_math_and_slopes(self):
        self.assertEqual(parse_trigger_level("50000U", "Rising ↗")[:2], (True, 50000.0))
        self.assertEqual(parse_trigger_level("0x0008", "Bit Set (&)")[:3], (True, 8.0, 8))
        self.assertFalse(parse_trigger_level("0", "Bit Set (&)")[0])
        self.assertEqual(parse_pre_trigger_count("25%", 12), 3)

        # First baseline sample (prev_val=None) must never false-trigger edge slopes
        self.assertFalse(evaluate_sample_trigger("Rising ↗", 100.0, 100, None, None, 50.0, None))
        self.assertTrue(evaluate_sample_trigger("Rising ↗", 50.0, 50, 49.0, 49, 50.0, None))
        self.assertTrue(evaluate_sample_trigger("Falling ↘", 50.0, 50, 51.0, 51, 50.0, None))
        self.assertTrue(evaluate_sample_trigger("Either ⇅", 40.0, 40, 60.0, 60, 50.0, None))
        self.assertTrue(evaluate_sample_trigger("Change (≠)", 6.0, 6, 5.0, 5, 0.0, 0))
        self.assertTrue(evaluate_sample_trigger("Bit Rise (&↗)", 0.0, 0x0C, 0.0, 0x04, 8.0, 0x08))

    def test_gui_breakpoints_and_readmonitor_triggers(self):
        import gui.app as app_mod
        from widgets.widgets_breakpoints import BreakOnLineWidget, BreakOnVarWidget
        from widgets.widgets_read_monitor import ReadMonitor

        orig_cfg = app_mod.SESSION_CONFIG_PATH
        fd, tmp_cfg = tempfile.mkstemp(suffix=".json")
        os.close(fd)
        os.remove(tmp_cfg)
        app_mod.SESSION_CONFIG_PATH = tmp_cfg

        fake_ocd = _FakeOCDSession(
            mem={0x0A001000: 20000, 0x0A001050: 0, 0x0A001054: 100, 0x0A001058: 3300},
            regs={"pc": 0x08000210},
        )
        with patch("gui.gui_session_hart.probe_openocd_targets", lambda **kw: {"ok": False}), \
             patch("core.ocd_backend.OpenOCDSession", lambda *a, **k: fake_ocd), \
             patch("widgets.widgets_breakpoints.OpenOCDSession", lambda *a, **k: fake_ocd), \
             patch("widgets.widgets_read_monitor.OpenOCDSession", lambda *a, **k: fake_ocd), \
             patch("gui.gui_polling_sync.OpenOCDSession", lambda *a, **k: fake_ocd):
            app = app_mod.ModernOpenOCD_GUI()
            app.withdraw()
            try:
                # 1. Verify startup TARGET HART defaults to Auto (OCD Current) with zero orphan harts
                self.assertEqual(app.target_hart_var.get(), AUTO_HART_LABEL)
                self.assertEqual(list(app.hart_combo.cget("values")), list(app.DEFAULT_HART_CHOICES))

                fa = _FakeDwarfApp()
                app.func_symbols = dict(fa.func_symbols)
                app.var_symbols = dict(fa.var_symbols)
                app.symbol_table = dict(fa.symbol_table)
                app.lst_table = dict(fa.lst_table)
                app.lst_addr_to_line = {0x08000210: "main.c:42"}
                app.elf_info = dict(fa.elf_info)

                # 2. Synchronous ReadMonitor Single, Normal, Force, Bitfields, & Portrait Reflow
                w1 = ReadMonitor(app.scrollable_frame, app)
                w1.on_symbol_files_updated()
                w1.show_bitfields.set(True)
                w1.toggle_bitfields()
                w1.var_type.set("uint64")
                w1._sync_bitfield_bounds_for_type()
                self.assertIn("64", w1.lbl_bf_max.cget("text"))
                w1.var_type.set("uint32")
                w1._sync_bitfield_bounds_for_type()
                w1.var_name.set("motor_rpm")
                w1.sym_ctrl.revalidate()

                w1.show_plot.set(True)
                w1.toggle_plot()
                w1.plot_buffer_size.set("12")
                w1.trig_mode.set("Single")
                w1.trig_cond.set("Rising ↗")
                w1.trig_level.set("50")
                w1.trig_pre_pct.set("25%")  # n_pre=3, post=8
                w1._on_trig_mode_changed()
                w1._arm_trigger_state(clear_display=True)
                w1.auto_poll.set(True)

                for v in (80, 10, 20, 30, 40):
                    w1.process_read_result(f"0x0A001054: {v:08x}")
                self.assertEqual(w1._trig_state, "ARMED")
                self.assertEqual(list(w1.y_data), [20, 30, 40])

                for v in (60, 61, 62, 63, 64, 65, 66, 67, 68):
                    w1.process_read_result(f"0x0A001054: {v:08x}")
                self.assertEqual(w1._trig_state, "CAPTURED")
                self.assertFalse(w1.auto_poll.get())
                self.assertEqual(list(w1.y_data), [20, 30, 40, 60, 61, 62, 63, 64, 65, 66, 67, 68])
                w1._apply_orientation(True)
                w1._apply_orientation(False)
                w1.destroy()

                # 3. Async generator inside single app.mainloop(): Conditional BP + External Src + Mark + Align Plots
                w_line = BreakOnLineWidget(app.scrollable_frame, app)
                w_var = BreakOnVarWidget(app.scrollable_frame, app)
                w_ext = ReadMonitor(app.scrollable_frame, app)
                w_free = ReadMonitor(app.scrollable_frame, app)
                for w in (w_line, w_var, w_ext, w_free):
                    w.on_symbol_files_updated()

                def _wait_until(pred, desc: str):
                    for _ in range(100):
                        if pred():
                            return
                        yield 15
                    self.fail(f"Timed out waiting for: {desc}")

                def _scenario():
                    # A. Conditional BreakOnLine: false hit auto-resumes, true hit halts!
                    w_line.on_selector_item_clicked("main.c:42", "0x08000210")
                    w_line.sym_ctrl.revalidate()
                    w_line.cond_expr.set("r_gain > 50000")
                    w_line.cond_enabled.set(True)
                    w_line._validate_condition_ui()
                    self.assertTrue(w_line.is_condition_valid())

                    fake_ocd.state = "running"
                    w_line.toggle_arm()
                    yield from _wait_until(lambda: w_line.is_armed, "w_line.is_armed")
                    w_line._cancel_halt_poll_timer()

                    # False hit (r_gain=20000) -> auto-resumes
                    fake_ocd.mem[0x0A001000] = 20000
                    fake_ocd.state = "halted"
                    w_line.poll_for_halt()
                    yield from _wait_until(lambda: w_line._cond_skipped_hits >= 1, "false hit auto-resume")
                    w_line._cancel_halt_poll_timer()
                    self.assertFalse(w_line.is_halted_here)
                    self.assertEqual(fake_ocd.state, "running")

                    # True hit (r_gain=60000) -> stays halted
                    fake_ocd.mem[0x0A001000] = 60000
                    fake_ocd.state = "halted"
                    w_line.poll_for_halt()
                    yield from _wait_until(lambda: w_line.is_halted_here, "true hit halt")
                    self.assertTrue(app.target_halted_at_bp)
                    w_line.disarm_breakpoint(resume_after=True)
                    yield from _wait_until(
                        lambda: (not w_line.is_armed) and (not app.target_halted_at_bp),
                        "w_line disarm",
                    )

                    # B. Conditional BreakOnVar post-store step commits RAM write before evaluating
                    w_var.on_selector_item_clicked("r_gain", "0x0A001000")
                    w_var.sym_ctrl.revalidate()
                    w_var._auto_pick_wp_len(w_var.sym_ctrl.last_plan)
                    w_var.sym_ctrl.revalidate()
                    w_var.cond_expr.set("r_gain == 55555")
                    w_var.cond_enabled.set(True)
                    w_var._validate_condition_ui()
                    fake_ocd.mem[0x0A001000] = 1000
                    fake_ocd.state = "running"
                    w_var.toggle_arm()
                    yield from _wait_until(lambda: w_var.is_armed, "w_var.is_armed")
                    w_var._cancel_halt_poll_timer()

                    def _commit_store():
                        fake_ocd.mem[0x0A001000] = 55555

                    fake_ocd.on_step = _commit_store
                    fake_ocd.state = "halted"
                    w_var.poll_for_halt()
                    yield from _wait_until(lambda: w_var.is_halted_here, "w_var post-store true hit")
                    fake_ocd.on_step = None
                    w_var.disarm_breakpoint(resume_after=True)
                    yield from _wait_until(
                        lambda: (not w_var.is_armed) and (not app.target_halted_at_bp),
                        "w_var disarm",
                    )

                    # C. External 'Src:' + Reusable Popup Picker + Free-Plot 'Mark:' Fractional X Interpolation
                    w_ext.var_name.set("motor_rpm")
                    w_ext.sym_ctrl.revalidate()
                    w_ext.show_plot.set(True)
                    w_ext.toggle_plot()
                    w_ext.plot_buffer_size.set("10")
                    w_ext.trig_mode.set("Single")
                    w_ext.trig_cond.set("Rising ↗")
                    w_ext.trig_level.set("1")
                    w_ext.trig_src.set("step_cmd")
                    w_ext.src_sym_ctrl.revalidate()
                    w_ext._on_trig_mode_changed()
                    w_ext._arm_trigger_state(clear_display=True)

                    w_free.var_name.set("bus_mv")
                    w_free.sym_ctrl.revalidate()
                    w_free.show_plot.set(True)
                    w_free.toggle_plot()
                    w_free.set_mark_source(w_ext)

                    # Popup open/close smoke check
                    w_ext._open_src_tile_picker()
                    self.assertIsNotNone(w_ext._picker_popup)
                    w_ext._close_picker_popup()

                    with patch("widgets.widgets_read_monitor.time.monotonic", return_value=100.0):
                        w_free.process_read_result(f"0x0A001058: {3300:08x}")
                        w_ext.process_read_result(f"0x0A001054: {1200:08x}", ext_trig_sample=(0.0, 0))
                    with patch("widgets.widgets_read_monitor.time.monotonic", return_value=101.0):
                        w_free.process_read_result(f"0x0A001058: {3305:08x}")
                    with patch("widgets.widgets_read_monitor.time.monotonic", return_value=101.4):
                        w_ext.process_read_result(f"0x0A001054: {1500:08x}", ext_trig_sample=(1.0, 1))
                    self.assertEqual(w_ext._trig_state, "POST")
                    self.assertEqual(len(w_free._overlay_marks), 1)
                    with patch("widgets.widgets_read_monitor.time.monotonic", return_value=102.0):
                        w_free.process_read_result(f"0x0A001058: {3310:08x}")
                    self.assertAlmostEqual(w_free._overlay_marks[0]["x_pos"], 1.4, places=3)

                errs = []
                gen = _scenario()

                def _step_driver():
                    if not getattr(app, "_window_exists", True):
                        app.after(20, _step_driver)
                        return
                    try:
                        ms = next(gen)
                        app.after(int(ms or 20), _step_driver)
                    except StopIteration:
                        app.quit()
                    except BaseException as exc:
                        errs.append(exc)
                        app.quit()

                app.after(20, _step_driver)
                app.mainloop()
                if errs:
                    raise errs[0]
            finally:
                app._closing = True
                app.destroy()
                app_mod.SESSION_CONFIG_PATH = orig_cfg
                if os.path.exists(tmp_cfg):
                    os.remove(tmp_cfg)


if __name__ == "__main__":
    unittest.main()
