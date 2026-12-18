# widgets_breakpoints.py
import re
import struct
import threading
import customtkinter as ctk

from gui.gui_autocomplete import SymbolAutocomplete
from core.ocd_backend import (
    OpenOCDSession,
    get_active_ocd_bp_addrs,
    get_effective_target_hart,
    get_last_lst_meta,
    inspect_halted_execution_context,
    parse_ocd_scalar_word,
    perform_riscv_step,
    read_riscv_pc,
)
from core.elf_expr_planner import get_dwarf_type_size, unwrap_dwarf_type
from core.ocd_logger import debug_logger
from widgets.widgets_base import BaseWidget

debug_logger.register_module("widgets_breakpoints", __file__)


class BaseBreakpointWidget(BaseWidget):
    # --- SHARED BASE CLASS FOR ALL 3 BREAKPOINT WIDGETS ---
    FORMATS = [
        "Hex",
        "uint64",
        "int64",
        "uint32",
        "int32",
        "uint16",
        "int16",
        "uint8",
        "int8",
        "float",
        "double",
        "bin",
    ]

    def __init__(self, parent, app, border_color="#00ACC1", selector_title="Select Target"):
        self._base_border_color = border_color
        super().__init__(
            parent,
            width=920,
            height=410,
            corner_radius=10,
            border_width=2,
            border_color=border_color,
        )
        self.app = app
        self.selector_title = selector_title
        self.pack(fill="x", pady=10, padx=10)

        self.is_armed = False
        self.is_halted_here = False
        self._stepping = False
        self._no_lst_tip_shown = False
        self._step_seq = 0
        self._exec_ctx = None
        self._active_stop_sel_key = ""
        self._flash_timer = None
        self._halt_poll_timer = None
        self.sym_ctrl = None

        self.active_bp_addr = None
        self.keep_armed = ctk.BooleanVar(value=True)
        self.global_fmt = ctk.StringVar(value="Hex")
        self.filter_var = ctk.StringVar(value="")
        self.selector_filter_var = ctk.StringVar(value="")

        self.selector_buttons = {}
        self.var_rows = {}

        # 1. Top Control Row
        self.top_frame = ctk.CTkFrame(self, fg_color="transparent")
        self.top_frame.pack(fill="x", padx=10, pady=(6, 3))
        self.build_specific_controls(self.top_frame)

        # 2. Status & Action Bar
        ctrl_frame = ctk.CTkFrame(self, fg_color="transparent")
        ctrl_frame.pack(fill="x", padx=12, pady=(2, 4))

        self.arm_btn = ctk.CTkButton(
            ctrl_frame,
            text="Arm Breakpoint",
            width=112,
            fg_color="#00838F",
            hover_color="#006064",
            command=self.toggle_arm,
        )
        self.arm_btn.pack(side="left", padx=(0, 6))

        self.step_over_btn = ctk.CTkButton(
            ctrl_frame,
            text="Step Over",
            width=86,
            fg_color="#1565C0",
            hover_color="#0D47A1",
            state="disabled",
            command=lambda: self.step_target(mode="over"),
        )
        self.step_over_btn.pack(side="left", padx=(0, 6))

        self.step_into_btn = ctk.CTkButton(
            ctrl_frame,
            text="Step Into",
            width=82,
            fg_color="#455A64",
            hover_color="#37474F",
            state="disabled",
            command=lambda: self.step_target(mode="into"),
        )
        self.step_into_btn.pack(side="left", padx=(0, 6))

        self.resume_btn = ctk.CTkButton(
            ctrl_frame,
            text="Resume Code",
            width=102,
            fg_color="#2E7D32",
            hover_color="#1B5E20",
            state="disabled",
            command=self.resume_target,
        )
        self.resume_btn.pack(side="left", padx=(0, 8))

        ctk.CTkCheckBox(ctrl_frame, text="Keep Armed on Resume", variable=self.keep_armed, width=140).pack(
            side="left", padx=4
        )

        self.status_lbl = ctk.CTkLabel(
            ctrl_frame, text="Status: Disarmed", font=("Consolas", 12, "bold"), text_color="gray"
        )
        self.status_lbl.pack(side="left", padx=10)

        # 3. Visual Execution & Next-Step Feedback Card
        self.exec_card = ctk.CTkFrame(
            self,
            fg_color="#13181D",
            border_width=1,
            border_color="#2B3640",
            corner_radius=6,
        )
        self.exec_card.pack(fill="x", padx=12, pady=(0, 6))

        exec_hdr = ctk.CTkFrame(self.exec_card, fg_color="transparent")
        exec_hdr.pack(fill="x", padx=8, pady=(4, 1))

        self.exec_badge = ctk.CTkLabel(
            exec_hdr,
            text=" DISARMED ",
            font=("Consolas", 10, "bold"),
            fg_color="#2E343B",
            text_color="#B0BEC5",
            corner_radius=4,
            height=18,
        )
        self.exec_badge.pack(side="left", padx=(0, 8))

        self.exec_confirm_lbl = ctk.CTkLabel(
            exec_hdr,
            text="Arm trigger to catch execution and inspect stopped / next instructions.",
            font=("Consolas", 10),
            text_color="#78909C",
            anchor="w",
        )
        self.exec_confirm_lbl.pack(side="left", fill="x", expand=True)

        stop_row = ctk.CTkFrame(self.exec_card, fg_color="transparent")
        stop_row.pack(fill="x", padx=8, pady=1)
        ctk.CTkLabel(
            stop_row, text="STOPPED ▶", font=("Consolas", 11, "bold"), text_color="#FF8A80", width=78, anchor="w"
        ).pack(side="left")
        self.stopped_at_lbl = ctk.CTkLabel(
            stop_row, text="---", font=("Consolas", 11, "bold"), text_color="#757575", anchor="w"
        )
        self.stopped_at_lbl.pack(side="left", fill="x", expand=True, padx=(4, 0))

        next_row = ctk.CTkFrame(self.exec_card, fg_color="transparent")
        next_row.pack(fill="x", padx=8, pady=(1, 4))
        ctk.CTkLabel(
            next_row, text="NEXT    ⏭", font=("Consolas", 11, "bold"), text_color="#4DD0E1", width=78, anchor="w"
        ).pack(side="left")
        self.next_step_lbl = ctk.CTkLabel(
            next_row, text="---", font=("Consolas", 11), text_color="#757575", anchor="w"
        )
        self.next_step_lbl.pack(side="left", fill="x", expand=True, padx=(4, 0))

        # 4. Side-by-Side Split Container
        split_frame = ctk.CTkFrame(self, fg_color="transparent")
        split_frame.pack(fill="both", expand=True, padx=12, pady=(0, 10))
        split_frame.grid_columnconfigure(0, weight=2)
        split_frame.grid_columnconfigure(1, weight=3)
        split_frame.grid_rowconfigure(0, weight=1)

        # --- LEFT PANE: SCROLLABLE TARGET SELECTOR ---
        left_pane = ctk.CTkFrame(split_frame, fg_color="#181818", corner_radius=6)
        left_pane.grid(row=0, column=0, sticky="nsew", padx=(0, 6))

        left_hdr = ctk.CTkFrame(left_pane, fg_color="transparent")
        left_hdr.pack(fill="x", padx=6, pady=4)
        self.selector_title_lbl = ctk.CTkLabel(
            left_hdr, text=self.selector_title, font=("Consolas", 12, "bold"), text_color="#4DD0E1"
        )
        self.selector_title_lbl.pack(side="left", padx=4)

        sel_filter_entry = ctk.CTkEntry(
            left_hdr, textvariable=self.selector_filter_var, width=110, placeholder_text="Search list..."
        )
        sel_filter_entry.pack(side="right", padx=4)
        sel_filter_entry.bind("<KeyRelease>", lambda e: self.apply_selector_filter())

        self.selector_scroll = ctk.CTkScrollableFrame(left_pane, height=165, corner_radius=5, fg_color="#1E1E1E")
        self.selector_scroll.pack(fill="both", expand=True, padx=6, pady=(0, 6))

        # --- RIGHT PANE: SCROLLABLE ALL-VARIABLES SNAPSHOT ---
        right_pane = ctk.CTkFrame(split_frame, fg_color="#181818", corner_radius=6)
        right_pane.grid(row=0, column=1, sticky="nsew", padx=(6, 0))

        right_hdr = ctk.CTkFrame(right_pane, fg_color="transparent")
        right_hdr.pack(fill="x", padx=6, pady=4)

        ctk.CTkLabel(right_hdr, text="Variables Snapshot on Hit:", font=("Consolas", 12, "bold")).pack(
            side="left", padx=4
        )
        filter_entry = ctk.CTkEntry(
            right_hdr, textvariable=self.filter_var, width=105, placeholder_text="Filter var..."
        )
        filter_entry.pack(side="left", padx=6)
        filter_entry.bind("<KeyRelease>", lambda e: self.apply_filter())

        ctk.CTkComboBox(
            right_hdr, variable=self.global_fmt, values=self.FORMATS, width=85, command=self.apply_global_format
        ).pack(side="right", padx=4)
        ctk.CTkLabel(right_hdr, text="Format All:").pack(side="right", padx=2)

        self.var_scroll = ctk.CTkScrollableFrame(right_pane, height=165, corner_radius=5, fg_color="#1E1E1E")
        self.var_scroll.pack(fill="both", expand=True, padx=6, pady=(0, 6))

        self.populate_selector_rows()
        self.populate_var_rows()
        self.setup_symbol_autocomplete()

    def _get_min_content_size(self):
        return (830, 365)

    def build_specific_controls(self, parent):
        pass

    def setup_symbol_autocomplete(self):
        pass

    def _set_target_inputs_locked(self, locked: bool):
        if hasattr(self, "target_entry") and self.target_entry.winfo_exists():
            if locked and self.sym_ctrl is not None:
                self.sym_ctrl.hide_popup()
            self.target_entry.configure(state="disabled" if locked else "normal")

    def is_target_valid(self) -> bool:
        if self.sym_ctrl is None:
            return True
        return bool(self.sym_ctrl.is_valid)

    def _sync_arm_and_border_state(self):
        if not self.winfo_exists():
            return
        detached = getattr(self.app, "session_detached", False)
        if detached or self._stepping:
            return
        if self.is_armed or self.is_halted_here:
            self._set_target_inputs_locked(True)
            self.arm_btn.configure(state="normal")
            return

        self._set_target_inputs_locked(False)
        valid = self.is_target_valid()
        self.arm_btn.configure(state="normal" if valid else "disabled")
        self.configure(border_color=self._base_border_color if valid else "#FF5252")

    def get_selector_dict(self):
        return {}

    def on_selector_item_clicked(self, key, addr):
        pass

    def get_current_target_key(self):
        return ""

    def get_stop_highlight_key(self, ctx: dict) -> str:
        return ""

    def resolve_trigger_command(self):
        return None

    # --- VISUAL FEEDBACK, BANNER & SELECTOR HIGHLIGHT HELPERS ---
    def _cancel_flash_timer(self):
        if self._flash_timer is not None:
            try:
                self.after_cancel(self._flash_timer)
            except Exception:
                pass
            self._flash_timer = None

    def _pulse_visual_confirmation(self, settle_badge_bg: str, settle_card_border: str, settle_tile_border: str):
        """Flashes the confirmation badge, inspector card, and tile border briefly on hit/step."""
        self._cancel_flash_timer()

        def _settle():
            self._flash_timer = None
            if not self.winfo_exists() or not self.is_halted_here:
                return
            self.exec_badge.configure(fg_color=settle_badge_bg, text_color="#FFFFFF")
            self.exec_card.configure(border_color=settle_card_border)
            self.configure(border_color=settle_tile_border)

        self._flash_timer = self.after(850, _settle)

    def _set_banner_idle(self, armed: bool, note: str = None):
        self._cancel_flash_timer()
        self._exec_ctx = None
        self._step_seq = 0
        self._active_stop_sel_key = ""
        self.exec_card.configure(border_color="#2B3640")

        if armed:
            self.configure(border_color=self._base_border_color)
            desc = getattr(self, "bp_desc", "Trigger")
            self.exec_badge.configure(text=" ● ARMED — WAITING ", fg_color="#6D4C00", text_color="#FFD740")
            self.exec_confirm_lbl.configure(
                text=note or f"Monitoring hardware trigger ({desc})...", text_color="#FFD740"
            )
        else:
            valid = self.is_target_valid()
            self.configure(border_color=self._base_border_color if valid else "#FF5252")
            self.exec_badge.configure(text=" DISARMED ", fg_color="#2E343B", text_color="#B0BEC5")
            self.exec_confirm_lbl.configure(
                text=note or "Arm trigger to catch execution and inspect stopped / next instructions.",
                text_color="#78909C",
            )

        self.stopped_at_lbl.configure(text="---", text_color="#757575")
        self.next_step_lbl.configure(text="---", text_color="#757575")
        self._sync_arm_and_border_state()
        self._refresh_selector_highlights()

    @staticmethod
    def _clip(text: str, max_len: int) -> str:
        if not text:
            return ""
        return (text[: max_len - 3] + "...") if len(text) > max_len else text

    def _render_execution_context(
        self,
        ctx: dict,
        badge_text: str,
        confirm_text: str,
        is_step: bool = False,
        warn_step: bool = False,
    ):
        """Populates STOPPED AT, NEXT STEP preview, confirmation badge, and left-list stop highlight."""
        if not self.winfo_exists() or not ctx:
            return
        self._exec_ctx = ctx

        parts = [ctx["pc_hex"]]
        if ctx.get("func_label"):
            parts.append(f"[{ctx['func_label']}]")
        if ctx.get("line_key"):
            parts.append(ctx["line_key"])
        if ctx.get("src_text"):
            parts.append(f"| {self._clip(ctx['src_text'], 44)}")
        if ctx.get("asm_text"):
            parts.append(f"{{{self._clip(ctx['asm_text'], 34)}}}")

        self.stopped_at_lbl.configure(text="  ".join(parts), text_color="#FFFFFF")
        self.next_step_lbl.configure(
            text=self._clip(ctx.get("next_preview_text", "---"), 108),
            text_color="#80DEEA",
        )

        if is_step:
            if warn_step:
                self.exec_badge.configure(text=f" {badge_text} ", fg_color="#FF8F00", text_color="#000000")
                self.exec_confirm_lbl.configure(text=confirm_text, text_color="#FFD740")
                self.exec_card.configure(border_color="#FFB300")
                self.configure(border_color="#FFB300")
                self._pulse_visual_confirmation("#E65100", "#5D4037", "#FF5252")
            else:
                self.exec_badge.configure(text=f" {badge_text} ", fg_color="#00E676", text_color="#00251A")
                self.exec_confirm_lbl.configure(text=confirm_text, text_color="#69F0AE")
                self.exec_card.configure(border_color="#00E676")
                self.configure(border_color="#00E676")
                self._pulse_visual_confirmation("#2E7D32", "#2E5741", "#FF5252")
        else:
            self.exec_badge.configure(text=f" {badge_text} ", fg_color="#FF5252", text_color="#FFFFFF")
            self.exec_confirm_lbl.configure(text=confirm_text, text_color="#FFAB91")
            self.exec_card.configure(border_color="#FF5252")
            self.configure(border_color="#FF5252")
            self._pulse_visual_confirmation("#C62828", "#6A2323", "#FF5252")

        stop_key = self.get_stop_highlight_key(ctx)
        self._active_stop_sel_key = stop_key
        self._refresh_selector_highlights()
        if stop_key:
            self._scroll_selector_to_key(stop_key)

    def _refresh_selector_highlights(self):
        current_sel = self.get_current_target_key()
        stop_key = self._active_stop_sel_key if self.is_halted_here else ""

        for k, info in self.selector_buttons.items():
            btn = info["btn"]
            if not btn.winfo_exists():
                continue
            addr = info["addr"]
            if stop_key and k == stop_key:
                prefix = "▶ "
                fg = "#B71C1C"
                tc = "#FFFFFF"
            elif k == current_sel:
                prefix = "● " if self.is_armed else "  "
                fg = "#0277BD"
                tc = "#FFFFFF"
            else:
                prefix = "  "
                fg = "transparent"
                tc = "#E0E0E0"
            btn.configure(text=f"{prefix}{k:<26} {addr}", fg_color=fg, text_color=tc)

    def _scroll_selector_to_key(self, key: str):
        info = self.selector_buttons.get(key)
        if not info:
            return
        btn = info["btn"]
        if not btn.winfo_exists() or not btn.winfo_manager():
            return
        try:
            canvas = getattr(self.selector_scroll, "_parent_canvas", None)
            if canvas is None or not canvas.winfo_exists():
                return
            self.selector_scroll.update_idletasks()
            inner_h = self.selector_scroll.winfo_height()
            vp_h = canvas.winfo_height()
            if inner_h <= vp_h or vp_h <= 20:
                return
            y = btn.winfo_y()
            bh = max(24, btn.winfo_height())
            top_frac, bot_frac = canvas.yview()
            vis_top = top_frac * inner_h
            vis_bot = bot_frac * inner_h
            if y < vis_top or (y + bh) > vis_bot:
                target_top = max(0.0, min(float(inner_h - vp_h), y - vp_h * 0.35))
                canvas.yview_moveto(target_top / float(inner_h))
        except Exception:
            pass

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
        if not self.winfo_exists():
            return
        self.arm_btn.configure(text="Arm Breakpoint", fg_color="#00838F", hover_color="#006064")
        self._set_halt_action_buttons(False)
        self.status_lbl.configure(
            text=f"Disarmed ({note})" if note else "Status: Disarmed",
            text_color="#FFB74D" if note else "gray",
        )
        self._set_banner_idle(armed=False, note=f"Disarmed: {note}" if note else None)
    def _set_halt_action_buttons(self, enabled: bool):
        st = "normal" if enabled else "disabled"
        self.step_over_btn.configure(state=st)
        self.step_into_btn.configure(state=st)
        self.resume_btn.configure(state=st)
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

    def _read_all_vars_locked(self, ocd) -> dict:
        results = {}
        for var_name, info in list(self.var_rows.items()):
            addr = info["addr"]
            try:
                aligned4 = (int(addr, 16) % 4) == 0
            except ValueError:
                aligned4 = False
            if not aligned4:
                continue
            fmt_cur = info["fmt_var"].get()
            want_64 = (info.get("bits", 32) == 64) or (fmt_cur in ("uint64", "int64", "double"))
            eff_bits = 64 if want_64 else 32
            out = ocd.send(f"mdw {addr} 2" if eff_bits == 64 else f"mdw {addr}")
            val = parse_ocd_scalar_word(out, bits=eff_bits)
            if val is not None:
                info["read_bits"] = eff_bits
                results[var_name] = val
        return results

    def _apply_var_snapshot_ui(self, results: dict, highlight_changes: bool = True) -> int:
        changed_count = 0
        for var_name, raw_val in results.items():
            info = self.var_rows.get(var_name)
            if not info:
                continue
            prev_raw = info["raw"]
            changed = highlight_changes and (prev_raw is not None) and (prev_raw != raw_val)
            if changed:
                changed_count += 1
            info["raw"] = raw_val
            self.update_single_row_display(var_name)
            info["val_lbl"].configure(text_color="#FFD740" if changed else "#00E676")
        return changed_count

    def on_symbol_files_updated(self):
        self.populate_selector_rows()
        self.populate_var_rows()
        super().on_symbol_files_updated()
        self._sync_arm_and_border_state()

        # Re-annotate active stop banner immediately if .lst or .map was loaded while already halted
        if self.is_halted_here and not getattr(self.app, "session_detached", False):
            def _reannotate():
                ctx = None
                with self.app.jtag_lock:
                    try:
                        with OpenOCDSession(timeout=2.0) as ocd:
                            ctx = inspect_halted_execution_context(
                                ocd,
                                func_symbols=self.app.func_symbols,
                                addr_to_line=getattr(self.app, "lst_addr_to_line", None),
                            )
                    except Exception:
                        pass
                if ctx:
                    self.after(
                        0,
                        lambda: self._render_execution_context(
                            ctx,
                            badge_text="● STOPPED AT BREAKPOINT",
                            confirm_text="Updated stopped location & next-step preview with loaded symbol files.",
                            is_step=False,
                        ),
                    )

            threading.Thread(target=_reannotate, daemon=True).start()

    def populate_selector_rows(self):
        for child in self.selector_scroll.winfo_children():
            child.destroy()
        self.selector_buttons.clear()

        items_dict = self.get_selector_dict()
        if not items_dict:
            ctk.CTkLabel(
                self.selector_scroll,
                text="Load .elf / .map (or .lst) file above\nto populate scrollable list.",
                text_color="gray",
            ).pack(pady=20)
            return

        for key in sorted(items_dict.keys()):
            addr = items_dict[key]
            btn = ctk.CTkButton(
                self.selector_scroll,
                text=f"  {key:<26} {addr}",
                font=("Consolas", 11),
                anchor="w",
                height=24,
                fg_color="transparent",
                hover_color="#263238",
                text_color="#E0E0E0",
                command=lambda k=key, a=addr: self._handle_selector_click(k, a),
            )
            btn.pack(fill="x", pady=1, padx=2)
            self.selector_buttons[key] = {"btn": btn, "addr": addr}

        self._refresh_selector_highlights()
        self.apply_selector_filter()

    def _handle_selector_click(self, key, addr):
        if self.is_armed or self.is_halted_here or getattr(self.app, "session_detached", False):
            return
        self.on_selector_item_clicked(key, addr)
        self._refresh_selector_highlights()

    def apply_selector_filter(self):
        query = self.selector_filter_var.get().strip().lower()
        for key, info in self.selector_buttons.items():
            if not query or query in key.lower() or query in info["addr"].lower():
                info["btn"].pack(fill="x", pady=1, padx=2)
            else:
                info["btn"].pack_forget()

    def populate_var_rows(self):
        for child in self.var_scroll.winfo_children():
            child.destroy()
        self.var_rows.clear()

        source_vars = self.app.var_symbols if self.app.var_symbols else self.app.symbol_table
        if not source_vars:
            ctk.CTkLabel(
                self.var_scroll,
                text="Load a .elf or .map file to populate\nthe variable snapshot list.",
                text_color="gray",
            ).pack(pady=20)
            return

        var_types = (self.app.elf_info or {}).get("var_types") or {}
        dwarf_types = (self.app.elf_info or {}).get("types") or {}

        for var_name in sorted(source_vars.keys()):
            addr = source_vars[var_name]
            t_ref = var_types.get(var_name)
            t_unw, _ = unwrap_dwarf_type(dwarf_types, t_ref) if (t_ref is not None and dwarf_types) else (None, None)
            is_8b_scalar = bool(
                t_unw
                and t_unw.get("kind") in ("base", "pointer", "union")
                and get_dwarf_type_size(dwarf_types, t_ref) == 8
            )
            row_bits = 64 if is_8b_scalar else 32

            row = ctk.CTkFrame(self.var_scroll, fg_color="transparent")
            row.pack(fill="x", pady=1, padx=2)

            ctk.CTkLabel(row, text=var_name, font=("Consolas", 11), width=155, anchor="w").pack(
                side="left", padx=(2, 4)
            )
            ctk.CTkLabel(row, text=addr, font=("Consolas", 10), text_color="#888888", width=85, anchor="w").pack(
                side="left", padx=2
            )

            val_lbl = ctk.CTkLabel(
                row, text="---", font=("Consolas", 12, "bold"), text_color="#00E676", width=150, anchor="w"
            )
            val_lbl.pack(side="left", padx=6)

            fmt_var = ctk.StringVar(value=self.global_fmt.get())
            fmt_box = ctk.CTkComboBox(
                row,
                variable=fmt_var,
                values=self.FORMATS,
                width=82,
                height=22,
                command=lambda choice, vn=var_name: self.update_single_row_display(vn),
            )
            fmt_box.pack(side="right", padx=2)

            self.var_rows[var_name] = {
                "addr": addr,
                "bits": row_bits,
                "read_bits": row_bits,
                "raw": None,
                "fmt_var": fmt_var,
                "val_lbl": val_lbl,
                "frame": row,
            }

        self.apply_filter()

    def apply_filter(self):
        query = self.filter_var.get().strip().lower()
        for var_name, info in self.var_rows.items():
            if not query or query in var_name.lower():
                info["frame"].pack(fill="x", pady=1, padx=2)
            else:
                info["frame"].pack_forget()

    def apply_global_format(self, fmt_choice):
        need_64_upgrade = []
        for var_name, info in self.var_rows.items():
            info["fmt_var"].set(fmt_choice)
            if (
                fmt_choice in ("uint64", "int64", "double")
                and info.get("read_bits", 32) < 64
                and info["raw"] is not None
                and self.is_halted_here
                and not getattr(self.app, "session_detached", False)
            ):
                need_64_upgrade.append(var_name)
            else:
                self.update_single_row_display(var_name, allow_halted_upgrade=False)
        if need_64_upgrade:
            self._upgrade_halted_rows_to_64(need_64_upgrade)

    def _upgrade_halted_rows_to_64(self, var_names: list):
        """On-demand 64-bit re-read when a .map-only row (initially 32-bit) is switched to uint64/int64/double while halted."""
        def _task():
            upgraded = {}
            with self.app.jtag_lock:
                if not self.is_halted_here or getattr(self.app, "session_detached", False):
                    return
                try:
                    with OpenOCDSession(timeout=2.0) as ocd:
                        for vn in var_names:
                            info = self.var_rows.get(vn)
                            if not info:
                                continue
                            try:
                                if (int(info["addr"], 16) % 4) != 0:
                                    continue
                            except ValueError:
                                continue
                            val = parse_ocd_scalar_word(ocd.send(f"mdw {info['addr']} 2"), bits=64)
                            if val is not None:
                                upgraded[vn] = val
                except Exception:
                    pass

            def _apply():
                if not self.winfo_exists():
                    return
                for vn, val64 in upgraded.items():
                    info = self.var_rows.get(vn)
                    if info:
                        info["raw"] = val64
                        info["read_bits"] = 64
                        self.update_single_row_display(vn, allow_halted_upgrade=False)

            try:
                self.after(0, _apply)
            except Exception:
                pass

        threading.Thread(target=_task, daemon=True).start()

    @staticmethod
    def format_raw_value(raw_uval, fmt, bits: int = 32):
        if raw_uval is None:
            return "---"
        raw_u64 = int(raw_uval) & 0xFFFFFFFFFFFFFFFF
        raw_u32 = raw_u64 & 0xFFFFFFFF
        if fmt == "Hex":
            return f"0x{raw_u64:016X}" if bits == 64 else f"0x{raw_u32:08X}"
        elif fmt == "uint64":
            return str(raw_u64)
        elif fmt == "int64":
            return str(raw_u64 - (1 << 64) if (raw_u64 & (1 << 63)) else raw_u64)
        elif fmt == "uint32":
            return str(raw_u32)
        elif fmt == "int32":
            val = raw_u32 - (1 << 32) if (raw_u32 & 0x80000000) else raw_u32
            return str(val)
        elif fmt == "uint16":
            return str(raw_u32 & 0xFFFF)
        elif fmt == "int16":
            v16 = raw_u32 & 0xFFFF
            return str(v16 - (1 << 16) if (v16 & 0x8000) else v16)
        elif fmt == "uint8":
            return str(raw_u32 & 0xFF)
        elif fmt == "int8":
            v8 = raw_u32 & 0xFF
            return str(v8 - (1 << 8) if (v8 & 0x80) else v8)
        elif fmt == "float":
            try:
                f_val = struct.unpack("<f", struct.pack("<I", raw_u32))[0]
                return f"{f_val:.6g}"
            except Exception:
                return "NaN"
        elif fmt == "double":
            try:
                d_val = struct.unpack("<d", struct.pack("<Q", raw_u64))[0]
                return f"{d_val:.10g}"
            except Exception:
                return "NaN"
        elif fmt == "bin":
            return f"0b{raw_u64:064b}" if bits == 64 else f"0b{raw_u32:032b}"
        return f"0x{raw_u64:016X}" if bits == 64 else f"0x{raw_u32:08X}"

    def update_single_row_display(self, var_name, allow_halted_upgrade: bool = True):
        info = self.var_rows.get(var_name)
        if not info:
            return
        fmt_cur = info["fmt_var"].get()
        if (
            allow_halted_upgrade
            and fmt_cur in ("uint64", "int64", "double")
            and info.get("read_bits", 32) < 64
            and info["raw"] is not None
            and self.is_halted_here
            and not getattr(self.app, "session_detached", False)
        ):
            self._upgrade_halted_rows_to_64([var_name])
            return
        eff_bits = max(info.get("bits", 32), info.get("read_bits", 32))
        formatted = self.format_raw_value(info["raw"], fmt_cur, bits=eff_bits)
        info["val_lbl"].configure(text=formatted)

    # --- BREAKPOINT ARM / HALT / STEP / RESUME LIFECYCLE ---
    def toggle_arm(self):
        if not self.is_armed:
            if not self.is_target_valid():
                if self.sym_ctrl is not None:
                    self.sym_ctrl.revalidate()
                return
            trig = self.resolve_trigger_command()
            if not trig:
                return
            addr, set_cmd, clear_cmd, desc = trig
            self.active_bp_addr = addr
            self.set_cmd = set_cmd
            self.clear_cmd = clear_cmd
            self.bp_desc = desc

            def _arm_task():
                with self.app.jtag_lock:
                    try:
                        with OpenOCDSession(timeout=2.0) as ocd:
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

                        def _armed_ui():
                            if not self.winfo_exists():
                                return
                            self.arm_btn.configure(text="Disarm", fg_color="#C62828", hover_color="#b71c1c")
                            self.status_lbl.configure(text=f"Armed ({self.bp_desc})", text_color="#FFD740")
                            self._set_banner_idle(armed=True)
                            self.app.log_msg(f"Armed {self.bp_desc} at {self.active_bp_addr}")
                            self._schedule_halt_poll(200)

                        try:
                            self.after(0, _armed_ui)
                        except Exception:
                            pass
                    except Exception as e:
                        err_msg = str(e)
                        if "wp " in (self.set_cmd or "") and " 8 " in (self.set_cmd or ""):
                            err_msg += (
                                " (Tip: 8-byte watchpoints require RV64 NAPOT trigger support & 8-byte alignment — "
                                "set Bytes='4' on RV32 / exact-match triggers.)"
                            )
                        try:
                            self.after(0, lambda err=err_msg: self.app.log_msg(f"Breakpoint Arm ERROR: {err}"))
                        except Exception:
                            pass

            threading.Thread(target=_arm_task, daemon=True).start()
        else:
            self.disarm_breakpoint()

    def disarm_breakpoint(self, resume_after=False):
        self._cancel_halt_poll_timer()
        clear_cmd = getattr(self, "clear_cmd", None)
        was_owner_of_halt = self.is_halted_here
        self.is_armed = False
        self.is_halted_here = False

        def _disarm_task():
            with self.app.jtag_lock:
                try:
                    with OpenOCDSession(timeout=2.0) as ocd:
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
                self._set_banner_idle(armed=False)
                self.app.log_msg("Breakpoint disarmed.")

            try:
                self.after(0, _disarmed_ui)
            except Exception:
                pass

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
            with self.app.jtag_lock:
                if (
                    self.is_armed
                    and not getattr(self.app, "session_detached", False)
                    and not getattr(self.app, "target_halted_at_bp", False)
                ):
                    try:
                        with OpenOCDSession(timeout=1.5) as ocd:
                            state = ocd.send("[target current] curstate")
                            if "halted" in state:
                                hit_detected = True
                                self.is_halted_here = True
                                self.app.target_halted_at_bp = True
                    except Exception:
                        pass

            def _after_check():
                if not self.winfo_exists():
                    return
                if hit_detected:
                    self.on_breakpoint_hit()
                elif self.is_armed and not getattr(self.app, "session_detached", False):
                    self._schedule_halt_poll(200)

            try:
                self.after(0, _after_check)
            except Exception:
                pass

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
            with self.app.jtag_lock:
                try:
                    with OpenOCDSession(timeout=4.0) as ocd:
                        hart_lbl = get_effective_target_hart()
                        ctx = inspect_halted_execution_context(
                            ocd,
                            func_symbols=self.app.func_symbols,
                            addr_to_line=getattr(self.app, "lst_addr_to_line", None),
                        )
                        results = self._read_all_vars_locked(ocd)
                except Exception as e:
                    self.after(0, lambda err=str(e): self.app.log_msg(f"Snapshot Read ERROR: {err}"))

            def _apply_ui():
                if not self.winfo_exists():
                    return
                self._apply_var_snapshot_ui(results, highlight_changes=True)
                pc_int = ctx["pc"] if ctx else None
                loc_str = self._format_pc_loc(pc_int=pc_int)
                hart_tag = f" [{hart_lbl}]" if hart_lbl else ""
                self._set_halt_action_buttons(True)
                self.status_lbl.configure(text=f"HALTED{hart_tag} @ PC={loc_str}", text_color="#FF5252")

                if ctx:
                    trig_desc = getattr(self, "bp_desc", "Trigger")
                    self._render_execution_context(
                        ctx,
                        badge_text=f"● STOPPED AT BREAKPOINT{hart_tag}",
                        confirm_text=f"Caught {trig_desc}  |  Snapshotted {len(results)} RAM variables (auto-poll paused)",
                        is_step=False,
                    )

                self.app.log_msg(
                    f"Breakpoint hit{hart_tag} at PC={loc_str}. Auto-poll disabled; updated {len(results)} variables."
                )
                self.app.refresh_other_widgets_halted()

            self.after(0, _apply_ui)

        threading.Thread(target=_snapshot_task, daemon=True).start()

    def step_target(self, mode: str = "over"):
        """Executes Step Over or Step Into with visual confirmation and next-step preview."""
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

        def _step_task():
            step_info = None
            new_ctx = None
            results = {}
            err_str = None
            with self.app.jtag_lock:
                try:
                    with OpenOCDSession(timeout=5.0) as ocd:
                        state = (ocd.send("[target current] curstate") or "").strip().lower()
                        if "halted" not in state:
                            err_str = f"Target is not halted ({state})."
                        else:
                            if self.is_armed and clear_cmd:
                                ocd.send(clear_cmd)
                            try:
                                step_info = perform_riscv_step(
                                    ocd,
                                    mode=mode,
                                    addr_to_line=addr_to_line,
                                )
                            finally:
                                if self.is_armed and set_cmd:
                                    try:
                                        ocd.send(set_cmd)
                                    except Exception:
                                        pass
                            new_ctx = inspect_halted_execution_context(
                                ocd,
                                func_symbols=self.app.func_symbols,
                                addr_to_line=addr_to_line,
                            )
                            results = self._read_all_vars_locked(ocd)
                except Exception as e:
                    err_str = str(e)

            def _apply_step_ui():
                self._stepping = False
                if not self.winfo_exists():
                    return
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
                stats_str = f"[{delta_str}{steps_n} inst(s){calls_str}, {changed} var(s) changed]"

                # Classify step outcome for unambiguous visual confirmation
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
                        "Tip: No .elf DWARF / .lst lines loaded — stepping 1 instruction (with live RV32IMC decode). "
                        "Load .elf (-g) or .lst for C source-line previews and C-line stepping."
                    )

                if timed_out:
                    self.app.log_msg(
                        f"{action_lbl} Timeout (3.0s): Callee did not return — halted CPU safely at PC={loc_str}."
                    )
                else:
                    self.app.log_msg(f"{badge}: {confirm_msg}")

            self.after(0, _apply_step_ui)

        threading.Thread(target=_step_task, daemon=True).start()

    def resume_target(self):
        if not self.is_halted_here or self._stepping:
            return
        keep = self.keep_armed.get()

        def _resume_task():
            with self.app.jtag_lock:
                try:
                    with OpenOCDSession(timeout=2.0) as ocd:
                        cur_pc = read_riscv_pc(ocd)
                        ocd.send(self.clear_cmd)
                        active_bps = get_active_ocd_bp_addrs(ocd)
                        had_other_bp = cur_pc in active_bps
                        if had_other_bp:
                            ocd.send(f"rbp 0x{cur_pc:08X}")

                        ocd.send("step")

                        if had_other_bp:
                            ocd.send(f"bp 0x{cur_pc:08X} 2 hw")
                        rearmed_ok = False
                        if keep and getattr(self, "set_cmd", None):
                            set_resp = (ocd.send(self.set_cmd) or "").lower()
                            if not any(err in set_resp for err in ("error", "can't add", "failed", "resource", "unable")):
                                rearmed_ok = True
                        ocd.send("resume")

                    self.app.target_halted_at_bp = False
                    self.is_halted_here = False
                    self.is_armed = rearmed_ok

                    def _update_ui():
                        if not self.winfo_exists():
                            return
                        if hasattr(self.app, "update_hart_badge_state"):
                            self.app.update_hart_badge_state("running")
                        if rearmed_ok:
                            self.arm_btn.configure(text="Disarm", fg_color="#C62828", hover_color="#b71c1c")
                            self._set_halt_action_buttons(False)
                            self.status_lbl.configure(text=f"Armed ({self.bp_desc})", text_color="#FFD740")
                            self._set_banner_idle(
                                armed=True, note=f"Target resumed — trigger re-armed ({self.bp_desc})."
                            )
                            self.app.log_msg("Target resumed (breakpoint re-armed).")
                            self._schedule_halt_poll(200)
                        else:
                            self.is_armed = False
                            self._set_halt_action_buttons(False)
                            self.arm_btn.configure(text="Arm Breakpoint", fg_color="#00838F", hover_color="#006064")
                            self.status_lbl.configure(text="Status: Disarmed", text_color="gray")
                            self._set_banner_idle(armed=False, note="Target resumed — trigger disarmed.")
                            self.app.log_msg("Target resumed (breakpoint disarmed).")

                    self.after(0, _update_ui)
                except Exception as e:
                    self.after(0, lambda err=str(e): self.app.log_msg(f"Resume ERROR: {err}"))

        threading.Thread(target=_resume_task, daemon=True).start()

    def refresh_halted_hart_context(self):
        """Re-reads halted PC, next-step preview, and variable snapshot when user switches between halted harts."""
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

    def destroy(self):
        self._cancel_halt_poll_timer()
        self._cancel_flash_timer()
        if self.is_armed:
            self.disarm_breakpoint()
        elif self.is_halted_here:
            self.is_halted_here = False
            self.app.target_halted_at_bp = False
        super().destroy()


