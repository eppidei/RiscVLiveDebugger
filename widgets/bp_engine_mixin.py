# widgets/bp_engine_mixin.py
"""
Hardware breakpoint / watchpoint execution lifecycle mixin for BaseBreakpointWidget:
  - Live C/Python condition validation & callbacks
  - Arm / Disarm over OpenOCD TCL
  - Atomic conditional halt polling (with post-store watchpoint step & false-hit auto-resume)
  - Breakpoint hit context inspection, Step Over / Step Into, Resume, AMP hart switch, & JTAG Detach
"""
import threading
import time

from core.bp_condition import (
    ConditionCompileError,
    ConditionEvalError,
    compile_bp_condition,
)
from core.ocd_backend import (
    get_active_ocd_bp_addrs,
    get_effective_target_hart,
    get_last_lst_meta,
    inspect_halted_execution_context,
    perform_riscv_step,
    read_riscv_pc,
)


class BreakpointEngineMixin:
    """Encapsulates condition validation, arm/disarm, halt polling, stepping, resume, and JTAG detach."""

    def has_active_condition(self) -> bool:
        return bool(self.cond_enabled.get() and self.cond_expr.get().strip())

    def is_condition_valid(self) -> bool:
        if not self.has_active_condition():
            return True
        return self._compiled_cond is not None and not self._cond_error

    def _on_cond_key_release(self, _event=None):
        if self._suppress_cond_trace or self.is_armed or self.is_halted_here:
            return
        txt = self.cond_expr.get().strip()
        self._suppress_cond_trace = True
        try:
            if txt and not self.cond_enabled.get():
                self.cond_enabled.set(True)
            elif not txt and self.cond_enabled.get():
                self.cond_enabled.set(False)
        finally:
            self._suppress_cond_trace = False
        self._validate_condition_ui()

    def _on_cond_toggled(self):
        if self._suppress_cond_trace or self.is_armed or self.is_halted_here:
            return
        if self.cond_enabled.get() and not self.cond_expr.get().strip():
            if hasattr(self, "cond_entry") and self.cond_entry.winfo_exists():
                self.cond_entry.focus_set()
        self._validate_condition_ui()

    def _clear_condition(self):
        if self.is_armed or self.is_halted_here or getattr(self.app, "session_detached", False):
            return
        self._suppress_cond_trace = True
        try:
            self.cond_expr.set("")
            self.cond_enabled.set(False)
        finally:
            self._suppress_cond_trace = False
        self._validate_condition_ui()

    @staticmethod
    def _format_cond_obs(obs: dict, max_items: int = 3) -> str:
        if not obs:
            return ""
        items = list(obs.items())[:max_items]
        extra = len(obs) - len(items)
        s = ", ".join(f"{k}={v}" for k, v in items)
        return f"{s} (+{extra})" if extra > 0 else s

    def _validate_condition_ui(self):
        if not hasattr(self, "cond_status_lbl") or not self.cond_status_lbl.winfo_exists():
            return
        raw = self.cond_expr.get().strip()
        enabled = bool(self.cond_enabled.get())

        if not raw:
            self._compiled_cond = None
            self._cond_error = ""
            self.cond_entry.configure(border_color="#3E4C59")
            if enabled:
                self.cond_status_lbl.configure(
                    text="Enter an expression (or uncheck 'If:' for unconditional)",
                    text_color="#90A4AE",
                )
            else:
                self.cond_status_lbl.configure(
                    text="(Unconditional — stops on every hit)",
                    text_color="#78909C",
                )
            self._sync_arm_and_border_state()
            return

        if not enabled:
            self._compiled_cond = None
            self._cond_error = ""
            self.cond_entry.configure(border_color="#3E4C59")
            self.cond_status_lbl.configure(
                text="(Condition bypassed — check 'If:' to enable)",
                text_color="#78909C",
            )
            self._sync_arm_and_border_state()
            return

        try:
            comp = compile_bp_condition(raw, self.app, var_fmt_overrides=self._var_fmt_overrides)
            self._compiled_cond = comp
            self._cond_error = ""
            if not self.is_armed and not self.is_halted_here:
                self.cond_entry.configure(border_color="#2E7D32")
                desc = comp.describe_targets() if comp else ""
                self.cond_status_lbl.configure(
                    text=f"✔ Ready: {self._clip(desc, 56)}",
                    text_color="#69F0AE",
                )
        except ConditionCompileError as err:
            self._compiled_cond = None
            self._cond_error = str(err)
            if not self.is_armed and not self.is_halted_here:
                self.cond_entry.configure(border_color="#FF5252")
                self.cond_status_lbl.configure(
                    text=f"✖ {self._clip(self._cond_error, 68)}",
                    text_color="#FF5252",
                )
        self._sync_arm_and_border_state()

    # --- TIMER & BUTTON STATE HELPERS ---
    def _cancel_halt_poll_timer(self):
        if self._halt_poll_timer is not None:
            try:
                self.after_cancel(self._halt_poll_timer)
            except Exception:
                pass
            self._halt_poll_timer = None

    def _schedule_halt_poll(self, delay_ms: int = 200):
        self._cancel_halt_poll_timer()
        if self.winfo_exists() and self.is_armed and not self.is_halted_here:
            self._halt_poll_timer = self.after(delay_ms, self.poll_for_halt)

    def force_disarm_local(self, note: str = None):
        """Resets local UI/polling state when OpenOCD stops, target resets, or workspace clears."""
        self._cancel_halt_poll_timer()
        self._cancel_flash_timer()
        self.is_armed = False
        self.is_halted_here = False
        self._armed_cond = None
        if not self.winfo_exists():
            return
        self.arm_btn.configure(text="Arm Breakpoint", fg_color="#00838F", hover_color="#006064")
        self._set_halt_action_buttons(False)
        self.status_lbl.configure(
            text=f"Disarmed ({note})" if note else "Status: Disarmed",
            text_color="#FFB74D" if note else "gray",
        )
        self._validate_condition_ui()
        self._set_banner_idle(armed=False, note=f"Disarmed: {note}" if note else None)

    def _set_halt_action_buttons(self, enabled: bool):
        st = "normal" if enabled else "disabled"
        self.step_over_btn.configure(state=st)
        self.step_into_btn.configure(state=st)
        self.resume_btn.configure(state=st)
        if hasattr(self, "btn_read_all_once") and self.btn_read_all_once.winfo_exists():
            has_any_vars = bool(self.var_rows)
            self.btn_read_all_once.configure(state="normal" if (enabled and has_any_vars) else "disabled")
        if (
            not enabled
            and not self.is_halted_here
            and not self._stepping
            and not getattr(self.app, "session_detached", False)
        ):
            self._set_banner_idle(armed=self.is_armed)

    def _format_pc_loc(self, pc_int: int = None, pc_str: str = None) -> str:
        if pc_int is None and pc_str:
            try:
                pc_int = int(pc_str, 16)
            except ValueError:
                pass
        if pc_int is not None:
            base = f"0x{pc_int:08X}"
            line_map = getattr(self.app, "lst_addr_to_line", None) or get_last_lst_meta().get("addr_to_line") or {}
            src_line = line_map.get(pc_int)
            return f"{base} ({src_line})" if src_line else base
        return pc_str or "unknown"

    # --- BREAKPOINT ARM / HALT / STEP / RESUME LIFECYCLE ---
    def toggle_arm(self):
        if not self.is_armed:
            if not self.is_target_valid():
                if self.sym_ctrl is not None:
                    self.sym_ctrl.revalidate()
                return
            self._validate_condition_ui()
            if not self.is_condition_valid():
                self.app.log_msg(f"Breakpoint Condition ERROR: {self._cond_error}")
                return
            trig = self.resolve_trigger_command()
            if not trig:
                return
            addr, set_cmd, clear_cmd, desc = trig
            self.active_bp_addr = addr
            self.set_cmd = set_cmd
            self.clear_cmd = clear_cmd
            self.bp_desc = desc
            self._armed_cond = self._compiled_cond if self.has_active_condition() else None
            self._cond_total_hits = 0
            self._cond_skipped_hits = 0
            self._cond_last_obs = {}
            self._cond_match_note = ""
            self._cond_false_times.clear()
            self._cond_rate_warned = False

            def _arm_task():
                err_msg = None
                with self.app.jtag_lock:
                    try:
                        with self._open_ocd_session(timeout=12.0) as ocd:
                            state = ocd.send("[target current] curstate")
                            was_running = "running" in state
                            if was_running:
                                ocd.send("halt; wait_halt")
                            ocd.send(self.clear_cmd)
                            set_resp = (ocd.send(self.set_cmd) or "").strip()
                            if was_running:
                                ocd.send("resume")

                            low_resp = set_resp.lower()
                            if any(err in low_resp for err in ("error", "can't add", "failed", "resource", "unable")):
                                raise RuntimeError(set_resp or "Hardware trigger slot unavailable on target.")

                        self.is_armed = True
                    except Exception as e:
                        self._armed_cond = None
                        err_msg = str(e)
                        if "wp " in (self.set_cmd or "") and " 8 " in (self.set_cmd or ""):
                            err_msg += (
                                " (Tip: 8-byte watchpoints require RV64 NAPOT trigger support & 8-byte alignment — "
                                "set Bytes='4' on RV32 / exact-match triggers.)"
                            )

                if err_msg is not None:
                    self.app.after(0, lambda err=err_msg: self.app.log_msg(f"Breakpoint Arm ERROR: {err}"))
                    return

                def _armed_ui():
                    if not self.winfo_exists():
                        return
                    self.arm_btn.configure(text="Disarm", fg_color="#C62828", hover_color="#b71c1c")
                    self.status_lbl.configure(text=f"Armed ({self.bp_desc})", text_color="#FFD740")
                    if self._armed_cond is not None:
                        self.cond_status_lbl.configure(
                            text="● Active (0 hits skipped)",
                            text_color="#FFD740",
                        )
                        self.app.log_msg(
                            f"Armed {self.bp_desc} at {self.active_bp_addr} [If: {self._armed_cond.expr}]"
                        )
                    else:
                        self.app.log_msg(f"Armed {self.bp_desc} at {self.active_bp_addr}")
                    self._set_banner_idle(armed=True)
                    self._schedule_halt_poll(120 if self._armed_cond is not None else 200)

                self.app.after(0, _armed_ui)

            threading.Thread(target=_arm_task, daemon=True).start()
        else:
            self.disarm_breakpoint()

    def disarm_breakpoint(self, resume_after=False):
        self._cancel_halt_poll_timer()
        clear_cmd = getattr(self, "clear_cmd", None)
        was_owner_of_halt = self.is_halted_here
        self.is_armed = False
        self.is_halted_here = False
        self._armed_cond = None

        def _disarm_task():
            with self.app.jtag_lock:
                try:
                    with self._open_ocd_session(timeout=8.0) as ocd:
                        state = ocd.send("[target current] curstate")
                        was_running = "running" in state
                        if was_running:
                            ocd.send("halt; wait_halt")
                        if clear_cmd:
                            ocd.send(clear_cmd)
                        if was_running or resume_after:
                            ocd.send("resume")
                            self.app.target_halted_at_bp = False
                        elif was_owner_of_halt:
                            self.app.target_halted_at_bp = False
                except Exception:
                    if was_owner_of_halt:
                        self.app.target_halted_at_bp = False

            def _disarmed_ui():
                if not self.winfo_exists():
                    return
                self.arm_btn.configure(text="Arm Breakpoint", fg_color="#00838F", hover_color="#006064")
                self._set_halt_action_buttons(False)
                self.status_lbl.configure(text="Status: Disarmed", text_color="gray")
                self._validate_condition_ui()
                self._set_banner_idle(armed=False)
                self.app.log_msg("Breakpoint disarmed.")

            self.app.after(0, _disarmed_ui)

        threading.Thread(target=_disarm_task, daemon=True).start()

    def poll_for_halt(self):
        self._halt_poll_timer = None
        if not self.winfo_exists() or not self.is_armed or self.is_halted_here:
            return
        if getattr(self.app, "session_detached", False):
            return
        if getattr(self.app, "target_halted_at_bp", False):
            self._schedule_halt_poll(250)
            return

        def _check_task():
            hit_detected = False
            false_skipped = False
            cond_eval_err = None
            obs_snapshot = {}
            with self.app.jtag_lock:
                if (
                    self.is_armed
                    and not getattr(self.app, "session_detached", False)
                    and not getattr(self.app, "target_halted_at_bp", False)
                ):
                    try:
                        armed_cond = self._armed_cond
                        sess_to = 5.0 if armed_cond is not None else 1.5
                        with self._open_ocd_session(timeout=sess_to) as ocd:
                            state = (ocd.send("[target current] curstate") or "").strip().lower()
                            if "halted" in state:
                                self._cond_total_hits += 1
                                hit_num = self._cond_total_hits
                                if armed_cond is None:
                                    self._cond_match_note = ""
                                    hit_detected = True
                                    self.is_halted_here = True
                                    self.app.target_halted_at_bp = True
                                else:
                                    is_wp_trig = bool(
                                        getattr(self, "set_cmd", None)
                                        and self.set_cmd.strip().lower().startswith("wp ")
                                    )
                                    try:
                                        if is_wp_trig:
                                            # RISC-V mcontrol triggers halt BEFORE the memory access commits;
                                            # step 1 instruction with wp cleared so RAM reflects the newly written value.
                                            if getattr(self, "clear_cmd", None):
                                                ocd.send(self.clear_cmd)
                                            try:
                                                ocd.send("step")
                                                matched, obs_snapshot = armed_cond.evaluate(ocd, hit_count=hit_num)
                                            finally:
                                                if getattr(self, "set_cmd", None):
                                                    ocd.send(self.set_cmd)
                                            if not matched:
                                                ocd.send("resume")
                                        else:
                                            matched, obs_snapshot = armed_cond.evaluate(ocd, hit_count=hit_num)
                                            if not matched:
                                                cur_pc = read_riscv_pc(ocd)
                                                if getattr(self, "clear_cmd", None):
                                                    ocd.send(self.clear_cmd)
                                                active_bps = get_active_ocd_bp_addrs(ocd)
                                                had_other_bp = (cur_pc is not None) and (cur_pc in active_bps)
                                                if had_other_bp:
                                                    ocd.send(f"rbp 0x{cur_pc:08X}")
                                                ocd.send("step")
                                                if had_other_bp:
                                                    ocd.send(f"bp 0x{cur_pc:08X} 2 hw")
                                                if getattr(self, "set_cmd", None):
                                                    ocd.send(self.set_cmd)
                                                ocd.send("resume")

                                        self._cond_last_obs = dict(obs_snapshot)
                                        if matched:
                                            hit_detected = True
                                            self.is_halted_here = True
                                            self.app.target_halted_at_bp = True
                                            obs_s = self._format_cond_obs(obs_snapshot)
                                            obs_part = f" [{obs_s}]" if obs_s else ""
                                            self._cond_match_note = (
                                                f"If ({self._clip(armed_cond.expr, 34)}) TRUE on hit #{hit_num} "
                                                f"({self._cond_skipped_hits} skipped){obs_part}"
                                            )
                                        else:
                                            false_skipped = True
                                            self._cond_skipped_hits += 1
                                    except ConditionEvalError as ce:
                                        cond_eval_err = str(ce)
                                        hit_detected = True
                                        self.is_halted_here = True
                                        self.app.target_halted_at_bp = True
                                        self._cond_match_note = f"⚠ Halted (Condition Error: {cond_eval_err})"
                    except Exception:
                        pass

            def _after_check():
                if not self.winfo_exists():
                    return
                if hit_detected:
                    if cond_eval_err:
                        self.app.log_msg(
                            f"[Conditional Breakpoint] Kept target HALTED due to evaluation error: {cond_eval_err}"
                        )
                    self.on_breakpoint_hit()
                elif false_skipped and self.is_armed and not getattr(self.app, "session_detached", False):
                    now_t = time.monotonic()
                    self._cond_false_times.append(now_t)
                    recent = [t for t in self._cond_false_times if (now_t - t) <= 2.0]
                    high_rate = len(recent) >= 8
                    obs_s = self._format_cond_obs(obs_snapshot)
                    obs_part = f" [{obs_s}]" if obs_s else ""
                    sk = self._cond_skipped_hits
                    if high_rate:
                        self.cond_status_lbl.configure(
                            text=f"⚠ Skipped: {sk} (>4 hits/s — JTAG halts may slow loop){obs_part}",
                            text_color="#FFB74D",
                        )
                        if not self._cond_rate_warned:
                            self._cond_rate_warned = True
                            self.app.log_msg(
                                f"[Conditional Breakpoint] Notice: High false-hit rate on '{self.bp_desc}' "
                                f"({sk} hits auto-resumed). Frequent JTAG halts can throttle tight real-time loops."
                            )
                    else:
                        self.cond_status_lbl.configure(
                            text=f"● Skipped: {sk} (False{obs_part})",
                            text_color="#4DD0E1",
                        )
                    self.exec_badge.configure(
                        text=f" ● ARMED (IF) — SKIPPED: {sk} ",
                        fg_color="#6D4C00",
                        text_color="#FFD740",
                    )
                    self._schedule_halt_poll(60 if high_rate else 100)
                elif self.is_armed and not getattr(self.app, "session_detached", False):
                    self._schedule_halt_poll(120 if self._armed_cond is not None else 200)

            self.app.after(0, _after_check)

        threading.Thread(target=_check_task, daemon=True).start()

    def on_breakpoint_hit(self):
        if not self.winfo_exists():
            return
        self._step_seq = 0
        self._set_target_inputs_locked(True)
        self.app.disable_all_auto_poll()
        if hasattr(self.app, "update_hart_badge_state"):
            self.app.update_hart_badge_state("halted")
        self.status_lbl.configure(text="HALTED! Inspecting context...", text_color="#FF5252")
        self.exec_badge.configure(text=" ● READING HALT CONTEXT... ", fg_color="#C62828", text_color="#FFFFFF")

        def _snapshot_task():
            ctx = None
            results = {}
            hart_lbl = ""
            snap_err = None
            with self.app.jtag_lock:
                try:
                    with self._open_ocd_session(timeout=8.0) as ocd:
                        hart_lbl = get_effective_target_hart()
                        ctx = inspect_halted_execution_context(
                            ocd,
                            func_symbols=self.app.func_symbols,
                            addr_to_line=getattr(self.app, "lst_addr_to_line", None),
                        )
                        results = self._read_watched_vars_locked(ocd)
                except Exception as e:
                    snap_err = str(e)

            if snap_err is not None:
                self.app.after(0, lambda err=snap_err: self.app.log_msg(f"Snapshot Read ERROR: {err}"))

            def _apply_ui():
                if not self.winfo_exists():
                    return
                changed = self._apply_var_snapshot_ui(results, highlight_changes=True)
                pc_int = ctx["pc"] if ctx else None
                loc_str = self._format_pc_loc(pc_int=pc_int)
                hart_tag = f" [{hart_lbl}]" if hart_lbl else ""
                self._set_halt_action_buttons(True)
                self.status_lbl.configure(text=f"HALTED{hart_tag} @ PC={loc_str}", text_color="#FF5252")

                total_n = len(self.var_rows)
                if results:
                    snap_note = f"Read {len(results)}/{total_n} watched var(s) ({changed} Δ)"
                else:
                    snap_note = "Fast halt (0 vars watched — check ☑ vars or click '⚡ Read All')"

                if ctx:
                    trig_desc = getattr(self, "bp_desc", "Trigger")
                    if self._cond_match_note:
                        confirm_s = f"{self._cond_match_note}  |  {snap_note}"
                        is_err_note = self._cond_match_note.startswith("⚠")
                        self.cond_status_lbl.configure(
                            text=self._clip(self._cond_match_note, 72),
                            text_color="#FFB74D" if is_err_note else "#00E676",
                        )
                    else:
                        confirm_s = f"Caught {trig_desc}  |  {snap_note}"
                    self._render_execution_context(
                        ctx,
                        badge_text=f"● STOPPED AT BREAKPOINT{hart_tag}",
                        confirm_text=confirm_s,
                        is_step=False,
                    )

                cond_log = f" [{self._cond_match_note}]" if self._cond_match_note else ""
                self.app.log_msg(
                    f"Breakpoint hit{hart_tag} at PC={loc_str}.{cond_log} Auto-poll disabled; {snap_note}."
                )
                if hasattr(self.app, "notify_trigger_event"):
                    bp_lbl = self.get_current_target_key() or getattr(self, "bp_desc", "BP")
                    self.app.notify_trigger_event(self, f"BP:{bp_lbl}")
                self.app.refresh_other_widgets_halted()

            self.app.after(0, _apply_ui)

        threading.Thread(target=_snapshot_task, daemon=True).start()

    def step_target(self, mode: str = "over"):
        """Executes Step Over or Step Into with visual confirmation and lightweight watched-variable snapshot."""
        if not self.is_halted_here or self._stepping or getattr(self.app, "session_detached", False):
            return

        prev_ctx = self._exec_ctx
        self._stepping = True
        self._cancel_flash_timer()
        self._set_halt_action_buttons(False)
        self.arm_btn.configure(state="disabled")

        action_lbl = "Step Over" if mode == "over" else "Step Into"
        self.status_lbl.configure(text=f"{action_lbl}...", text_color="#4DD0E1")
        self.exec_badge.configure(
            text=f" ⏳ {action_lbl.upper()}... ",
            fg_color="#0277BD",
            text_color="#FFFFFF",
        )
        if prev_ctx:
            self.exec_confirm_lbl.configure(
                text=f"Stepping from {prev_ctx['pc_hex']}...",
                text_color="#80DEEA",
            )

        addr_to_line = getattr(self.app, "lst_addr_to_line", None) or get_last_lst_meta().get("addr_to_line")
        clear_cmd = getattr(self, "clear_cmd", None)
        set_cmd = getattr(self, "set_cmd", None)
        keep_trig = bool(self.keep_armed.get())
        is_wp_trig = bool(set_cmd and set_cmd.strip().lower().startswith("wp "))

        def _step_task():
            step_info = None
            new_ctx = None
            results = {}
            err_str = None
            disarmed_one_shot = False
            with self.app.jtag_lock:
                try:
                    with self._open_ocd_session(timeout=15.0) as ocd:
                        state = (ocd.send("[target current] curstate") or "").strip().lower()
                        if "halted" not in state:
                            err_str = f"Target is not halted ({state})."
                        else:
                            if self.is_armed and clear_cmd and (not keep_trig or is_wp_trig):
                                ocd.send(clear_cmd)
                                if not keep_trig:
                                    self.is_armed = False
                                    disarmed_one_shot = True
                            try:
                                step_info = perform_riscv_step(
                                    ocd,
                                    mode=mode,
                                    addr_to_line=addr_to_line,
                                )
                            finally:
                                if self.is_armed and keep_trig and is_wp_trig and set_cmd:
                                    try:
                                        ocd.send(set_cmd)
                                    except Exception:
                                        pass
                            new_ctx = inspect_halted_execution_context(
                                ocd,
                                func_symbols=self.app.func_symbols,
                                addr_to_line=addr_to_line,
                            )
                            results = self._read_watched_vars_locked(ocd)
                except Exception as e:
                    err_str = str(e)

            def _apply_step_ui():
                self._stepping = False
                if not self.winfo_exists():
                    return
                if disarmed_one_shot:
                    self.arm_btn.configure(text="Arm Breakpoint", fg_color="#00838F", hover_color="#006064")
                self.arm_btn.configure(state="normal")
                if not self.is_halted_here:
                    self._sync_arm_and_border_state()
                    return
                self._set_halt_action_buttons(True)

                if err_str:
                    self.status_lbl.configure(text="HALTED (Step Error)", text_color="#FF5252")
                    self.exec_badge.configure(text=" ✖ STEP ERROR ", fg_color="#C62828", text_color="#FFFFFF")
                    self.exec_confirm_lbl.configure(text=err_str, text_color="#FF8A80")
                    self.app.log_msg(f"{action_lbl} ERROR: {err_str}")
                    return

                changed = self._apply_var_snapshot_ui(results, highlight_changes=True)
                pc_int = new_ctx["pc"] if new_ctx else step_info.get("pc")
                loc_str = self._format_pc_loc(pc_int=pc_int)
                self.status_lbl.configure(text=f"HALTED @ PC={loc_str}", text_color="#FF5252")
                self.app.refresh_other_widgets_halted()

                if step_info.get("error"):
                    if new_ctx:
                        self._render_execution_context(
                            new_ctx,
                            badge_text="⚠ STEP BLOCKED",
                            confirm_text=step_info["error"],
                            is_step=True,
                            warn_step=True,
                        )
                    self.app.log_msg(f"{action_lbl} Stopped: {step_info['error']}")
                    return

                self._step_seq += 1
                steps_n = step_info.get("steps", 1)
                calls_n = step_info.get("calls_skipped", 0)
                timed_out = step_info.get("note") == "timeout"

                prev_loc = self._format_pc_loc(pc_int=prev_ctx["pc"]) if prev_ctx else "previous PC"
                delta_str = ""
                if prev_ctx and pc_int is not None:
                    diff = pc_int - prev_ctx["pc"]
                    if abs(diff) <= 4096:
                        delta_str = f"{diff:+d}B, "

                calls_str = f", {calls_n} call(s) skipped" if calls_n else ""
                var_stat = f"{changed}/{len(results)} watched Δ" if results else "0 watched"
                stats_str = f"[{delta_str}{steps_n} inst(s){calls_str}, {var_stat}]"

                warn_flag = False
                if timed_out:
                    badge = f"⚠ STEP #{self._step_seq} TIMEOUT HALT"
                    confirm_msg = f"Callee did not return in 3.0s — safely halted at {loc_str}"
                    warn_flag = True
                elif (
                    prev_ctx
                    and new_ctx
                    and prev_ctx.get("line_key")
                    and prev_ctx.get("line_key") == new_ctx.get("line_key")
                ):
                    badge = f"↻ STEP #{self._step_seq} (SAME C LINE)"
                    confirm_msg = (
                        f"{prev_ctx['pc_hex']} ➔ {new_ctx['pc_hex']} (still on {new_ctx['line_key']})  {stats_str}"
                    )
                    warn_flag = True
                elif (
                    mode == "into"
                    and prev_ctx
                    and new_ctx
                    and new_ctx.get("func_base")
                    and new_ctx.get("func_base") != prev_ctx.get("func_base")
                ):
                    badge = f"✔ STEP #{self._step_seq} ENTERED {new_ctx['func_base']}"
                    confirm_msg = f"{prev_loc} ➔ {loc_str}  {stats_str}"
                elif prev_ctx and prev_ctx.get("insn_kind") == "return" and new_ctx:
                    badge = f"✔ STEP #{self._step_seq} RETURNED"
                    confirm_msg = f"{prev_loc} ➔ {loc_str}  {stats_str}"
                else:
                    expected_pc = (
                        prev_ctx.get("next_over_pc" if mode == "over" else "next_into_pc")
                        if prev_ctx
                        else None
                    )
                    if expected_pc is not None and pc_int is not None and pc_int != expected_pc and calls_n > 0:
                        badge = f"⚡ STEP #{self._step_seq} HIT TRIGGER IN CALLEE"
                        confirm_msg = f"Stopped inside callee at {loc_str}  {stats_str}"
                        warn_flag = True
                    else:
                        badge = f"✔ STEP #{self._step_seq} CONFIRMED"
                        confirm_msg = f"{prev_loc} ➔ {loc_str}  {stats_str}"

                if new_ctx:
                    self._render_execution_context(
                        new_ctx,
                        badge_text=badge,
                        confirm_text=confirm_msg,
                        is_step=True,
                        warn_step=warn_flag,
                    )

                if not addr_to_line and not self._no_lst_tip_shown:
                    self._no_lst_tip_shown = True
                    self.app.log_msg(
                        "Tip: No .elf DWARF / .lst lines loaded — stepping 1 instruction (with live RISC-V decode). "
                        "Load .elf (-g) or .lst for C source-line previews and C-line stepping."
                    )

                if timed_out:
                    self.app.log_msg(
                        f"{action_lbl} Timeout (3.0s): Callee did not return — halted CPU safely at PC={loc_str}."
                    )
                else:
                    self.app.log_msg(f"{badge}: {confirm_msg}")

            self.app.after(0, _apply_step_ui)

        threading.Thread(target=_step_task, daemon=True).start()

    def resume_target(self):
        if not self.is_halted_here or self._stepping:
            return
        keep = self.keep_armed.get()

        def _resume_task():
            rearmed_ok = False
            resume_err = None
            with self.app.jtag_lock:
                try:
                    with self._open_ocd_session(timeout=10.0) as ocd:
                        cur_pc = read_riscv_pc(ocd)
                        if self.is_armed and getattr(self, "clear_cmd", None):
                            ocd.send(self.clear_cmd)
                        active_bps = get_active_ocd_bp_addrs(ocd)
                        had_other_bp = cur_pc in active_bps
                        if had_other_bp:
                            ocd.send(f"rbp 0x{cur_pc:08X}")

                        if keep or had_other_bp:
                            ocd.send("step")

                        if had_other_bp:
                            ocd.send(f"bp 0x{cur_pc:08X} 2 hw")
                        if keep and getattr(self, "set_cmd", None):
                            set_resp = (ocd.send(self.set_cmd) or "").lower()
                            if not any(err in set_resp for err in ("error", "can't add", "failed", "resource", "unable")):
                                rearmed_ok = True
                        ocd.send("resume")

                    self.app.target_halted_at_bp = False
                    self.is_halted_here = False
                    self.is_armed = rearmed_ok
                except Exception as e:
                    resume_err = str(e)

            if resume_err is not None:
                self.app.after(0, lambda err=resume_err: self.app.log_msg(f"Resume ERROR: {err}"))
                return

            def _update_ui():
                if not self.winfo_exists():
                    return
                if hasattr(self.app, "update_hart_badge_state"):
                    self.app.update_hart_badge_state("running")
                if rearmed_ok:
                    self.arm_btn.configure(text="Disarm", fg_color="#C62828", hover_color="#b71c1c")
                    self._set_halt_action_buttons(False)
                    self.status_lbl.configure(text=f"Armed ({self.bp_desc})", text_color="#FFD740")
                    if self._armed_cond is not None:
                        self.cond_status_lbl.configure(
                            text=f"● Active ({self._cond_skipped_hits} skipped, {self._cond_total_hits} total hits)",
                            text_color="#FFD740",
                        )
                    self._set_banner_idle(
                        armed=True, note=f"Target resumed — trigger re-armed ({self.bp_desc})."
                    )
                    self.app.log_msg("Target resumed (breakpoint re-armed).")
                    self._schedule_halt_poll(120 if self._armed_cond is not None else 200)
                else:
                    self.is_armed = False
                    self._armed_cond = None
                    self._set_halt_action_buttons(False)
                    self.arm_btn.configure(text="Arm Breakpoint", fg_color="#00838F", hover_color="#006064")
                    self.status_lbl.configure(text="Status: Disarmed", text_color="gray")
                    self._validate_condition_ui()
                    self._set_banner_idle(armed=False, note="Target resumed — trigger disarmed.")
                    self.app.log_msg("Target resumed (breakpoint disarmed).")

            self.app.after(0, _update_ui)

        threading.Thread(target=_resume_task, daemon=True).start()

    def refresh_halted_hart_context(self):
        """Re-reads halted PC, next-step preview, and watched variable snapshot when user switches between halted harts."""
        if not self.winfo_exists() or not self.is_halted_here or self._stepping:
            return
        self.on_breakpoint_hit()

    def park_halt_on_hart_switch(self, new_hart: str):
        """Safely parks Step/Resume controls if user switches from a halted AMP hart to a running hart."""
        if not self.winfo_exists():
            return
        self.is_halted_here = False
        self._set_halt_action_buttons(False)
        note = (
            f"Switched to running '{new_hart}' (trigger stays armed)"
            if self.is_armed
            else f"Switched to '{new_hart}'"
        )
        self.status_lbl.configure(
            text=f"Armed ({self.bp_desc})" if self.is_armed else "Status: Disarmed",
            text_color="#FFD740" if self.is_armed else "gray",
        )
        self._set_banner_idle(armed=self.is_armed, note=note)

    def set_detached_ui(self, detached: bool, pc_str: str = None):
        """Freezes/restores breakpoint and step controls across a JTAG Detach -> Resume Session handoff."""
        if not self.winfo_exists():
            return
        self._cancel_flash_timer()
        if detached:
            self._set_target_inputs_locked(True)
            self.arm_btn.configure(state="disabled")
            self.step_over_btn.configure(state="disabled")
            self.step_into_btn.configure(state="disabled")
            self.resume_btn.configure(state="disabled")
            if hasattr(self, "btn_read_all_once") and self.btn_read_all_once.winfo_exists():
                self.btn_read_all_once.configure(state="disabled")
            self.configure(border_color="#CE93D8")
            self.exec_card.configure(border_color="#8E24AA")
            self.exec_badge.configure(text=" 🔌 JTAG DETACHED ", fg_color="#6A1B9A", text_color="#FFFFFF")
            if self.is_halted_here:
                loc = self._format_pc_loc(pc_str=pc_str)
                self.status_lbl.configure(text=f"DETACHED @ PC={loc} (JTAG Free)", text_color="#CE93D8")
                self.exec_confirm_lbl.configure(
                    text="CPU frozen in Debug Mode — close external JTAG tool before clicking 'Resume Session'.",
                    text_color="#E1BEE7",
                )
            elif self.is_armed:
                self.status_lbl.configure(text="Paused (JTAG Detached)", text_color="#CE93D8")
                self.exec_confirm_lbl.configure(
                    text="Trigger paused while JTAG pins are released.", text_color="#E1BEE7"
                )
        else:
            if self.is_halted_here:
                self._set_target_inputs_locked(True)
                self.arm_btn.configure(state="normal")
                self._set_halt_action_buttons(True)
                loc = self._format_pc_loc(pc_str=pc_str)
                self.status_lbl.configure(text=f"HALTED @ PC={loc} (Verified)", text_color="#FF5252")
                self.configure(border_color="#FF5252")
                self.exec_card.configure(border_color="#6A2323")
                self.exec_badge.configure(
                    text=" ● HALTED (SESSION VERIFIED) ", fg_color="#C62828", text_color="#FFFFFF"
                )
                self.exec_confirm_lbl.configure(
                    text=f"Reconnected & verified PC={loc} intact — ready to Step Over / Step Into / Resume.",
                    text_color="#69F0AE",
                )
            elif self.is_armed:
                self._set_target_inputs_locked(True)
                self.arm_btn.configure(state="normal")
                self._set_halt_action_buttons(False)
                self.status_lbl.configure(text=f"Armed ({self.bp_desc})", text_color="#FFD740")
                self._set_banner_idle(armed=True)
                self._schedule_halt_poll(200)
            else:
                self._sync_arm_and_border_state()

    def mark_state_altered(self, detail: str):
        """Disarms widget safely if target state/PC was altered while JTAG was detached."""
        self.force_disarm_local(note=detail)
