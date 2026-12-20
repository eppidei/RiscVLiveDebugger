# gui_session_hart.py
import os
import re
import threading
from tkinter import filedialog, messagebox

from core.ocd_backend import (
    AUTO_HART_LABEL,
    OpenOCDSession,
    build_openocd_command,
    clear_all_ocd_triggers,
    clear_openocd_target_cache,
    get_effective_target_hart,
    get_requested_target_hart,
    graceful_shutdown_openocd,
    normalize_hart_spec,
    probe_openocd_targets,
    set_requested_target_hart,
    set_session_detached,
    start_openocd_console,
    stop_openocd_console,
    wait_for_openocd_ready,
)
from core.ocd_logger import debug_logger
from core.softconsole_launch import (
    RESET_MODE_HW_HALT,
    RESET_MODE_HW_INIT,
    RESET_MODE_HW_RUN,
    RESET_MODE_LAUNCH_PROFILE,
    RESET_MODE_RESTART_ALL_HARTS,
    default_launch_profile,
    execute_target_reset_or_restart,
    inspect_cfg_reset_quirks,
)
from gui.gui_launch_dialog import SoftConsoleLaunchDialog, ask_or_show_gdb_vs_openocd_reset_guide
from widgets.widgets_breakpoints import BaseBreakpointWidget

debug_logger.register_module("gui_session", __file__)


