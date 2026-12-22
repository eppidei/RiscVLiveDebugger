# gui_polling_sync.py
import datetime
import math
import os
import re
import struct
import threading
import time
from collections import deque
from tkinter import filedialog, messagebox

from core.elf_dwarf import execute_address_plan
from core.ocd_backend import OpenOCDSession, get_effective_target_hart, parse_ocd_scalar_word
from core.ocd_logger import debug_logger
from core.telemetry_export import export_telemetry_snapshot, interpolate_time_at_x
from widgets.widgets_base import format_monitor_word, type_bit_width
from widgets.widgets_read_monitor import ReadMonitor
from widgets.widgets_telemetry import AliveLightWidget, MemBlockPlotter

debug_logger.register_module("gui_polling", __file__)


class PollingSyncMixin:
    """Batch telemetry reads, 4-layer Refresh Guard, X-axis aligned plot polling, and write-widget sync."""

    MAX_READS_PER_HALT = 16          # Max scalar commands before brief firmware resume breather
    MAX_WORDS_PER_SLICE = 128        # Max 8/16/32-bit words read in a single halt window
    MAX_HALT_SLICE_MS = 450.0        # Max wall-clock ms to hold a running CPU halted per slice (sized for USB HID JTAG)
    HALT_BREATHER_S = 0.003          # 3 ms CPU execution window between micro-halt slices
    MAX_SAFE_BATCH_WORDS = 1024      # Confirmation threshold for huge manual 'Read All' dumps
    MAX_AUTO_PLOTTER_WORDS = 256     # Safe per-plotter word cap during continuous 'Read All Auto'
    MIN_READ_ALL_AUTO_MS = 250       # Hard floor (4 Hz max) for workspace-wide 'Read All Auto'
    MAX_JTAG_DUTY_MS_PER_SEC = 650   # Max cumulative JTAG busy ms per 1s rolling window (65%)

    def _cancel_sync_plot_timer(self):
        if self._sync_plot_timer is not None:
            try:
                self.after_cancel(self._sync_plot_timer)
            except Exception:
                pass
            self._sync_plot_timer = None

    def _cancel_read_all_timer(self):
        if self._read_all_timer is not None:
            try:
                self.after_cancel(self._read_all_timer)
            except Exception:
                pass
            self._read_all_timer = None

    def has_armed_conditional_bp(self) -> bool:
        """True when at least one armed breakpoint widget has an active software-evaluated condition."""
        try:
            for w in self.scrollable_frame.winfo_children():
                if (
                    w.winfo_exists()
                    and getattr(w, "is_armed", False)
                    and not getattr(w, "is_halted_here", False)
                    and getattr(w, "_armed_cond", None) is not None
                ):
                    return True
        except Exception:
            pass
        return False

    def disable_all_auto_poll(self):
        """Disables global Read All Auto, aligned plot timers, and per-widget Auto Poll immediately."""
        self._cancel_sync_plot_timer()
        self._cancel_read_all_timer()
        if getattr(self, "acquisition_paused", False):
            self.acquisition_paused = False
            self._acq_pause_gen = getattr(self, "_acq_pause_gen", 0) + 1
            self._update_pause_button_ui()
        if self.read_all_auto.get():
            self.read_all_auto.set(False)
        for widget in self.scrollable_frame.winfo_children():
            try:
                if hasattr(widget, "_plot_synced"):
                    widget._plot_synced = False
                    widget._sync_gen = getattr(widget, "_sync_gen", 0) + 1
                if hasattr(widget, "cancel_poll_timer"):
                    widget.cancel_poll_timer()
                if hasattr(widget, "auto_poll") and widget.auto_poll.get():
                    widget.auto_poll.set(False)
                    if isinstance(widget, AliveLightWidget):
                        widget.toggle_poll()
                if isinstance(widget, ReadMonitor) and hasattr(widget, "_update_trig_ui_state"):
                    widget._update_trig_ui_state()
            except Exception:
                pass

    def stop_all_activity(self):
        """Flushes queued JTAG threads, stops all auto-polling, and disarms breakpoint timers."""
        self.abort_transfers = True
        self.target_halted_at_bp = False
        if hasattr(self, "scrollable_frame") and hasattr(self.scrollable_frame, "cancel_pending_scroll"):
            self.scrollable_frame.cancel_pending_scroll()
        self.disable_all_auto_poll()
        for widget in self.scrollable_frame.winfo_children():
            if getattr(widget, "is_armed", False) or getattr(widget, "is_halted_here", False):
                if hasattr(widget, "force_disarm_local"):
                    widget.force_disarm_local()
                else:
                    widget.is_armed = False
                    widget.is_halted_here = False

    # --- PLOT X-AXIS ALIGNMENT & SINGLE-HALT LOCKSTEP POLLING ---
    def align_read_plots(self):
        """Aligns newer active ReadMonitor plots to the oldest running master plot and locks their polling tick."""
        if self.read_all_auto.get():
            self._cancel_read_all_timer()
            self.read_all_auto.set(False)
            self.log_msg("Align Plots: Paused global 'Read All Auto' so aligned plots own the polling loop.")

        self.abort_transfers = False

        raw_candidates = [
            w for w in self.scrollable_frame.winfo_children()
            if isinstance(w, ReadMonitor)
            and w.winfo_exists()
            and w.show_plot.get()
            and w.auto_poll.get()
        ]

        candidates = []
        for w in raw_candidates:
            specs = w.get_channel_read_specs()
            if any(plan is not None for _, _, _, plan, _ in specs):
                candidates.append(w)
            else:
                first_err = next((em for _, _, _, _, em in specs if em), None)
                w.show_special_status("ERR", "#FF5252")
                w.auto_poll.set(False)
                w._plot_synced = False
                w.cancel_poll_timer()
                self.log_msg(f"Align Plots Skip: {first_err or f'{w.var_name.get()!r} is invalid.'}")

        if len(candidates) < 2:
            self.log_msg("Align Plots: Enable both 'Plot' and 'Auto' on at least two valid Read Var widgets first.")
            return

        self._cancel_sync_plot_timer()

        trig_candidates = [w for w in candidates if w.trig_mode.get() in ("Single", "Normal")]
        synced_existing = [w for w in candidates if w._plot_synced and len(w.y_data) > 0]
        if trig_candidates:
            master = trig_candidates[0]
        elif synced_existing:
            master = min(synced_existing, key=lambda w: w._poll_start_time)
        else:
            master = min(candidates, key=lambda w: w._poll_start_time)

        buf_sz = master.get_buffer_capacity()
        interval = master.get_poll_interval_ms()
        master_x = list(master.x_data)
        master_sample_idx = master._sample_idx

        newly_aligned = 0
        for w in candidates:
            w.cancel_poll_timer()
            w._sync_gen += 1

            if w is master or (w._plot_synced and list(w.x_data) == master_x):
                w._plot_synced = True
                if w.x_data.maxlen != buf_sz or w.y_data.maxlen != buf_sz:
                    w.plot_buffer_size.set(str(buf_sz))
                    w.x_data = deque(w.x_data, maxlen=buf_sz)
                    for ch in w.channels:
                        ch["y_data"] = deque(ch["y_data"], maxlen=buf_sz)
                    w.y_data = w.channels[0]["y_data"]
                w.poll_interval.set(str(interval))
                w.update_plot_visuals()
            else:
                w.plot_buffer_size.set(str(buf_sz))
                w.poll_interval.set(str(interval))
                w.x_data = deque(master_x, maxlen=buf_sz)
                for ch in w.channels:
                    ch["y_data"] = deque([float("nan")] * len(master_x), maxlen=buf_sz)
                w.y_data = w.channels[0]["y_data"]
                w._x_timestamps = deque(master._x_timestamps, maxlen=buf_sz)
                w._sample_idx = master_sample_idx
                w._plot_synced = True
                w.update_plot_visuals()
                newly_aligned += 1

        self._sync_plot_interval = interval
        if master.trig_mode.get() in ("Single", "Normal"):
            lvl_ok, _, _, _ = master._get_parsed_trig_level()
            if lvl_ok:
                master._arm_trigger_state(clear_display=(master.trig_mode.get() == "Single"))
                master._update_trig_ui_state()
        self.log_msg(
            f"Aligned {len(candidates)} plots ({newly_aligned} newly joined) to master "
            f"'{master.var_name.get()}' at X={master_sample_idx} ({interval} ms, buffer={buf_sz})."
        )
        if getattr(self, "acquisition_paused", False):
            self.log_msg("[Capture] Aligned plots configured while paused — click '▶ Resume' to start lockstep polling.")
        else:
            self._run_synced_plot_tick()

    def _get_synced_plot_widgets(self):
        return [
            w for w in self.scrollable_frame.winfo_children()
            if isinstance(w, ReadMonitor) and w.winfo_exists() and w._plot_synced and w.show_plot.get()
        ]

    def sync_aligned_followers_on_arm(self, master_w, n_pre: int, master_mode: str, clear_display: bool):
        start_x = master_w._sample_idx
        for w in self._get_synced_plot_widgets():
            if w is not master_w and w.trig_mode.get() == "Free":
                w._follower_sync_arm(n_pre=n_pre, master_mode=master_mode, clear_display=clear_display, start_x=start_x)

    def release_aligned_followers(self, master_w):
        others_active = any(
            w is not master_w and w.trig_mode.get() in ("Single", "Normal")
            for w in self._get_synced_plot_widgets()
        )
        if not others_active:
            for w in self._get_synced_plot_widgets():
                if w is not master_w and getattr(w, "_follower_trig_active", False):
                    w._follower_sync_release()

    def restart_aligned_group_for_trigger(self, master_w):
        peers = self._get_synced_plot_widgets()
        if len(peers) < 2:
            master_w._plot_synced = False
            master_w.auto_poll.set(True)
            master_w.toggle_poll()
            return
        self.abort_transfers = False
        self._cancel_sync_plot_timer()
        for w in peers:
            w.cancel_poll_timer()
            if not w.auto_poll.get():
                w.auto_poll.set(True)
            w._update_trig_ui_state()
        self._sync_plot_interval = master_w.get_poll_interval_ms()
        if not getattr(self, "acquisition_paused", False):
            self._run_synced_plot_tick()

    # --- TRIGGER EVENT PUB/SUB & SCROLLABLE 'MARK:' CATALOG FOR FREE-RUNNING PLOTS ---
    def get_trigger_source_catalog(self, exclude_widget=None) -> list:
        """Returns catalog entries of other ReadMonitor and Breakpoint tiles for the scrollable 'Mark:' picker."""
        catalog = []
        r_idx = 0
        bp_idx = 0
        for w in self.scrollable_frame.winfo_children():
            if not w.winfo_exists() or w is exclude_widget:
                continue
            if isinstance(w, ReadMonitor):
                r_idx += 1
                names = w.get_active_var_names()
                nm = names[0] if names else (w.var_name.get().strip() or f"ReadVar#{r_idx}")
                disp_nm = "+".join(names) if len(names) > 1 else nm
                tm = w.trig_mode.get()
                if tm != "Free":
                    raw_s = w.trig_src.get().strip()
                    src_s = f" (Src: {raw_s})" if (raw_s and raw_s.lower() != "self") else ""
                    lvl_s = "" if w.trig_cond.get() == "Change (≠)" else f" {w.trig_level.get()}"
                    desc = f"{tm}: {w.trig_cond.get()}{lvl_s}{src_s}"
                    fg = "#69F0AE" if w._trig_state in ("ARMED", "POST") else "#80DEEA"
                    bullet = "●"
                else:
                    desc = "Free (set Single/Normal on tile to emit marks)"
                    fg = "#B0BEC5"
                    bullet = "○"
                catalog.append(
                    {
                        "label": f"{bullet} [Read #{r_idx}] {disp_nm}  —  {desc}",
                        "spec": f"var:{nm}",
                        "widget": w,
                        "fg": fg,
                    }
                )
            elif hasattr(w, "get_current_target_key") and hasattr(w, "is_armed"):
                bp_idx += 1
                tgt = w.get_current_target_key() or f"BP#{bp_idx}"
                cls_tag = w.__class__.__name__.replace("BreakOn", "").replace("Widget", "")
                st_s = "Armed" if getattr(w, "is_armed", False) else "Disarmed"
                cond_s = f", If: {w.cond_expr.get().strip()}" if getattr(w, "has_active_condition", lambda: False)() else ""
                catalog.append(
                    {
                        "label": f"⚡ [BP {cls_tag} #{bp_idx}] {tgt}  —  {st_s}{cond_s}",
                        "spec": f"bp:{tgt}",
                        "widget": w,
                        "fg": "#FFAB91" if getattr(w, "is_armed", False) else "#B0BEC5",
                    }
                )
        return catalog

    def find_widget_by_mark_spec(self, spec: str, exclude_widget=None):
        if not spec or spec in ("none", "*ALL*"):
            return None
        for w in self.scrollable_frame.winfo_children():
            if not w.winfo_exists() or w is exclude_widget:
                continue
            if spec.startswith("var:") and isinstance(w, ReadMonitor):
                if spec[4:] in w.get_active_var_names():
                    return w
            elif spec.startswith("bp:") and hasattr(w, "get_current_target_key"):
                if w.get_current_target_key() == spec[3:]:
                    return w
        return None

    def notify_trigger_event(self, source_widget, label: str, timestamp: float = None):
        """Broadcasts a trigger firing event to all Free-running ReadMonitor plots subscribed via 'Mark:'."""
        ts = float(timestamp if timestamp is not None else time.monotonic())
        for w in self.scrollable_frame.winfo_children():
            if isinstance(w, ReadMonitor) and w.winfo_exists() and w is not source_widget:
                w.record_external_trigger_mark(source_widget, label, event_ts=ts)

    # --- REFRESH-TIME SAFETY GUARD & BATCH READ / AUTO-POLL ENGINE ---
    def _sanitize_read_all_interval(self, log_clamp: bool = False) -> int:
        raw = self.read_all_interval.get().strip()
        try:
            val = int(raw)
        except ValueError:
            self.read_all_interval.set("1000")
            if log_clamp:
                self.log_msg("Read All Auto: Invalid period — reset to safe default 1000 ms.")
            return 1000

        if val < self.MIN_READ_ALL_AUTO_MS:
            self.read_all_interval.set(str(self.MIN_READ_ALL_AUTO_MS))
            if log_clamp:
                self.log_msg(
                    f"[Refresh Guard] Clamped Read All Auto period to {self.MIN_READ_ALL_AUTO_MS} ms minimum "
                    "to prevent JTAG bus saturation and CPU starvation."
                )
            return self.MIN_READ_ALL_AUTO_MS

        if val > 60000:
            self.read_all_interval.set("60000")
            return 60000
        return val

    def toggle_read_all_auto(self):
        """Enables/disables periodic global Read All with explicit hardware usage warnings and safeguards."""
        if not self.read_all_auto.get():
            self._cancel_read_all_timer()
            self._read_all_fail_streak = 0
            self._read_all_overrun_streak = 0
            self.log_msg("Read All Auto-Poll stopped.")
            return

        if getattr(self, "session_detached", False):
            self.read_all_auto.set(False)
            self.log_msg("Read All Auto blocked: OpenOCD session is detached. Click 'Resume Session' first.")
            return

        if self.target_halted_at_bp:
            self.read_all_auto.set(False)
            self.log_msg(
                "Read All Auto blocked: Target is currently halted at a breakpoint (use one-shot 'Read All')."
            )
            return

        monitors = [
            w for w in self.scrollable_frame.winfo_children()
            if w.winfo_exists() and isinstance(w, (ReadMonitor, AliveLightWidget, MemBlockPlotter))
        ]
        if not monitors:
            self.read_all_auto.set(False)
            self.log_msg("Read All Auto: Add at least one Read Var, Alive Light, or Mem Plotter widget first.")
            return

        interval_ms = self._sanitize_read_all_interval(log_clamp=True)

        # 1. Explicit Usage Limitations Confirmation (first enable per session, or whenever < 500 ms)
        if not self._read_all_warned_once or interval_ms < 500:
            rate_warn = (
                f"\n⚠ Fast global rate selected ({interval_ms} ms): 1000 ms+ is recommended for real-time loops.\n"
                if interval_ms < 500
                else ""
            )
            ok = messagebox.askokcancel(
                "Read All Auto-Poll — Target Usage Limitations",
                "Enabling global Read All Auto-Poll will periodically halt, read, and resume the target CPU.\n"
                f"{rate_warn}\n"
                "PLEASE VERIFY BEFORE CONTINUING:\n"
                "1. CPU Micro-Stutters (Non-SBA Cores): On PolarFire Mi-V, memory reads execute via the "
                "Debug Program Buffer and briefly pause PWM/PID/ISR loops each cycle.\n"
                "2. Hardware Watchdogs (WDT): Ensure your WDT timeout has sufficient margin for periodic micro-halts.\n"
                "3. Peripheral Side-Effects: Do NOT poll clear-on-read status registers or hardware FIFOs.\n"
                "4. Multi-Slice Snapshots: Large batches slice across 3 ms breathers and are not single-cycle coherent "
                "(use Breakpoints for cycle-exact freeze-frames).\n\n"
                f"Start Read All Auto-Poll at {interval_ms} ms?",
            )
            if not ok:
                self.read_all_auto.set(False)
                return
            self._read_all_warned_once = True

        # 2. Heavy MemBlockPlotter Guard (> 256 words)
        heavy_plotters = []
        for w in monitors:
            if isinstance(w, MemBlockPlotter):
                try:
                    cnt = max(1, int(w.word_count.get()))
                except ValueError:
                    cnt = 64
                if cnt > self.MAX_AUTO_PLOTTER_WORDS:
                    heavy_plotters.append((w.base_addr.get().strip() or "Plotter", cnt))

        self._read_all_allow_heavy_plotters = False
        self._read_all_skipped_plotters_logged.clear()

        if heavy_plotters:
            desc = ", ".join(f"{nm} ({c}w)" for nm, c in heavy_plotters[:3])
            choice = messagebox.askyesnocancel(
                "Heavy Mem Plotter Detected — Protect Real-Time Loop?",
                f"Large Mem Plotter dump(s) detected: {desc}.\n\n"
                "Polling large memory arrays continuously can saturate JTAG bandwidth and increase CPU halt jitter.\n\n"
                f"• YES (Recommended): Skip Mem Plotters > {self.MAX_AUTO_PLOTTER_WORDS} words during automatic ticks "
                "(poll scalar variables & small buffers only).\n"
                "• NO: Include all Mem Plotters anyway (sliced into 128-word micro-halts).\n"
                "• CANCEL: Abort Read All Auto-Poll.",
            )
            if choice is None:
                self.read_all_auto.set(False)
                return
            self._read_all_allow_heavy_plotters = not bool(choice)

        # 3. Consolidate any active individual widget Auto-Poll / Aligned-Plot timers to prevent double halts
        self._cancel_sync_plot_timer()
        paused_indep = 0
        for w in monitors:
            if hasattr(w, "_plot_synced") and w._plot_synced:
                w._plot_synced = False
                w._sync_gen += 1
            if hasattr(w, "cancel_poll_timer"):
                w.cancel_poll_timer()
            if hasattr(w, "auto_poll") and w.auto_poll.get():
                w.auto_poll.set(False)
                paused_indep += 1

        if paused_indep:
            self.log_msg(
                f"[Read All Auto] Consolidated {paused_indep} individual Auto-Poll widget(s) into the unified batch loop."
            )

        self.abort_transfers = False
        self._read_all_fail_streak = 0
        self._read_all_overrun_streak = 0
        if getattr(self, "acquisition_paused", False):
            self.log_msg(
                f"[Capture] Read All Auto armed @ {interval_ms} ms while paused — "
                "click '▶ Resume' to start polling."
            )
            return
        self.log_msg(
            f"[Read All Auto] Active @ {interval_ms} ms (micro-halt guard: <={self.MAX_READS_PER_HALT} reads / "
            f"<={self.MAX_WORDS_PER_SLICE} words / <={int(self.MAX_HALT_SLICE_MS)} ms per halt)."
        )
        self._run_read_all_auto_tick()

    def _run_read_all_auto_tick(self):
        self._read_all_timer = None
        if (
            not self.read_all_auto.get()
            or self.abort_transfers
            or getattr(self, "session_detached", False)
            or getattr(self, "acquisition_paused", False)
        ):
            return
        if self.target_halted_at_bp:
            self.read_all_auto.set(False)
            return
        if self._read_all_busy:
            # Natural backpressure: never stack overlapping batch threads
            self._read_all_timer = self.after(self._sanitize_read_all_interval(), self._run_read_all_auto_tick)
            return
        self.read_all_widgets(from_auto_tick=True)

    def _record_jtag_busy_window(self, jtag_ms: float):
        """Tracks rolling 1-second cumulative JTAG lock/halt time on the GUI thread."""
        now = time.monotonic()
        self._jtag_busy_history.append((now, max(0.0, float(jtag_ms))))
        cutoff = now - 1.0
        while self._jtag_busy_history and self._jtag_busy_history[0][0] < cutoff:
            self._jtag_busy_history.popleft()

        if (now - self._last_global_throttle_ts) < 2.0 or len(self._jtag_busy_history) < 3:
            return

        span_s = now - self._jtag_busy_history[0][0]
        if span_s < 0.75:
            return

        busy_ms_per_sec = sum(ms for _, ms in self._jtag_busy_history) / max(0.75, span_s)
        if busy_ms_per_sec <= self.MAX_JTAG_DUTY_MS_PER_SEC:
            return

        active_pollers = [
            w for w in self.scrollable_frame.winfo_children()
            if w.winfo_exists() and hasattr(w, "auto_poll") and w.auto_poll.get()
        ]
        scaled_any = False

        if self.read_all_auto.get():
            cur_ra = self._sanitize_read_all_interval()
            new_ra = min(60000, max(cur_ra + 100, int(math.ceil((cur_ra * 1.5) / 50.0) * 50)))
            self.read_all_interval.set(str(new_ra))
            scaled_any = True

        for w in active_pollers:
            try:
                cur_ms = max(50, int(w.poll_interval.get()))
            except ValueError:
                cur_ms = 500
            new_ms = min(10000, max(cur_ms + 50, int(math.ceil((cur_ms * 1.5) / 50.0) * 50)))
            w.poll_interval.set(str(new_ms))
            scaled_any = True

        if not scaled_any:
            return

        self._last_global_throttle_ts = now
        if self._sync_plot_timer is not None or self._sync_plot_busy:
            self._sync_plot_interval = min(
                10000,
                max(self._sync_plot_interval + 50, int(math.ceil((self._sync_plot_interval * 1.5) / 50.0) * 50)),
            )

        self.log_msg(
            f"[Refresh Guard] High aggregate JTAG load ({busy_ms_per_sec:.0f} ms/s > 65% bus time). "
            "Auto-scaled active poll period(s) by 1.5x to protect target CPU."
        )

    def notify_auto_poll_started(self, widget):
        """Warns if individual widget Auto-Poll is turned on alongside global Read All Auto or >6 widgets."""
        widget._fail_streak = 0
        widget._overrun_streak = 0
        if self.read_all_auto.get():
            self.log_msg(
                "[Refresh Guard] Note: Global 'Read All Auto' is already active — running individual widget "
                "Auto-Poll simultaneously adds extra CPU halts."
            )
            return
        indep_pollers = [
            w for w in self.scrollable_frame.winfo_children()
            if w.winfo_exists()
            and hasattr(w, "auto_poll")
            and w.auto_poll.get()
            and not getattr(w, "_plot_synced", False)
        ]
        if len(indep_pollers) > 6:
            self.log_msg(
                f"[Refresh Guard] {len(indep_pollers)} independent Auto-Poll widgets active "
                "(each halts CPU separately). Tip: Use 'Read All + Auto' or 'Align Plots' to batch reads."
            )

    def record_refresh_metrics(
        self, widget, label: str, interval_ms: int, cycle_ms: float, jtag_ms: float, success: bool
    ):
        """Evaluates single-widget refresh health, auto-throttling overruns and pausing dead links."""
        if not widget.winfo_exists():
            return

        self._record_jtag_busy_window(jtag_ms)

        if not success:
            streak = getattr(widget, "_fail_streak", 0) + 1
            widget._fail_streak = streak
            if streak >= 3 and hasattr(widget, "auto_poll") and widget.auto_poll.get():
                widget._fail_streak = 0
                widget.auto_poll.set(False)
                if hasattr(widget, "cancel_poll_timer"):
                    widget.cancel_poll_timer()
                if isinstance(widget, AliveLightWidget):
                    widget.set_error("Comm Error")
                elif hasattr(widget, "value_label"):
                    widget.value_label.configure(text="ERR")
                self.log_msg(
                    f"[Refresh Guard] Paused Auto-Poll on '{label}' after 3 consecutive JTAG read failures."
                )
            return

        widget._fail_streak = 0
        if not (hasattr(widget, "auto_poll") and widget.auto_poll.get()):
            widget._overrun_streak = 0
            return

        if cycle_ms > 0.80 * interval_ms:
            ostreak = getattr(widget, "_overrun_streak", 0) + 1
            widget._overrun_streak = ostreak
            if ostreak >= 3:
                widget._overrun_streak = 0
                new_ms = min(10000, max(interval_ms + 50, int(math.ceil((cycle_ms / 0.45) / 50.0) * 50)))
                widget.poll_interval.set(str(new_ms))
                self.log_msg(
                    f"[Refresh Guard] '{label}' refresh took {cycle_ms:.0f} ms (>{interval_ms} ms budget). "
                    f"Auto-throttled poll period to {new_ms} ms to prevent JTAG saturation."
                )
        else:
            widget._overrun_streak = 0

    def read_all_widgets(self, halted_only: bool = False, silent: bool = False, from_auto_tick: bool = False):
        """Reads all ReadMonitor, AliveLight, and MemBlockPlotter widgets with micro-halt slicing."""
        quiet_ok = silent or from_auto_tick
        if from_auto_tick and getattr(self, "acquisition_paused", False):
            return

        if getattr(self, "session_detached", False):
            if from_auto_tick:
                self.read_all_auto.set(False)
                self._cancel_read_all_timer()
            if not silent:
                self.log_msg("Read All blocked: OpenOCD session is detached. Click 'Resume Session' first.")
            return

        if self._read_all_busy:
            if not quiet_ok:
                self.log_msg("Read All: A batch read is already in progress.")
            return

        if not halted_only and not quiet_ok:
            self.abort_transfers = False

        read_widgets = [
            w for w in self.scrollable_frame.winfo_children()
            if w.winfo_exists() and isinstance(w, (ReadMonitor, AliveLightWidget, MemBlockPlotter))
        ]
        if not read_widgets:
            if from_auto_tick:
                self.read_all_auto.set(False)
                self._cancel_read_all_timer()
                self.log_msg("Read All Auto stopped: No monitor widgets remaining on the workspace.")
            elif not silent:
                self.log_msg("Read All: No Read Var, Alive Light, or Mem Plotter widgets on the workspace.")
            return

        unique_keys = []
        seen = set()
        dyn_plans = {}
        widget_jobs = []
        ext_trig_jobs = {}
        total_words = 0

        for w in read_widgets:
            if isinstance(w, ReadMonitor):
                ch_specs = w.get_channel_read_specs()
                ch_job_map = {}  # {ch_idx: ("scalar", key) | ("dyn_ptr", key) | ("align_err", None)}
                first_err = None
                for ch_idx, raw_name, eb, plan, err_msg in ch_specs:
                    if not plan:
                        if err_msg and first_err is None:
                            first_err = err_msg
                        continue
                    cmd = "mdb" if eb == 1 else ("mdh" if eb == 2 else "mdw")
                    sc_cnt = 2 if eb == 8 else 1
                    access_align = min(eb, 4)
                    if plan["is_static"]:
                        if access_align > 1 and (int(plan["static_addr"], 16) % access_align) != 0:
                            w.show_special_status("ALIGN", "#FFB74D", ch_idx=ch_idx)
                            ch_job_map[ch_idx] = ("align_err", None)
                            continue
                        key = ("scalar", plan["static_addr"], cmd, sc_cnt)
                        ch_job_map[ch_idx] = ("scalar", key)
                        if key not in seen:
                            seen.add(key)
                            unique_keys.append(key)
                            total_words += sc_cnt
                    else:
                        key = ("dyn_ptr", (id(w), ch_idx), cmd, eb)
                        dyn_plans[key] = plan
                        ch_job_map[ch_idx] = ("dyn_ptr", key)
                        unique_keys.append(key)
                        total_words += 1 + sc_cnt

                valid_ch_jobs = {ci: kv for ci, kv in ch_job_map.items() if kv[0] != "align_err"}
                if not valid_ch_jobs:
                    if not ch_job_map:
                        w.show_special_status("ERR", "#FF5252")
                        w.auto_poll.set(False)
                        w._plot_synced = False
                        w.cancel_poll_timer()
                        if not quiet_ok:
                            self.log_msg(first_err or f"Read All Skip: '{w.var_name.get()}' is invalid.")
                    continue
                widget_jobs.append((w, "read_multi", ch_job_map, w._sync_gen))

                ext_spec = w.get_external_trig_read_spec()
                if ext_spec is not None:
                    e_plan, e_bits, e_vtype = ext_spec
                    e_eb = max(1, e_bits // 8)
                    e_cmd = "mdb" if e_eb == 1 else ("mdh" if e_eb == 2 else "mdw")
                    e_cnt = 2 if e_eb == 8 else 1
                    e_align = min(e_eb, 4)
                    if e_plan["is_static"]:
                        if e_align == 1 or (int(e_plan["static_addr"], 16) % e_align) == 0:
                            ekey = ("scalar", e_plan["static_addr"], e_cmd, e_cnt)
                            ext_trig_jobs[w] = ("scalar", ekey, e_bits, e_vtype)
                            if ekey not in seen:
                                seen.add(ekey)
                                unique_keys.append(ekey)
                                total_words += e_cnt
                    else:
                        ekey = ("dyn_ptr", ("ext", id(w)), e_cmd, e_eb)
                        dyn_plans[ekey] = e_plan
                        ext_trig_jobs[w] = ("dyn_ptr", ekey, e_bits, e_vtype)
                        unique_keys.append(ekey)
                        total_words += 1 + e_cnt

            elif isinstance(w, AliveLightWidget):
                raw_name = w.var_name.get()
                addr, err_msg = (
                    w.resolve_target_addr(raw_name)
                    if hasattr(w, "resolve_target_addr")
                    else (w.get_resolved_addr(raw_name), None)
                )
                if not addr:
                    w.set_error("Invalid Address")
                    w.auto_poll.set(False)
                    if hasattr(w, "cancel_poll_timer"):
                        w.cancel_poll_timer()
                    if not quiet_ok:
                        self.log_msg(err_msg or f"Read All Skip: '{raw_name}' is invalid.")
                    continue
                vt = w.var_type.get()
                eb_al = 1 if "8" in vt else (2 if "16" in vt else (8 if "64" in vt else 4))
                align_al = min(eb_al, 4)
                if align_al > 1 and (int(addr, 16) % align_al) != 0:
                    w.set_error("Unaligned Addr")
                    w.auto_poll.set(False)
                    if hasattr(w, "cancel_poll_timer"):
                        w.cancel_poll_timer()
                    continue
                cmd = "mdb" if "8" in vt else ("mdh" if "16" in vt else "mdw")
                sc_cnt = 2 if "64" in vt else 1
                key = ("scalar", addr, cmd, sc_cnt)
                widget_jobs.append((w, "alive", key, 0))
                if key not in seen:
                    seen.add(key)
                    unique_keys.append(key)
                    total_words += sc_cnt

            elif isinstance(w, MemBlockPlotter):
                raw_name = w.base_addr.get()
                addr, err_msg = (
                    w.resolve_target_addr(raw_name)
                    if hasattr(w, "resolve_target_addr")
                    else (w.get_resolved_addr(raw_name), None)
                )
                if not addr:
                    w.auto_poll.set(False)
                    if hasattr(w, "cancel_poll_timer"):
                        w.cancel_poll_timer()
                    if not quiet_ok:
                        self.log_msg(err_msg or f"Read All Skip: Plotter '{raw_name}' is invalid.")
                    continue
                try:
                    cnt = max(1, int(w.word_count.get()))
                except ValueError:
                    cnt = 64

                # Protect continuous Read All Auto from newly added or oversized block dumps
                if from_auto_tick and not self._read_all_allow_heavy_plotters and cnt > self.MAX_AUTO_PLOTTER_WORDS:
                    if id(w) not in self._read_all_skipped_plotters_logged:
                        self._read_all_skipped_plotters_logged.add(id(w))
                        self.log_msg(
                            f"[Refresh Guard] Skipping heavy Mem Plotter '{raw_name.strip()}' ({cnt} words > "
                            f"{self.MAX_AUTO_PLOTTER_WORDS}w auto cap) during Read All Auto. "
                            "Use manual 'Read All' or 'Dump & Plot' for large buffers."
                        )
                    continue

                ws = w._sync_word_size_from_type() if hasattr(w, "_sync_word_size_from_type") else w.word_size.get()
                eb_pl = 1 if ws == "8" else (2 if ws == "16" else (8 if ws == "64" else 4))
                align_pl = min(eb_pl, 4)
                if align_pl > 1 and (int(addr, 16) % align_pl) != 0:
                    w.auto_poll.set(False)
                    if hasattr(w, "cancel_poll_timer"):
                        w.cancel_poll_timer()
                    w.inspect_lbl.configure(
                        text=f"Alignment Guard: {addr} is not {align_pl}B-aligned for {w.var_type.get()}",
                        text_color="#FFB74D",
                    )
                    continue
                cmd = "mdb" if ws == "8" else ("mdh" if ws == "16" else "mdw")
                ocd_cnt = cnt * 2 if ws == "64" else cnt
                key = ("block", addr, cmd, ocd_cnt, ws == "64")
                widget_jobs.append((w, "plotter", key, 0))
                if key not in seen:
                    seen.add(key)
                    unique_keys.append(key)
                    total_words += ocd_cnt

        if not widget_jobs:
            if from_auto_tick:
                self.read_all_auto.set(False)
                self._cancel_read_all_timer()
                self.log_msg("Read All Auto stopped: No valid/eligible widgets to poll.")
            return

        if (
            not halted_only
            and not quiet_ok
            and not self.target_halted_at_bp
            and total_words > self.MAX_SAFE_BATCH_WORDS
        ):
            proceed = messagebox.askyesno(
                "Refresh Safety Check — Large JTAG Read",
                f"Read All is about to fetch {total_words} words across {len(widget_jobs)} widget(s).\n\n"
                f"Reads will be sliced into micro-halts (max {self.MAX_WORDS_PER_SLICE} words / "
                f"{int(self.MAX_HALT_SLICE_MS)} ms per halt) to protect watchdogs and control loops, "
                "but very large dumps can still introduce real-time jitter.\n\n"
                "Proceed with Read All?",
            )
            if not proceed:
                return

        self._read_all_busy = True
        pause_gen = getattr(self, "_acq_pause_gen", 0)
        if not from_auto_tick and hasattr(self, "btn_read_all"):
            self.btn_read_all.configure(text="Reading...", state="disabled")

        def _batch_worker():
            t_req_start = time.perf_counter()
            outputs = {}
            err_msg = None
            halt_slices = 0
            max_slice_ms = 0.0
            jtag_ms = 0.0

            try:
                with self.jtag_lock:
                    if self.abort_transfers or getattr(self, "session_detached", False):
                        return
                    if from_auto_tick and (
                        getattr(self, "acquisition_paused", False)
                        or getattr(self, "_acq_pause_gen", 0) != pause_gen
                    ):
                        return
                    t_lock = time.perf_counter()
                    dyn_timeout = min(12.0, max(2.5, 1.5 + total_words * 0.015))

                    try:
                        with OpenOCDSession(timeout=dyn_timeout) as ocd:
                            saw_unexpected_halt = False
                            if halted_only or self.target_halted_at_bp:
                                externally_halted = True
                            else:
                                state = (ocd.send("[target current] curstate") or "").strip().lower()
                                if "halted" in state:
                                    externally_halted = True
                                    saw_unexpected_halt = True
                                else:
                                    externally_halted = False

                            if externally_halted:
                                for item in unique_keys:
                                    if self.abort_transfers:
                                        break
                                    if item[0] == "dyn_ptr":
                                        _, _, cmd_p, eb_p = item
                                        plan_p = dyn_plans[item]
                                        a_hex, p_err = execute_address_plan(plan_p, ocd, final_align=min(eb_p, 4))
                                        rd_s = f"{cmd_p} {a_hex} 2" if (a_hex and eb_p == 8) else f"{cmd_p} {a_hex}"
                                        outputs[item] = (p_err, ocd.send(rd_s) if a_hex else "")
                                    elif item[0] == "scalar":
                                        _, addr, cmd, sc_cnt = item
                                        outputs[item] = ocd.send(f"{cmd} {addr} {sc_cnt}" if sc_cnt > 1 else f"{cmd} {addr}")
                                    else:
                                        _, addr, cmd, cnt, _is64 = item
                                        outputs[item] = ocd.send(f"{cmd} {addr} {cnt}")
                            else:
                                currently_halted = False
                                slice_reads = 0
                                slice_words = 0
                                slice_t0 = 0.0

                                def _close_slice():
                                    nonlocal currently_halted, max_slice_ms
                                    if currently_halted:
                                        held = (time.perf_counter() - slice_t0) * 1000.0
                                        if held > max_slice_ms:
                                            max_slice_ms = held
                                        ocd.send("resume")
                                        currently_halted = False

                                def _open_slice_for(words_needed: int):
                                    nonlocal currently_halted, halt_slices, slice_reads, slice_words, slice_t0
                                    if currently_halted:
                                        held = (time.perf_counter() - slice_t0) * 1000.0
                                        if (
                                            slice_reads >= self.MAX_READS_PER_HALT
                                            or (slice_words + words_needed) > self.MAX_WORDS_PER_SLICE
                                            or held >= self.MAX_HALT_SLICE_MS
                                        ):
                                            _close_slice()
                                    if not currently_halted:
                                        if halt_slices > 0:
                                            time.sleep(self.HALT_BREATHER_S)
                                        ocd.send("halt; wait_halt")
                                        currently_halted = True
                                        halt_slices += 1
                                        slice_reads = 0
                                        slice_words = 0
                                        slice_t0 = time.perf_counter()

                                try:
                                    for item in unique_keys:
                                        if self.abort_transfers:
                                            break
                                        if item[0] == "dyn_ptr":
                                            _, _, cmd_p, eb_p = item
                                            plan_p = dyn_plans[item]
                                            w_need = 3 if eb_p == 8 else 2
                                            _open_slice_for(w_need)
                                            a_hex, p_err = execute_address_plan(plan_p, ocd, final_align=min(eb_p, 4))
                                            rd_s = f"{cmd_p} {a_hex} 2" if (a_hex and eb_p == 8) else f"{cmd_p} {a_hex}"
                                            outputs[item] = (p_err, ocd.send(rd_s) if a_hex else "")
                                            slice_reads += 2
                                            slice_words += w_need
                                        elif item[0] == "scalar":
                                            _, addr, cmd, sc_cnt = item
                                            _open_slice_for(sc_cnt)
                                            outputs[item] = ocd.send(f"{cmd} {addr} {sc_cnt}" if sc_cnt > 1 else f"{cmd} {addr}")
                                            slice_reads += 1
                                            slice_words += sc_cnt
                                        else:
                                            _, addr, cmd, cnt, is64_blk = item
                                            byte_step = 1 if cmd == "mdb" else (2 if cmd == "mdh" else 4)
                                            base_int = int(addr, 16)
                                            chunks = []
                                            offset = 0
                                            slice_cap = (self.MAX_WORDS_PER_SLICE & ~1) if is64_blk else self.MAX_WORDS_PER_SLICE
                                            while offset < cnt and not self.abort_transfers:
                                                sub_cnt = min(slice_cap, cnt - offset)
                                                _open_slice_for(sub_cnt)
                                                sub_addr = f"0x{(base_int + offset * byte_step):08X}"
                                                chunks.append(ocd.send(f"{cmd} {sub_addr} {sub_cnt}"))
                                                slice_reads += 1
                                                slice_words += sub_cnt
                                                offset += sub_cnt
                                                if offset < cnt:
                                                    _close_slice()
                                            outputs[item] = "\n".join(chunks)
                                finally:
                                    if currently_halted and not self.target_halted_at_bp:
                                        try:
                                            _close_slice()
                                        except Exception:
                                            pass
                    except Exception as e:
                        err_msg = str(e)

                    jtag_ms = (time.perf_counter() - t_lock) * 1000.0
            finally:
                total_ms = (time.perf_counter() - t_req_start) * 1000.0

                def _deliver_all():
                    self._read_all_busy = False
                    if (
                        not from_auto_tick
                        and hasattr(self, "btn_read_all")
                        and not getattr(self, "session_detached", False)
                    ):
                        self.btn_read_all.configure(text="Read All", state="normal")

                    if jtag_ms > 0:
                        self._record_jtag_busy_window(jtag_ms)

                    if self.abort_transfers:
                        return
                    if from_auto_tick and (
                        getattr(self, "acquisition_paused", False)
                        or getattr(self, "_acq_pause_gen", 0) != pause_gen
                    ):
                        return

                    if err_msg or not outputs:
                        if from_auto_tick:
                            self._read_all_fail_streak += 1
                            if self._read_all_fail_streak >= 3:
                                self._read_all_fail_streak = 0
                                self.read_all_auto.set(False)
                                self._cancel_read_all_timer()
                                self.log_msg(
                                    f"[Refresh Guard] Disabled Read All Auto-Poll after 3 consecutive JTAG failures "
                                    f"({err_msg or 'empty response'})."
                                )
                                return
                        elif not silent:
                            self.log_msg(f"Read All ERROR (Is OpenOCD connected?): {err_msg or 'No response'}")
                    else:
                        self._read_all_fail_streak = 0
                        updated = 0
                        for w, kind, key, gen in widget_jobs:
                            if not w.winfo_exists():
                                continue
                            if kind == "read_multi":
                                ext_sample = None
                                if w in ext_trig_jobs:
                                    ekind, ekey, ebits, evtype = ext_trig_jobs[w]
                                    eresp = outputs.get(ekey)
                                    if ekind == "scalar" and eresp:
                                        ext_sample = w.decode_external_trig_response(eresp, ebits, evtype)
                                    elif ekind == "dyn_ptr" and eresp and not eresp[0]:
                                        ext_sample = w.decode_external_trig_response(eresp[1], ebits, evtype)
                                ch_deliver = {}
                                for ch_idx, (ckind, ckey) in key.items():
                                    if ckind == "align_err":
                                        ch_deliver[ch_idx] = ("SPECIAL", "ALIGN")
                                    elif ckind == "scalar" and ckey in outputs:
                                        ch_deliver[ch_idx] = ("OK", outputs[ckey])
                                    elif ckind == "dyn_ptr" and ckey in outputs:
                                        p_err, ptr_resp = outputs[ckey]
                                        if p_err in ("NULL", "UNALIGNED"):
                                            ch_deliver[ch_idx] = ("SPECIAL", "ALIGN" if p_err == "UNALIGNED" else "NULL")
                                        else:
                                            ch_deliver[ch_idx] = ("OK", ptr_resp)
                                if not ch_deliver:
                                    continue
                                if not w.is_multichannel():
                                    w.value_label.configure(text_color="#DCE4EE")
                                w.process_multi_read_results(
                                    ch_deliver,
                                    sync_gen=gen,
                                    skip_plot_append=bool(w._plot_synced and not halted_only),
                                    ext_trig_sample=ext_sample,
                                )
                                updated += 1
                                continue

                            if key not in outputs:
                                continue
                            resp = outputs[key]
                            if kind == "alive":
                                w.process_read(resp)
                            elif kind == "plotter":
                                w._last_resolved_addr = key[1]
                                w.process_dump(resp)
                            updated += 1

                        if from_auto_tick and self.read_all_auto.get():
                            cur_iv = self._sanitize_read_all_interval()
                            if total_ms > 0.65 * cur_iv:
                                self._read_all_overrun_streak += 1
                                if self._read_all_overrun_streak >= 3:
                                    self._read_all_overrun_streak = 0
                                    new_iv = min(
                                        60000,
                                        max(cur_iv + 100, int(math.ceil((total_ms / 0.40) / 50.0) * 50)),
                                    )
                                    self.read_all_interval.set(str(new_iv))
                                    self.log_msg(
                                        f"[Refresh Guard] Read All Auto batch took {total_ms:.0f} ms "
                                        f"(>{cur_iv} ms budget). Auto-throttled period to {new_iv} ms."
                                    )
                            else:
                                self._read_all_overrun_streak = 0
                        elif not silent:
                            if halt_slices > 1:
                                self.log_msg(
                                    f"Read All: Updated {updated} widget(s) ({len(unique_keys)} cmd(s), "
                                    f"{total_words} words sliced into {halt_slices} micro-halts, "
                                    f"max halt {max_slice_ms:.0f} ms) in {total_ms:.0f} ms."
                                )
                            else:
                                self.log_msg(
                                    f"Read All: Updated {updated} widget(s) ({len(unique_keys)} unique read(s), "
                                    f"{total_words} words) in {total_ms:.0f} ms."
                                )
                            if max_slice_ms > 600.0:
                                self.log_msg(
                                    f"[Refresh Guard] Notice: Single JTAG halt lasted {max_slice_ms:.0f} ms "
                                    "(check JTAG TCK speed or reduce block dump sizes if watchdogs trip)."
                                )

                    if saw_unexpected_halt and not self.has_armed_conditional_bp():
                        self.disable_all_auto_poll()

                    if (
                        from_auto_tick
                        and self.read_all_auto.get()
                        and not self.abort_transfers
                        and not getattr(self, "session_detached", False)
                        and not self.target_halted_at_bp
                        and not getattr(self, "acquisition_paused", False)
                    ):
                        next_iv = self._sanitize_read_all_interval()
                        self._read_all_timer = self.after(next_iv, self._run_read_all_auto_tick)

                if not self._closing:
                    self.after(0, _deliver_all)

        threading.Thread(target=_batch_worker, daemon=True).start()

    def _run_synced_plot_tick(self):
        self._sync_plot_timer = None
        if (
            self.abort_transfers
            or getattr(self, "session_detached", False)
            or getattr(self, "acquisition_paused", False)
        ):
            return

        synced_widgets = [
            w for w in self.scrollable_frame.winfo_children()
            if isinstance(w, ReadMonitor)
            and w.winfo_exists()
            and w._plot_synced
            and w.auto_poll.get()
            and w.show_plot.get()
        ]
        if not synced_widgets:
            return

        interval = synced_widgets[0].get_poll_interval_ms()
        self._sync_plot_interval = interval

        if self._sync_plot_busy:
            self._sync_plot_timer = self.after(interval, self._run_synced_plot_tick)
            return

        synced_widget_plans = []  # [(w, ch_map, gen)] where ch_map = {ch_idx: ("static", key) | ("dyn", dyn_idx) | ("align", None)}
        dynamic_jobs = []
        ext_sync_jobs = {}
        unique_reads = []
        seen = set()
        cmd_map = {1: ("mdb", 1), 2: ("mdh", 1), 4: ("mdw", 1), 8: ("mdw", 2)}

        for w in synced_widgets:
            ch_specs = w.get_channel_read_specs()
            ch_map = {}
            has_valid_ch = False
            for ch_idx, _raw_nm, eb, plan, _err in ch_specs:
                if not plan:
                    continue
                mem_cmd, sc_cnt = cmd_map.get(eb, ("mdw", 1))
                if plan["is_static"]:
                    access_align = min(eb, 4)
                    if access_align > 1 and (int(plan["static_addr"], 16) % access_align) != 0:
                        w.show_special_status("ALIGN", "#FFB74D", ch_idx=ch_idx)
                        ch_map[ch_idx] = ("align", None)
                        continue
                    key = (plan["static_addr"], mem_cmd, sc_cnt)
                    if key not in seen:
                        seen.add(key)
                        unique_reads.append(key)
                    ch_map[ch_idx] = ("static", key)
                    has_valid_ch = True
                else:
                    dyn_idx = len(dynamic_jobs)
                    dynamic_jobs.append((w, plan, mem_cmd, eb, w._sync_gen))
                    ch_map[ch_idx] = ("dyn", dyn_idx)
                    has_valid_ch = True

            if not has_valid_ch:
                if not ch_map:
                    w.show_special_status("ERR", "#FF5252")
                w.auto_poll.set(False)
                w._plot_synced = False
                continue

            synced_widget_plans.append((w, ch_map, w._sync_gen))

            ext_spec = w.get_external_trig_read_spec()
            if ext_spec is not None:
                e_plan, e_bits, e_vtype = ext_spec
                e_eb = max(1, e_bits // 8)
                e_cmd, e_cnt = cmd_map.get(e_eb, ("mdw", 1))
                if e_plan["is_static"]:
                    e_align = min(e_eb, 4)
                    if e_align == 1 or (int(e_plan["static_addr"], 16) % e_align) == 0:
                        ekey = (e_plan["static_addr"], e_cmd, e_cnt)
                        if ekey not in seen:
                            seen.add(ekey)
                            unique_reads.append(ekey)
                        ext_sync_jobs[w] = ("static", ekey, e_bits, e_vtype)
                else:
                    dyn_idx = len(dynamic_jobs)
                    dynamic_jobs.append((None, e_plan, e_cmd, e_eb, 0))
                    ext_sync_jobs[w] = ("dyn", ("dyn", dyn_idx), e_bits, e_vtype)

        if not synced_widget_plans:
            return

        self._sync_plot_busy = True
        pause_gen = getattr(self, "_acq_pause_gen", 0)

        def _batch_read_task():
            t_start = time.perf_counter()
            jtag_ms = 0.0
            outputs = {}
            had_error = False
            try:
                with self.jtag_lock:
                    if (
                        self.abort_transfers
                        or getattr(self, "session_detached", False)
                        or getattr(self, "acquisition_paused", False)
                        or getattr(self, "_acq_pause_gen", 0) != pause_gen
                    ):
                        return
                    t_lock = time.perf_counter()
                    total_ops = len(unique_reads) + 2 * len(dynamic_jobs)
                    try:
                        with OpenOCDSession(timeout=max(2.5, 1.5 + total_ops * 0.04)) as ocd:
                            def _eval_dyn_halted():
                                for idx_d, (_, plan_d, cmd_d, eb_d, _) in enumerate(dynamic_jobs):
                                    a_hex, p_err = execute_address_plan(plan_d, ocd, final_align=min(eb_d, 4))
                                    rd_s = f"{cmd_d} {a_hex} 2" if (a_hex and eb_d == 8) else f"{cmd_d} {a_hex}"
                                    outputs[("dyn", idx_d)] = (p_err, ocd.send(rd_s) if a_hex else "")

                            saw_unexpected_sync_halt = False
                            if self.target_halted_at_bp:
                                for addr, mem_cmd, sc_cnt in unique_reads:
                                    outputs[(addr, mem_cmd, sc_cnt)] = ocd.send(
                                        f"{mem_cmd} {addr} {sc_cnt}" if sc_cnt > 1 else f"{mem_cmd} {addr}"
                                    )
                                _eval_dyn_halted()
                            else:
                                state = (ocd.send("[target current] curstate") or "").strip().lower()
                                if "halted" in state:
                                    saw_unexpected_sync_halt = True
                                    for addr, mem_cmd, sc_cnt in unique_reads:
                                        outputs[(addr, mem_cmd, sc_cnt)] = ocd.send(
                                            f"{mem_cmd} {addr} {sc_cnt}" if sc_cnt > 1 else f"{mem_cmd} {addr}"
                                        )
                                    _eval_dyn_halted()
                                else:
                                    currently_halted = False
                                    slice_reads = 0
                                    slice_t0 = 0.0
                                    halt_slices = 0

                                    def _ensure_halt():
                                        nonlocal currently_halted, slice_reads, slice_t0, halt_slices
                                        if currently_halted and (
                                            slice_reads >= self.MAX_READS_PER_HALT
                                            or (time.perf_counter() - slice_t0) * 1000.0 >= self.MAX_HALT_SLICE_MS
                                        ):
                                            ocd.send("resume")
                                            currently_halted = False
                                        if not currently_halted:
                                            if halt_slices > 0:
                                                time.sleep(self.HALT_BREATHER_S)
                                            ocd.send("halt; wait_halt")
                                            currently_halted = True
                                            halt_slices += 1
                                            slice_reads = 0
                                            slice_t0 = time.perf_counter()

                                    try:
                                        for addr, mem_cmd, sc_cnt in unique_reads:
                                            if self.abort_transfers:
                                                break
                                            _ensure_halt()
                                            outputs[(addr, mem_cmd, sc_cnt)] = ocd.send(
                                                f"{mem_cmd} {addr} {sc_cnt}" if sc_cnt > 1 else f"{mem_cmd} {addr}"
                                            )
                                            slice_reads += 1
                                        for idx_d, (_, plan_d, cmd_d, eb_d, _) in enumerate(dynamic_jobs):
                                            if self.abort_transfers:
                                                break
                                            _ensure_halt()
                                            a_hex, p_err = execute_address_plan(plan_d, ocd, final_align=min(eb_d, 4))
                                            rd_s = f"{cmd_d} {a_hex} 2" if (a_hex and eb_d == 8) else f"{cmd_d} {a_hex}"
                                            outputs[("dyn", idx_d)] = (
                                                p_err,
                                                ocd.send(rd_s) if a_hex else "",
                                            )
                                            slice_reads += 2
                                    finally:
                                        if currently_halted and not self.target_halted_at_bp:
                                            ocd.send("resume")
                    except Exception:
                        had_error = True
                    jtag_ms = (time.perf_counter() - t_lock) * 1000.0
            finally:
                cycle_ms = (time.perf_counter() - t_start) * 1000.0

                def _finish_synced_tick():
                    self._sync_plot_busy = False
                    if jtag_ms > 0:
                        self._record_jtag_busy_window(jtag_ms)

                    if (
                        self.abort_transfers
                        or getattr(self, "session_detached", False)
                        or getattr(self, "acquisition_paused", False)
                        or getattr(self, "_acq_pause_gen", 0) != pause_gen
                    ):
                        return

                    if had_error or not outputs:
                        self._sync_fail_streak += 1
                        if self._sync_fail_streak >= 3:
                            self._sync_fail_streak = 0
                            self.disable_all_auto_poll()
                            self.log_msg(
                                "[Refresh Guard] Paused aligned plot polling after 3 consecutive JTAG read failures."
                            )
                            return
                    else:
                        self._sync_fail_streak = 0
                        def _resolve_ext_sync(widget):
                            if widget not in ext_sync_jobs:
                                return None
                            ekind, ekey, ebits, evtype = ext_sync_jobs[widget]
                            eresp = outputs.get(ekey)
                            if ekind == "static" and eresp:
                                return widget.decode_external_trig_response(eresp, ebits, evtype)
                            if ekind == "dyn" and eresp and not eresp[0]:
                                return widget.decode_external_trig_response(eresp[1], ebits, evtype)
                            return None

                        for w, ch_map, gen in synced_widget_plans:
                            if not (w.winfo_exists() and w._plot_synced):
                                continue
                            ch_deliver = {}
                            for ch_idx, (ckind, c_ref) in ch_map.items():
                                if ckind == "align":
                                    ch_deliver[ch_idx] = ("SPECIAL", "ALIGN")
                                elif ckind == "static":
                                    ch_deliver[ch_idx] = ("OK", outputs.get(c_ref, ""))
                                elif ckind == "dyn":
                                    p_err, resp_d = outputs.get(("dyn", c_ref), ("ERR", ""))
                                    if p_err in ("NULL", "UNALIGNED"):
                                        ch_deliver[ch_idx] = ("SPECIAL", "ALIGN" if p_err == "UNALIGNED" else "NULL")
                                    else:
                                        ch_deliver[ch_idx] = ("OK", resp_d)
                            if not w.is_multichannel():
                                w.value_label.configure(text_color="#DCE4EE")
                            w.process_multi_read_results(
                                ch_deliver,
                                sync_gen=gen,
                                from_sync_tick=True,
                                ext_trig_sample=_resolve_ext_sync(w),
                            )

                        # Coordinate multi-channel oscilloscope trigger state across aligned plots
                        synced_now = self._get_synced_plot_widgets()
                        fired_evt = None
                        captured_evt = None
                        any_master_armed = False
                        for w in synced_now:
                            ev = getattr(w, "_last_tick_event", None)
                            if ev and ev[0] == "FIRED" and fired_evt is None:
                                fired_evt = ev
                            elif ev and ev[0] == "CAPTURED" and captured_evt is None:
                                captured_evt = ev
                            if w.trig_mode.get() in ("Single", "Normal") and w._trig_state == "ARMED":
                                any_master_armed = True

                        if fired_evt is not None:
                            _, tx_val, post_tot = fired_evt
                            for fw in synced_now:
                                if fw.trig_mode.get() == "Free" and getattr(fw, "_follower_trig_active", False):
                                    use_lv = (fw._follower_mode == "Single") or (not fw._has_captured_frame)
                                    ftx = fw.x_data if use_lv else fw._stage_x
                                    ftts = fw._x_timestamps if use_lv else fw._stage_ts
                                    key_y = "y_data" if use_lv else "stage_y"
                                    keep_cap = fw._trig_n_pre + 1
                                    while len(ftx) > keep_cap:
                                        ftx.popleft()
                                        if ftts:
                                            ftts.popleft()
                                    for ch in fw.channels:
                                        while len(ch[key_y]) > keep_cap:
                                            ch[key_y].popleft()
                                    fw._follower_sync_fire(tx_val, post_tot)
                        if captured_evt is not None:
                            _, cap_mode = captured_evt
                            for fw in synced_now:
                                if fw.trig_mode.get() == "Free" and getattr(fw, "_follower_trig_active", False):
                                    fw._follower_sync_complete()
                            if cap_mode == "Single":
                                self._cancel_sync_plot_timer()
                                for w in synced_now:
                                    if w.auto_poll.get():
                                        w.auto_poll.set(False)
                                    w._update_trig_ui_state()
                                return
                        elif any_master_armed:
                            for fw in synced_now:
                                if (
                                    fw.trig_mode.get() == "Free"
                                    and getattr(fw, "_follower_trig_active", False)
                                    and fw._trig_state == "ARMED"
                                ):
                                    use_lv = (fw._follower_mode == "Single") or (not fw._has_captured_frame)
                                    ftx = fw.x_data if use_lv else fw._stage_x
                                    ftts = fw._x_timestamps if use_lv else fw._stage_ts
                                    key_y = "y_data" if use_lv else "stage_y"
                                    if fw._trig_n_pre > 0:
                                        while len(ftx) > fw._trig_n_pre:
                                            ftx.popleft()
                                            if ftts:
                                                ftts.popleft()
                                        for ch in fw.channels:
                                            while len(ch[key_y]) > fw._trig_n_pre:
                                                ch[key_y].popleft()
                                    else:
                                        ftx.clear()
                                        ftts.clear()
                                        for ch in fw.channels:
                                            ch[key_y].clear()
                                    if use_lv and fw.show_plot.get():
                                        fw.update_plot_visuals()

                        if saw_unexpected_sync_halt and not self.has_armed_conditional_bp():
                            self.disable_all_auto_poll()
                            return

                        if cycle_ms > 0.70 * self._sync_plot_interval:
                            self._sync_overrun_streak += 1
                            if self._sync_overrun_streak >= 3:
                                self._sync_overrun_streak = 0
                                old_ms = self._sync_plot_interval
                                new_ms = min(
                                    10000,
                                    max(old_ms + 50, int(math.ceil((cycle_ms / 0.45) / 50.0) * 50)),
                                )
                                self._sync_plot_interval = new_ms
                                for w, _, _ in synced_widget_plans:
                                    if w.winfo_exists() and w._plot_synced:
                                        w.poll_interval.set(str(new_ms))
                                self.log_msg(
                                    f"[Refresh Guard] Aligned batch took {cycle_ms:.0f} ms (>{old_ms} ms budget). "
                                    f"Auto-throttled aligned period to {new_ms} ms."
                                )
                        else:
                            self._sync_overrun_streak = 0

                    self._schedule_next_synced_tick()

                if not self._closing:
                    self.after(0, _finish_synced_tick)

        threading.Thread(target=_batch_read_task, daemon=True).start()

    def _schedule_next_synced_tick(self):
        if (
            self.abort_transfers
            or self._sync_plot_timer is not None
            or getattr(self, "session_detached", False)
            or getattr(self, "acquisition_paused", False)
        ):
            return
        any_active = any(
            isinstance(w, ReadMonitor)
            and w.winfo_exists()
            and w._plot_synced
            and w.auto_poll.get()
            and w.show_plot.get()
            for w in self.scrollable_frame.winfo_children()
        )
        if any_active:
            self._sync_plot_timer = self.after(self._sync_plot_interval, self._run_synced_plot_tick)

    def refresh_other_widgets_halted(self):
        """Updates all read/monitor widgets in one deduplicated socket transaction while halted."""
        self.read_all_widgets(halted_only=True, silent=True)

    # --- WRITE-WIDGET SYNC FROM TARGET RAM ---
    def sync_write_widgets(self, target_widgets=None):
        """Reads live target RAM values once and updates write widgets (excluding MemFileLoader)."""
        if getattr(self, "session_detached", False):
            self.log_msg("Sync blocked: OpenOCD session is detached. Click 'Resume Session' first.")
            return

        self.abort_transfers = False

        if target_widgets is None:
            widgets = [
                w for w in self.scrollable_frame.winfo_children()
                if w.winfo_exists() and hasattr(w, "get_sync_requests")
            ]
        else:
            widgets = [w for w in target_widgets if w.winfo_exists() and hasattr(w, "get_sync_requests")]

        if not widgets:
            self.log_msg("Sync: No write-capable widgets on the workspace to sync.")
            return

        unique_reqs = []
        seen = set()
        active_widgets = []
        for w in widgets:
            reqs = w.get_sync_requests()
            if reqs:
                active_widgets.append(w)
                for key in reqs:
                    if key not in seen:
                        seen.add(key)
                        unique_reqs.append(key)

        if not unique_reqs:
            return
        self.abort_transfers = False

        def _sync_task():
            raw_results = {}
            with self.jtag_lock:
                if self.abort_transfers or getattr(self, "session_detached", False):
                    return
                try:
                    with OpenOCDSession(timeout=2.5) as ocd:
                        state = (ocd.send("[target current] curstate") or "").strip().lower()
                        was_running = "running" in state
                        if was_running:
                            ocd.send("halt; wait_halt")
                        try:
                            for addr, mem_cmd in unique_reqs:
                                align_req = 1 if mem_cmd == "mdb" else (2 if mem_cmd == "mdh" else 4)
                                if align_req > 1 and (int(addr, 16) % align_req) != 0:
                                    continue
                                if mem_cmd == "mdw2":
                                    resp = ocd.send(f"mdw {addr} 2")
                                    parsed_w = parse_ocd_scalar_word(resp, bits=64)
                                else:
                                    resp = ocd.send(f"{mem_cmd} {addr}")
                                    parsed_w = parse_ocd_scalar_word(resp)
                                if parsed_w is not None:
                                    raw_results[(addr, mem_cmd)] = parsed_w
                        finally:
                            if was_running and not self.target_halted_at_bp:
                                ocd.send("resume")
                except Exception as e:
                    if not self._closing:
                        self.after(0, lambda err=str(e): self.log_msg(f"Sync ERROR (Is OpenOCD connected?): {err}"))
                    return

            def _apply_all():
                synced = 0
                for w in active_widgets:
                    if w.winfo_exists():
                        w.apply_sync_results(raw_results)
                        synced += 1
                self.log_msg(f"Synced {synced} write widget(s) from target RAM.")

            if not self._closing:
                self.after(0, _apply_all)

        threading.Thread(target=_sync_task, daemon=True).start()

    # =====================================================================
    # NON-DESTRUCTIVE GLOBAL ACQUISITION PAUSE / RESUME & MATLAB EXPORTER
    # =====================================================================
    def _update_pause_button_ui(self):
        btn = getattr(self, "btn_pause_acq", None)
        if btn is None or not btn.winfo_exists():
            return
        if getattr(self, "acquisition_paused", False):
            btn.configure(
                text="▶ Resume",
                fg_color="#EF6C00",
                hover_color="#E65100",
                text_color="#FFFFFF",
            )
        else:
            btn.configure(
                text="⏸ Pause",
                fg_color="#455A64",
                hover_color="#37474F",
                text_color="#DCE4EE",
            )

    def pause_all_acquisition(self):
        """
        Freezes all GUI plot and memory acquisition timers non-destructively (preserving
        per-widget Auto switches, Align Plots groups, and Single/Normal trigger buffers).
        """
        if getattr(self, "acquisition_paused", False):
            return

        self.acquisition_paused = True
        self._acq_pause_gen = getattr(self, "_acq_pause_gen", 0) + 1
        self._cancel_sync_plot_timer()
        self._cancel_read_all_timer()

        active_widgets = 0
        for w in self.scrollable_frame.winfo_children():
            if not w.winfo_exists():
                continue
            if hasattr(w, "cancel_poll_timer"):
                w.cancel_poll_timer()
            if hasattr(w, "auto_poll") and w.auto_poll.get():
                active_widgets += 1
            if isinstance(w, ReadMonitor) and hasattr(w, "_update_trig_ui_state"):
                w._update_trig_ui_state()

        self._update_pause_button_ui()
        if self.read_all_auto.get():
            self.log_msg(
                "[Capture] Acquisition PAUSED — global 'Read All Auto' frozen in place. "
                "Plots & RAM dumps locked for inspection or Export (click '▶ Resume' to continue)."
            )
        elif active_widgets > 0:
            self.log_msg(
                f"[Capture] Acquisition PAUSED — froze {active_widgets} active Auto-Poll widget(s) "
                "(target CPU running with zero JTAG micro-halts; click '▶ Resume' to continue)."
            )
        else:
            self.log_msg(
                "[Capture] Acquisition PAUSED — display buffers locked ready for Export (click '▶ Resume' to unpause)."
            )

    def resume_all_acquisition(self):
        """Restores the exact pre-pause polling topology and resets sample Δt baselines."""
        if not getattr(self, "acquisition_paused", False):
            return

        self.acquisition_paused = False
        self._acq_pause_gen = getattr(self, "_acq_pause_gen", 0) + 1
        self._update_pause_button_ui()

        if getattr(self, "session_detached", False) or self.target_halted_at_bp:
            for w in self.scrollable_frame.winfo_children():
                if isinstance(w, ReadMonitor) and w.winfo_exists():
                    w._update_trig_ui_state()
            self.log_msg("[Capture] Unpaused (target is halted/detached — automatic polling kept idle).")
            return

        self.abort_transfers = False
        synced_group = []
        indep_widgets = []

        for w in self.scrollable_frame.winfo_children():
            if not w.winfo_exists():
                continue
            if isinstance(w, ReadMonitor):
                # Reset wall-clock Δt baseline so pause duration does not skew Δt≈...ms or Mark: interpolation
                w._last_sample_ts = None
                w._update_trig_ui_state()
            if hasattr(w, "auto_poll") and w.auto_poll.get():
                if isinstance(w, ReadMonitor) and w._plot_synced and w.show_plot.get():
                    synced_group.append(w)
                else:
                    indep_widgets.append(w)

        if self.read_all_auto.get():
            self.log_msg("[Capture] Acquisition RESUMED — restarted global 'Read All Auto'.")
            self._run_read_all_auto_tick()
            return

        resumed_desc = []
        if synced_group:
            self._sync_plot_interval = synced_group[0].get_poll_interval_ms()
            self._run_synced_plot_tick()
            resumed_desc.append(f"{len(synced_group)} aligned plot(s)")

        for w in indep_widgets:
            if isinstance(w, MemBlockPlotter):
                w.execute_dump(from_auto=True)
            elif hasattr(w, "execute_read"):
                w.execute_read(from_auto=True)
        if indep_widgets:
            resumed_desc.append(f"{len(indep_widgets)} independent Auto-Poll widget(s)")

        if resumed_desc:
            self.log_msg(f"[Capture] Acquisition RESUMED — restarted {' + '.join(resumed_desc)}.")
        else:
            self.log_msg("[Capture] Acquisition RESUMED (no Auto-Poll switches currently enabled).")

    def toggle_pause_acquisition(self):
        if getattr(self, "acquisition_paused", False):
            self.resume_all_acquisition()
        else:
            self.pause_all_acquisition()

    def collect_workspace_export_snapshot(self) -> dict:
        """
        Collects a lossless, MATLAB-ready snapshot of all ReadMonitor plots/scalars/bitfields,
        MemBlockPlotter RAM dumps (preserving 64-bit unsigned raw words), and AliveLight indicators.
        """
        elf_p = (self._symbol_sources.get("elf") or {}).get("filepath", "")
        map_p = (self._symbol_sources.get("map") or {}).get("filepath", "")
        lst_p = (self._symbol_sources.get("lst") or {}).get("filepath", "")

        meta = {
            "exported_at": datetime.datetime.now().isoformat(timespec="seconds"),
            "app": "RISC-V Live Tuner & Telemetry Dashboard",
            "paused": bool(getattr(self, "acquisition_paused", False)),
            "elf_path": elf_p,
            "map_path": map_p,
            "lst_path": lst_p,
            "target_hart": get_effective_target_hart(),
        }

        plots = []
        mem_blocks = []
        scalars = []

        for w in self.scrollable_frame.winfo_children():
            if not w.winfo_exists():
                continue

            if isinstance(w, ReadMonitor):
                w._sync_active_vars_to_channel()
                poll_ms = w.get_poll_interval_ms()
                xs = list(w.x_data)
                dt_ms = float(w._avg_dt_ms if w._avg_dt_ms is not None else poll_ms)
                ts_raw = list(w._x_timestamps)
                if xs and len(ts_raw) == len(xs):
                    t_origin = float(ts_raw[0])
                    t_s_shared = [round(float(t) - t_origin, 6) for t in ts_raw]
                elif xs:
                    x0 = float(xs[0])
                    dt_s = dt_ms / 1000.0
                    t_s_shared = [round((float(x) - x0) * dt_s, 6) for x in xs]
                else:
                    t_s_shared = []

                trig_x = w._trig_x
                t0_s = interpolate_time_at_x(xs, t_s_shared, trig_x) if (trig_x is not None and xs) else None
                if t0_s is not None and not math.isfinite(t0_s):
                    t0_s = None

                marks_out = []
                for mk in w._overlay_marks:
                    xp = mk.get("x_pos")
                    if xp is None:
                        continue
                    mt = interpolate_time_at_x(xs, t_s_shared, xp)
                    marks_out.append(
                        {
                            "x_pos": float(xp),
                            "t_s": round(mt, 6) if math.isfinite(mt) else None,
                            "label": str(mk.get("label", "TRIG")),
                        }
                    )

                for ch_idx, ch in enumerate(w.channels):
                    raw_expr = (ch.get("var_name") or "").strip()
                    if not raw_expr and len(w.channels) > 1 and ch.get("last_raw_val") is None and not ch["y_data"]:
                        continue
                    expr = raw_expr or (f"ReadVar_CH{ch_idx + 1}" if len(w.channels) > 1 else "ReadVar")
                    vtype = ch.get("var_type", "uint32")
                    dfmt = ch.get("display_fmt", "Dec")
                    bits = type_bit_width(vtype)
                    fbits = w._get_channel_frac_bits(ch_idx)
                    raw_val = ch.get("last_raw_val")

                    has_val = raw_val is not None
                    num_val = None
                    raw_hex = ""
                    formatted_s = ""
                    if has_val:
                        hex_w = max(2, bits // 4)
                        masked = int(raw_val) & ((1 << bits) - 1)
                        raw_hex = f"0x{masked:0{hex_w}X}"
                        if dfmt == "Float" and bits in (16, 32, 64):
                            if bits == 64:
                                fv = struct.unpack("<d", struct.pack("<Q", masked))[0]
                            elif bits == 32:
                                fv = struct.unpack("<f", struct.pack("<I", masked))[0]
                            else:
                                fv = struct.unpack("<e", struct.pack("<H", masked))[0]
                            num_val = float(fv)
                        else:
                            is_signed = vtype.startswith("int")
                            sval = masked - (1 << bits) if (is_signed and (masked & (1 << (bits - 1)))) else masked
                            num_val = (sval / float(1 << fbits)) if fbits > 0 else float(sval)
                        formatted_s = format_monitor_word(
                            masked,
                            bits=bits,
                            is_signed=vtype.startswith("int"),
                            fmt=dfmt,
                            frac_bits=fbits,
                            group_bin=True,
                        )

                    # Extract configured bitfields for this channel
                    bf_list = []
                    for bf_pair in (ch.get("bitfields") or []):
                        bf_name = (bf_pair[0] or "").strip()
                        bf_rng = (bf_pair[1] or "").strip()
                        if not bf_name and not bf_rng:
                            continue
                        bf_raw = None
                        bf_fmt_s = ""
                        if has_val and bf_rng:
                            m = re.match(r"^(\d+)(?:[:-](\d+))?$", bf_rng)
                            if m:
                                hi = int(m.group(1))
                                lo = int(m.group(2)) if m.group(2) else hi
                                if lo > hi:
                                    hi, lo = lo, hi
                                if hi < bits:
                                    width = hi - lo + 1
                                    bf_raw = ((int(raw_val) & ((1 << bits) - 1)) >> lo) & ((1 << width) - 1)
                                    bf_fmt_s = w._format_bitfield_slice(
                                        bf_raw, width, bf_fmt=ch.get("bf_display_fmt")
                                    )
                        bf_list.append(
                            {
                                "name": bf_name or f"bits_{bf_rng}",
                                "range": bf_rng,
                                "raw": bf_raw,
                                "raw_hex": f"0x{bf_raw:X}" if bf_raw is not None else "",
                                "formatted": bf_fmt_s,
                            }
                        )

                    scalars.append(
                        {
                            "widget_type": "ReadMonitor",
                            "channel": ch_idx + 1,
                            "color": w.get_channel_color(ch_idx),
                            "expr": expr,
                            "var_type": vtype,
                            "display_fmt": dfmt,
                            "frac_bits": fbits,
                            "has_value": has_val,
                            "value": num_val,
                            "raw_word": int(raw_val) & ((1 << bits) - 1) if has_val else 0,
                            "raw_word_dec": str(int(raw_val) & ((1 << bits) - 1)) if has_val else "",
                            "raw_hex": raw_hex,
                            "formatted": formatted_s,
                            "bitfields": bf_list,
                        }
                    )

                    ys = [float(v) for v in ch["y_data"]]
                    ch_xs = xs if len(xs) == len(ys) else list(range(len(ys)))
                    ch_ts = (
                        t_s_shared
                        if len(t_s_shared) == len(ys)
                        else [round(i * (dt_ms / 1000.0), 6) for i in range(len(ys))]
                    )
                    if w.show_plot.get() or len(ys) > 0:
                        plots.append(
                            {
                                "channel": ch_idx + 1,
                                "color": w.get_channel_color(ch_idx),
                                "y_axis_mode": w.y_axis_mode.get(),
                                "expr": expr,
                                "var_type": vtype,
                                "display_fmt": dfmt,
                                "frac_bits": fbits,
                                "poll_ms": poll_ms,
                                "aligned": bool(w._plot_synced),
                                "x": ch_xs,
                                "t_s": ch_ts,
                                "y": ys,
                                "dt_est_ms": round(dt_ms, 3),
                                "trig_mode": w.trig_mode.get(),
                                "trig_state": w._trig_state,
                                "trig_cond": w.trig_cond.get(),
                                "trig_level": w.trig_level.get(),
                                "trig_src": w.trig_src.get().strip() or "Self",
                                "trig_x": trig_x,
                                "t0_s": round(t0_s, 6) if t0_s is not None else None,
                                "overlay_marks": marks_out,
                            }
                        )

            elif isinstance(w, MemBlockPlotter):
                expr = w.base_addr.get().strip() or "MemBlock"
                bits = w._get_bits()
                byte_step = max(1, bits // 8)
                hex_w = max(2, bits // 4)
                res_addr = w._last_resolved_addr or (w.get_resolved_addr(expr) if w.is_var_valid() else None) or ""
                base_int = int(res_addr, 16) if res_addr.startswith("0x") else 0
                raw_words = [int(rw) & ((1 << bits) - 1) for rw in w.last_raw_words]
                values = list(w._decode_raw_words(raw_words)) if raw_words else list(w.last_values)
                byte_offs = [idx * byte_step for idx in range(len(raw_words))]
                addrs = [base_int + off for off in byte_offs]

                mem_blocks.append(
                    {
                        "expr": expr,
                        "resolved_addr": res_addr,
                        "var_type": w.var_type.get(),
                        "display_fmt": w.display_fmt.get(),
                        "plot_type": w.plot_type.get(),
                        "word_bits": bits,
                        "byte_offsets": byte_offs,
                        "addrs": addrs,
                        "addrs_hex": [f"0x{a:08X}" for a in addrs],
                        "values": values,
                        "raw_words": raw_words,
                        "raw_words_dec": [str(rw) for rw in raw_words],
                        "raw_words_hex": [f"0x{rw:0{hex_w}X}" for rw in raw_words],
                    }
                )

            elif isinstance(w, AliveLightWidget):
                expr = w.var_name.get().strip() or "AliveLight"
                vtype = w.var_type.get()
                dfmt = w.display_fmt.get()
                bits = w._get_bits()
                raw_val = w._last_raw_val
                has_val = raw_val is not None
                masked = (int(raw_val) & ((1 << bits) - 1)) if has_val else 0
                hex_w = max(2, bits // 4)
                raw_hex = f"0x{masked:0{hex_w}X}" if has_val else ""
                formatted = (
                    format_monitor_word(
                        masked,
                        bits=bits,
                        is_signed=vtype.startswith("int"),
                        fmt=dfmt,
                        group_bin=True,
                    )
                    if has_val
                    else ""
                )
                scalars.append(
                    {
                        "widget_type": "AliveLight",
                        "expr": expr,
                        "var_type": vtype,
                        "display_fmt": dfmt,
                        "frac_bits": 0,
                        "has_value": has_val,
                        "value": float(1.0 if masked != 0 else 0.0) if has_val else None,
                        "raw_word": masked,
                        "raw_word_dec": str(masked) if has_val else "",
                        "raw_hex": raw_hex,
                        "formatted": w.status_lbl.cget("text") if has_val else formatted,
                        "bitfields": [],
                    }
                )

        return {
            "meta": meta,
            "plots": plots,
            "mem_blocks": mem_blocks,
            "scalars": scalars,
        }

    def export_workspace_data(self, filepath: str = None, fmt: str = "auto"):
        """
        Exports all captured Read Var plots, Mem Plotter RAM dumps, and scalar/bitfield snapshots
        to a MATLAB MAT-file (.mat), CSV table (.csv), or JSON snapshot (.json).
        """
        snapshot = self.collect_workspace_export_snapshot()
        if not snapshot["plots"] and not snapshot["mem_blocks"] and not snapshot["scalars"]:
            self.log_msg(
                "[Export] Nothing to export: add at least one Read Var, Mem Plotter, or Alive Light widget first."
            )
            return None

        if filepath is None:
            stamp = datetime.datetime.now().strftime("%Y%m%d_%H%M%S")
            filepath = filedialog.asksaveasfilename(
                title="Export Telemetry & Memory Snapshot (MATLAB / CSV / JSON)",
                defaultextension=".mat",
                initialfile=f"capture_{stamp}.mat",
                filetypes=[
                    ("MATLAB MAT-File (*.mat)", "*.mat"),
                    ("CSV Table (*.csv)", "*.csv"),
                    ("JSON Snapshot (*.json)", "*.json"),
                    ("All Files (*.*)", "*.*"),
                ],
            )
            if not filepath:
                return None

        try:
            info = export_telemetry_snapshot(snapshot, filepath, fmt=fmt)
        except Exception as exc:
            self.log_msg(f"[Export ERROR] Failed to save '{filepath}': {exc}")
            return None

        fname = os.path.basename(info["filepath"])
        hint = ""
        if info["format"] == "mat":
            hint = f"  |  MATLAB: S = load('{fname}');"
        elif info["format"] == "csv":
            hint = f"  |  MATLAB: T = readtable('{fname}');"
        elif info["format"] == "json":
            hint = f"  |  MATLAB: S = jsondecode(fileread('{fname}'));"

        self.log_msg(
            f"[Export] Saved {info['format'].upper()} snapshot -> {info['filepath']} "
            f"({info['num_plots']} plot(s), {info['num_mem_blocks']} mem block(s), "
            f"{info['num_scalars']} scalar(s)){hint}"
        )
        return info