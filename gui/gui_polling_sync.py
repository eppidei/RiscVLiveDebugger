# gui_polling_sync.py
import math
import re
import threading
import time
from collections import deque
from tkinter import messagebox

from core.elf_dwarf import execute_address_plan
from core.ocd_backend import OpenOCDSession, parse_ocd_scalar_word
from core.ocd_logger import debug_logger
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
            except Exception:
                pass

    def stop_all_activity(self):
        """Flushes queued JTAG threads, stops all auto-polling, and disarms breakpoint timers."""
        self.abort_transfers = True
        self.target_halted_at_bp = False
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
            name = w.var_name.get()
            plan, err_msg = w.resolve_address_plan(name)
            if plan:
                candidates.append(w)
            else:
                w.show_special_status("ERR", "#FF5252")
                w.auto_poll.set(False)
                w._plot_synced = False
                w.cancel_poll_timer()
                self.log_msg(f"Align Plots Skip: {err_msg or f'{name!r} is invalid.'}")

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
                if w.y_data.maxlen != buf_sz:
                    w.plot_buffer_size.set(str(buf_sz))
                    w.x_data = deque(w.x_data, maxlen=buf_sz)
                    w.y_data = deque(w.y_data, maxlen=buf_sz)
                w.poll_interval.set(str(interval))
                w.update_plot_visuals()
            else:
                w.plot_buffer_size.set(str(buf_sz))
                w.poll_interval.set(str(interval))
                w.x_data = deque(master_x, maxlen=buf_sz)
                w.y_data = deque([float("nan")] * len(master_x), maxlen=buf_sz)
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
                nm = w.var_name.get().strip() or f"ReadVar#{r_idx}"
                tm = w.trig_mode.get()
                if tm != "Free":
                    src_s = f" (Src: {w.trig_src.get().strip()})" if w.has_external_trig_src() else ""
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
                        "label": f"{bullet} [Read #{r_idx}] {nm}  —  {desc}",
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
                if w.var_name.get().strip() == spec[4:]:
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
        self.log_msg(
            f"[Read All Auto] Active @ {interval_ms} ms (micro-halt guard: <={self.MAX_READS_PER_HALT} reads / "
            f"<={self.MAX_WORDS_PER_SLICE} words / <={int(self.MAX_HALT_SLICE_MS)} ms per halt)."
        )
        self._run_read_all_auto_tick()

    def _run_read_all_auto_tick(self):
        self._read_all_timer = None
        if not self.read_all_auto.get() or self.abort_transfers or getattr(self, "session_detached", False):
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
                raw_name = w.var_name.get()
                eb = w._get_elem_bytes()
                plan, err_msg = w.resolve_address_plan(raw_name, elem_bytes=eb)
                if not plan:
                    w.show_special_status("ERR", "#FF5252")
                    w.auto_poll.set(False)
                    w._plot_synced = False
                    w.cancel_poll_timer()
                    if not quiet_ok:
                        self.log_msg(err_msg or f"Read All Skip: '{raw_name}' is invalid.")
                    continue
                cmd = "mdb" if eb == 1 else ("mdh" if eb == 2 else "mdw")
                sc_cnt = 2 if eb == 8 else 1
                access_align = min(eb, 4)
                if plan["is_static"]:
                    if access_align > 1 and (int(plan["static_addr"], 16) % access_align) != 0:
                        w.show_special_status("ALIGN", "#FFB74D")
                        continue
                    key = ("scalar", plan["static_addr"], cmd, sc_cnt)
                    widget_jobs.append((w, "read", key, w._sync_gen))
                    if key not in seen:
                        seen.add(key)
                        unique_keys.append(key)
                        total_words += sc_cnt
                else:
                    key = ("dyn_ptr", id(w), cmd, eb)
                    dyn_plans[key] = plan
                    widget_jobs.append((w, "read_ptr", key, w._sync_gen))
                    unique_keys.append(key)
                    total_words += 1 + sc_cnt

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
                            if not w.winfo_exists() or key not in outputs:
                                continue
                            resp = outputs[key]
                            ext_sample = None
                            if w in ext_trig_jobs:
                                ekind, ekey, ebits, evtype = ext_trig_jobs[w]
                                eresp = outputs.get(ekey)
                                if ekind == "scalar" and eresp:
                                    ext_sample = w.decode_external_trig_response(eresp, ebits, evtype)
                                elif ekind == "dyn_ptr" and eresp and not eresp[0]:
                                    ext_sample = w.decode_external_trig_response(eresp[1], ebits, evtype)
                            if kind == "read":
                                w.value_label.configure(text_color="#DCE4EE")
                                w.process_read_result(
                                    resp,
                                    sync_gen=gen,
                                    skip_plot_append=bool(w._plot_synced and not halted_only),
                                    ext_trig_sample=ext_sample,
                                )
                            elif kind == "read_ptr":
                                p_err, ptr_resp = resp
                                if p_err == "NULL":
                                    w.show_special_status("NULL", "#FFB74D")
                                elif p_err == "UNALIGNED":
                                    w.show_special_status("ALIGN", "#FFB74D")
                                else:
                                    w.value_label.configure(text_color="#DCE4EE")
                                    w.process_read_result(
                                        ptr_resp,
                                        sync_gen=gen,
                                        skip_plot_append=bool(w._plot_synced and not halted_only),
                                        ext_trig_sample=ext_sample,
                                    )
                            elif kind == "alive":
                                w.process_read(resp)
                            elif kind == "plotter":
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
                    ):
                        next_iv = self._sanitize_read_all_interval()
                        self._read_all_timer = self.after(next_iv, self._run_read_all_auto_tick)

                if not self._closing:
                    self.after(0, _deliver_all)

        threading.Thread(target=_batch_worker, daemon=True).start()

    def _run_synced_plot_tick(self):
        self._sync_plot_timer = None
        if self.abort_transfers or getattr(self, "session_detached", False):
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

        static_jobs = []
        dynamic_jobs = []
        ext_sync_jobs = {}
        unique_reads = []
        seen = set()
        cmd_map = {1: ("mdb", 1), 2: ("mdh", 1), 4: ("mdw", 1), 8: ("mdw", 2)}

        for w in synced_widgets:
            eb = w._get_elem_bytes()
            plan, _ = w.resolve_address_plan(w.var_name.get(), elem_bytes=eb)
            if not plan:
                w.show_special_status("ERR", "#FF5252")
                w.auto_poll.set(False)
                w._plot_synced = False
                continue
            mem_cmd, sc_cnt = cmd_map.get(eb, ("mdw", 1))
            if plan["is_static"]:
                access_align = min(eb, 4)
                if access_align > 1 and (int(plan["static_addr"], 16) % access_align) != 0:
                    w.show_special_status("ALIGN", "#FFB74D")
                    w.auto_poll.set(False)
                    w._plot_synced = False
                    continue
                key = (plan["static_addr"], mem_cmd, sc_cnt)
                if key not in seen:
                    seen.add(key)
                    unique_reads.append(key)
                static_jobs.append((w, key, w._sync_gen))
            else:
                dynamic_jobs.append((w, plan, mem_cmd, eb, w._sync_gen))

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

        if not static_jobs and not dynamic_jobs:
            return

        self._sync_plot_busy = True

        def _batch_read_task():
            t_start = time.perf_counter()
            jtag_ms = 0.0
            outputs = {}
            had_error = False
            try:
                with self.jtag_lock:
                    if self.abort_transfers or getattr(self, "session_detached", False):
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

                    if self.abort_transfers or getattr(self, "session_detached", False):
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

                        for w, key, gen in static_jobs:
                            if w.winfo_exists() and w._plot_synced:
                                w.value_label.configure(text_color="#DCE4EE")
                                w.process_read_result(
                                    outputs.get(key, ""),
                                    sync_gen=gen,
                                    from_sync_tick=True,
                                    ext_trig_sample=_resolve_ext_sync(w),
                                )
                        for idx_d, (w, _, _, _, gen) in enumerate(dynamic_jobs):
                            if w is not None and w.winfo_exists() and w._plot_synced:
                                p_err, resp_d = outputs.get(("dyn", idx_d), ("ERR", ""))
                                if p_err == "NULL":
                                    w.show_special_status("NULL", "#FFB74D", from_sync_tick=True)
                                elif p_err == "UNALIGNED":
                                    w.show_special_status("ALIGN", "#FFB74D", from_sync_tick=True)
                                else:
                                    w.value_label.configure(text_color="#DCE4EE")
                                    w.process_read_result(
                                        resp_d,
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
                                    fty = fw.y_data if use_lv else fw._stage_y
                                    ftx = fw.x_data if use_lv else fw._stage_x
                                    keep_cap = fw._trig_n_pre + 1
                                    while len(fty) > keep_cap:
                                        ftx.popleft()
                                        fty.popleft()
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
                                    fty = fw.y_data if use_lv else fw._stage_y
                                    ftx = fw.x_data if use_lv else fw._stage_x
                                    if fw._trig_n_pre > 0:
                                        while len(fty) > fw._trig_n_pre:
                                            ftx.popleft()
                                            fty.popleft()
                                    else:
                                        ftx.clear()
                                        fty.clear()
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
                                for w, _, _ in static_jobs:
                                    if w.winfo_exists() and w._plot_synced:
                                        w.poll_interval.set(str(new_ms))
                                for w, _, _, _, _ in dynamic_jobs:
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
        if self.abort_transfers or self._sync_plot_timer is not None or getattr(self, "session_detached", False):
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