class SessionHartMixin:
    """OpenOCD server lifecycle, pre-start CLI/clock controls, global hart sync, and JTAG detach/resume."""

    def browse_exe(self):
        cur_exe = self.ocd_exe_path.get().strip()
        init_dir = os.path.dirname(cur_exe) if (cur_exe and os.path.isdir(os.path.dirname(cur_exe))) else None
        fp = filedialog.askopenfilename(
            title="Select openocd.exe",
            initialdir=init_dir,
            filetypes=[("Executable", "*.exe"), ("All Files", "*.*")],
        )
        if fp:
            self.ocd_exe_path.set(fp)
            if hasattr(self, "save_session_config"):
                self.save_session_config()
            if self.elf64_loader_enabled.get():
                self._refresh_objcopy_status(auto_fill=not bool(self.get_objcopy_input_path()), log_result=False)

    def browse_cfg(self):
        cur_cfg = self.ocd_cfg_path.get().strip()
        init_dir = os.path.dirname(cur_cfg) if (cur_cfg and os.path.isdir(os.path.dirname(cur_cfg))) else None
        if not init_dir:
            cur_exe = self.ocd_exe_path.get().strip()
            if cur_exe:
                scripts_cand = os.path.normpath(os.path.join(os.path.dirname(cur_exe), "..", "share", "openocd", "scripts"))
                if os.path.isdir(scripts_cand):
                    init_dir = scripts_cand
        fp = filedialog.askopenfilename(
            title="Select main OpenOCD .cfg",
            initialdir=init_dir,
            filetypes=[("Config Files", "*.cfg"), ("All Files", "*.*")],
        )
        if fp:
            self.ocd_cfg_path.set(fp)
            self._refresh_cfg_smp_hint()
            if hasattr(self, "save_session_config"):
                self.save_session_config()

    def get_ocd_extra_cmds(self) -> str:
        if hasattr(self, "ent_ocd_extra") and self.ent_ocd_extra.winfo_exists():
            return self.ent_ocd_extra.get().strip()
        return ""

    def set_ocd_extra_cmds(self, text: str):
        if not hasattr(self, "ent_ocd_extra") or not self.ent_ocd_extra.winfo_exists():
            return
        prev_state = self.ent_ocd_extra.cget("state")
        if prev_state == "disabled":
            self.ent_ocd_extra.configure(state="normal")
        self.ent_ocd_extra.delete(0, "end")
        if text:
            self.ent_ocd_extra.insert(0, text)
        else:
            # Trigger placeholder_text restoration when unfocused
            if self.focus_get() is not getattr(self.ent_ocd_extra, "_entry", None):
                try:
                    self.ent_ocd_extra._activate_placeholder()
                except Exception:
                    pass
        if prev_state == "disabled":
            self.ent_ocd_extra.configure(state="disabled")
        self._refresh_cfg_smp_hint()
        if hasattr(self, "_schedule_save_session_config"):
            self._schedule_save_session_config()

    def clear_ocd_extra_cmds(self):
        if getattr(self, "ocd_process", None) is not None or getattr(self, "session_detached", False):
            return
        self.set_ocd_extra_cmds("")
        self.focus_set()

    def _set_prestart_ocd_controls_state(self, enabled: bool):
        st = "normal" if enabled else "disabled"
        if hasattr(self, "ent_ocd_extra") and self.ent_ocd_extra.winfo_exists():
            self.ent_ocd_extra.configure(state=st)
        if hasattr(self, "btn_clr_extra") and self.btn_clr_extra.winfo_exists():
            self.btn_clr_extra.configure(state=st)
        if hasattr(self, "jtag_speed_combo") and self.jtag_speed_combo.winfo_exists():
            self.jtag_speed_combo.configure(state=st)

    def _refresh_cfg_smp_hint(self):
        """Passively inspects .cfg and Extra Cmds for 'target smp' / 'DEVICE MPFS' multicore hints."""
        cfg = self.ocd_cfg_path.get().strip()
        extra = self.get_ocd_extra_cmds()
        has_smp = False
        has_mpfs = bool(re.search(r"\bset\s+DEVICE\s+MPFS\b", extra, re.IGNORECASE))

        if cfg and os.path.isfile(cfg):
            try:
                with open(cfg, "r", encoding="utf-8", errors="ignore") as f:
                    for raw_line in f:
                        line = raw_line.split("#", 1)[0].strip()
                        if re.match(r"^target\s+smp\b", line):
                            has_smp = True
                            break
            except Exception:
                pass

        self._cfg_has_smp = has_smp or has_mpfs
        if hasattr(self, "hart_hint_lbl") and self.hart_hint_lbl.winfo_exists():
            if has_mpfs:
                self.hart_hint_lbl.configure(
                    text="[MPFS 5-hart SMP]",
                    text_color="#80CBC4",
                )
            elif has_smp:
                self.hart_hint_lbl.configure(
                    text="[SMP in .cfg]",
                    text_color="#80CBC4",
                )
            else:
                self.hart_hint_lbl.configure(
                    text="",
                    text_color="#78909C",
                )

    # --- GLOBAL HART SELECTOR, LIVE INDICATOR & GRACEFUL FALLBACK ---
    def _set_hart_combo_display(self, text: str):
        self._suppress_hart_cb = True
        try:
            self.target_hart_var.set(text)
        finally:
            self._suppress_hart_cb = False

    def _set_hart_badge_offline(self, connecting: bool = False):
        if not hasattr(self, "hart_indicator_badge") or not self.hart_indicator_badge.winfo_exists():
            return
        req = get_requested_target_hart()
        if connecting:
            disp = "Auto" if req == "auto" else req
            self.hart_indicator_badge.configure(
                text=f" ⏳ HART: Connecting ({disp})... ",
                fg_color="#1E3A4C",
                text_color="#80DEEA",
            )
            return

        if req == "auto":
            self.hart_indicator_badge.configure(
                text=" ○ HART: Auto (Offline) ",
                fg_color="#2A2E33",
                text_color="#90A4AE",
            )
            self._hart_badge_tip.text = (
                "Target Hart: Auto (OCD Current) — Offline.\n"
                "Start OpenOCD or click '⟳ Probe' to discover available harts."
            )
        else:
            self.hart_indicator_badge.configure(
                text=f" ○ HART: {req} (Pending — Offline) ",
                fg_color="#2E353B",
                text_color="#B0BEC5",
            )
            self._hart_badge_tip.text = (
                f"Requested Hart: '{req}' (buffered while OpenOCD is offline).\n"
                "Will verify & apply automatically on connect, or fall back safely if absent."
            )

    def _schedule_backend_hart_event(self, evt: dict):
        if self._closing:
            return
        try:
            self.after(0, lambda e=dict(evt): self._apply_hart_event_ui(e))
        except Exception:
            pass

    def _apply_hart_event_ui(self, evt: dict):
        if self._closing or not self.winfo_exists() or not evt or not evt.get("ok"):
            return

        self._last_hart_evt = dict(evt)
        targets = evt.get("targets") or []
        states = evt.get("states") or {}
        active = evt.get("active_hart") or "default"
        st = (evt.get("state") or states.get(active) or "ready").strip().lower()
        mode = evt.get("mode", "auto")
        is_fallback = bool(evt.get("fallback"))
        failed_hart = evt.get("failed_hart")

        self._known_ocd_targets = list(targets)
        combo_vals = (
            ([AUTO_HART_LABEL] + self._known_ocd_targets)
            if self._known_ocd_targets
            else self.DEFAULT_HART_CHOICES
        )
        self.hart_combo.configure(values=combo_vals)

        if mode == "auto":
            self._set_hart_combo_display(AUTO_HART_LABEL)
        elif active:
            self._set_hart_combo_display(active)

        n_t = len(targets)
        halted_cnt = sum(1 for t in targets if "halted" in (states.get(t) or ""))
        if n_t > 1:
            if halted_cnt > 0:
                multi_tag = f" • {halted_cnt}/{n_t} halted"
            else:
                multi_tag = f" • {n_t} harts"
        elif n_t == 1:
            multi_tag = " • 1 hart"
        else:
            multi_tag = ""

        mode_tag = " (Auto)" if mode == "auto" else ""

        if is_fallback:
            avail_str = ", ".join(targets) if targets else (active or "none")
            self.hart_indicator_badge.configure(
                text=f" ⚠ FALLBACK ➔ {active} [{st.upper() if 'halted' in st else st}] ('{failed_hart}' missing) ",
                fg_color="#4E3810",
                text_color="#FFD740",
            )
            self.log_msg(
                f"[Hart Fallback] Requested hart '{failed_hart}' not present on target "
                f"(available: {avail_str}). Gracefully recovered to '{active}' (Auto)."
            )
        elif "halted" in st:
            self.hart_indicator_badge.configure(
                text=f" ● HART: {active} [HALTED]{mode_tag}{multi_tag} ",
                fg_color="#4E1C1C",
                text_color="#FF8A80",
            )
        else:
            self.hart_indicator_badge.configure(
                text=f" ● HART: {active} [{st}]{mode_tag}{multi_tag} ",
                fg_color="#123B34",
                text_color="#69F0AE",
            )

        # Build detailed multi-hart hover tooltip
        tip_lines = [
            f"Active Target Hart: {active} ({st})",
            f"Selection Mode:     {'Auto (OpenOCD Current)' if mode == 'auto' else 'Pinned Manual Selection'}",
        ]
        if is_fallback:
            tip_lines.append(f"Last Recovery:      '{failed_hart}' not found -> fell back to '{active}'")
        if self._cfg_has_smp:
            tip_lines.append("OpenOCD Config:     'target smp' detected in .cfg (breakpoints halt grouped harts)")
        if targets:
            tip_lines.append(f"Discovered Targets ({len(targets)}):")
            for idx, t_name in enumerate(targets):
                mark = "▶" if t_name == active else " "
                t_st = states.get(t_name, "unknown")
                tip_lines.append(f"  {mark} [{idx}] {t_name:<20} — {t_st}")
        self._hart_badge_tip.text = "\n".join(tip_lines)

    def update_hart_badge_state(self, new_state: str):
        """Fast UI-only state update called when breakpoints hit or resume without extra JTAG traffic."""
        if self._closing or not self._last_hart_evt or getattr(self, "session_detached", False):
            return
        evt = dict(self._last_hart_evt)
        active = evt.get("active_hart")
        st_low = (new_state or "").strip().lower()
        evt["state"] = st_low
        evt["fallback"] = False
        evt["failed_hart"] = None
        if active and isinstance(evt.get("states"), dict):
            evt["states"] = dict(evt["states"])
            evt["states"][active] = st_low
        self._apply_hart_event_ui(evt)

    def _on_hart_selected(self, choice: str):
        if self._suppress_hart_cb or getattr(self, "session_detached", False):
            return
        set_requested_target_hart(choice)
        if not self._known_ocd_targets:
            self.hart_combo.configure(values=self.DEFAULT_HART_CHOICES)
        self.probe_target_harts(silent_if_offline=True, user_switched=True)

    def _on_hart_entry_commit(self, event=None):
        if self._suppress_hart_cb or getattr(self, "session_detached", False):
            return
        typed = self.target_hart_var.get()
        norm = normalize_hart_spec(typed)
        is_return = bool(event is not None and getattr(event, "keysym", "") == "Return")
        if norm != get_requested_target_hart() or is_return:
            set_requested_target_hart(typed)
            if not self._known_ocd_targets:
                self.hart_combo.configure(values=self.DEFAULT_HART_CHOICES)
            self.probe_target_harts(silent_if_offline=True, user_switched=True)

    def probe_target_harts(self, silent_if_offline: bool = False, user_switched: bool = False):
        """Queries OpenOCD targets, applies/validates selected hart (with fallback), and syncs UI."""
        if getattr(self, "session_detached", False):
            if not silent_if_offline:
                self.log_msg("Hart Probe blocked: OpenOCD session is detached. Click 'Resume Session' first.")
            return
        if self._hart_probe_busy:
            self._hart_probe_pending = (silent_if_offline, user_switched)
            return

        self._hart_probe_pending = None
        self._refresh_cfg_smp_hint()
        self._hart_probe_busy = True

        def _worker():
            with self.jtag_lock:
                res = probe_openocd_targets(emit_event=False)

            def _finish():
                self._hart_probe_busy = False
                if self._closing or not self.winfo_exists():
                    return

                pending = getattr(self, "_hart_probe_pending", None)
                if pending is not None:
                    self._hart_probe_pending = None
                    p_silent, p_user = pending
                    self.probe_target_harts(
                        silent_if_offline=bool(silent_if_offline and p_silent),
                        user_switched=bool(user_switched or p_user),
                    )
                    return

                if not res.get("ok"):
                    self._last_hart_evt = None
                    self._known_ocd_targets = []
                    self.hart_combo.configure(values=self.DEFAULT_HART_CHOICES)
                    self._set_hart_badge_offline(connecting=False)
                    req = get_requested_target_hart()
                    disp = AUTO_HART_LABEL if req == "auto" else req
                    if user_switched:
                        self.log_msg(
                            f"[Target Hart] Selected '{disp}' (OpenOCD offline — will verify & apply on connect)."
                        )
                    elif not silent_if_offline:
                        self.log_msg(f"Hart Probe: OpenOCD not reachable on port 6666 ({res.get('error', 'offline')}).")
                    return

                self.abort_transfers = False
                prev_active = self._last_hart_evt.get("active_hart") if self._last_hart_evt else None
                self._apply_hart_event_ui(res)

                active = res.get("active_hart") or "default"
                st = (res.get("state") or "").lower()
                mode = res.get("mode", "auto")

                if user_switched and not res.get("fallback"):
                    mode_lbl = "Auto" if mode == "auto" else "Pinned"
                    n_t = len(res.get("targets") or [])
                    self.log_msg(
                        f"[Target Hart] Active hart -> '{active}' ({mode_lbl}, state: {st or 'ready'}, "
                        f"{n_t or 1} target(s))."
                    )

                # Synchronize halted breakpoint context cleanly when switching harts
                if user_switched and prev_active and active and prev_active != active:
                    halted_bps = [
                        w for w in self.scrollable_frame.winfo_children()
                        if isinstance(w, BaseBreakpointWidget) and w.winfo_exists() and w.is_halted_here
                    ]
                    if halted_bps:
                        if "halted" in st:
                            for bw in halted_bps:
                                if hasattr(bw, "refresh_halted_hart_context"):
                                    bw.refresh_halted_hart_context()
                        else:
                            self.target_halted_at_bp = False
                            for bw in halted_bps:
                                if hasattr(bw, "park_halt_on_hart_switch"):
                                    bw.park_halt_on_hart_switch(active)
                            self.log_msg(
                                f"[Target Hart] Switched to running hart '{active}'; "
                                f"parked halt controls from '{prev_active}'."
                            )

            if not self._closing:
                self.after(0, _finish)

        threading.Thread(target=_worker, daemon=True).start()

    @staticmethod
    def _read_reg_hex(ocd, reg_name: str):
        """Reads a RISC-V register via OpenOCD TCL and returns ('0xXXXXXXXX', int_val) or (None, None)."""
        try:
            out = ocd.send(f"reg {reg_name}")
            m = re.search(r"0x([0-9a-fA-F]+)", out or "")
            if m:
                val = int(m.group(1), 16)
                return f"0x{val:08X}", val
        except Exception:
            pass
        return None, None

    # --- OPENOCD START/STOP, EXTERNAL JTAG DETACH/RESUME & TARGET RESET ---
    def toggle_openocd(self):
        # Escape hatch if user wants to abandon a detached session without reconnecting
        if self.session_detached:
            ctx_widgets = {
                b["widget"]
                for b in ((self.detached_context or {}).get("armed_bps") or [])
                if b.get("widget") is not None
            }
            set_session_detached(False)
            clear_openocd_target_cache()
            self._known_ocd_targets = []
            self.hart_combo.configure(values=self.DEFAULT_HART_CHOICES)
            self.session_detached = False
            self.detached_context = None
            self.stop_all_activity()
            self.abort_transfers = False
            for w in self.scrollable_frame.winfo_children():
                if w in ctx_widgets and hasattr(w, "mark_state_altered"):
                    w.mark_state_altered("Detach Aborted")
            self.btn_start_ocd.configure(
                text="Start OpenOCD", fg_color="#00695C", hover_color="#004D40", state="normal"
            )
            self.btn_detach_ocd.configure(text="Detach Session", state="normal")
            self.btn_resume_ocd.configure(text="Resume Session", state="disabled")
            self.btn_rst.configure(state="normal")
            if hasattr(self, "reset_mode_menu"):
                self.reset_mode_menu.configure(state="normal")
            if hasattr(self, "btn_launch_cfg"):
                self.btn_launch_cfg.configure(state="normal")
            self.hart_combo.configure(state="normal")
            self.btn_probe_harts.configure(state="normal")
            self._set_prestart_ocd_controls_state(True)
            self._set_hart_badge_offline(connecting=False)
            self._update_target_mode_ui()
            self.log_msg("Detached session aborted. Ready to start a fresh OpenOCD session.")
            return

        if self.ocd_process is None:
            if hasattr(self, "save_session_config"):
                self.save_session_config()
            exe = self.ocd_exe_path.get().strip()
            cfg = self.ocd_cfg_path.get().strip()
            extra = self.get_ocd_extra_cmds()
            spd_raw = self.ocd_jtag_speed.get().strip()

            _, _, cmd_err, notes = build_openocd_command(
                exe_path=exe,
                cfg_path=cfg,
                extra_cmds=extra,
                jtag_speed_khz=spd_raw,
            )
            if cmd_err:
                self.log_msg(f"ERROR: {cmd_err}")
                return

            for n in notes:
                self.log_msg(f"[OCD Args] {n}")

            try:
                set_session_detached(False)
                clear_openocd_target_cache()
                self._refresh_cfg_smp_hint()
                self.abort_transfers = False
                proc = start_openocd_console(
                    exe,
                    cfg,
                    extra_cmds=extra,
                    jtag_speed_khz=spd_raw,
                )
                self.ocd_process = proc
                self.btn_start_ocd.configure(text="Stop OpenOCD", fg_color="#C62828", hover_color="#b71c1c")
                self.btn_detach_ocd.configure(text="Detach Session", state="normal")
                self.btn_resume_ocd.configure(text="Resume Session", state="disabled")
                self._set_prestart_ocd_controls_state(False)
                self._set_hart_badge_offline(connecting=True)

                ovr_parts = []
                if extra:
                    ovr_parts.append(f"Extra: {extra}")
                if spd_raw and spd_raw.lower() not in ("default", "default (.cfg)", "auto", ".cfg", "cfg"):
                    ovr_parts.append(f"JTAG: {spd_raw} kHz")
                ovr_tag = f" [{', '.join(ovr_parts)}]" if ovr_parts else ""
                self.log_msg(f"OpenOCD started in colorized console window{ovr_tag}.")

                def _wait_ready_and_discover():
                    ready, err = wait_for_openocd_ready(proc=proc, timeout=12.0)
                    if self._closing or self.ocd_process is not proc or self.session_detached:
                        return
                    if not ready:
                        exited = proc.poll() is not None

                        def _on_not_ready():
                            if self._closing or not self.winfo_exists():
                                return
                            self._set_hart_badge_offline(connecting=False)
                            if exited and self.ocd_process is proc:
                                self.ocd_process = None
                                self.btn_start_ocd.configure(
                                    text="Start OpenOCD", fg_color="#00695C", hover_color="#004D40"
                                )
                                self._set_prestart_ocd_controls_state(True)
                            if self.target_mode_var.get() != "Attach (Running)":
                                self.log_msg(f"Target ELF Auto-Load skipped: {err}")
                            else:
                                self.log_msg(f"OpenOCD readiness note: {err}")

                        try:
                            self.after(0, _on_not_ready)
                        except Exception:
                            pass
                        return

                    with self.jtag_lock:
                        probe_res = probe_openocd_targets(emit_event=False)

                    def _after_ready():
                        if self._closing or self.ocd_process is not proc or self.session_detached:
                            return
                        if probe_res.get("ok"):
                            self._apply_hart_event_ui(probe_res)
                        if self.target_mode_var.get() != "Attach (Running)":
                            self.execute_elf_target_load(from_start_ocd=True)

                    self.after(0, _after_ready)

                threading.Thread(target=_wait_ready_and_discover, daemon=True).start()
            except Exception as e:
                self._set_prestart_ocd_controls_state(True)
                self.log_msg(f"Failed to start OpenOCD: {e}")
        else:
            set_session_detached(False)
            self.stop_all_activity()
            stop_openocd_console(self.ocd_process)
            self.ocd_process = None
            clear_openocd_target_cache()
            self._last_hart_evt = None
            self._known_ocd_targets = []
            self.hart_combo.configure(values=self.DEFAULT_HART_CHOICES)
            self._set_prestart_ocd_controls_state(True)
            self._set_hart_badge_offline(connecting=False)
            self.btn_start_ocd.configure(text="Start OpenOCD", fg_color="#00695C", hover_color="#004D40")
            self.log_msg("OpenOCD server stopped. All polling and queued reads flushed.")

    def detach_openocd_session(self):
        """Snapshots target state, warns user, clears OpenOCD triggers cleanly, and releases JTAG pins."""
        if self.session_detached:
            return
        self.btn_detach_ocd.configure(text="Checking...", state="disabled")

        def _probe_task():
            with self.jtag_lock:
                try:
                    with OpenOCDSession(timeout=2.0, ignore_detach=True) as ocd:
                        state = ocd.send("[target current] curstate").strip().lower()
                        was_halted = "halted" in state
                        pc_str, pc_int = self._read_reg_hex(ocd, "pc") if was_halted else (None, None)
                        sp_str, sp_int = self._read_reg_hex(ocd, "sp") if was_halted else (None, None)
                        ra_str, ra_int = self._read_reg_hex(ocd, "ra") if was_halted else (None, None)
                except Exception as e:
                    if not self._closing:
                        self.after(0, lambda err=str(e): self._on_detach_probe_failed(err))
                    return

            if not self._closing:
                self.after(
                    0,
                    lambda: self._confirm_and_execute_detach(
                        state, was_halted, pc_str, pc_int, sp_str, sp_int, ra_str, ra_int
                    ),
                )

        threading.Thread(target=_probe_task, daemon=True).start()

    def _on_detach_probe_failed(self, err_msg: str):
        self.btn_detach_ocd.configure(text="Detach Session", state="normal")
        self.log_msg(f"Detach Failed (Is OpenOCD running on port 6666?): {err_msg}")

    def _confirm_and_execute_detach(self, state, was_halted, pc_str, pc_int, sp_str, sp_int, ra_str, ra_int):
        halt_before_detach = False
        active_hart = get_effective_target_hart() or "target"

        if not was_halted:
            ans = messagebox.askyesnocancel(
                "Target Running — Halt Before Detaching?",
                f"Target ({active_hart}) is currently RUNNING (not halted at a breakpoint).\n\n"
                "• YES: Halt the CPU right now to freeze its PC before releasing JTAG.\n"
                "• NO: Detach OpenOCD while leaving the CPU free-running.\n"
                "• CANCEL: Abort detach.\n\n"
                "Note: Do NOT issue a reset in your external JTAG client while detached.",
            )
            if ans is None:
                self.btn_detach_ocd.configure(text="Detach Session", state="normal")
                return
            halt_before_detach = bool(ans)
        else:
            ok = messagebox.askokcancel(
                "Detach OpenOCD Session — JTAG Handoff Warning",
                f"Target ({active_hart}) is currently HALTED at PC = {pc_str or 'unknown'}.\n\n"
                "OpenOCD will shut down cleanly to release the USB JTAG pins for your hardware debugger "
                "(e.g. Synopsys Identify / SmartDebug).\n\n"
                "IMPORTANT HANDOFF RULES:\n"
                "1. Do NOT reset the CPU/FPGA in the external JTAG tool.\n"
                "2. Free-running FPGA fabric logic, DMAs, and watchdogs keep clocking while halted.\n"
                "3. Disconnect/close the external JTAG tool before clicking 'Resume Session'.",
            )
            if not ok:
                self.btn_detach_ocd.configure(text="Detach Session", state="normal")
                return

        # Freeze auto-polling without wiping armed breakpoint widgets
        self.abort_transfers = True
        self.disable_all_auto_poll()

        armed_bps = []
        for w in self.scrollable_frame.winfo_children():
            if getattr(w, "is_armed", False) and w.winfo_exists():
                armed_bps.append(
                    {
                        "widget": w,
                        "set_cmd": getattr(w, "set_cmd", None),
                        "was_halted_here": bool(getattr(w, "is_halted_here", False)),
                    }
                )

        proc_to_close = self.ocd_process
        self.btn_detach_ocd.configure(text="Detaching...", state="disabled")

        def _detach_worker():
            nonlocal was_halted, pc_str, pc_int, sp_str, sp_int, ra_str, ra_int
            snap_hart = get_effective_target_hart()
            with self.jtag_lock:
                try:
                    with OpenOCDSession(timeout=8.0, ignore_detach=True) as ocd:
                        snap_hart = get_effective_target_hart() or snap_hart
                        if halt_before_detach:
                            ocd.send("halt; wait_halt")
                            was_halted = True
                            pc_str, pc_int = self._read_reg_hex(ocd, "pc")
                            sp_str, sp_int = self._read_reg_hex(ocd, "sp")
                            ra_str, ra_int = self._read_reg_hex(ocd, "ra")
                        # Clear triggers cleanly so no orphaned tdata1 trigger remains while detached; CPU stays halted
                        clear_all_ocd_triggers(ocd)
                        ocd.send("shutdown")
                except Exception:
                    pass

                graceful_shutdown_openocd(proc_to_close)
                clear_openocd_target_cache()
                set_session_detached(True)

            def _apply_detached_ui():
                self.ocd_process = None
                self.session_detached = True
                self.detached_context = {
                    "active_hart": snap_hart,
                    "was_halted": was_halted,
                    "halted_by_detach": halt_before_detach,
                    "pc_str": pc_str,
                    "pc_int": pc_int,
                    "sp_str": sp_str,
                    "sp_int": sp_int,
                    "ra_str": ra_str,
                    "ra_int": ra_int,
                    "armed_bps": armed_bps,
                }

                for b in armed_bps:
                    if b["widget"].winfo_exists() and hasattr(b["widget"], "set_detached_ui"):
                        b["widget"].set_detached_ui(True, pc_str)

                self.btn_start_ocd.configure(
                    text="Abort Detach", fg_color="#555555", hover_color="#424242", state="normal"
                )
                self.btn_detach_ocd.configure(text="Detached", state="disabled")
                self.btn_resume_ocd.configure(text="Resume Session", state="normal")
                self.btn_rst.configure(state="disabled")
                if hasattr(self, "reset_mode_menu"):
                    self.reset_mode_menu.configure(state="disabled")
                if hasattr(self, "btn_launch_cfg"):
                    self.btn_launch_cfg.configure(state="disabled")
                self.hart_combo.configure(state="disabled")
                self.btn_probe_harts.configure(state="disabled")
                self._set_prestart_ocd_controls_state(False)
                self.hart_indicator_badge.configure(
                    text=f" 🔌 DETACHED: {snap_hart or 'target'} ",
                    fg_color="#3B1B54",
                    text_color="#E1BEE7",
                )
                self._update_target_mode_ui()

                state_desc = f"HALTED at PC={pc_str}" if was_halted else "RUNNING"
                self.log_msg(
                    f"[DETACHED] OpenOCD closed & JTAG pins released ({snap_hart or 'target'}: {state_desc}). "
                    "Close external JTAG tool before clicking 'Resume Session'."
                )

            if not self._closing:
                self.after(0, _apply_detached_ui)

        threading.Thread(target=_detach_worker, daemon=True).start()

    def resume_openocd_session(self):
        """Re-launches/reconnects OpenOCD, verifies target state & PC/SP/RA, and restores hardware triggers."""
        if not self.session_detached or not self.detached_context:
            return

        exe = self.ocd_exe_path.get().strip()
        cfg = self.ocd_cfg_path.get().strip()
        extra = self.get_ocd_extra_cmds()
        spd_raw = self.ocd_jtag_speed.get().strip()

        self.btn_resume_ocd.configure(text="Reconnecting...", state="disabled")
        self.btn_start_ocd.configure(state="disabled")
        alive_bp_cmds = [
            b["set_cmd"]
            for b in (self.detached_context.get("armed_bps") or [])
            if b.get("widget") is not None and b["widget"].winfo_exists() and b.get("set_cmd")
        ]

        def _resume_worker():
            spawned_proc = None
            already_up, _ = wait_for_openocd_ready(proc=None, timeout=0.4)
            if not already_up:
                _, _, cmd_err, _ = build_openocd_command(
                    exe_path=exe,
                    cfg_path=cfg,
                    extra_cmds=extra,
                    jtag_speed_khz=spd_raw,
                )
                if cmd_err:
                    if not self._closing:
                        self.after(
                            0,
                            lambda msg=cmd_err: self._on_resume_failed(
                                f"{msg} (or start external OpenOCD before clicking 'Resume Session')."
                            ),
                        )
                    return
                try:
                    spawned_proc = start_openocd_console(
                        exe,
                        cfg,
                        extra_cmds=extra,
                        jtag_speed_khz=spd_raw,
                    )
                except Exception as e:
                    if not self._closing:
                        self.after(
                            0, lambda err=str(e): self._on_resume_failed(f"Failed to launch OpenOCD: {err}")
                        )
                    return

            ready, state_or_err = wait_for_openocd_ready(proc=spawned_proc, timeout=12.0)
            if not ready:
                if spawned_proc is not None:
                    stop_openocd_console(spawned_proc)
                if not self._closing:
                    self.after(
                        0,
                        lambda err=state_or_err: self._on_resume_failed(
                            f"{err}\n\nEnsure your other JTAG client (e.g. Identify / SmartDebug) is closed so the USB JTAG probe is free."
                        ),
                    )
                return

            ctx = self.detached_context
            probe_res = None
            with self.jtag_lock:
                try:
                    with OpenOCDSession(timeout=12.0, ignore_detach=True) as ocd:
                        # Ensure we verify registers against the exact hart snapshotted before Detach
                        snap_hart = ctx.get("active_hart")
                        if snap_hart and get_requested_target_hart() == "auto":
                            ocd.send(f"targets {{{snap_hart}}}")
                        probe_res = probe_openocd_targets(ocd=ocd, emit_event=False)
                        if snap_hart and get_requested_target_hart() == "auto":
                            ocd.send(f"targets {{{snap_hart}}}")

                        curstate = ocd.send("[target current] curstate").strip().lower()
                        now_halted = "halted" in curstate
                        new_pc_str, new_pc_int = self._read_reg_hex(ocd, "pc") if now_halted else (None, None)
                        new_sp_str, new_sp_int = self._read_reg_hex(ocd, "sp") if now_halted else (None, None)
                        new_ra_str, new_ra_int = self._read_reg_hex(ocd, "ra") if now_halted else (None, None)

                        expected_halted = ctx["was_halted"]
                        pc_matches = (ctx["pc_int"] == new_pc_int) if (expected_halted and now_halted) else False
                        state_intact = (expected_halted and now_halted and pc_matches) or (
                            not expected_halted and not now_halted
                        )

                        resynced_count = 0
                        if state_intact:
                            for cmd_s in alive_bp_cmds:
                                ocd.send(cmd_s)
                                resynced_count += 1
                except Exception as e:
                    if spawned_proc is not None:
                        stop_openocd_console(spawned_proc)
                    if not self._closing:
                        self.after(
                            0, lambda err=str(e): self._on_resume_failed(f"JTAG verification query failed: {err}")
                        )
                    return

                set_session_detached(False)
                self.abort_transfers = False

            if not self._closing:
                self.after(
                    0,
                    lambda: self._finish_resume_session(
                        spawned_proc,
                        probe_res,
                        curstate,
                        now_halted,
                        new_pc_str,
                        new_pc_int,
                        new_sp_str,
                        new_sp_int,
                        new_ra_str,
                        new_ra_int,
                        state_intact,
                        resynced_count,
                    ),
                )

        threading.Thread(target=_resume_worker, daemon=True).start()

    def _on_resume_failed(self, msg: str):
        """Keeps detached snapshot alive so the user can close Identify and retry 'Resume Session'."""
        self.btn_resume_ocd.configure(text="Resume Session", state="normal")
        self.btn_start_ocd.configure(state="normal")
        self.log_msg(f"Resume Session Failed: {msg.splitlines()[0]}")
        messagebox.showerror("Resume Session Failed — JTAG Busy or Unreachable", msg)

    def _finish_resume_session(
        self,
        spawned_proc,
        probe_res,
        curstate,
        now_halted,
        new_pc_str,
        new_pc_int,
        new_sp_str,
        new_sp_int,
        new_ra_str,
        new_ra_int,
        state_intact,
        resynced_count,
    ):
        ctx = self.detached_context
        self.detached_context = None
        self.session_detached = False
        if spawned_proc is not None:
            self.ocd_process = spawned_proc

        if self.ocd_process is not None:
            self.btn_start_ocd.configure(
                text="Stop OpenOCD", fg_color="#C62828", hover_color="#b71c1c", state="normal"
            )
        else:
            self.btn_start_ocd.configure(
                text="Start OpenOCD", fg_color="#00695C", hover_color="#004D40", state="normal"
            )
        self.btn_detach_ocd.configure(text="Detach Session", state="normal")
        self.btn_resume_ocd.configure(text="Resume Session", state="disabled")
        self.btn_rst.configure(state="normal")
        if hasattr(self, "reset_mode_menu"):
            self.reset_mode_menu.configure(state="normal")
        if hasattr(self, "btn_launch_cfg"):
            self.btn_launch_cfg.configure(state="normal")
        self.hart_combo.configure(state="normal")
        self.btn_probe_harts.configure(state="normal")
        self._set_prestart_ocd_controls_state(self.ocd_process is None)
        self._update_target_mode_ui()
        if probe_res and probe_res.get("ok"):
            self._apply_hart_event_ui(probe_res)

        expected_halted = ctx["was_halted"]

        # Case 1: Halted state & PC verified intact
        if expected_halted and state_intact:
            any_bp_halted = any(b["was_halted_here"] and b["widget"].winfo_exists() for b in ctx["armed_bps"])
            self.target_halted_at_bp = any_bp_halted
            for b in ctx["armed_bps"]:
                if b["widget"].winfo_exists() and hasattr(b["widget"], "set_detached_ui"):
                    b["widget"].set_detached_ui(False, new_pc_str)

            self.refresh_other_widgets_halted()

            sp_changed = ctx["sp_int"] is not None and new_sp_int is not None and ctx["sp_int"] != new_sp_int
            ra_changed = ctx["ra_int"] is not None and new_ra_int is not None and ctx["ra_int"] != new_ra_int
            if sp_changed or ra_changed:
                warn = (
                    f"PC still matches ({new_pc_str}), but SP/RA changed while detached:\n"
                    f"  SP: {ctx['sp_str']} -> {new_sp_str}\n"
                    f"  RA: {ctx['ra_str']} -> {new_ra_str}\n\n"
                    "Target was kept HALTED. Inspect variables before resuming execution."
                )
                self.log_msg(f"[RESUME WARNING] PC={new_pc_str} matched, but SP/RA changed during detach!")
                messagebox.showwarning("Register Change Detected During Detach", warn)
                return

            self.log_msg(
                f"[RESUMED SESSION] Verified CPU still HALTED at PC={new_pc_str} (SP/RA intact). "
                f"Re-synced {resynced_count} trigger(s)."
            )

            if ctx.get("halted_by_detach") and not any_bp_halted:
                if messagebox.askyesno(
                    "Session Verified — Resume CPU Execution?",
                    f"Verified CPU still halted at PC = {new_pc_str}.\n\nResume firmware execution now?",
                ):
                    def _unpause():
                        with self.jtag_lock:
                            try:
                                with OpenOCDSession(timeout=2.0) as ocd:
                                    ocd.send("resume")
                                if not self._closing:
                                    self.after(0, lambda: self.update_hart_badge_state("running"))
                                    self.after(0, lambda: self.log_msg("Target CPU resumed after JTAG handoff."))
                            except Exception as e:
                                if not self._closing:
                                    self.after(0, lambda err=str(e): self.log_msg(f"Resume CPU error: {err}"))

                    threading.Thread(target=_unpause, daemon=True).start()
            return

        # Case 2: Detached while running and still running
        if not expected_halted and state_intact:
            self.target_halted_at_bp = False
            for b in ctx["armed_bps"]:
                if b["widget"].winfo_exists() and hasattr(b["widget"], "set_detached_ui"):
                    b["widget"].set_detached_ui(False)
            self.log_msg(f"[RESUMED SESSION] Reattached to running target; re-armed {resynced_count} trigger(s).")
            return

        # Case 3: Target state or PC was altered while detached!
        self.target_halted_at_bp = False
        if expected_halted and not now_halted:
            reason = "Target Now Running"
            detail_msg = (
                f"Expected CPU HALTED at PC = {ctx['pc_str']}, but target is now RUNNING ({curstate}).\n\n"
                "A reset or resume occurred while detached (check your external JTAG tool or OpenOCD .cfg script). "
                "Previous breakpoints were left disarmed for safety."
            )
        elif expected_halted and now_halted:
            reason = f"PC Moved -> {new_pc_str}"
            self.refresh_other_widgets_halted()
            detail_msg = (
                f"CPU is halted, but Program Counter changed while detached!\n\n"
                f"  Before Detach: PC = {ctx['pc_str']}\n"
                f"  On Reconnect:  PC = {new_pc_str}\n\n"
                "Target remains HALTED for inspection, and previous breakpoints were disarmed so you don't step from an unexpected state."
            )
        else:
            reason = f"Halted @ {new_pc_str}"
            self.refresh_other_widgets_halted()
            detail_msg = f"Target was running before detach, but is now HALTED at PC = {new_pc_str}."

        for b in ctx["armed_bps"]:
            if b["widget"].winfo_exists() and hasattr(b["widget"], "mark_state_altered"):
                b["widget"].mark_state_altered(reason)

        self.log_msg(f"[STATE ALTERED] {reason} detected on Resume Session! Triggers left disarmed.")
        messagebox.showwarning("Target State Altered During JTAG Detach", detail_msg)

    # --- SOFTCONSOLE (.LAUNCH) IMPORTER & MULTI-MODE RESET / SOFT-RESTART ---
    def open_softconsole_launch_dialog(self):
        if getattr(self, "session_detached", False):
            self.log_msg("SoftConsole Launch Dialog blocked while session is detached. Click 'Resume Session' first.")
            return
        SoftConsoleLaunchDialog(self)

    def open_reset_behavior_guide(self):
        ask_or_show_gdb_vs_openocd_reset_guide(self, requested_hw_mode=None)

    def _on_reset_mode_changed(self, _choice: str = None):
        self._refresh_reset_button_style()
        if hasattr(self, "_schedule_save_session_config"):
            self._schedule_save_session_config()

    def _refresh_launch_btn_badge(self):
        if not hasattr(self, "btn_launch_cfg") or not self.btn_launch_cfg.winfo_exists():
            return
        prof = getattr(self, "launch_profile", None) or {}
        ln = (prof.get("launch_name") or "").strip()
        if ln:
            self.btn_launch_cfg.configure(
                fg_color="#00695C",
                hover_color="#004D40",
                border_width=1,
                border_color="#4DD0E1",
            )
            if hasattr(self, "_launch_btn_tip"):
                self._launch_btn_tip.text = (
                    f"Active SoftConsole Profile: {ln}.launch\n"
                    f"• Initial Reset: {'reset ' + prof.get('first_reset_type', 'init') if prof.get('do_first_reset') else 'OFF'}\n"
                    f"• PC Restart: {prof.get('pc_mode', 'all_harts_start')} ({prof.get('pc_symbol') or '_start'})\n"
                    f"• Breakpoint: {prof.get('stop_at') if prof.get('set_stop_at') else 'OFF'}  |  "
                    f"Continue: {'ON' if prof.get('do_continue') else 'OFF'}\n"
                    "Click to edit or import another SoftConsole .launch file."
                )
        else:
            self.btn_launch_cfg.configure(
                fg_color="#00838F",
                hover_color="#006064",
                border_width=0,
            )

    def _refresh_reset_button_style(self):
        if not hasattr(self, "btn_rst") or not self.btn_rst.winfo_exists():
            return
        mode = self.reset_mode_var.get()
        if mode in (RESET_MODE_HW_INIT, RESET_MODE_HW_HALT, RESET_MODE_HW_RUN):
            self.btn_rst.configure(fg_color="#C62828", hover_color="#8E0000")
            if hasattr(self, "_rst_btn_tip"):
                self._rst_btn_tip.text = (
                    f"Execute '{mode}':\n"
                    "⚠ Hardware reset targets silicon Boot Vector / eNVM (or sets PC=0x0 on microsemi-riscv.cfg) "
                    "and does NOT jump to RAM '_start'."
                )
        else:
            self.btn_rst.configure(fg_color="#E65100", hover_color="#BF360C")
            if hasattr(self, "_rst_btn_tip"):
                self._rst_btn_tip.text = (
                    f"Execute '{mode}':\n"
                    "Clears stale hardware triggers, moves PC cleanly to firmware entry (preserving RAM code), "
                    "and resumes/halts per mode."
                )

    def apply_softconsole_launch_profile(
        self, prof: dict, imported_ocd_meta: dict = None, execute_now: bool = False
    ):
        """Applies an imported or edited SoftConsole launch configuration to the dashboard."""
        merged = default_launch_profile()
        if isinstance(prof, dict):
            merged.update(prof)
        self.launch_profile = merged

        meta = imported_ocd_meta or {}
        ocd_running = getattr(self, "ocd_process", None) is not None
        changed_running_args = False

        if meta.get("ocd_exe_path"):
            if meta["ocd_exe_path"] != self.ocd_exe_path.get().strip():
                self.ocd_exe_path.set(meta["ocd_exe_path"])
                if ocd_running:
                    changed_running_args = True
        if meta.get("ocd_cfg_path"):
            if meta["ocd_cfg_path"] != self.ocd_cfg_path.get().strip():
                self.ocd_cfg_path.set(meta["ocd_cfg_path"])
                if ocd_running:
                    changed_running_args = True
        if "extra_ocd_cmds" in meta and meta.get("ok"):
            new_extra = (meta.get("extra_ocd_cmds") or "").strip()
            if new_extra != self.get_ocd_extra_cmds():
                self.set_ocd_extra_cmds(new_extra)
                if ocd_running:
                    changed_running_args = True
        if meta.get("jtag_speed_khz"):
            new_spd = str(meta["jtag_speed_khz"])
            if new_spd != self.ocd_jtag_speed.get().strip():
                self.ocd_jtag_speed.set(new_spd)
                if ocd_running:
                    changed_running_args = True

        for note in (meta.get("notes") or []):
            self.log_msg(f"[.launch] {note}")

        if changed_running_args:
            self.log_msg(
                "[.launch] Updated OpenOCD path/args in toolbar — Stop and Start OpenOCD for new pre-start args to take effect."
            )

        # Load symbols & executable .elf if present
        elf_fp = (merged.get("elf_path") or "").strip()
        if (merged.get("load_symbols") or merged.get("load_executable")) and elf_fp:
            if os.path.isfile(elf_fp):
                cur_elf = (self._symbol_sources.get("elf") or {}).get("filepath", "")
                if os.path.normcase(os.path.abspath(cur_elf)) != os.path.normcase(os.path.abspath(elf_fp)):
                    self.load_elf_from_path(elf_fp, quiet_elf64_tip=bool(merged.get("load_executable")))
            else:
                self.log_msg(
                    f"[.launch] ELF binary not found on disk yet: '{elf_fp}' (build project or browse to .elf)."
                )

        # Auto-reset pinned 'mpfs.*' hart back to Auto if switching to a single-hart Mi-V .launch
        is_mpfs_extra = bool(re.search(r"\bset\s+DEVICE\s+(?:MPFS|G5SOC)", self.get_ocd_extra_cmds(), re.IGNORECASE))
        if meta.get("ok") and not is_mpfs_extra and get_requested_target_hart().lower().startswith("mpfs."):
            set_requested_target_hart("auto")
            if not self._known_ocd_targets:
                self.hart_combo.configure(values=self.DEFAULT_HART_CHOICES)
            self._set_hart_combo_display(AUTO_HART_LABEL)
            if not ocd_running:
                self._set_hart_badge_offline(connecting=False)
            self.log_msg("[.launch] Switched from PolarFire SoC to non-MPFS target — reset TARGET HART to Auto.")

        # Auto-enable ELF64 (.bin) objcopy loader for RV64 debug launches, or turn OFF for RV32 ELF32 launches
        elf_src = self._symbol_sources.get("elf")
        if merged.get("load_executable") and elf_src and elf_src.get("is_elf64"):
            if not self.elf64_loader_enabled.get():
                self._elf64_warned_once = True
                self.elf64_loader_enabled.set(True)
                self.elf64_bar.grid()
                found_obj = self._refresh_objcopy_status(
                    auto_fill=not bool(self.get_objcopy_input_path()),
                    log_result=False,
                )
                if found_obj:
                    self.log_msg(
                        f"[.launch] Auto-enabled 'ELF64 (.bin)' loader for 64-bit firmware using {os.path.basename(found_obj)}."
                    )
                else:
                    self.log_msg(
                        "[.launch] Auto-enabled 'ELF64 (.bin)' for 64-bit firmware — please verify RISC-V objcopy path."
                    )
        elif elf_src and not elf_src.get("is_elf64") and self.elf64_loader_enabled.get():
            self.elf64_loader_enabled.set(False)
            self.elf64_bar.grid_remove()
            self.log_msg(
                "[.launch] 32-bit ELF32 firmware detected — using native OpenOCD load_image (ELF64 .bin loader turned OFF)."
            )

        is_passive_attach = (
            not merged.get("load_executable")
            and merged.get("pc_mode") == "none"
            and not merged.get("do_second_reset")
            and not merged.get("set_pc_register")
        )
        if merged.get("load_executable") and self._has_loadable_elf():
            self.target_mode_var.set("Load .elf (Launch Config)")
        else:
            self.target_mode_var.set("Attach (Running)")

        # Keep RESET on safe '_start' restart when importing an attach-only .launch (which has no restart PC!)
        if is_passive_attach:
            self.reset_mode_var.set(RESET_MODE_RESTART_ALL_HARTS)
        else:
            self.reset_mode_var.set(RESET_MODE_LAUNCH_PROFILE)
        self._refresh_cfg_smp_hint()
        self._refresh_launch_btn_badge()
        self._refresh_reset_button_style()
        self._update_target_mode_ui()
        if hasattr(self, "save_session_config"):
            self.save_session_config()

        ln_lbl = f"'{merged['launch_name']}.launch'" if merged.get("launch_name") else "SoftConsole Launch Profile"
        bp_lbl = f", break @ {merged['stop_at']}" if merged.get("set_stop_at") else ""
        cont_lbl = "Continue=ON" if merged.get("do_continue") else "Continue=OFF (halt @ entry)"
        self.log_msg(
            f"[.launch Applied] {ln_lbl} -> Mode: '{self.target_mode_var.get()}', "
            f"PC: {merged.get('pc_mode')}{bp_lbl}, {cont_lbl}."
        )

        if execute_now:
            if self.ocd_process is not None:
                if merged.get("load_executable") and self._has_loadable_elf():
                    self.execute_elf_target_load(from_start_ocd=False)
                else:
                    self.probe_target_harts(silent_if_offline=False)
            else:
                already_up, _ = wait_for_openocd_ready(proc=None, timeout=0.25)
                if already_up:
                    if merged.get("load_executable") and self._has_loadable_elf():
                        self.execute_elf_target_load(from_start_ocd=False)
                    else:
                        self.probe_target_harts(silent_if_offline=False)
                else:
                    self.toggle_openocd()

    def reset_target(self):
        if getattr(self, "session_detached", False):
            self.log_msg("Reset blocked: Session is detached. Click 'Resume Session' first.")
            return
        if getattr(self, "_reset_busy", False):
            return

        mode = self.reset_mode_var.get()
        if mode in (RESET_MODE_HW_INIT, RESET_MODE_HW_HALT, RESET_MODE_HW_RUN) and not getattr(
            self, "_suppress_hw_reset_warn", False
        ):
            choice = ask_or_show_gdb_vs_openocd_reset_guide(self, requested_hw_mode=mode)
            if choice == "cancel":
                return
            if choice == "restart_start":
                mode = RESET_MODE_RESTART_ALL_HARTS
                self.reset_mode_var.set(mode)
                self._refresh_reset_button_style()
                if hasattr(self, "save_session_config"):
                    self.save_session_config()

        self._reset_busy = True
        self.abort_transfers = False
        self.btn_rst.configure(text="...", state="disabled")

        elf_snap = dict(self.elf_info) if self.elf_info else None
        func_snap = dict(self.func_symbols) if self.func_symbols else None
        sym_snap = dict(self.symbol_table) if self.symbol_table else None
        prof_snap = dict(getattr(self, "launch_profile", None) or default_launch_profile())
        cfg_snap = self.ocd_cfg_path.get().strip()
        extra_snap = self.get_ocd_extra_cmds()

        def _task():
            with self.jtag_lock:
                try:
                    res = execute_target_reset_or_restart(
                        mode,
                        elf_info=elf_snap,
                        func_symbols=func_snap,
                        symbol_table=sym_snap,
                        launch_profile=prof_snap,
                    )
                except Exception as e:
                    res = {"ok": False, "error": f"{e} (Is OpenOCD running on port 6666?)"}

            def _after_rst():
                self._reset_busy = False
                if self._closing or not self.winfo_exists():
                    return
                if not getattr(self, "session_detached", False):
                    self.btn_rst.configure(text="Execute", state="normal")

                if not res.get("ok"):
                    self.log_msg(f"Reset / Restart ERROR: {res.get('error', 'Unknown error')}")
                    return

                for w in self.scrollable_frame.winfo_children():
                    if isinstance(w, BaseBreakpointWidget) and w.winfo_exists():
                        w.force_disarm_local(note="CPU Reset/Restart")

                probe_res = res.get("probe_res")
                if probe_res and probe_res.get("ok"):
                    self._apply_hart_event_ui(probe_res)

                for note in (res.get("notes") or []):
                    self.log_msg(f"[Reset Info] {note}")

                pc_after = res.get("pc_after")
                quirks = inspect_cfg_reset_quirks(cfg_snap, extra_snap)
                if pc_after == 0 and mode in (RESET_MODE_HW_INIT, RESET_MODE_HW_HALT):
                    self.log_msg(
                        "[HW Reset Warning] Target halted at PC = 0x00000000 ('microsemi-riscv.cfg' init_regs sets reg pc 0). "
                        "Do NOT resume from 0x0 — use '↻ Restart @ _start (All Harts)' or 'Load' to set Entry PC!"
                    )
                elif mode == RESET_MODE_HW_RUN and quirks.get("has_empty_init_reset"):
                    self.log_msg(
                        "[HW Reset Note] Sent 'reset run'. Note: 'microsemi-riscv.cfg' defines an empty init_reset proc — "
                        "choose '↻ Restart @ _start (All Harts)' to restart RAM firmware from _start."
                    )

                pc_tag = f" | PC = 0x{pc_after:08X}" if pc_after is not None else ""
                self.log_msg(
                    f"[Reset / Restart] {res.get('action', mode)} | Active Hart: '{res.get('active_hart', 'target')}'{pc_tag}."
                )

                if res.get("halted"):
                    self.disable_all_auto_poll()
                    self.update_hart_badge_state("halted")
                    if hasattr(self, "_sync_breakpoint_inspector_widget") and (
                        res.get("bp_armed") or mode in (RESET_MODE_LAUNCH_PROFILE, RESET_MODE_HW_INIT, RESET_MODE_HW_HALT)
                    ):
                        self._sync_breakpoint_inspector_widget(
                            halt_sym=res.get("halt_sym") or "_start",
                            halt_addr=res.get("halt_addr") or f"0x{(pc_after or 0):08X}",
                            bp_armed=bool(res.get("bp_armed")),
                            is_halted=True,
                        )
                    else:
                        self.target_halted_at_bp = False
                        self.refresh_other_widgets_halted()
                else:
                    self.target_halted_at_bp = False
                    self.update_hart_badge_state("running")
                    if res.get("bp_armed") and hasattr(self, "_sync_breakpoint_inspector_widget"):
                        self._sync_breakpoint_inspector_widget(
                            halt_sym=res.get("halt_sym") or "main",
                            halt_addr=res.get("halt_addr") or "0x00000000",
                            bp_armed=True,
                            is_halted=False,
                        )

            if not self._closing:
                self.after(0, _after_rst)

        threading.Thread(target=_task, daemon=True).start()