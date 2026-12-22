# widgets/read_monitor_trigger.py
"""
Phase-1 Software Oscilloscope Trigger Engine Mixin for ReadMonitor:
  - Free / Single / Normal acquisition state machine with pre/post-trigger sample windows
  - External Trigger Source ('Src:') coherent single-halt read spec & picker
  - Free-running plot external Trigger Event Overlay Markers ('Mark:') with wall-clock
    fractional X interpolation
  - Follower hooks for multi-channel 'Align Plots' cross-triggering
"""
from collections import deque
import math

from core.bp_condition import _infer_var_read_spec, decode_scalar_bits
from core.ocd_backend import parse_ocd_scalar_word
from core.read_trigger import (
    evaluate_sample_trigger,
    parse_pre_trigger_count,
    parse_trigger_level,
)
from core.symbol_safety import validate_symbol_input
from gui.gui_picker_popup import close_picker_popup, open_scrollable_picker_popup


class ReadMonitorTriggerMixin:
    """Encapsulates oscilloscope trigger modes, external Src, Free-plot Mark overlays, and Align Plots sync."""

    @staticmethod
    def _is_internal_ch_token(raw_src: str) -> bool:
        s = (raw_src or "").strip().upper()
        return s in ("", "SELF", "CH1", "CH2", "CH3", "CH4")

    def _resolve_internal_trig_channel_idx(self):
        """
        Returns 0..N-1 when trig_src selects Self or an internal channel ('CH1'..'CH4'),
        -1 if an out-of-range/invalid 'CHk' token is specified, or None if trig_src is an external symbol.
        """
        raw = self.trig_src.get().strip()
        if not raw or raw.lower() == "self":
            return 0
        up = raw.upper()
        if up in ("CH1", "CH2", "CH3", "CH4"):
            idx = int(up[2:]) - 1
            if 0 <= idx < len(getattr(self, "channels", [None])):
                return idx
            return -1
        return None

    def _validate_custom_trig_src(self, raw_text: str):
        """
        Custom validator hook for src_sym_ctrl so internal channel tokens ('Self', 'CH1'..'CH4')
        validate natively with clean green borders, accurate hover tooltips, and <Return> commit.
        """
        s = (raw_text or "").strip()
        if not s:
            return None
        up = s.upper()
        if up == "SELF":
            ch0_nm = (self.channels[0].get("var_name") or "").strip() or "CH1"
            return (
                True,
                f"Internal Trigger Channel CH1 ({ch0_nm})",
                {
                    "expr": "Self",
                    "is_internal_ch": True,
                    "ch_idx": 0,
                    "safety": {
                        "tier": "safe",
                        "color": self.get_channel_color(0),
                        "border_color": "#2E7D32",
                        "short_tag": "internal CH1",
                        "advisory": "Triggers on Channel 1 inside the same JTAG halt (zero extra reads).",
                    },
                },
            )
        if up in ("CH1", "CH2", "CH3", "CH4"):
            self._sync_active_vars_to_channel()
            idx = int(up[2:]) - 1
            n_ch = len(getattr(self, "channels", []))
            if not (0 <= idx < n_ch):
                return (
                    False,
                    f"Channel {up} does not exist on this tile (currently {n_ch} channel(s)).",
                    None,
                )
            ch = self.channels[idx]
            ch_nm = (ch.get("var_name") or "").strip()
            if not ch.get("is_valid"):
                return (
                    False,
                    f"Internal {up} ({ch_nm or 'unassigned'}) does not have a valid variable assigned yet.",
                    None,
                )
            return (
                True,
                f"Internal Trigger {up}: {ch_nm} ({ch.get('var_type', 'uint32')})",
                {
                    "expr": up,
                    "is_internal_ch": True,
                    "ch_idx": idx,
                    "safety": {
                        "tier": "safe",
                        "color": self.get_channel_color(idx),
                        "border_color": "#2E7D32",
                        "short_tag": f"internal {up}",
                        "advisory": f"Triggers on this widget's {up} ('{ch_nm}') in the same JTAG halt (zero extra reads).",
                    },
                },
            )
        return None

    def _get_custom_trig_src_candidates(self, raw_query: str) -> list:
        """Prepends active internal channels (CH1..CH4) to the Src: autocomplete popup."""
        if not self.is_multichannel():
            return []
        self._sync_active_vars_to_channel()
        ql = (raw_query or "").strip().lower()
        out = []
        for c_i, ch in enumerate(self.channels):
            if not ch.get("is_valid"):
                continue
            tok = f"CH{c_i + 1}"
            nm = (ch.get("var_name") or "").strip()
            vt = ch.get("var_type", "uint32")
            if ql and not (tok.lower().startswith(ql) or ql in nm.lower() or "self".startswith(ql)):
                continue
            ins = "" if c_i == 0 else tok
            disp_tok = "CH1 (Self)" if c_i == 0 else tok
            out.append(
                {
                    "insert": ins if ins else "CH1",
                    "display": f"{disp_tok:<26} [internal {nm} ({vt}) • 0 extra reads]",
                    "color": self.get_channel_color(c_i),
                    "keep_open": False,
                    "select_index_zero": False,
                }
            )
        return out

    def has_external_trig_src(self) -> bool:
        raw = self.trig_src.get().strip()
        if not raw or self._is_internal_ch_token(raw):
            return False
        return True

    def _resolve_external_trig_plan(self):
        if self.src_sym_ctrl is not None:
            if self.src_sym_ctrl.is_valid and self.src_sym_ctrl.last_plan:
                return self.src_sym_ctrl.last_plan
            return None
        raw = self.trig_src.get().strip()
        if not raw:
            return None
        ok, _rsn, plan = validate_symbol_input(
            raw,
            self.app,
            mode="var_any",
            allow_raw_hex=True,
            allow_aggregate_base=False,
        )
        return plan if ok else None

    def is_trig_src_valid(self) -> bool:
        int_idx = self._resolve_internal_trig_channel_idx()
        if int_idx is not None:
            if int_idx < 0:
                return False
            if hasattr(self, "channels") and int_idx < len(self.channels):
                self._sync_active_vars_to_channel()
                # CH1 ('Self') is validated by widget validity; explicit CH2..CH4 requires that channel to be valid
                if int_idx == 0 and not self.trig_src.get().strip():
                    return True
                return bool(self.channels[int_idx].get("is_valid"))
            return True
        return self._resolve_external_trig_plan() is not None

    def get_external_trig_read_spec(self):
        """
        Returns (plan_dict, read_bits, val_type_str) when Single/Normal mode is using a valid
        external trigger source variable/address, or None when triggering on Self.
        """
        if self.trig_mode.get() not in ("Single", "Normal") or not self.has_external_trig_src():
            return None
        plan = self._resolve_external_trig_plan()
        if not plan:
            return None
        raw = self.trig_src.get().strip()
        bits, vtype = _infer_var_read_spec(raw, plan, None)
        return plan, bits, vtype

    @staticmethod
    def decode_external_trig_response(resp_text: str, bits: int, val_type: str):
        """Decodes raw OpenOCD scalar output for an external Src variable into (float_val, raw_int)."""
        raw_u = parse_ocd_scalar_word(resp_text, bits=bits)
        if raw_u is None:
            return None, None
        val = decode_scalar_bits(raw_u, val_type, bits=bits)
        fval = float(val)
        return (fval if math.isfinite(fval) else float("nan")), int(raw_u) & ((1 << bits) - 1)

    def _on_trig_src_validation_changed(self, _is_valid: bool, _reason: str, _info):
        if hasattr(self, "lbl_trig_status"):
            self._update_trig_ui_state()
            if self.show_plot.get():
                self.update_plot_visuals()

    def _on_trig_src_committed(self, expr: str, _info, _trigger: str):
        s_up = expr.strip().upper()
        if s_up in ("SELF", "CH1") and not self.is_multichannel():
            self.trig_src.set("")
        elif s_up in ("CH1", "CH2", "CH3", "CH4") and expr.strip() != s_up:
            self.trig_src.set(s_up)
        if self.trig_mode.get() in ("Single", "Normal") and self._trig_state in ("ARMED", "CAPTURED"):
            if self.is_trig_src_valid():
                self._arm_trigger_state(
                    clear_display=(self.trig_mode.get() == "Single" and self._trig_state == "CAPTURED")
                )
        self._update_trig_ui_state()
        if self.show_plot.get():
            self.update_plot_visuals()

    def _clear_trig_src(self):
        self.trig_src.set("")
        if self.src_sym_ctrl is not None:
            self.src_sym_ctrl.hide_popup()
            self.src_sym_ctrl.revalidate()
        self._update_trig_ui_state()
        if self.show_plot.get():
            self.update_plot_visuals()

    def _close_picker_popup(self):
        win = getattr(self, "_picker_popup", None)
        self._picker_popup = None
        close_picker_popup(win)

    def _close_picker_if_unfocused(self):
        win = getattr(self, "_picker_popup", None)
        if win is None or not win.winfo_exists():
            return
        try:
            foc = win.focus_get()
            if foc is None or foc.winfo_toplevel() is not win:
                self._close_picker_popup()
        except Exception:
            self._close_picker_popup()

    def _on_picker_closed(self, closed_win):
        if getattr(self, "_picker_popup", None) is closed_win:
            self._picker_popup = None

    def _open_scrollable_picker_popup(self, anchor_widget, header_text: str, items: list, on_pick):
        """Opens a dark-mode scrollable popup list (tk.Listbox + CTkScrollbar) below anchor_widget."""
        self._close_picker_popup()
        if self.src_sym_ctrl is not None:
            self.src_sym_ctrl.hide_popup()
        self._picker_popup = open_scrollable_picker_popup(
            parent_app=self.app,
            anchor_widget=anchor_widget,
            header_text=header_text,
            items=items,
            on_pick=on_pick,
            on_close=self._on_picker_closed,
        )

    def _open_src_tile_picker(self):
        """Scrollable picker to use internal CH1..CH4 or any other workspace tile's variable as Trigger Src."""
        self._sync_active_vars_to_channel()
        cur_src = self.trig_src.get().strip()
        cur_int_idx = self._resolve_internal_trig_channel_idx()
        items = []

        for c_i, ch in enumerate(self.channels):
            c_nm = (ch.get("var_name") or "").strip() or "unassigned"
            c_val = "" if c_i == 0 else f"CH{c_i + 1}"
            c_lbl = (
                f"● Self / CH1 ({c_nm}) — Trigger on Channel 1"
                if c_i == 0
                else f"● Internal CH{c_i + 1} ({c_nm}) — Same-tile channel (0 extra JTAG reads)"
            )
            items.append(
                {
                    "label": c_lbl,
                    "value": c_val,
                    "fg": self.get_channel_color(c_i),
                    "selected": cur_int_idx == c_i,
                }
            )

        seen_vars = set()
        idx_tile = 0
        for w in self.app.scrollable_frame.winfo_children():
            if w is self or not w.winfo_exists():
                continue
            idx_tile += 1
            cls_n = w.__class__.__name__
            short_cls = "Read" if cls_n == "ReadMonitor" else cls_n.replace("Widget", "")
            cand_list = []
            if hasattr(w, "get_active_var_names"):
                cand_list = w.get_active_var_names()
            elif hasattr(w, "var_name"):
                v_s = w.var_name.get().strip()
                if v_s:
                    cand_list = [v_s]
            elif hasattr(w, "var_target"):
                v_s = w.var_target.get().strip()
                if v_s:
                    cand_list = [v_s]
            for v_cand in cand_list:
                if not v_cand or v_cand in seen_vars:
                    continue
                seen_vars.add(v_cand)
                t_tag = f" ({w.var_type.get()})" if (hasattr(w, "var_type") and len(cand_list) == 1) else ""
                items.append(
                    {
                        "label": f"[{short_cls} #{idx_tile}] {v_cand}{t_tag}",
                        "value": v_cand,
                        "fg": "#80DEEA" if cls_n == "ReadMonitor" else "#E0E6ED",
                        "selected": cur_src == v_cand,
                    }
                )

        def _picked(it):
            self.trig_src.set(it["value"])
            if self.src_sym_ctrl is not None:
                self.src_sym_ctrl.hide_popup()
                self.src_sym_ctrl.revalidate()
            self._on_trig_src_committed(it["value"], None, "picker")

        self._open_scrollable_picker_popup(
            self.btn_pick_src,
            "Select Trigger Source (Self or Active Workspace Variable):",
            items,
            _picked,
        )

    def _open_mark_widget_picker(self):
        """Scrollable picker in Free mode to select another triggered widget whose firing overlays marks on this plot."""
        catalog = (
            self.app.get_trigger_source_catalog(exclude_widget=self)
            if hasattr(self.app, "get_trigger_source_catalog")
            else []
        )
        cur_spec = self._mark_source_spec
        cur_w = self._mark_source_widget
        items = [
            {
                "label": "○ None — Do not overlay external trigger marks",
                "spec": "none",
                "widget": None,
                "fg": "#90A4AE",
                "selected": cur_spec == "none",
            },
            {
                "label": "★ All Active Triggers — Mark when ANY widget triggers",
                "spec": "*ALL*",
                "widget": None,
                "fg": "#FFD740",
                "selected": cur_spec == "*ALL*",
            },
        ]
        for entry in catalog:
            is_sel = (cur_w is not None and entry["widget"] is cur_w) or (
                cur_w is None and cur_spec != "none" and cur_spec == entry["spec"]
            )
            items.append(
                {
                    "label": entry["label"],
                    "spec": entry["spec"],
                    "widget": entry["widget"],
                    "fg": entry["fg"],
                    "selected": is_sel,
                }
            )

        def _picked(it):
            self._mark_source_spec = it["spec"]
            self._mark_source_widget = it["widget"]
            self._update_trig_ui_state()
            if self.show_plot.get():
                self.update_plot_visuals()

        self._open_scrollable_picker_popup(
            self.btn_mark_picker,
            "Overlay Trigger Marker on Free Plot When Widget Fires:",
            items,
            _picked,
        )

    def set_mark_source(self, source_widget_or_all):
        """Programmatic helper to link a Free plot's overlay markers to another widget, '*ALL*', or None."""
        if source_widget_or_all is None or source_widget_or_all == "none":
            self._mark_source_spec = "none"
            self._mark_source_widget = None
        elif source_widget_or_all == "*ALL*":
            self._mark_source_spec = "*ALL*"
            self._mark_source_widget = None
        else:
            self._mark_source_widget = source_widget_or_all
            if hasattr(source_widget_or_all, "var_name"):
                self._mark_source_spec = f"var:{source_widget_or_all.var_name.get().strip()}"
            elif hasattr(source_widget_or_all, "get_current_target_key"):
                self._mark_source_spec = f"bp:{source_widget_or_all.get_current_target_key()}"
            else:
                self._mark_source_spec = "widget"
        self._update_trig_ui_state()
        if self.show_plot.get():
            self.update_plot_visuals()

    def clear_overlay_marks(self):
        self._overlay_marks.clear()
        self._update_trig_ui_state()
        if self.show_plot.get():
            self.update_plot_visuals()

    def _matches_mark_subscription(self, source_widget) -> bool:
        if source_widget is self or self.trig_mode.get() != "Free" or self._follower_trig_active:
            return False
        if self._mark_source_spec == "none":
            return False
        if self._mark_source_spec == "*ALL*":
            return True
        if self._mark_source_widget is not None:
            if self._mark_source_widget.winfo_exists():
                return source_widget is self._mark_source_widget
            self._mark_source_widget = None
        # Lazy reconnect by saved spec ('var:<name>' or 'bp:<key>') after layout JSON load
        if self._mark_source_spec.startswith("var:"):
            want = self._mark_source_spec[4:]
            if want:
                src_names = (
                    source_widget.get_active_var_names()
                    if hasattr(source_widget, "get_active_var_names")
                    else ([source_widget.var_name.get().strip()] if hasattr(source_widget, "var_name") else [])
                )
                if want in src_names:
                    self._mark_source_widget = source_widget
                    return True
        elif self._mark_source_spec.startswith("bp:") and hasattr(source_widget, "get_current_target_key"):
            want = self._mark_source_spec[3:]
            if want and source_widget.get_current_target_key() == want:
                self._mark_source_widget = source_widget
                return True
        return False

    def _resolve_mark_display_title(self) -> str:
        if self._mark_source_spec == "none":
            return "None (overlay trigger from widget...) ▾"
        if self._mark_source_spec == "*ALL*":
            return "★ All Active Triggers ▾"
        w = self._mark_source_widget
        if w is not None and not w.winfo_exists():
            self._mark_source_widget = None
            w = None
        if w is None and hasattr(self.app, "find_widget_by_mark_spec"):
            w = self.app.find_widget_by_mark_spec(self._mark_source_spec, exclude_widget=self)
            if w is not None:
                self._mark_source_widget = w
        if w is not None:
            if hasattr(w, "var_name"):
                nm = w.var_name.get().strip() or "ReadVar"
                tm = w.trig_mode.get()
                tag = f" [{tm}: {w.trig_cond.get()} {w.trig_level.get()}]" if tm != "Free" else " [Free]"
                return f"● {self._clip_str(nm + tag, 34)} ▾"
            if hasattr(w, "get_current_target_key"):
                nm = w.get_current_target_key() or "Breakpoint"
                return f"⚡ BP: {self._clip_str(nm, 30)} ▾"
        raw_s = self._mark_source_spec.split(":", 1)[-1]
        return f"◌ {self._clip_str(raw_s, 28)} (offline) ▾"

    @staticmethod
    def _clip_str(s: str, max_len: int) -> str:
        return (s[: max_len - 2] + "..") if len(s) > max_len else s

    def record_external_trigger_mark(self, source_widget, label: str, event_ts: float = None):
        """Stamps a wall-clock interpolated vertical trigger marker onto this Free-running plot."""
        if not self._matches_mark_subscription(source_widget):
            return
        ts = float(event_ts if event_ts is not None else self._monotonic_now())
        xs = list(self.x_data)
        ts_list = list(self._x_timestamps)
        x_pos = None
        finalized = False

        if xs and len(xs) == len(ts_list):
            t_last = ts_list[-1]
            x_last = float(xs[-1])
            if ts <= t_last:
                if len(xs) == 1 or ts <= ts_list[0]:
                    x_pos = float(xs[0])
                else:
                    # Linear wall-clock interpolation between bracketing samples
                    x_pos = x_last
                    for k in range(len(ts_list) - 2, -1, -1):
                        tk0, tk1 = ts_list[k], ts_list[k + 1]
                        if tk0 <= ts <= tk1:
                            frac = (ts - tk0) / max(1e-6, tk1 - tk0)
                            x_pos = float(xs[k]) + frac * float(xs[k + 1] - xs[k])
                            break
                finalized = True
            else:
                # Fired after latest sample — place provisional fractional X immediately, refine on next sample!
                dt_est_s = max(0.02, float(self._avg_dt_ms or self.get_poll_interval_ms()) / 1000.0)
                frac = min(0.95, max(0.0, (ts - t_last) / dt_est_s))
                x_pos = x_last + frac
                finalized = False

        self._overlay_marks.append(
            {
                "ts": ts,
                "x_pos": x_pos,
                "finalized": finalized,
                "label": self._clip_str(label or "TRIG", 18),
            }
        )
        self._update_trig_ui_state()
        if self.show_plot.get():
            self.update_plot_visuals()

    def _refine_and_prune_overlay_marks(self, new_sample_x: int, new_sample_ts: float):
        """Refines any pending inter-sample mark positions when the next Free-plot sample arrives and prunes scrolled marks."""
        if not self._overlay_marks:
            return
        xs = list(self.x_data)
        ts_list = list(self._x_timestamps)
        for mk in self._overlay_marks:
            if not mk["finalized"]:
                if len(xs) >= 2 and len(ts_list) >= 2:
                    t0, t1 = ts_list[-2], new_sample_ts
                    x0, x1 = float(xs[-2]), float(new_sample_x)
                    if mk["ts"] <= t0:
                        mk["x_pos"] = x0
                    else:
                        frac = min(1.0, max(0.0, (mk["ts"] - t0) / max(1e-6, t1 - t0)))
                        mk["x_pos"] = x0 + frac * (x1 - x0)
                else:
                    mk["x_pos"] = float(new_sample_x)
                mk["finalized"] = True

        buf_sz = self.get_buffer_capacity()
        min_keep_x = (new_sample_x - buf_sz) if new_sample_x >= buf_sz else -1
        while self._overlay_marks and self._overlay_marks[0]["finalized"]:
            xp = self._overlay_marks[0]["x_pos"]
            if xp is not None and xp < min_keep_x:
                self._overlay_marks.popleft()
            else:
                break

    def _get_parsed_trig_level(self):
        return parse_trigger_level(self.trig_level.get(), self.trig_cond.get())

    def _format_dt_tag(self) -> str:
        dt = self._avg_dt_ms
        if dt is None:
            dt = float(self.get_poll_interval_ms())
        return f"Δt≈{dt:.0f}ms"

    def _arm_trigger_state(self, clear_display: bool = False):
        buf_sz = self.get_buffer_capacity()
        self._trig_n_pre = parse_pre_trigger_count(self.trig_pre_pct.get(), buf_sz)
        self._trig_state = "ARMED"
        self._trig_prev_val = None
        self._trig_prev_raw = None
        self._trig_post_rem = 0
        self._trig_post_total = 0
        self._trig_force_next = False
        self._stage_x = deque(maxlen=buf_sz)
        self._stage_ts = deque(maxlen=buf_sz)
        for ch in self.channels:
            ch["stage_y"] = deque(maxlen=buf_sz)
        self._stage_y = self.channels[0]["stage_y"]
        self._stage_trig_x = None
        if clear_display:
            self.x_data = deque(maxlen=buf_sz)
            self._x_timestamps = deque(maxlen=buf_sz)
            for ch in self.channels:
                ch["y_data"] = deque(maxlen=buf_sz)
            self.y_data = self.channels[0]["y_data"]
            self._trig_x = None
            self._has_captured_frame = False
        elif not self._has_captured_frame:
            while len(self.x_data) > self._trig_n_pre:
                self.x_data.popleft()
                if self._x_timestamps:
                    self._x_timestamps.popleft()
            for ch in self.channels:
                while len(ch["y_data"]) > self._trig_n_pre:
                    ch["y_data"].popleft()
            self._trig_x = None

        # If this tile is part of an 'Align Plots' group, arm aligned 'Free' follower plots in lockstep!
        if self._plot_synced and hasattr(self.app, "sync_aligned_followers_on_arm"):
            self.app.sync_aligned_followers_on_arm(self, self._trig_n_pre, self.trig_mode.get(), clear_display)

    def _on_trig_mode_changed(self, _mode_choice=None):
        mode = self.trig_mode.get()
        self._follower_trig_active = False
        self._trig_capture_cnt = 0
        if mode == "Free":
            self._trig_state = "IDLE"
            self._trig_x = None
            self._stage_x.clear()
            for ch in self.channels:
                ch["stage_y"].clear()
            self._stage_ts.clear()
            self._has_captured_frame = False
            if self._plot_synced and hasattr(self.app, "release_aligned_followers"):
                self.app.release_aligned_followers(self)
        else:
            lvl_ok, _, _, _ = self._get_parsed_trig_level()
            is_streaming = self.auto_poll.get() or bool(
                getattr(self.app, "read_all_auto", None) and self.app.read_all_auto.get()
            )
            if lvl_ok and is_streaming:
                self._arm_trigger_state(clear_display=(mode == "Single"))
            else:
                self._trig_state = "IDLE"
        self._update_trig_ui_state()
        if self.show_plot.get():
            self.update_plot_visuals()

    def _on_trig_param_changed(self, _choice=None, rearm_if_needed: bool = False):
        if rearm_if_needed and self.trig_mode.get() in ("Single", "Normal"):
            lvl_ok, _, _, _ = self._get_parsed_trig_level()
            if lvl_ok and (self.auto_poll.get() or self._trig_state in ("ARMED", "CAPTURED")):
                self._arm_trigger_state(
                    clear_display=(self.trig_mode.get() == "Single" and self._trig_state == "CAPTURED")
                )
        self._update_trig_ui_state()
        if self.show_plot.get():
            self.update_plot_visuals()

    def _on_trig_arm_or_force_clicked(self):
        mode = self.trig_mode.get()
        if mode == "Free":
            return
        if not self.is_var_valid():
            self.app.log_msg("[Trigger] Select a valid variable or 0x address before arming.")
            return

        # Clicking 'Force' while ARMED forces T=0 on the next incoming sample!
        if self._trig_state == "ARMED" and (
            self.auto_poll.get() or (hasattr(self.app, "read_all_auto") and self.app.read_all_auto.get())
        ):
            self._trig_force_next = True
            self.lbl_trig_status.configure(text="⚡ Forcing T=0...", text_color="#FFB74D")
            return

        if not self.is_trig_src_valid():
            self.app.log_msg(f"[Trigger] Invalid external Src '{self.trig_src.get().strip()}'.")
            self._update_trig_ui_state()
            return

        lvl_ok, _, _, err_s = self._get_parsed_trig_level()
        if not lvl_ok:
            self.app.log_msg(f"[Trigger] {err_s}.")
            self._update_trig_ui_state()
            return

        self._trig_capture_cnt = 0
        self._arm_trigger_state(clear_display=True)
        self._update_trig_ui_state()
        if self.show_plot.get():
            self.update_plot_visuals()

        # Start polling automatically if neither widget Auto nor global Read All Auto is running!
        global_auto = bool(hasattr(self.app, "read_all_auto") and self.app.read_all_auto.get())
        if not self.auto_poll.get() and not global_auto:
            if self._plot_synced and hasattr(self.app, "restart_aligned_group_for_trigger"):
                self.app.restart_aligned_group_for_trigger(self)
            else:
                self.auto_poll.set(True)
                self.toggle_poll()

    def _update_trig_ui_state(self):
        if not hasattr(self, "lbl_trig_status") or not self.lbl_trig_status.winfo_exists():
            return
        mode = self.trig_mode.get()
        cond = self.trig_cond.get()

        is_paused = bool(getattr(self.app, "acquisition_paused", False))
        has_auto_src = self.auto_poll.get() or bool(
            hasattr(self.app, "read_all_auto") and self.app.read_all_auto.get()
        )

        if mode == "Free":
            self.src_bar.pack_forget()
            self.mark_bar.pack(fill="x")
            self.cmb_trig_cond.configure(state="disabled")
            self.ent_trig_lvl.configure(state="disabled", border_color="#3E4C59")
            self.cmb_trig_pre.configure(state="disabled")
            self.btn_trig_arm.configure(text="Arm", state="disabled", fg_color="#37474F")
            self.btn_mark_picker.configure(text=self._resolve_mark_display_title())
            n_mk = len(self._overlay_marks)
            if self._mark_source_spec == "none":
                self.lbl_mark_hint.configure(text="No overlay trigger selected", text_color="#78909C")
            elif n_mk == 0:
                self.lbl_mark_hint.configure(text="Armed — waiting for source trigger", text_color="#CE93D8")
            else:
                last_m = self._overlay_marks[-1]
                xp_s = f" @ X={last_m['x_pos']:.1f}" if last_m["x_pos"] is not None else ""
                self.lbl_mark_hint.configure(
                    text=f"▼ {n_mk} mark(s) (last: {last_m['label']}{xp_s})",
                    text_color="#FF80AB",
                )
            if is_paused and has_auto_src:
                self.lbl_trig_status.configure(text="⏸ Paused", text_color="#FFD54F")
            elif self._follower_trig_active:
                st_txt = f"⛓ Linked ({self._trig_state})"
                col = "#4DD0E1" if self._trig_state in ("ARMED", "POST") else "#69F0AE"
                self.lbl_trig_status.configure(text=st_txt, text_color=col)
            else:
                self.lbl_trig_status.configure(text="Free-run", text_color="#78909C")
            return

        self.mark_bar.pack_forget()
        self.src_bar.pack(fill="x")
        src_valid = self.is_trig_src_valid()
        int_ch_idx = self._resolve_internal_trig_channel_idx()
        if int_ch_idx is not None:
            if int_ch_idx >= 0 and src_valid:
                ch_nm = (self.channels[int_ch_idx].get("var_name") or "").strip() or f"CH{int_ch_idx + 1}"
                if int_ch_idx == 0 and not self.trig_src.get().strip():
                    self.ent_trig_src.configure(border_color="#3E4C59")
                    lbl_s = f"Self / CH1 ({ch_nm})" if self.is_multichannel() else "Self (own plotted signal)"
                    self.lbl_trig_src_hint.configure(text=lbl_s, text_color="#78909C")
                else:
                    self.ent_trig_src.configure(border_color="#2E7D32")
                    self.lbl_trig_src_hint.configure(
                        text=f"✔ Internal CH{int_ch_idx + 1} [{ch_nm}] (same-halt)",
                        text_color=self.get_channel_color(int_ch_idx),
                    )
            else:
                self.ent_trig_src.configure(border_color="#FF5252")
                self.lbl_trig_src_hint.configure(
                    text=f"✖ Channel '{self.trig_src.get().strip()}' not active/valid",
                    text_color="#FF5252",
                )
        elif src_valid:
            p_src = self.src_sym_ctrl.last_plan
            _, vt_src = _infer_var_read_spec(self.trig_src.get().strip(), p_src, None)
            loc_s = p_src.get("static_addr") or "ptr"
            self.ent_trig_src.configure(border_color="#2E7D32")
            self.lbl_trig_src_hint.configure(
                text=f"✔ Ext [{vt_src} @ {loc_s}] (same-halt)",
                text_color="#69F0AE",
            )
        else:
            self.ent_trig_src.configure(border_color="#FF5252")
            rsn = (self.src_sym_ctrl.validation_reason if self.src_sym_ctrl else "") or "Invalid symbol"
            self.lbl_trig_src_hint.configure(text=f"✖ {self._clip_str(rsn, 38)}", text_color="#FF5252")

        self.cmb_trig_cond.configure(state="normal")
        self.cmb_trig_pre.configure(state="normal")
        if cond == "Change (≠)":
            self.ent_trig_lvl.configure(state="disabled", border_color="#3E4C59")
            lvl_ok, err_s = True, ""
        else:
            self.ent_trig_lvl.configure(state="normal")
            lvl_ok, _, _, err_s = self._get_parsed_trig_level()
            self.ent_trig_lvl.configure(border_color="#2E7D32" if lvl_ok else "#FF5252")

        if not src_valid:
            self.btn_trig_arm.configure(text="Arm", state="disabled", fg_color="#37474F")
            self.lbl_trig_status.configure(text="✖ Invalid Src", text_color="#FF5252")
            return

        if not lvl_ok:
            self.btn_trig_arm.configure(text="Arm", state="disabled", fg_color="#37474F")
            self.lbl_trig_status.configure(text=f"✖ {err_s}", text_color="#FF5252")
            return

        self.btn_trig_arm.configure(state="normal")
        is_streaming = has_auto_src
        pause_prefix = "⏸ " if (is_paused and has_auto_src) else ""

        if self._trig_state == "ARMED" and is_streaming:
            self.btn_trig_arm.configure(text="Force", fg_color="#EF6C00", hover_color="#E65100")
            use_live = (mode == "Single") or (not self._has_captured_frame)
            cur_pre = len(self.y_data if use_live else self._stage_y)
            n_pre = parse_pre_trigger_count(self.trig_pre_pct.get(), self.get_buffer_capacity())
            pre_s = f"Pre {cur_pre}/{n_pre}" if n_pre > 0 else "0% Pre"
            cnt_tag = f"#{self._trig_capture_cnt} • " if (mode == "Normal" and self._trig_capture_cnt > 0) else ""
            self.lbl_trig_status.configure(
                text=f"{pause_prefix}● {cnt_tag}ARMED ({pre_s}, {self._format_dt_tag()})",
                text_color="#FFD740",
            )
        elif self._trig_state == "POST":
            self.btn_trig_arm.configure(text="Re-Arm", fg_color="#00838F", hover_color="#006064")
            done_n = max(0, self._trig_post_total - self._trig_post_rem)
            self.lbl_trig_status.configure(
                text=f"{pause_prefix}⚡ TRIG'D (Post {done_n}/{self._trig_post_total})",
                text_color="#4DD0E1",
            )
        elif self._trig_state == "CAPTURED":
            self.btn_trig_arm.configure(text="Re-Arm", fg_color="#00838F", hover_color="#006064")
            tx_s = f" @ X={self._trig_x}" if self._trig_x is not None else ""
            self.lbl_trig_status.configure(
                text=f"✔ CAPTURED{tx_s} ({self._format_dt_tag()})",
                text_color="#00E676",
            )
        else:
            self.btn_trig_arm.configure(text="Arm", fg_color="#00838F", hover_color="#006064")
            self.lbl_trig_status.configure(text="Idle (click Arm)", text_color="#90A4AE")

    def _complete_trigger_capture(self, use_live: bool):
        buf_sz = self.get_buffer_capacity()
        self._trig_capture_cnt += 1
        self._has_captured_frame = True
        if not use_live:
            self.x_data = deque(self._stage_x, maxlen=buf_sz)
            self._x_timestamps = deque(self._stage_ts, maxlen=buf_sz)
            for ch in self.channels:
                ch["y_data"] = deque(ch["stage_y"], maxlen=buf_sz)
            self.y_data = self.channels[0]["y_data"]
            self._trig_x = self._stage_trig_x

        mode = self.trig_mode.get()
        self._last_tick_event = ("CAPTURED", mode)

        if mode == "Single":
            self._trig_state = "CAPTURED"
            if self.auto_poll.get() and not self._plot_synced:
                self.auto_poll.set(False)
                self.cancel_poll_timer()
            lead_nm = (self.channels[0].get("var_name") or "").strip() or self.var_name.get().strip()
            ch_tag = f" ({len(self.channels)} ch)" if self.is_multichannel() else ""
            self.app.log_msg(
                f"[Trigger] Single capture complete on '{lead_nm}'{ch_tag} "
                f"({len(self.x_data)} samples, T=0 @ X={self._trig_x}, {self._format_dt_tag()})."
            )
        else:
            # Normal mode: keep captured trace frozen on display and immediately stage next trigger!
            self._stage_x = deque(maxlen=buf_sz)
            self._stage_ts = deque(maxlen=buf_sz)
            for ch in self.channels:
                ch["stage_y"] = deque(maxlen=buf_sz)
            self._stage_y = self.channels[0]["stage_y"]
            self._stage_trig_x = None
            self._trig_prev_val = None
            self._trig_prev_raw = None
            self._trig_force_next = False
            self._trig_state = "ARMED"

        self._update_trig_ui_state()
        if self.show_plot.get():
            self.update_plot_visuals()

    # --- FOLLOWER HOOKS FOR MULTI-PLOT 'ALIGN PLOTS' CROSS-TRIGGERING ---
    def _follower_sync_arm(self, n_pre: int, master_mode: str, clear_display: bool, start_x: int):
        buf_sz = self.get_buffer_capacity()
        self._follower_trig_active = True
        self._follower_mode = master_mode
        self._trig_n_pre = n_pre
        self._trig_state = "ARMED"
        self._stage_x = deque(maxlen=buf_sz)
        self._stage_ts = deque(maxlen=buf_sz)
        for ch in self.channels:
            ch["stage_y"] = deque(maxlen=buf_sz)
        self._stage_y = self.channels[0]["stage_y"]
        self._stage_trig_x = None
        self._sample_idx = start_x
        if clear_display:
            self.x_data = deque(maxlen=buf_sz)
            self._x_timestamps = deque(maxlen=buf_sz)
            for ch in self.channels:
                ch["y_data"] = deque(maxlen=buf_sz)
            self.y_data = self.channels[0]["y_data"]
            self._trig_x = None
            self._has_captured_frame = False
        self._update_trig_ui_state()
        if self.show_plot.get():
            self.update_plot_visuals()

    def _follower_sync_release(self):
        self._follower_trig_active = False
        self._trig_state = "IDLE"
        self._trig_x = None
        self._stage_x.clear()
        for ch in self.channels:
            ch["stage_y"].clear()
        self._stage_ts.clear()
        self._has_captured_frame = False
        self._update_trig_ui_state()
        if self.show_plot.get():
            self.update_plot_visuals()

    def _follower_sync_fire(self, trig_x: int, post_total: int):
        if not self._follower_trig_active:
            return
        use_live = (self._follower_mode == "Single") or (not self._has_captured_frame)
        if use_live:
            self._trig_x = trig_x
        else:
            self._stage_trig_x = trig_x
        self._trig_post_total = post_total
        self._trig_post_rem = post_total
        if post_total == 0:
            self._follower_sync_complete()
        else:
            self._trig_state = "POST"
            self._update_trig_ui_state()
            if use_live and self.show_plot.get():
                self.update_plot_visuals()

    def _follower_sync_complete(self):
        if not self._follower_trig_active:
            return
        buf_sz = self.get_buffer_capacity()
        use_live = (self._follower_mode == "Single") or (not self._has_captured_frame)
        self._has_captured_frame = True
        if not use_live:
            self.x_data = deque(self._stage_x, maxlen=buf_sz)
            self._x_timestamps = deque(self._stage_ts, maxlen=buf_sz)
            for ch in self.channels:
                ch["y_data"] = deque(ch["stage_y"], maxlen=buf_sz)
            self.y_data = self.channels[0]["y_data"]
            self._trig_x = self._stage_trig_x
        if self._follower_mode == "Single":
            self._trig_state = "CAPTURED"
        else:
            self._stage_x = deque(maxlen=buf_sz)
            self._stage_ts = deque(maxlen=buf_sz)
            for ch in self.channels:
                ch["stage_y"] = deque(maxlen=buf_sz)
            self._stage_y = self.channels[0]["stage_y"]
            self._stage_trig_x = None
            self._trig_state = "ARMED"
        self._update_trig_ui_state()
        if self.show_plot.get():
            self.update_plot_visuals()

    def _ingest_plot_sample(self, numeric_val: float, raw_val: int = None, ext_trig_sample=None):
        """Backward-compatible single-channel ingestion wrapper delegating to multi-channel lockstep ingest."""
        n_ch = len(self.channels)
        vals = [float(numeric_val)] + [float("nan")] * max(0, n_ch - 1)
        raws = [raw_val] + [None] * max(0, n_ch - 1)
        self._ingest_multi_plot_samples(vals, raws, ext_trig_sample=ext_trig_sample)

    def _ingest_multi_plot_samples(self, channel_vals: list, channel_raws: list, ext_trig_sample=None):
        now_ts = self._monotonic_now()
        if self._last_sample_ts is not None:
            dt = (now_ts - self._last_sample_ts) * 1000.0
            if 5.0 <= dt <= 60000.0:
                self._avg_dt_ms = dt if self._avg_dt_ms is None else (0.7 * self._avg_dt_ms + 0.3 * dt)
        self._last_sample_ts = now_ts
        self._last_tick_event = None

        buf_sz = self.get_buffer_capacity()
        if self.x_data.maxlen != buf_sz:
            self.x_data = deque(self.x_data, maxlen=buf_sz)
        if self._x_timestamps.maxlen != buf_sz:
            self._x_timestamps = deque(self._x_timestamps, maxlen=buf_sz)
        for ch in self.channels:
            if ch["y_data"].maxlen != buf_sz:
                ch["y_data"] = deque(ch["y_data"], maxlen=buf_sz)
        self.y_data = self.channels[0]["y_data"]
        mode = self.trig_mode.get()

        def _append_all(use_live_bufs: bool, sx: int):
            tx = self.x_data if use_live_bufs else self._stage_x
            tts = self._x_timestamps if use_live_bufs else self._stage_ts
            tx.append(sx)
            tts.append(now_ts)
            key_y = "y_data" if use_live_bufs else "stage_y"
            for c_i, ch in enumerate(self.channels):
                v = float(channel_vals[c_i]) if c_i < len(channel_vals) else float("nan")
                ch[key_y].append(v)

        def _trim_all_to(use_live_bufs: bool, max_keep: int):
            tx = self.x_data if use_live_bufs else self._stage_x
            tts = self._x_timestamps if use_live_bufs else self._stage_ts
            key_y = "y_data" if use_live_bufs else "stage_y"
            while len(tx) > max_keep:
                tx.popleft()
                if tts:
                    tts.popleft()
            for ch in self.channels:
                while len(ch[key_y]) > max_keep:
                    ch[key_y].popleft()

        def _clear_all(use_live_bufs: bool):
            tx = self.x_data if use_live_bufs else self._stage_x
            tts = self._x_timestamps if use_live_bufs else self._stage_ts
            key_y = "y_data" if use_live_bufs else "stage_y"
            tx.clear()
            tts.clear()
            for ch in self.channels:
                ch[key_y].clear()

        # 1. Standard Free-Running Strip Chart (with optional external overlay markers!)
        if mode == "Free" and not self._follower_trig_active:
            self._trig_x = None
            cur_x = self._sample_idx
            _append_all(True, cur_x)
            self._sample_idx += 1
            self._refine_and_prune_overlay_marks(cur_x, now_ts)
            if self._overlay_marks:
                self._update_trig_ui_state()
            if self.show_plot.get():
                self.update_plot_visuals()
            return

        # 2. Aligned Follower Plot driven by a Trigger Master in 'Align Plots'
        if mode == "Free" and self._follower_trig_active:
            if self._trig_state == "CAPTURED":
                return
            use_live = (self._follower_mode == "Single") or (not self._has_captured_frame)
            sample_x = self._sample_idx
            self._sample_idx += 1
            if self._trig_state == "ARMED":
                if self._trig_n_pre > 0:
                    _append_all(use_live, sample_x)
                    # Leave +1 slot temporarily so if master fires on this exact tick, T=0 sample is kept!
                    _trim_all_to(use_live, self._trig_n_pre + 1)
                else:
                    _clear_all(use_live)
                    _append_all(use_live, sample_x)
                if use_live and self.show_plot.get():
                    self.update_plot_visuals()
            elif self._trig_state == "POST":
                _append_all(use_live, sample_x)
                self._trig_post_rem = max(0, self._trig_post_rem - 1)
                if use_live and self.show_plot.get():
                    self.update_plot_visuals()
            return

        # 3. Active Trigger Master ('Single' or 'Normal')
        if self._trig_state == "CAPTURED":
            return

        lvl_ok, lvl_f, lvl_mask, _ = self._get_parsed_trig_level()
        if not lvl_ok:
            return

        if self._trig_state == "IDLE":
            self._arm_trigger_state(clear_display=(mode == "Single"))

        n_pre = parse_pre_trigger_count(self.trig_pre_pct.get(), buf_sz)
        self._trig_n_pre = n_pre
        use_live = (mode == "Single") or (not self._has_captured_frame)
        sample_x = self._sample_idx
        self._sample_idx += 1

        if self._trig_state == "ARMED":
            cond = self.trig_cond.get()
            if self.has_external_trig_src():
                if ext_trig_sample is not None:
                    eval_val, eval_raw = ext_trig_sample
                else:
                    eval_val, eval_raw = float("nan"), None
            else:
                int_idx = self._resolve_internal_trig_channel_idx()
                if int_idx is None or not (0 <= int_idx < len(self.channels)):
                    int_idx = 0
                eval_val = float(channel_vals[int_idx]) if int_idx < len(channel_vals) else float("nan")
                eval_raw = channel_raws[int_idx] if int_idx < len(channel_raws) else None

            fired = bool(self._trig_force_next) or evaluate_sample_trigger(
                cond=cond,
                curr_val=eval_val,
                curr_raw=eval_raw,
                prev_val=self._trig_prev_val,
                prev_raw=self._trig_prev_raw,
                level_float=lvl_f,
                level_mask=lvl_mask,
            )
            if eval_val is not None and not math.isnan(eval_val):
                self._trig_prev_val = eval_val
                self._trig_prev_raw = eval_raw

            if not fired:
                if n_pre > 0:
                    _append_all(use_live, sample_x)
                    _trim_all_to(use_live, n_pre)
                else:
                    _clear_all(use_live)
                self._update_trig_ui_state()
                if use_live and self.show_plot.get():
                    self.update_plot_visuals()
                return

            # Trigger FIRED at sample_x!
            self._trig_force_next = False
            _trim_all_to(use_live, n_pre)
            _append_all(use_live, sample_x)

            post_total = max(0, buf_sz - n_pre - 1)
            self._trig_post_total = post_total
            self._trig_post_rem = post_total
            if use_live:
                self._trig_x = sample_x
            else:
                self._stage_trig_x = sample_x
            self._last_tick_event = ("FIRED", sample_x, post_total)

            # Broadcast trigger event to any Free-running plots subscribed via 'Mark:'
            if hasattr(self.app, "notify_trigger_event"):
                int_idx = self._resolve_internal_trig_channel_idx()
                lead_i = int_idx if (int_idx is not None and 0 <= int_idx < len(self.channels)) else 0
                own_nm = (self.channels[lead_i].get("var_name") or "").strip() or self.var_name.get().strip() or "ReadVar"
                src_nm = self.trig_src.get().strip() if self.has_external_trig_src() else ""
                ev_lbl = f"{own_nm}[{src_nm}]" if src_nm else own_nm
                self.app.notify_trigger_event(self, ev_lbl, timestamp=now_ts)

            if post_total == 0:
                self._complete_trigger_capture(use_live)
            else:
                self._trig_state = "POST"
                self._update_trig_ui_state()
                if use_live and self.show_plot.get():
                    self.update_plot_visuals()
            return

        if self._trig_state == "POST":
            _append_all(use_live, sample_x)
            self._trig_post_rem = max(0, self._trig_post_rem - 1)
            if self._trig_post_rem == 0:
                self._complete_trigger_capture(use_live)
            else:
                self._update_trig_ui_state()
                if use_live and self.show_plot.get():
                    self.update_plot_visuals()

    def _serialize_mark_source(self) -> str:
        if self._mark_source_spec in ("none", "*ALL*"):
            return self._mark_source_spec
        w = self._mark_source_widget
        if w is not None and w.winfo_exists():
            if hasattr(w, "var_name"):
                return f"var:{w.var_name.get().strip()}"
            if hasattr(w, "get_current_target_key"):
                return f"bp:{w.get_current_target_key()}"
        return self._mark_source_spec