class BreakOnFuncWidget(BaseBreakpointWidget):
    # --- 1. BREAK ON FUNCTION WIDGET ---
    def __init__(self, parent, app):
        self.func_name = ctk.StringVar(value="main")
        super().__init__(parent, app, border_color="#00ACC1", selector_title="Select Function (.elf / .map):")

    def build_specific_controls(self, parent):
        ctk.CTkLabel(parent, text="Break on Func | Selected Function / Hex:").pack(side="left", padx=(5, 5))
        self.target_entry = ctk.CTkEntry(parent, textvariable=self.func_name, width=220)
        self.target_entry.pack(side="left", padx=5)
        self.addr_preview = ctk.CTkLabel(parent, text="", font=("Consolas", 11), text_color="#4DD0E1")
        self.addr_preview.pack(side="left", padx=10)
        ctk.CTkButton(
            parent, text="X", width=30, fg_color="#C62828", hover_color="#b71c1c", command=self.destroy
        ).pack(side="right", padx=5)

    def setup_symbol_autocomplete(self):
        self.sym_ctrl = self.register_symbol_controller(
            SymbolAutocomplete(
                entry=self.target_entry,
                textvariable=self.func_name,
                app=self.app,
                owner_widget=self,
                mode="func",
                allow_raw_hex=True,
                on_validation_changed=self._on_target_validation_changed,
                on_commit=self._on_target_committed,
            )
        )

    def _on_target_validation_changed(self, is_valid: bool, _reason: str, info):
        self._sync_arm_and_border_state()
        if is_valid and info:
            self.addr_preview.configure(text=f"-> {info['static_addr']}", text_color="#4DD0E1")
        else:
            hint = "(Load .elf/.map or 0x addr)" if not self.app.func_symbols else "✖ Locked (Invalid Func)"
            self.addr_preview.configure(text=hint, text_color="#FF5252")
        self._refresh_selector_highlights()

    def _on_target_committed(self, expr: str, _info, _trigger: str):
        if expr in self.selector_buttons:
            self._scroll_selector_to_key(expr)

    def get_selector_dict(self):
        return self.app.func_symbols

    def get_current_target_key(self):
        return self.func_name.get().strip()

    def get_stop_highlight_key(self, ctx: dict) -> str:
        return (ctx.get("func_base") or "") if ctx else ""

    def on_selector_item_clicked(self, key, addr):
        self.func_name.set(key)
        self.addr_preview.configure(text=f"-> {addr}", text_color="#4DD0E1")

    def resolve_trigger_command(self):
        if not self.is_target_valid() or not self.sym_ctrl or not self.sym_ctrl.last_plan:
            return None
        target = self.func_name.get().strip()
        addr = self.sym_ctrl.last_plan["static_addr"]
        self.addr_preview.configure(text=f"-> {addr}", text_color="#4DD0E1")
        return (addr, f"bp {addr} 2 hw", f"rbp {addr}", f"Func: {target} @ {addr}")

    def get_state(self):
        return {"widget_type": "bp_func", "func_name": self.func_name.get(), "global_fmt": self.global_fmt.get()}

    def set_state(self, state):
        fmt = state.get("global_fmt", "Hex")
        self.global_fmt.set(fmt)
        self.apply_global_format(fmt)
        self.populate_selector_rows()
        self.func_name.set(state.get("func_name", "main"))
        if self.sym_ctrl is not None:
            self.sym_ctrl.revalidate()


