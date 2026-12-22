# widgets_breakpoints.py
import threading
import tkinter as tk
from collections import deque
import customtkinter as ctk

from core.ocd_backend import OpenOCDSession, inspect_halted_execution_context
from core.ocd_logger import debug_logger
from gui.gui_autocomplete import SymbolAutocomplete
from widgets.bp_engine_mixin import BreakpointEngineMixin
from widgets.bp_watchlist_mixin import (
    _MMIO_SEC_HINTS,
    BreakpointWatchlistMixin,
    _LightweightStrVar,
    _LightweightValProxy,
)
from widgets.widgets_base import BaseWidget

debug_logger.register_module("widgets_breakpoints", __file__)


class BaseBreakpointWidget(BreakpointWatchlistMixin, BreakpointEngineMixin, BaseWidget):
    # --- SHARED BASE CLASS FOR ALL 3 BREAKPOINT WIDGETS ---
    FORMATS = [
        "Auto",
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

    MAX_COALESCE_WORDS = 64       # Max 32-bit mdw words (256 bytes) per coalesced RAM burst
    MAX_COALESCE_GAP_BYTES = 32   # Max intra-section RAM gap bridged when coalescing

    @staticmethod
    def _open_ocd_session(timeout: float = 2.0, **kwargs):
        """Patch-safe OpenOCDSession factory honoring patch('widgets.widgets_breakpoints.OpenOCDSession')."""
        return OpenOCDSession(timeout=timeout, **kwargs)

    def __init__(self, parent, app, border_color="#00ACC1", selector_title="Select Target"):
        self._base_border_color = border_color
        super().__init__(
            parent,
            width=920,
            height=462,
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
        self.add_watch_ctrl = None

        self.active_bp_addr = None
        self.keep_armed = ctk.BooleanVar(value=True)
        self.global_fmt = ctk.StringVar(value="Auto")
        self.filter_var = ctk.StringVar(value="")
        self.selector_filter_var = ctk.StringVar(value="")
        self.watch_view_mode = ctk.StringVar(value="All")
        self.add_watch_var = ctk.StringVar(value="")

        # Conditional breakpoint state (shared across Func, Line, and Var triggers)
        self.cond_enabled = ctk.BooleanVar(value=False)
        self.cond_expr = ctk.StringVar(value="")
        self._compiled_cond = None
        self._armed_cond = None
        self._cond_error = ""
        self._cond_total_hits = 0
        self._cond_skipped_hits = 0
        self._cond_last_obs = {}
        self._cond_match_note = ""
        self._cond_false_times = deque(maxlen=16)
        self._cond_rate_warned = False
        self._suppress_cond_trace = False

        # Persistent watch state across symbol reloads and layout JSON save/load
        self.watched_vars = set()            # Checked variable / expression names read on hit & step
        self._custom_watch_exprs = []        # Ordered user-added expressions (struct.field, arr[i], 0x...)
        self._var_fmt_overrides = {}         # {var_name: explicit_fmt}
        self._selected_var_key = None        # Currently highlighted row in right-pane listbox
        self._syncing_row_bar = False

        # Virtualized listbox backing arrays (0 CTk widgets per symbol!)
        self.selector_buttons = {}           # Metadata map {key: {"addr": addr}}
        self._selector_visible_keys = []     # Keys currently rendered in self.selector_listbox
        self._selector_key_to_idx = {}       # Fast O(1) index lookup {key: listbox_idx}
        self._selector_styled_indices = set()
        self.var_rows = {}                   # Metadata map {var_name: {...}}
        self._var_visible_keys = []          # Keys currently rendered in self.var_listbox

        # 1. Top Control Row
        self.top_frame = ctk.CTkFrame(self, fg_color="transparent")
        self.top_frame.pack(fill="x", padx=10, pady=(6, 2))
        self.build_specific_controls(self.top_frame)

        # 1b. Optional Condition Row (shared by Break on Func, Line, and Var)
        cond_frame = ctk.CTkFrame(self, fg_color="transparent")
        cond_frame.pack(fill="x", padx=12, pady=(0, 3))

        self.cond_chk = ctk.CTkCheckBox(
            cond_frame,
            text="If:",
            variable=self.cond_enabled,
            width=46,
            checkbox_width=16,
            checkbox_height=16,
            font=("Consolas", 11, "bold"),
            text_color="#80CBC4",
            command=self._on_cond_toggled,
        )
        self.cond_chk.pack(side="left", padx=(0, 4))

        self.cond_entry = ctk.CTkEntry(
            cond_frame,
            textvariable=self.cond_expr,
            width=335,
            height=24,
            font=("Consolas", 11),
            placeholder_text="Condition: e.g. r_gain > 50000 && mode == 2  |  $a0 == 1  |  $hits >= 5",
        )
        self.cond_entry.pack(side="left", padx=(0, 3))
        self.cond_entry.bind("<KeyRelease>", self._on_cond_key_release)
        self.cond_entry.bind("<FocusOut>", lambda _e: self._validate_condition_ui())

        self.btn_clear_cond = ctk.CTkButton(
            cond_frame,
            text="✕",
            width=22,
            height=22,
            font=("Consolas", 10, "bold"),
            fg_color="#37474F",
            hover_color="#546E7A",
            command=self._clear_condition,
        )
        self.btn_clear_cond.pack(side="left", padx=(0, 8))

        self.cond_status_lbl = ctk.CTkLabel(
            cond_frame,
            text="(Unconditional — stops on every hit)",
            font=("Consolas", 10),
            text_color="#78909C",
            anchor="w",
        )
        self.cond_status_lbl.pack(side="left", fill="x", expand=True)

        cond_tip = (
            "Optional Conditional Breakpoint (software-evaluated over JTAG on trigger hit):\n"
            "• Operators: == != < <= > >= && || ! & | ^ << >> + - * / % (and/or/not)\n"
            "• Variables: DWARF/.map globals, struct.field, arr[idx], ptr->field, *ptr, &sym\n"
            "  (Evaluated while CPU is halted — standard non-volatile RAM globals work as-is at Func entries & Var hits;\n"
            "   on a mid-loop -O2 Line BP where a value lives in a register, you can also check $a0..$s11 directly)\n"
            "• Raw Memory & Casts: *0x20002084, mem8/16/32/64(addr), int8..64(x), float32/64(x), abs(x)\n"
            "• CPU Registers & Pass Count: $a0..$a7, $t0..$t6, $s0..$s11, $sp, $ra, $pc, $hits\n"
            "• Real-Time Note: Each false hit briefly halts the CPU (~15–40 ms over USB JTAG) and auto-resumes.\n"
            "  Great for moderate-rate paths (<25 hits/s); avoid arming conditions inside multi-kHz tight loops/ISRs."
        )
        self._tip_if_avail(self.cond_chk, cond_tip)
        self._tip_if_avail(self.cond_entry, cond_tip)
        self._tip_if_avail(self.cond_status_lbl, cond_tip)
        self._tip_if_avail(self.btn_clear_cond, "Clear condition and return to unconditional hardware breakpoint")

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
            text="Arm trigger to catch execution — check ☑ only the variables you want read on break/step.",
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

        # --- LEFT PANE: VIRTUALIZED TARGET SELECTOR ---
        left_pane = ctk.CTkFrame(split_frame, fg_color="#181818", corner_radius=6)
        left_pane.grid(row=0, column=0, sticky="nsew", padx=(0, 5))

        left_hdr = ctk.CTkFrame(left_pane, fg_color="transparent")
        left_hdr.pack(fill="x", padx=6, pady=(4, 3))
        self.selector_title_lbl = ctk.CTkLabel(
            left_hdr, text=self.selector_title, font=("Consolas", 11, "bold"), text_color="#4DD0E1"
        )
        self.selector_title_lbl.pack(side="left", padx=2)

        sel_filter_entry = ctk.CTkEntry(
            left_hdr, textvariable=self.selector_filter_var, width=105, height=24, placeholder_text="Search list..."
        )
        sel_filter_entry.pack(side="right", padx=2)
        sel_filter_entry.bind("<KeyRelease>", lambda _e: self.apply_selector_filter())

        left_list_wrap = tk.Frame(left_pane, bg="#181E24", bd=0, highlightthickness=1, highlightbackground="#263238")
        left_list_wrap.pack(fill="both", expand=True, padx=6, pady=(0, 6))

        self.selector_listbox = tk.Listbox(
            left_list_wrap,
            bg="#181E24",
            fg="#E0E6ED",
            selectbackground="#22384E",
            selectforeground="#FFFFFF",
            font=("Consolas", 10),
            activestyle="none",
            borderwidth=0,
            highlightthickness=0,
            exportselection=False,
            height=8,
        )
        sel_sb = ctk.CTkScrollbar(left_list_wrap, orientation="vertical", width=12, command=self.selector_listbox.yview)
        self.selector_listbox.configure(yscrollcommand=sel_sb.set)
        self.selector_listbox.pack(side="left", fill="both", expand=True, padx=(4, 0), pady=2)
        sel_sb.pack(side="right", fill="y", padx=2, pady=2)
        self.selector_listbox.bind("<ButtonRelease-1>", self._on_selector_listbox_click)
        self.selector_listbox.bind("<Return>", self._on_selector_listbox_click)

        # --- RIGHT PANE: SELECTIVE WATCHLIST & WHOLE-CONTEXT SNAPSHOT ---
        right_pane = ctk.CTkFrame(split_frame, fg_color="#181818", corner_radius=6)
        right_pane.grid(row=0, column=1, sticky="nsew", padx=(5, 0))

        # Right Header Row 1: Watch counter badge | View [All | Watched] | Filter | Fmt All
        right_hdr = ctk.CTkFrame(right_pane, fg_color="transparent")
        right_hdr.pack(fill="x", padx=6, pady=(4, 2))

        self.watch_count_lbl = ctk.CTkLabel(
            right_hdr,
            text="Watch: 0 / 0",
            font=("Consolas", 11, "bold"),
            text_color="#4DD0E1",
        )
        self.watch_count_lbl.pack(side="left", padx=(2, 6))
        self._tip_if_avail(
            self.watch_count_lbl,
            "Only checked (☑) variables are read automatically on Breakpoint Hit & Step.\n"
            "Keep this list small for instant (<30 ms) stepping, or use '☑ All Globals' / '⚡ Read All' for full context.",
        )

        self.view_seg = ctk.CTkSegmentedButton(
            right_hdr,
            values=["All", "Watched"],
            variable=self.watch_view_mode,
            width=112,
            height=23,
            font=("Consolas", 10, "bold"),
            command=lambda _v: self.apply_filter(),
        )
        self.view_seg.pack(side="left", padx=(0, 6))
        self._tip_if_avail(self.view_seg, "Switch between browsing All loaded globals vs. only your ☑ Watched list")

        filter_entry = ctk.CTkEntry(
            right_hdr, textvariable=self.filter_var, width=110, height=24, placeholder_text="Filter var..."
        )
        filter_entry.pack(side="left", padx=2, fill="x", expand=True)
        filter_entry.bind("<KeyRelease>", lambda _e: self.apply_filter())

        self.global_fmt_combo = ctk.CTkComboBox(
            right_hdr,
            variable=self.global_fmt,
            values=self.FORMATS,
            width=80,
            height=24,
            font=("Consolas", 10),
            command=self.apply_global_format,
        )
        self.global_fmt_combo.pack(side="right", padx=(2, 2))
        ctk.CTkLabel(right_hdr, text="Fmt:", font=("Consolas", 10), text_color="#B0BEC5").pack(side="right", padx=1)

        # Right Header Row 2: + Add Watch/Expr | + Tiles | ☑ All Globals / Filtered | ☐ Clear | ⚡ Read All Once
        right_tools = ctk.CTkFrame(right_pane, fg_color="transparent")
        right_tools.pack(fill="x", padx=6, pady=(0, 3))

        self.add_watch_entry = ctk.CTkEntry(
            right_tools,
            textvariable=self.add_watch_var,
            width=150,
            height=24,
            font=("Consolas", 10),
            placeholder_text="+ var / struct.field / arr[i]",
        )
        self.add_watch_entry.pack(side="left", padx=(2, 4), fill="x", expand=True)
        self._tip_if_avail(
            self.add_watch_entry,
            "Type or autocomplete any variable, struct.field, arr[idx], or 0x hex address and press Enter to watch ☑",
        )

        self.btn_add_tiles = ctk.CTkButton(
            right_tools,
            text="+ Tiles",
            width=56,
            height=23,
            font=("Consolas", 10, "bold"),
            fg_color="#0277BD",
            hover_color="#01579B",
            command=self.add_workspace_tile_vars,
        )
        self.btn_add_tiles.pack(side="left", padx=2)
        self._tip_if_avail(
            self.btn_add_tiles,
            "Check ☑ all variables currently monitored/tuned in your active Read Var, Alive Light, Slider, & Enum tiles",
        )

        self.btn_select_all_vars = ctk.CTkButton(
            right_tools,
            text="☑ All Globals",
            width=92,
            height=23,
            font=("Consolas", 10, "bold"),
            fg_color="#37474F",
            hover_color="#263238",
            command=self.select_all_or_filtered_vars,
        )
        self.btn_select_all_vars.pack(side="left", padx=2)
        self._tip_if_avail(
            self.btn_select_all_vars,
            "Check ☑ all scalar RAM globals (or all variables matching your active Filter) using coalesced block reads.\n"
            "Note: Covers global/static RAM symbols in .elf/.map (skips raw struct/array aggregate blobs unless checked manually).",
        )

        self.btn_clear_vars = ctk.CTkButton(
            right_tools,
            text="☐ Clear",
            width=56,
            height=23,
            font=("Consolas", 10),
            fg_color="#424242",
            hover_color="#616161",
            command=self.clear_watched_vars,
        )
        self.btn_clear_vars.pack(side="left", padx=2)
        self._tip_if_avail(self.btn_clear_vars, "Uncheck all watched variables for zero-overhead stepping")

        self.btn_read_all_once = ctk.CTkButton(
            right_tools,
            text="⚡ Read All",
            width=78,
            height=23,
            font=("Consolas", 10, "bold"),
            fg_color="#6A1B9A",
            hover_color="#4A148C",
            state="disabled",
            command=self.read_whole_context_once,
        )
        self.btn_read_all_once.pack(side="right", padx=2)
        self._tip_if_avail(
            self.btn_read_all_once,
            "One-shot coalesced snapshot of ALL scalar RAM globals while halted,\n"
            "without adding them permanently to your per-step ☑ Watchlist.",
        )

        # Virtualized Dark Listbox for Variables Snapshot
        right_list_wrap = tk.Frame(right_pane, bg="#181E24", bd=0, highlightthickness=1, highlightbackground="#263238")
        right_list_wrap.pack(fill="both", expand=True, padx=6, pady=(0, 3))

        self.var_listbox = tk.Listbox(
            right_list_wrap,
            bg="#181E24",
            fg="#78909C",
            selectbackground="#22384E",
            selectforeground="#FFFFFF",
            font=("Consolas", 10),
            activestyle="none",
            borderwidth=0,
            highlightthickness=0,
            exportselection=False,
            height=7,
        )
        var_sb = ctk.CTkScrollbar(right_list_wrap, orientation="vertical", width=12, command=self.var_listbox.yview)
        self.var_listbox.configure(yscrollcommand=var_sb.set)
        self.var_listbox.pack(side="left", fill="both", expand=True, padx=(4, 0), pady=2)
        var_sb.pack(side="right", fill="y", padx=2, pady=2)

        self.var_listbox.bind("<ButtonRelease-1>", self._on_var_listbox_click)
        self.var_listbox.bind("<Double-Button-1>", self._on_var_listbox_double_click)
        self.var_listbox.bind("<space>", self._on_var_listbox_space)

        # Bottom Single-Row Inspector Bar (1 shared format dropdown instead of 500 per-row ComboBoxes!)
        row_bar = ctk.CTkFrame(right_pane, fg_color="#13181D", corner_radius=4, height=26)
        row_bar.pack(fill="x", padx=6, pady=(0, 5))

        self.row_watch_chk_var = ctk.BooleanVar(value=False)
        self.row_watch_chk = ctk.CTkCheckBox(
            row_bar,
            text="Watch",
            variable=self.row_watch_chk_var,
            width=62,
            checkbox_width=16,
            checkbox_height=16,
            font=("Consolas", 10),
            state="disabled",
            command=self._on_row_bar_watch_toggled,
        )
        self.row_watch_chk.pack(side="left", padx=(6, 4), pady=2)

        self.row_sel_lbl = ctk.CTkLabel(
            row_bar,
            text="Click any row to toggle ☑ or set row format",
            font=("Consolas", 10),
            text_color="#78909C",
            anchor="w",
        )
        self.row_sel_lbl.pack(side="left", padx=4, fill="x", expand=True)

        self.btn_remove_custom = ctk.CTkButton(
            row_bar,
            text="✕",
            width=22,
            height=20,
            font=("Consolas", 10, "bold"),
            fg_color="#424242",
            hover_color="#C62828",
            state="disabled",
            command=self._remove_selected_custom_watch,
        )
        self.btn_remove_custom.pack(side="right", padx=(2, 4), pady=2)
        self._tip_if_avail(self.btn_remove_custom, "Remove custom expression from watchlist")

        self.row_fmt_var = ctk.StringVar(value="Auto")
        self.row_fmt_combo = ctk.CTkComboBox(
            row_bar,
            variable=self.row_fmt_var,
            values=self.FORMATS,
            width=82,
            height=20,
            font=("Consolas", 10),
            state="disabled",
            command=self._on_row_bar_fmt_changed,
        )
        self.row_fmt_combo.pack(side="right", padx=2, pady=2)
        ctk.CTkLabel(row_bar, text="Row:", font=("Consolas", 10), text_color="#90A4AE").pack(side="right", padx=1)

        # Autocomplete on '+ var / struct.field / arr[i]' quick-add entry (halted inspection — no volatile nag)
        self.add_watch_ctrl = SymbolAutocomplete(
            entry=self.add_watch_entry,
            textvariable=self.add_watch_var,
            app=self.app,
            owner_widget=None,
            mode="var_static",
            allow_raw_hex=True,
            allow_aggregate_base=False,
            allow_empty_when=lambda: True,
            access_role="halted_watch",
            on_commit=self._on_add_watch_committed,
        )

        self.populate_selector_rows()
        self.populate_var_rows()
        self.setup_symbol_autocomplete()
        self._validate_condition_ui()

    def _tip_if_avail(self, widget, text: str):
        if not hasattr(self.app, "_tip"):
            return
        if isinstance(widget, ctk.CTkSegmentedButton):
            for btn in getattr(widget, "_buttons_dict", {}).values():
                try:
                    self.app._tip(btn, text)
                except Exception:
                    pass
            return
        try:
            self.app._tip(widget, text)
        except Exception:
            pass

    def _hide_symbol_popups(self):
        super()._hide_symbol_popups()
        if self.add_watch_ctrl is not None:
            try:
                self.add_watch_ctrl.hide_popup()
            except Exception:
                pass

    def _get_min_content_size(self):
        return (830, 405)

    def build_specific_controls(self, parent):
        pass

    def setup_symbol_autocomplete(self):
        pass

    def _set_target_inputs_locked(self, locked: bool):
        st = "disabled" if locked else "normal"
        if hasattr(self, "target_entry") and self.target_entry.winfo_exists():
            if locked and self.sym_ctrl is not None:
                self.sym_ctrl.hide_popup()
            self.target_entry.configure(state=st)
        if hasattr(self, "cond_chk") and self.cond_chk.winfo_exists():
            self.cond_chk.configure(state=st)
        if hasattr(self, "cond_entry") and self.cond_entry.winfo_exists():
            self.cond_entry.configure(state=st)
        if hasattr(self, "btn_clear_cond") and self.btn_clear_cond.winfo_exists():
            self.btn_clear_cond.configure(state=st)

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
        valid = self.is_target_valid() and self.is_condition_valid()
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
            n_w = sum(1 for vn in self.watched_vars if vn in self.var_rows)
            if self._armed_cond is not None:
                sk = self._cond_skipped_hits
                badge_s = f" ● ARMED (IF) — SKIPPED: {sk} " if sk > 0 else " ● ARMED (CONDITIONAL) "
                self.exec_badge.configure(text=badge_s, fg_color="#6D4C00", text_color="#FFD740")
                default_note = (
                    f"If ({self._clip(self._armed_cond.expr, 42)}) — {n_w} var(s) queued on match."
                )
            else:
                self.exec_badge.configure(text=" ● ARMED — WAITING ", fg_color="#6D4C00", text_color="#FFD740")
                default_note = f"Monitoring hardware trigger ({desc}) — {n_w} var(s) queued for snapshot."
            self.exec_confirm_lbl.configure(
                text=note or default_note,
                text_color="#FFD740",
            )
        else:
            valid = self.is_target_valid() and self.is_condition_valid()
            self.configure(border_color=self._base_border_color if valid else "#FF5252")
            self.exec_badge.configure(text=" DISARMED ", fg_color="#2E343B", text_color="#B0BEC5")
            self.exec_confirm_lbl.configure(
                text=note
                or "Arm trigger to catch execution — check ☑ only the variables you want read on break/step.",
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

    # --- VIRTUALIZED LEFT PANE TARGET SELECTOR ---
    def populate_selector_rows(self):
        self.selector_buttons.clear()
        items_dict = self.get_selector_dict() or {}
        for key in sorted(items_dict.keys()):
            self.selector_buttons[key] = {"addr": items_dict[key]}
        self.apply_selector_filter()

    def apply_selector_filter(self):
        if not hasattr(self, "selector_listbox") or not self.selector_listbox.winfo_exists():
            return
        self.selector_listbox.delete(0, "end")
        self._selector_visible_keys.clear()
        self._selector_key_to_idx.clear()
        self._selector_styled_indices.clear()

        if not self.selector_buttons:
            self.selector_listbox.insert("end", "  (Load .elf / .map / .lst above)")
            self.selector_listbox.itemconfig(0, fg="#78909C")
            return

        query = self.selector_filter_var.get().strip().lower()
        lines = []
        for key, info in self.selector_buttons.items():
            addr = info["addr"]
            if not query or query in key.lower() or query in addr.lower():
                self._selector_key_to_idx[key] = len(self._selector_visible_keys)
                self._selector_visible_keys.append(key)
                lines.append(f"  {key:<25} {addr}")

        if lines:
            self.selector_listbox.insert("end", *lines)
        self._refresh_selector_highlights()

    def _refresh_selector_highlights(self):
        if not hasattr(self, "selector_listbox") or not self.selector_listbox.winfo_exists():
            return
        if not self._selector_visible_keys:
            return
        current_sel = self.get_current_target_key()
        stop_key = self._active_stop_sel_key if self.is_halted_here else ""

        new_special = {}
        if current_sel and current_sel in self._selector_key_to_idx:
            new_special[self._selector_key_to_idx[current_sel]] = "sel"
        if stop_key and stop_key in self._selector_key_to_idx:
            new_special[self._selector_key_to_idx[stop_key]] = "stop"

        # O(1) differential update: only touch previously highlighted or newly highlighted indices!
        dirty_indices = self._selector_styled_indices | set(new_special.keys())
        n_vis = len(self._selector_visible_keys)
        for idx in sorted(dirty_indices):
            if not (0 <= idx < n_vis):
                continue
            k = self._selector_visible_keys[idx]
            addr = self.selector_buttons[k]["addr"]
            role = new_special.get(idx)
            if role == "stop":
                txt = f"▶ {k:<25} {addr}"
                bg, fg = "#8E1B1B", "#FFFFFF"
            elif role == "sel":
                prefix = "● " if self.is_armed else "▸ "
                txt = f"{prefix}{k:<25} {addr}"
                bg, fg = "#0277BD", "#FFFFFF"
            else:
                txt = f"  {k:<25} {addr}"
                bg, fg = "#181E24", "#E0E6ED"
            try:
                self.selector_listbox.delete(idx)
                self.selector_listbox.insert(idx, txt)
                self.selector_listbox.itemconfig(
                    idx,
                    bg=bg,
                    fg=fg,
                    selectbackground="#22384E" if role is None else bg,
                    selectforeground="#FFFFFF",
                )
            except tk.TclError:
                pass
        self._selector_styled_indices = set(new_special.keys())

    def _scroll_selector_to_key(self, key: str):
        if key not in self._selector_visible_keys:
            if key in self.selector_buttons and self.selector_filter_var.get().strip():
                self.selector_filter_var.set("")
                self.apply_selector_filter()
        if key in self._selector_visible_keys:
            idx = self._selector_visible_keys.index(key)
            try:
                self.selector_listbox.see(idx)
            except tk.TclError:
                pass

    def _on_selector_listbox_click(self, event=None):
        if self.is_armed or self.is_halted_here or getattr(self.app, "session_detached", False):
            return
        if not self._selector_visible_keys:
            return
        if event is not None and hasattr(event, "y") and event.type == tk.EventType.ButtonRelease:
            idx = self.selector_listbox.nearest(event.y)
        else:
            sel = self.selector_listbox.curselection()
            idx = sel[0] if sel else -1
        if 0 <= idx < len(self._selector_visible_keys):
            key = self._selector_visible_keys[idx]
            addr = self.selector_buttons[key]["addr"]
            self._handle_selector_click(key, addr)

    def _handle_selector_click(self, key, addr):
        if self.is_armed or self.is_halted_here or getattr(self.app, "session_detached", False):
            return
        self.on_selector_item_clicked(key, addr)
        self._refresh_selector_highlights()

    def on_symbol_files_updated(self):
        self.populate_selector_rows()
        self.populate_var_rows()
        super().on_symbol_files_updated()
        if self.add_watch_ctrl is not None:
            try:
                self.add_watch_ctrl.revalidate()
            except Exception:
                pass
        self._validate_condition_ui()
        self._sync_arm_and_border_state()

        # Re-annotate active stop banner immediately if .lst or .map was loaded while already halted
        if self.is_halted_here and not getattr(self.app, "session_detached", False):
            def _reannotate():
                ctx = None
                with self.app.jtag_lock:
                    try:
                        with self._open_ocd_session(timeout=6.0) as ocd:
                            ctx = inspect_halted_execution_context(
                                ocd,
                                func_symbols=self.app.func_symbols,
                                addr_to_line=getattr(self.app, "lst_addr_to_line", None),
                            )
                    except Exception:
                        pass
                if ctx:
                    self.app.after(
                        0,
                        lambda: self._render_execution_context(
                            ctx,
                            badge_text="● STOPPED AT BREAKPOINT",
                            confirm_text="Updated stopped location & next-step preview with loaded symbol files.",
                            is_step=False,
                        ),
                    )

            threading.Thread(target=_reannotate, daemon=True).start()

    def destroy(self):
        self._cancel_halt_poll_timer()
        self._cancel_flash_timer()
        if self.add_watch_ctrl is not None and hasattr(self.add_watch_ctrl, "cleanup"):
            try:
                self.add_watch_ctrl.cleanup()
            except Exception:
                pass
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
        return {
            "widget_type": "bp_func",
            "func_name": self.func_name.get(),
            **self._get_watchlist_state(),
        }

    def set_state(self, state):
        self._apply_watchlist_state(state)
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
        return {
            "widget_type": "bp_line",
            "line_spec": self.line_spec.get(),
            **self._get_watchlist_state(),
        }

    def set_state(self, state):
        self._apply_watchlist_state(state)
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

    def _auto_watch_target_var(self, expr: str, info: dict):
        """Automatically checks ☑ the watched target variable in the right-hand snapshot watchlist."""
        clean = (expr or "").strip()
        if not clean:
            return
        if clean in self.var_rows:
            if self.var_rows[clean].get("kind") != "aggregate":
                self.set_var_watched(clean, True, read_if_halted=False)
                self._selected_var_key = clean
                self._sync_selected_row_bar()
        elif info and info.get("static_addr") and not info.get("array_len"):
            if clean not in self._custom_watch_exprs:
                self._custom_watch_exprs.append(clean)
            self.watched_vars.add(clean)
            self._selected_var_key = clean
            self.populate_var_rows()

    def _on_target_committed(self, expr: str, info, _trigger: str):
        self._auto_pick_wp_len(info)
        self._auto_watch_target_var(expr, info)
        if expr in self.selector_buttons:
            self._scroll_selector_to_key(expr)

    def get_selector_dict(self):
        return self.app.var_symbols if self.app.var_symbols else self.app.symbol_table

    def get_current_target_key(self):
        return self.var_target.get().strip()

    def on_selector_item_clicked(self, key, addr):
        self.var_target.set(key)
        plan = self.sym_ctrl.last_plan if self.sym_ctrl else None
        if plan:
            self._auto_pick_wp_len(plan)
        self._auto_watch_target_var(key, plan)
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
            **self._get_watchlist_state(),
        }

    def set_state(self, state):
        self.wp_mode.set(state.get("wp_mode", "w"))
        self.wp_len.set(state.get("wp_len", "4"))
        self._apply_watchlist_state(state)
        self.var_target.set(state.get("var_target", ""))
        if self.sym_ctrl is not None:
            self.sym_ctrl.revalidate()