class BreakOnLineWidget(BaseBreakpointWidget):
    # --- 2. BREAK ON SOURCE LINE WIDGET ---
    def __init__(self, parent, app):
        self.line_spec = ctk.StringVar(value="")
        super().__init__(parent, app, border_color="#26A69A", selector_title="Select Source Line (.elf / .lst):")

    def build_specific_controls(self, parent):
        ctk.CTkLabel(parent, text="Break on Line | Selected file.c:line / Hex:").pack(side="left", padx=(5, 5))
        self.target_entry = ctk.CTkEntry(parent, textvariable=self.line_spec, width=220)
        self.target_entry.pack(side="left", padx=5)
        self.resolved_lbl = ctk.CTkLabel(
            parent, text="(Load .elf/.lst or enter 0x addr)", text_color="gray", font=("Consolas", 11)
        )
        self.resolved_lbl.pack(side="left", padx=10)
        ctk.CTkButton(
            parent, text="X", width=30, fg_color="#C62828", hover_color="#b71c1c", command=self.destroy
        ).pack(side="right", padx=5)

    def setup_symbol_autocomplete(self):
        self.sym_ctrl = self.register_symbol_controller(
            SymbolAutocomplete(
                entry=self.target_entry,
                textvariable=self.line_spec,
                app=self.app,
                owner_widget=self,
                mode="line",
                allow_raw_hex=True,
                on_validation_changed=self._on_target_validation_changed,
                on_commit=self._on_target_committed,
            )
        )

    def _on_target_validation_changed(self, is_valid: bool, _reason: str, info):
        self._sync_arm_and_border_state()
        if is_valid and info:
            self.resolved_lbl.configure(text=f"-> {info['static_addr']}", text_color="#00E676")
        else:
            hint = "(Load .elf/.lst or 0x addr)" if not self.app.lst_table else "✖ Locked (Invalid Line)"
            self.resolved_lbl.configure(text=hint, text_color="#FF5252")
        self._refresh_selector_highlights()

    def _on_target_committed(self, _expr: str, info, _trigger: str):
        key = info.get("expr", "") if info else ""
        if key in self.selector_buttons:
            if self.line_spec.get() != key:
                self.line_spec.set(key)
            self._scroll_selector_to_key(key)

    def get_selector_dict(self):
        return self.app.lst_table

    def get_current_target_key(self):
        raw = self.line_spec.get().strip()
        if self.sym_ctrl and self.sym_ctrl.is_valid and self.sym_ctrl.last_plan:
            return self.sym_ctrl.last_plan.get("expr", raw)
        return raw

    def get_stop_highlight_key(self, ctx: dict) -> str:
        return (ctx.get("line_key") or "") if ctx else ""

    def on_selector_item_clicked(self, key, addr):
        self.line_spec.set(key)
        self.resolved_lbl.configure(text=f"-> {addr}", text_color="#00E676")

    def resolve_trigger_command(self):
        if not self.is_target_valid() or not self.sym_ctrl or not self.sym_ctrl.last_plan:
            return None
        spec = self.sym_ctrl.last_plan.get("expr") or self.line_spec.get().strip()
        addr = self.sym_ctrl.last_plan["static_addr"]
        self.resolved_lbl.configure(text=f"-> {addr}", text_color="#00E676")
        return (addr, f"bp {addr} 2 hw", f"rbp {addr}", f"Line: {spec} @ {addr}")

    def get_state(self):
        return {"widget_type": "bp_line", "line_spec": self.line_spec.get(), "global_fmt": self.global_fmt.get()}

    def set_state(self, state):
        fmt = state.get("global_fmt", "Hex")
        self.global_fmt.set(fmt)
        self.apply_global_format(fmt)
        self.populate_selector_rows()
        self.line_spec.set(state.get("line_spec", ""))
        if self.sym_ctrl is not None:
            self.sym_ctrl.revalidate()


class BreakOnVarWidget(BaseBreakpointWidget):
    # --- 3. BREAK ON VARIABLE WATCHPOINT WIDGET ---
    def __init__(self, parent, app):
        self.var_target = ctk.StringVar(value="")
        self.wp_mode = ctk.StringVar(value="w")
        self.wp_len = ctk.StringVar(value="4")
        super().__init__(parent, app, border_color="#FF7043", selector_title="Select Watch Variable (.elf / .map):")

    def build_specific_controls(self, parent):
        ctk.CTkLabel(parent, text="Break on Var | Selected Var / Hex:").pack(side="left", padx=(5, 5))
        self.target_entry = ctk.CTkEntry(parent, textvariable=self.var_target, width=180)
        self.target_entry.pack(side="left", padx=5)

        ctk.CTkLabel(parent, text="Access:").pack(side="left", padx=(10, 2))
        self.wp_mode_combo = ctk.CTkComboBox(parent, variable=self.wp_mode, values=["w", "r", "a"], width=60)
        self.wp_mode_combo.pack(side="left", padx=2)

        ctk.CTkLabel(parent, text="Bytes:").pack(side="left", padx=(10, 2))
        self.wp_len_combo = ctk.CTkComboBox(
            parent,
            variable=self.wp_len,
            values=["1", "2", "4", "8"],
            width=60,
            command=lambda _c: self.sym_ctrl and self.sym_ctrl.revalidate(),
        )
        self.wp_len_combo.pack(side="left", padx=2)

        self.addr_preview = ctk.CTkLabel(parent, text="", font=("Consolas", 11), text_color="#FFAB91")
        self.addr_preview.pack(side="left", padx=8)

        ctk.CTkButton(
            parent, text="X", width=30, fg_color="#C62828", hover_color="#b71c1c", command=self.destroy
        ).pack(side="right", padx=5)

    def _set_target_inputs_locked(self, locked: bool):
        super()._set_target_inputs_locked(locked)
        st = "disabled" if locked else "normal"
        if hasattr(self, "wp_mode_combo") and self.wp_mode_combo.winfo_exists():
            self.wp_mode_combo.configure(state=st)
        if hasattr(self, "wp_len_combo") and self.wp_len_combo.winfo_exists():
            self.wp_len_combo.configure(state=st)

    def setup_symbol_autocomplete(self):
        self.sym_ctrl = self.register_symbol_controller(
            SymbolAutocomplete(
                entry=self.target_entry,
                textvariable=self.var_target,
                app=self.app,
                owner_widget=self,
                mode="var_static",
                allow_raw_hex=True,
                allow_aggregate_base=True,
                on_validation_changed=self._on_target_validation_changed,
                on_commit=self._on_target_committed,
            )
        )

    def _on_target_validation_changed(self, is_valid: bool, _reason: str, info):
        self._sync_arm_and_border_state()
        if is_valid and info:
            self.addr_preview.configure(text=f"-> {info['static_addr']}", text_color="#FFAB91")
        else:
            has_vars = bool(self.app.var_symbols or self.app.symbol_table)
            hint = "(Load .elf/.map or 0x addr)" if not has_vars else "✖ Locked (Invalid Var)"
            self.addr_preview.configure(text=hint, text_color="#FF5252")
        self._refresh_selector_highlights()

    def _auto_pick_wp_len(self, info: dict):
        if not info:
            return
        eb = info.get("suggested_elem_bits")
        if eb in ("8", "16", "32"):
            self.wp_len.set(str(int(eb) // 8))
        elif eb == "64":
            is_rv64 = (self.app.elf_info or {}).get("addr_size") == 8
            self.wp_len.set("8" if is_rv64 else "4")
            if not is_rv64:
                self.app.log_msg(
                    "[Watchpoint Note] 64-bit variable on RV32 target: defaulted Bytes='4' (RV32 hardware triggers are 32-bit)."
                )

    def _on_target_committed(self, expr: str, info, _trigger: str):
        self._auto_pick_wp_len(info)
        if expr in self.selector_buttons:
            self._scroll_selector_to_key(expr)

    def get_selector_dict(self):
        return self.app.var_symbols if self.app.var_symbols else self.app.symbol_table

    def get_current_target_key(self):
        return self.var_target.get().strip()

    def on_selector_item_clicked(self, key, addr):
        self.var_target.set(key)
        if self.sym_ctrl and self.sym_ctrl.last_plan:
            self._auto_pick_wp_len(self.sym_ctrl.last_plan)
        self.addr_preview.configure(text=f"-> {addr}", text_color="#FFAB91")

    def resolve_trigger_command(self):
        if not self.is_target_valid() or not self.sym_ctrl or not self.sym_ctrl.last_plan:
            return None
        target = self.var_target.get().strip()
        addr = self.sym_ctrl.last_plan["static_addr"]
        self.addr_preview.configure(text=f"-> {addr}", text_color="#FFAB91")
        mode = self.wp_mode.get().strip()
        length = self.wp_len.get().strip()
        return (addr, f"wp {addr} {length} {mode}", f"rwp {addr}", f"Var WP({mode}): {target} @ {addr}")

    def get_state(self):
        return {
            "widget_type": "bp_var",
            "var_target": self.var_target.get(),
            "wp_mode": self.wp_mode.get(),
            "wp_len": self.wp_len.get(),
            "global_fmt": self.global_fmt.get(),
        }

    def set_state(self, state):
        self.wp_mode.set(state.get("wp_mode", "w"))
        self.wp_len.set(state.get("wp_len", "4"))
        fmt = state.get("global_fmt", "Hex")
        self.global_fmt.set(fmt)
        self.apply_global_format(fmt)
        self.populate_selector_rows()
        self.var_target.set(state.get("var_target", ""))
        if self.sym_ctrl is not None:
            self.sym_ctrl.revalidate()