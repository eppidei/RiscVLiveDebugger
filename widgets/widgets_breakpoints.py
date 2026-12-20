# widgets_breakpoints.py
import re
import struct
import threading
import time
import tkinter as tk
from collections import deque
import customtkinter as ctk

from gui.gui_autocomplete import SymbolAutocomplete
from core.bp_condition import (
    ConditionCompileError,
    ConditionEvalError,
    compile_bp_condition,
)
from core.ocd_backend import (
    OpenOCDSession,
    get_active_ocd_bp_addrs,
    get_effective_target_hart,
    get_last_lst_meta,
    inspect_halted_execution_context,
    parse_ocd_dump_words,
    parse_ocd_scalar_word,
    perform_riscv_step,
    read_riscv_pc,
)
from core.elf_expr_planner import get_dwarf_type_size, unwrap_dwarf_type
from core.ocd_logger import debug_logger
from core.symbol_safety import validate_symbol_input
from widgets.widgets_base import BaseWidget

debug_logger.register_module("widgets_breakpoints", __file__)

_MMIO_SEC_HINTS = ("mmio", "periph", "iomem", "fabric", "fpga", "plic", "clint")


class _LightweightStrVar:
    """Zero-Tk-overhead string holder preserving .get()/.set() compatibility for 1000+ variable entries."""

    __slots__ = ("_val", "_on_set")

    def __init__(self, value: str = "Auto", on_set=None):
        self._val = str(value)
        self._on_set = on_set

    def get(self) -> str:
        return self._val

    def set(self, value: str):
        self._val = str(value)
        if self._on_set is not None:
            self._on_set(self._val)


class _LightweightValProxy:
    """Zero-Tk-overhead label proxy exposing .cget('text') over pure-data variable entries."""

    __slots__ = ("_info",)

    def __init__(self, info: dict):
        self._info = info

    def cget(self, key: str):
        if key == "text":
            return self._info.get("formatted", "---")
        if key == "text_color":
            return "#FFD740" if self._info.get("changed") else "#00E676"
        return ""


class BaseBreakpointWidget(BaseWidget):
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

        # Autocomplete on '+ var / struct.field / arr[i]' quick-add entry (isolated from tile border)
        self.add_watch_ctrl = SymbolAutocomplete(
            entry=self.add_watch_entry,
            textvariable=self.add_watch_var,
            app=self.app,
            owner_widget=None,
            mode="var_static",
            allow_raw_hex=True,
            allow_aggregate_base=False,
            allow_empty_when=lambda: True,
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
                text=note or "Arm trigger to catch execution — check ☑ only the variables you want read on break/step.",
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

    # =====================================================================
    # LIGHTWEIGHT WATCHLIST CATALOG & SAFE COALESCED RAM READER
    # =====================================================================
    def _build_ram_section_ranges(self) -> list:
        """Returns [(start_int, end_int, sec_name), ...] for safe non-MMIO RAM data sections."""
        elf_info = getattr(self.app, "elf_info", None) or {}
        secs = elf_info.get("data_sections") or elf_info.get("sections") or []
        ranges = []
        for s in secs:
            sname = (s.get("name") or "").lower()
            sflags = int(s.get("flags", 0x3) or 0)
            saddr = int(s.get("addr", 0) or 0)
            ssz = int(s.get("size", 0) or 0)
            if ssz <= 0 or (sflags & 0x4):  # Skip empty or executable .text sections
                continue
            if any(k in sname for k in _MMIO_SEC_HINTS):
                continue
            ranges.append((saddr, saddr + ssz, sname))
        return ranges

    @staticmethod
    def _span_in_single_ram_section(start_addr: int, end_addr: int, ram_ranges: list) -> bool:
        for lo, hi, _ in ram_ranges:
            if lo <= start_addr and end_addr <= hi:
                return True
        return False

    def _effective_row_fmt(self, info: dict) -> str:
        raw_fmt = info["fmt_var"].get()
        if raw_fmt == "Auto":
            return info.get("auto_fmt", "Hex")
        return raw_fmt

    def _effective_read_bits_for_row(self, info: dict) -> int:
        eff_fmt = self._effective_row_fmt(info)
        base_bits = info.get("bits", 32)
        if eff_fmt in ("uint64", "int64", "double") or base_bits == 64:
            return 64
        if base_bits in (8, 16):
            return base_bits
        return 32

    def _eligible_bulk_var_names(self, names=None) -> list:
        """Filters candidate names down to safe RAM scalar globals (skipping struct/array blobs & MMIO)."""
        ram_ranges = self._build_ram_section_ranges()
        cand_list = list(self.var_rows.keys()) if names is None else list(names)
        out = []
        for vn in cand_list:
            info = self.var_rows.get(vn)
            if not info:
                continue
            if info.get("kind") == "aggregate" and not info.get("is_custom"):
                continue
            a_int = info.get("addr_int")
            if a_int is None:
                continue
            # If ELF data_sections are present, restrict bulk 'All Globals' to known RAM sections
            if ram_ranges and not info.get("is_custom"):
                eb = max(1, self._effective_read_bits_for_row(info) // 8)
                if not self._span_in_single_ram_section(a_int, a_int + eb, ram_ranges):
                    continue
            out.append(vn)
        return out

    def _read_watched_vars_locked(self, ocd) -> dict:
        """Reads ONLY user-checked (☑) watched variables using safe contiguous block coalescing."""
        watched_now = [vn for vn in self.var_rows.keys() if vn in self.watched_vars]
        if not watched_now:
            return {}
        return self._read_vars_coalesced_locked(ocd, watched_now)

    def _read_all_vars_locked(self, ocd, target_names=None) -> dict:
        """Reads the specified variable names (or all eligible scalar globals when None) via coalesced bursts."""
        names = self._eligible_bulk_var_names() if target_names is None else list(target_names)
        if not names:
            return {}
        return self._read_vars_coalesced_locked(ocd, names)

    def _read_vars_coalesced_locked(self, ocd, var_names: list) -> dict:
        """
        Coalesces nearby 4-byte-aligned 32/64-bit reads into bounded 'mdw <base> <count>' bursts:
          - Always merges back-to-back / overlapping variables (gap == 0 -> zero unrequested bus bytes).
          - Bridges small gaps (<= 32B) ONLY when both variables lie inside the same ELF RAM data section.
          - Reads 8-bit ('mdb') and 16-bit ('mdh') scalars accurately without alignment skips.
        """
        results = {}
        word_items = []   # [(addr_int, byte_len, eff_bits, var_name)]
        sub_items = []    # [(addr_int, eff_bits, var_name)]
        ram_ranges = self._build_ram_section_ranges()

        for vn in var_names:
            info = self.var_rows.get(vn)
            if not info:
                continue
            a_int = info.get("addr_int")
            if a_int is None:
                continue
            eff_bits = self._effective_read_bits_for_row(info)
            if eff_bits in (32, 64):
                if (a_int % 4) != 0:
                    continue
                word_items.append((a_int, 8 if eff_bits == 64 else 4, eff_bits, vn))
            elif eff_bits == 16:
                if (a_int % 2) != 0:
                    continue
                sub_items.append((a_int, 16, vn))
            else:
                sub_items.append((a_int, 8, vn))

        # 1. Coalesce 4B-aligned 32/64-bit reads
        word_items.sort(key=lambda it: (it[0], -it[1]))
        spans = []
        for item in word_items:
            a_int, b_len, _, _ = item
            item_end = a_int + b_len
            if not spans:
                spans.append([a_int, item_end, [item]])
                continue
            sp_start, sp_end, sp_members = spans[-1]
            new_end = max(sp_end, item_end)
            new_words = (new_end - sp_start) // 4
            gap = a_int - sp_end
            can_merge = new_words <= self.MAX_COALESCE_WORDS and (
                gap <= 0
                or (
                    gap <= self.MAX_COALESCE_GAP_BYTES
                    and self._span_in_single_ram_section(sp_start, new_end, ram_ranges)
                )
            )
            if can_merge:
                spans[-1][1] = new_end
                sp_members.append(item)
            else:
                spans.append([a_int, item_end, [item]])

        for sp_start, sp_end, sp_members in spans:
            word_cnt = (sp_end - sp_start) // 4
            cmd = f"mdw 0x{sp_start:08X}" if word_cnt == 1 else f"mdw 0x{sp_start:08X} {word_cnt}"
            resp = ocd.send(cmd)
            if word_cnt == 1:
                w0 = parse_ocd_scalar_word(resp, bits=32)
                words = [w0] if w0 is not None else []
            else:
                words = parse_ocd_dump_words(resp, bits=32)

            if len(words) >= word_cnt:
                for a_int, _b_len, eff_bits, vn in sp_members:
                    w_off = (a_int - sp_start) // 4
                    if eff_bits == 64:
                        val = (words[w_off] & 0xFFFFFFFF) | ((words[w_off + 1] & 0xFFFFFFFF) << 32)
                    else:
                        val = words[w_off] & 0xFFFFFFFF
                    self.var_rows[vn]["read_bits"] = eff_bits
                    results[vn] = val
            else:
                # Fallback if target/mock returned partial burst
                for a_int, _b_len, eff_bits, vn in sp_members:
                    single_cmd = f"mdw 0x{a_int:08X} 2" if eff_bits == 64 else f"mdw 0x{a_int:08X}"
                    val = parse_ocd_scalar_word(ocd.send(single_cmd), bits=eff_bits)
                    if val is not None:
                        self.var_rows[vn]["read_bits"] = eff_bits
                        results[vn] = val

        # 2. Deduplicated 8-bit / 16-bit scalar reads
        sub_cache = {}
        for a_int, eff_bits, vn in sub_items:
            ck = (a_int, eff_bits)
            if ck not in sub_cache:
                op = "mdh" if eff_bits == 16 else "mdb"
                sub_cache[ck] = parse_ocd_scalar_word(ocd.send(f"{op} 0x{a_int:08X}"), bits=eff_bits)
            val = sub_cache[ck]
            if val is not None:
                self.var_rows[vn]["read_bits"] = eff_bits
                results[vn] = val

        return results

    def _apply_var_snapshot_ui(self, results: dict, highlight_changes: bool = True) -> int:
        changed_count = 0
        # Clear stale change flags on rows not updated in this snapshot
        for vn, info in self.var_rows.items():
            if vn not in results:
                info["changed"] = False

        for var_name, raw_val in results.items():
            info = self.var_rows.get(var_name)
            if not info:
                continue
            prev_raw = info["raw"]
            changed = highlight_changes and (prev_raw is not None) and (prev_raw != raw_val)
            if changed:
                changed_count += 1
            info["raw"] = raw_val
            info["changed"] = changed
            self._recompute_row_formatted_text(var_name)

        self._render_var_listbox()
        self._sync_selected_row_bar()
        return changed_count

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
                        with OpenOCDSession(timeout=6.0) as ocd:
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

    # =====================================================================
    # PURE-DATA CATALOG BUILDER & VIRTUALIZED LISTBOX RENDERER
    # =====================================================================
    def _classify_dwarf_symbol(self, var_name: str, addr: str, var_types: dict, dwarf_types: dict) -> dict:
        try:
            addr_int = int(addr, 16)
        except ValueError:
            addr_int = None

        t_ref = var_types.get(var_name)
        t_unw, _ = unwrap_dwarf_type(dwarf_types, t_ref) if (t_ref is not None and dwarf_types) else (None, None)

        if t_unw:
            kind_dw = t_unw.get("kind")
            sz = get_dwarf_type_size(dwarf_types, t_ref)
            if kind_dw == "base":
                bits = sz * 8 if sz in (1, 2, 4, 8) else 32
                if t_unw.get("is_float"):
                    auto_fmt = "double" if sz == 8 else ("float" if sz == 4 else "Hex")
                elif sz in (1, 2, 4, 8):
                    auto_fmt = f"{'int' if t_unw.get('signed') else 'uint'}{bits}"
                else:
                    auto_fmt = "Hex"
                return {"kind": "scalar", "bits": bits, "auto_fmt": auto_fmt, "type_tag": auto_fmt, "addr_int": addr_int}

            if kind_dw in ("pointer", "union"):
                bits = sz * 8 if sz in (1, 2, 4, 8) else 32
                tag = f"ptr{bits}" if kind_dw == "pointer" else f"union {sz}B"
                return {"kind": "scalar", "bits": bits, "auto_fmt": "Hex", "type_tag": tag, "addr_int": addr_int}

            if kind_dw in ("struct", "array"):
                return {
                    "kind": "aggregate",
                    "bits": 32,
                    "auto_fmt": "Hex",
                    "type_tag": f"{kind_dw} {sz}B",
                    "addr_int": addr_int,
                }

        # .map-only fallback (no DWARF type info)
        if addr_int is not None:
            fallback_bits = 32 if (addr_int % 4 == 0) else (16 if (addr_int % 2 == 0) else 8)
        else:
            fallback_bits = 32
        return {"kind": "scalar", "bits": fallback_bits, "auto_fmt": "Hex", "type_tag": "", "addr_int": addr_int}

    def _make_var_row_entry(
        self,
        var_name: str,
        addr: str,
        meta: dict,
        is_custom: bool = False,
        prev_entry: dict = None,
    ) -> dict:
        saved_fmt = self._var_fmt_overrides.get(var_name, self.global_fmt.get())
        if saved_fmt not in self.FORMATS:
            saved_fmt = "Auto"

        def _on_fmt_mutated(new_fmt: str, vn: str = var_name):
            if new_fmt == self.global_fmt.get():
                self._var_fmt_overrides.pop(vn, None)
            else:
                self._var_fmt_overrides[vn] = new_fmt

        fmt_holder = _LightweightStrVar(saved_fmt, on_set=_on_fmt_mutated)
        bits = meta["bits"]
        same_layout = bool(
            prev_entry
            and prev_entry.get("addr") == addr
            and prev_entry.get("bits") == bits
        )
        entry = {
            "addr": addr,
            "addr_int": meta["addr_int"],
            "bits": bits,
            "read_bits": prev_entry["read_bits"] if same_layout else bits,
            "raw": prev_entry["raw"] if same_layout else None,
            "changed": False,
            "kind": meta["kind"],
            "auto_fmt": meta["auto_fmt"],
            "type_tag": meta["type_tag"],
            "is_custom": is_custom,
            "fmt_var": fmt_holder,
            "formatted": "---",
        }
        entry["val_lbl"] = _LightweightValProxy(entry)
        return entry

    def populate_var_rows(self):
        old_rows = dict(self.var_rows)
        self.var_rows.clear()

        source_vars = self.app.var_symbols if self.app.var_symbols else self.app.symbol_table
        elf_info = getattr(self.app, "elf_info", None) or {}
        var_types = elf_info.get("var_types") or {}
        dwarf_types = elf_info.get("types") or {}

        # 1. Re-populate user custom expressions first (struct.field, arr[i], 0x hex)
        valid_customs = []
        for c_expr in self._custom_watch_exprs:
            if source_vars and c_expr in source_vars:
                continue
            ok, _reason, info = validate_symbol_input(
                c_expr,
                self.app,
                mode="var_static",
                allow_raw_hex=True,
                allow_aggregate_base=False,
            )
            if ok and info and info.get("static_addr"):
                valid_customs.append(c_expr)
                eb_s = info.get("suggested_elem_bits")
                c_bits = int(eb_s) if eb_s in ("8", "16", "32", "64") else 32
                sug_t = info.get("suggested_type")
                c_auto = sug_t if sug_t in self.FORMATS else "Hex"
                try:
                    a_int = int(info["static_addr"], 16)
                except ValueError:
                    a_int = None
                meta = {
                    "kind": "scalar",
                    "bits": c_bits,
                    "auto_fmt": c_auto,
                    "type_tag": c_auto if c_auto != "Hex" else f"{c_bits}b",
                    "addr_int": a_int,
                }
                self.var_rows[c_expr] = self._make_var_row_entry(
                    c_expr, info["static_addr"], meta, is_custom=True, prev_entry=old_rows.get(c_expr)
                )
                self._recompute_row_formatted_text(c_expr)
        self._custom_watch_exprs = valid_customs

        # 2. Populate top-level .elf / .map symbols with zero Tk widget allocations
        if source_vars:
            for var_name in sorted(source_vars.keys()):
                if var_name in self.var_rows:
                    continue
                addr = source_vars[var_name]
                meta = self._classify_dwarf_symbol(var_name, addr, var_types, dwarf_types)
                self.var_rows[var_name] = self._make_var_row_entry(
                    var_name, addr, meta, is_custom=False, prev_entry=old_rows.get(var_name)
                )
                self._recompute_row_formatted_text(var_name)

        if hasattr(self, "btn_read_all_once") and self.btn_read_all_once.winfo_exists():
            can_snap = self.is_halted_here and bool(self.var_rows) and not getattr(self.app, "session_detached", False)
            self.btn_read_all_once.configure(state="normal" if can_snap else "disabled")

        self.apply_filter()

    def _recompute_row_formatted_text(self, var_name: str):
        info = self.var_rows.get(var_name)
        if not info:
            return
        if info["raw"] is None:
            info["formatted"] = f"[{info['type_tag']}]" if info.get("kind") == "aggregate" and info.get("type_tag") else "---"
            return
        eff_fmt = self._effective_row_fmt(info)
        eff_bits = max(info.get("bits", 32), info.get("read_bits", 32))
        info["formatted"] = self.format_raw_value(info["raw"], eff_fmt, bits=eff_bits)

    def _format_listbox_var_line(self, var_name: str, info: dict) -> str:
        chk = "☑" if var_name in self.watched_vars else "☐"
        delta_ch = "Δ" if info.get("changed") else " "
        nm_disp = self._clip(var_name, 22)
        addr_disp = info["addr"]
        val_disp = self._clip(info.get("formatted", "---"), 21)
        eff_fmt = self._effective_row_fmt(info)
        tag = info["type_tag"] if (info.get("kind") == "aggregate" and info["raw"] is None) else eff_fmt
        return f" {chk} {nm_disp:<22} {addr_disp:<10} {delta_ch}{val_disp:<21} [{tag}]"

    def _update_watch_header_badges(self):
        total_n = len(self.var_rows)
        watched_n = sum(1 for vn in self.watched_vars if vn in self.var_rows)
        if hasattr(self, "watch_count_lbl") and self.watch_count_lbl.winfo_exists():
            if total_n == 0:
                self.watch_count_lbl.configure(text="Watch: 0 / 0", text_color="#78909C")
            elif watched_n == 0:
                self.watch_count_lbl.configure(text=f"Watch: 0 / {total_n} (Fast)", text_color="#4DD0E1")
            elif watched_n > 64:
                self.watch_count_lbl.configure(text=f"Watch: {watched_n} / {total_n}", text_color="#FFD740")
            else:
                self.watch_count_lbl.configure(text=f"Watch: {watched_n} / {total_n}", text_color="#69F0AE")

        if hasattr(self, "btn_select_all_vars") and self.btn_select_all_vars.winfo_exists():
            q = self.filter_var.get().strip().lower()
            if q:
                match_cnt = len(self._get_filter_matching_keys(ignore_view_tab=True))
                self.btn_select_all_vars.configure(text=f"☑ Filter ({match_cnt})")
            else:
                self.btn_select_all_vars.configure(text="☑ All Globals")

    def _get_filter_matching_keys(self, ignore_view_tab: bool = False) -> list:
        query = self.filter_var.get().strip().lower()
        only_watched_tab = (not ignore_view_tab) and (self.watch_view_mode.get() == "Watched")
        matched = []
        # Show custom expressions first, then globals in sorted order
        for var_name, info in self.var_rows.items():
            if only_watched_tab and var_name not in self.watched_vars:
                continue
            if query:
                hay = f"{var_name} {info['addr']} {info.get('type_tag', '')}".lower()
                if query not in hay:
                    continue
            matched.append(var_name)
        return matched

    def apply_filter(self):
        self._render_var_listbox()
        self._update_watch_header_badges()
        self._sync_selected_row_bar()

    def _render_var_listbox(self):
        if not hasattr(self, "var_listbox") or not self.var_listbox.winfo_exists():
            return
        prev_yview = self.var_listbox.yview()
        self.var_listbox.delete(0, "end")
        self._var_visible_keys.clear()

        if not self.var_rows:
            self.var_listbox.insert("end", "  Load .elf or .map (or + add 0x hex) to watch variables.")
            self.var_listbox.itemconfig(0, fg="#78909C")
            self._update_watch_header_badges()
            return

        keys = self._get_filter_matching_keys(ignore_view_tab=False)
        if not keys:
            if self.watch_view_mode.get() == "Watched":
                msg = "  (0 variables checked — switch to 'All', click '+ Tiles', or '+ add expr')"
            else:
                msg = "  (No variables match current filter)"
            self.var_listbox.insert("end", msg)
            self.var_listbox.itemconfig(0, fg="#78909C")
            self._update_watch_header_badges()
            return

        sel_idx_to_restore = None
        lines = []
        special_styles = []  # Only itemconfig rows differing from default (#78909C on #181E24)
        for idx, vn in enumerate(keys):
            info = self.var_rows[vn]
            self._var_visible_keys.append(vn)
            lines.append(self._format_listbox_var_line(vn, info))
            is_w = vn in self.watched_vars
            if info.get("changed"):
                special_styles.append((idx, "#FFD740", "#2B230E"))
            elif is_w:
                special_styles.append((idx, "#00E676" if info["raw"] is not None else "#80CBC4", "#181E24"))
            elif info["raw"] is not None:
                special_styles.append((idx, "#B0BEC5", "#181E24"))
            elif info.get("kind") == "aggregate":
                special_styles.append((idx, "#546E7A", "#181E24"))
            if vn == self._selected_var_key:
                sel_idx_to_restore = idx

        self.var_listbox.insert("end", *lines)
        for idx, fg, bg in special_styles:
            try:
                self.var_listbox.itemconfig(idx, fg=fg, bg=bg)
            except tk.TclError:
                pass

        if sel_idx_to_restore is not None:
            self.var_listbox.selection_set(sel_idx_to_restore)
            self.var_listbox.activate(sel_idx_to_restore)
        if prev_yview and prev_yview[0] > 0.0:
            try:
                self.var_listbox.yview_moveto(prev_yview[0])
            except tk.TclError:
                pass
        self._update_watch_header_badges()

    def _refresh_single_listbox_item(self, var_name: str):
        if var_name not in self._var_visible_keys or not self.var_listbox.winfo_exists():
            self._render_var_listbox()
            return
        idx = self._var_visible_keys.index(var_name)
        info = self.var_rows[var_name]
        was_sel = idx in self.var_listbox.curselection()
        line_s = self._format_listbox_var_line(var_name, info)
        is_w = var_name in self.watched_vars
        if info.get("changed"):
            fg, bg = "#FFD740", "#2B230E"
        elif is_w:
            fg, bg = ("#00E676" if info["raw"] is not None else "#80CBC4"), "#181E24"
        elif info["raw"] is not None:
            fg, bg = "#B0BEC5", "#181E24"
        elif info.get("kind") == "aggregate":
            fg, bg = "#546E7A", "#181E24"
        else:
            fg, bg = "#78909C", "#181E24"
        try:
            self.var_listbox.delete(idx)
            self.var_listbox.insert(idx, line_s)
            self.var_listbox.itemconfig(idx, fg=fg, bg=bg)
            if was_sel:
                self.var_listbox.selection_set(idx)
        except tk.TclError:
            pass
        self._update_watch_header_badges()

    # --- LISTBOX & BOTTOM ROW INSPECTOR INTERACTIONS ---
    def _on_var_listbox_click(self, event):
        if not self._var_visible_keys:
            return
        idx = self.var_listbox.nearest(event.y)
        if not (0 <= idx < len(self._var_visible_keys)):
            return
        vn = self._var_visible_keys[idx]
        self._selected_var_key = vn
        # Clicking in left checkbox gutter (x <= 32 px) toggles ☑ / ☐ directly
        if getattr(event, "x", 999) <= 32:
            self._toggle_watch_var(vn)
        else:
            self._sync_selected_row_bar()

    def _on_var_listbox_double_click(self, event):
        if not self._var_visible_keys:
            return
        idx = self.var_listbox.nearest(event.y)
        if 0 <= idx < len(self._var_visible_keys):
            vn = self._var_visible_keys[idx]
            self._selected_var_key = vn
            self._toggle_watch_var(vn)

    def _on_var_listbox_space(self, _event=None):
        if not self._var_visible_keys:
            return
        sel = self.var_listbox.curselection()
        idx = sel[0] if sel else -1
        if 0 <= idx < len(self._var_visible_keys):
            vn = self._var_visible_keys[idx]
            self._selected_var_key = vn
            self._toggle_watch_var(vn)
            return "break"
        return None

    def _sync_selected_row_bar(self):
        if not hasattr(self, "row_sel_lbl") or not self.row_sel_lbl.winfo_exists():
            return
        vn = self._selected_var_key
        info = self.var_rows.get(vn) if vn else None
        self._syncing_row_bar = True
        try:
            if not info:
                self.row_watch_chk_var.set(False)
                self.row_watch_chk.configure(state="disabled")
                self.row_fmt_combo.configure(state="disabled")
                self.btn_remove_custom.configure(state="disabled")
                self.row_sel_lbl.configure(
                    text="Click ☑ gutter (or double-click / Space) to watch; select row for format",
                    text_color="#78909C",
                )
                return

            self.row_watch_chk.configure(state="normal")
            self.row_watch_chk_var.set(vn in self.watched_vars)
            self.row_fmt_combo.configure(state="normal")
            self.row_fmt_var.set(info["fmt_var"].get())
            self.btn_remove_custom.configure(state="normal" if info.get("is_custom") else "disabled")
            tag_s = f" ({info['type_tag']})" if info.get("type_tag") else ""
            self.row_sel_lbl.configure(
                text=f"{self._clip(vn, 26)} @ {info['addr']}{tag_s}",
                text_color="#E0E6ED",
            )
        finally:
            self._syncing_row_bar = False

    def _on_row_bar_watch_toggled(self):
        if self._syncing_row_bar or not self._selected_var_key:
            return
        self.set_var_watched(self._selected_var_key, bool(self.row_watch_chk_var.get()))

    def _on_row_bar_fmt_changed(self, fmt_choice: str):
        if self._syncing_row_bar or not self._selected_var_key:
            return
        vn = self._selected_var_key
        info = self.var_rows.get(vn)
        if not info:
            return
        info["fmt_var"].set(fmt_choice)
        if not self.is_armed and not self.is_halted_here:
            self._validate_condition_ui()
        self.update_single_row_display(vn)

    def _remove_selected_custom_watch(self):
        vn = self._selected_var_key
        info = self.var_rows.get(vn) if vn else None
        if not info or not info.get("is_custom"):
            return
        self.watched_vars.discard(vn)
        self._var_fmt_overrides.pop(vn, None)
        if vn in self._custom_watch_exprs:
            self._custom_watch_exprs.remove(vn)
        self.var_rows.pop(vn, None)
        self._selected_var_key = None
        self.apply_filter()

    def _toggle_watch_var(self, var_name: str):
        self.set_var_watched(var_name, var_name not in self.watched_vars)

    def set_var_watched(self, var_name: str, watched: bool, read_if_halted: bool = True):
        if watched:
            self.watched_vars.add(var_name)
        else:
            self.watched_vars.discard(var_name)

        if self.watch_view_mode.get() == "Watched":
            self._render_var_listbox()
        else:
            self._refresh_single_listbox_item(var_name)
        self._sync_selected_row_bar()

        if (
            watched
            and read_if_halted
            and var_name in self.var_rows
            and self.is_halted_here
            and not getattr(self.app, "session_detached", False)
        ):
            self._read_specific_vars_while_halted([var_name], highlight_changes=False)

    # --- BULK WATCH SELECTION & CUSTOM EXPRESSION ACTIONS ---
    def _on_add_watch_committed(self, expr: str, info: dict, _trigger: str):
        clean = (expr or "").strip()
        if not clean:
            return
        if clean not in self.var_rows:
            if not info or not info.get("static_addr"):
                return
            if clean not in self._custom_watch_exprs:
                self._custom_watch_exprs.append(clean)
            self.populate_var_rows()

        self.watched_vars.add(clean)
        self._selected_var_key = clean
        self.add_watch_var.set("")
        if self.add_watch_ctrl is not None:
            self.add_watch_ctrl.hide_popup()
        self.apply_filter()

        if clean in self._var_visible_keys:
            try:
                idx = self._var_visible_keys.index(clean)
                self.var_listbox.selection_clear(0, "end")
                self.var_listbox.selection_set(idx)
                self.var_listbox.see(idx)
            except tk.TclError:
                pass

        if self.is_halted_here and not getattr(self.app, "session_detached", False):
            self._read_specific_vars_while_halted([clean], highlight_changes=False)

    def add_workspace_tile_vars(self):
        """Imports all static variables/expressions currently active on other dashboard tiles into ☑ Watchlist."""
        added = []
        for w in self.app.scrollable_frame.winfo_children():
            if w is self or isinstance(w, BaseBreakpointWidget) or not w.winfo_exists():
                continue
            cand = None
            if hasattr(w, "var_name"):
                cand = w.var_name.get().strip()
            if not cand:
                continue
            if cand in self.var_rows:
                if cand not in self.watched_vars:
                    self.watched_vars.add(cand)
                    added.append(cand)
                continue
            ok, _reason, info = validate_symbol_input(
                cand,
                self.app,
                mode="var_static",
                allow_raw_hex=True,
                allow_aggregate_base=False,
            )
            if ok and info and info.get("static_addr"):
                if cand not in self._custom_watch_exprs:
                    self._custom_watch_exprs.append(cand)
                self.watched_vars.add(cand)
                added.append(cand)

        if added:
            self.populate_var_rows()
            self.app.log_msg(f"Breakpoint Watchlist: Added {len(added)} variable(s) from active workspace tiles.")
            if self.is_halted_here and not getattr(self.app, "session_detached", False):
                self._read_specific_vars_while_halted(added, highlight_changes=False)
        else:
            self.app.log_msg("Breakpoint Watchlist: No new static variables found on active workspace tiles.")

    def select_all_or_filtered_vars(self):
        """Selects all matching filtered variables (if filter active) or all eligible RAM scalar globals."""
        q = self.filter_var.get().strip()
        if q:
            candidates = self._eligible_bulk_var_names(self._get_filter_matching_keys(ignore_view_tab=True))
        else:
            candidates = self._eligible_bulk_var_names()

        if not candidates:
            self.app.log_msg("Breakpoint Watchlist: No eligible scalar RAM variables to select.")
            return

        newly_checked = [vn for vn in candidates if vn not in self.watched_vars]
        self.watched_vars.update(candidates)
        self.apply_filter()

        scope_lbl = f"filtered '{q}'" if q else "all scalar RAM globals"
        self.app.log_msg(f"Breakpoint Watchlist: Selected {len(candidates)} variable(s) ({scope_lbl}).")

        if newly_checked and self.is_halted_here and not getattr(self.app, "session_detached", False):
            self._read_specific_vars_while_halted(newly_checked, highlight_changes=False)

    def clear_watched_vars(self):
        self.watched_vars.clear()
        self.apply_filter()

    def read_whole_context_once(self):
        """One-shot coalesced read of all eligible scalar globals while halted without altering ☑ Watchlist."""
        if not self.is_halted_here or getattr(self.app, "session_detached", False):
            return
        all_eligible = self._eligible_bulk_var_names()
        if not all_eligible:
            return
        self._read_specific_vars_while_halted(all_eligible, highlight_changes=True, log_label="Whole-context snapshot")

    def _read_specific_vars_while_halted(
        self,
        var_names: list,
        highlight_changes: bool = False,
        log_label: str = None,
    ):
        if not var_names:
            return

        def _task():
            res = {}
            with self.app.jtag_lock:
                if not self.is_halted_here or getattr(self.app, "session_detached", False):
                    return
                try:
                    with OpenOCDSession(timeout=10.0) as ocd:
                        res = self._read_vars_coalesced_locked(ocd, var_names)
                except Exception as e:
                    try:
                        self.after(0, lambda err=str(e): self.app.log_msg(f"Halted Watch Read ERROR: {err}"))
                    except Exception:
                        pass
                    return

            def _apply():
                if not self.winfo_exists():
                    return
                for vn, raw_v in res.items():
                    info = self.var_rows.get(vn)
                    if not info:
                        continue
                    prev = info["raw"]
                    info["changed"] = bool(highlight_changes and prev is not None and prev != raw_v)
                    info["raw"] = raw_v
                    self._recompute_row_formatted_text(vn)
                self._render_var_listbox()
                self._sync_selected_row_bar()
                if log_label:
                    self.app.log_msg(f"{log_label}: Read {len(res)} scalar RAM variable(s) via coalesced bursts.")

            try:
                self.after(0, _apply)
            except Exception:
                pass

        threading.Thread(target=_task, daemon=True).start()

    # --- FORMATTERS & ON-DEMAND 64-BIT UPGRADE ---
    def apply_global_format(self, fmt_choice):
        self._var_fmt_overrides.clear()
        need_64_upgrade = []
        for var_name, info in self.var_rows.items():
            info["fmt_var"].set(fmt_choice)
            eff_fmt = self._effective_row_fmt(info)
            if (
                eff_fmt in ("uint64", "int64", "double")
                and info.get("read_bits", 32) < 64
                and info["raw"] is not None
                and self.is_halted_here
                and not getattr(self.app, "session_detached", False)
            ):
                need_64_upgrade.append(var_name)
            else:
                self._recompute_row_formatted_text(var_name)
        self._render_var_listbox()
        self._sync_selected_row_bar()
        if not self.is_armed and not self.is_halted_here:
            self._validate_condition_ui()
        if need_64_upgrade:
            self._upgrade_halted_rows_to_64(need_64_upgrade)

    def _upgrade_halted_rows_to_64(self, var_names: list):
        """On-demand 64-bit re-read when a .map-only row (initially 32-bit) is switched to uint64/int64/double while halted."""
        self._read_specific_vars_while_halted(var_names, highlight_changes=False)

    @staticmethod
    def format_raw_value(raw_uval, fmt, bits: int = 32):
        if raw_uval is None:
            return "---"
        raw_u64 = int(raw_uval) & 0xFFFFFFFFFFFFFFFF
        raw_u32 = raw_u64 & 0xFFFFFFFF
        if fmt == "Hex":
            if bits == 64:
                return f"0x{raw_u64:016X}"
            if bits == 16:
                return f"0x{(raw_u32 & 0xFFFF):04X}"
            if bits == 8:
                return f"0x{(raw_u32 & 0xFF):02X}"
            return f"0x{raw_u32:08X}"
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
            w = bits if bits in (8, 16, 32, 64) else 32
            masked = raw_u64 & ((1 << w) - 1)
            return f"0b{masked:0{w}b}"
        return f"0x{raw_u64:016X}" if bits == 64 else f"0x{raw_u32:08X}"

    def update_single_row_display(self, var_name, allow_halted_upgrade: bool = True):
        info = self.var_rows.get(var_name)
        if not info:
            return
        eff_fmt = self._effective_row_fmt(info)
        if (
            allow_halted_upgrade
            and eff_fmt in ("uint64", "int64", "double")
            and info.get("read_bits", 32) < 64
            and info["raw"] is not None
            and self.is_halted_here
            and not getattr(self.app, "session_detached", False)
        ):
            self._upgrade_halted_rows_to_64([var_name])
            return
        self._recompute_row_formatted_text(var_name)
        self._refresh_single_listbox_item(var_name)
        if var_name == self._selected_var_key:
            self._sync_selected_row_bar()

    # --- SHARED WATCHLIST LAYOUT STATE HELPERS ---
    def _get_watchlist_state(self) -> dict:
        return {
            "global_fmt": self.global_fmt.get(),
            "watch_view_mode": self.watch_view_mode.get(),
            "watched_vars": sorted(self.watched_vars),
            "custom_watch_exprs": list(self._custom_watch_exprs),
            "var_formats": dict(self._var_fmt_overrides),
            "cond_enabled": bool(self.cond_enabled.get()),
            "cond_expr": self.cond_expr.get(),
        }

    def _apply_watchlist_state(self, state: dict):
        fmt = state.get("global_fmt", "Auto")
        if fmt not in self.FORMATS:
            fmt = "Auto"
        self.global_fmt.set(fmt)

        vmode = state.get("watch_view_mode", "All")
        self.watch_view_mode.set(vmode if vmode in ("All", "Watched") else "All")

        self.watched_vars = set(state.get("watched_vars") or [])
        self._custom_watch_exprs = list(state.get("custom_watch_exprs") or [])
        raw_fmts = state.get("var_formats") or {}
        self._var_fmt_overrides = {
            str(k): str(v) for k, v in raw_fmts.items() if str(v) in self.FORMATS
        }
        self._suppress_cond_trace = True
        try:
            saved_cexpr = str(state.get("cond_expr") or "")
            self.cond_expr.set(saved_cexpr)
            self.cond_enabled.set(bool(state.get("cond_enabled", False) and saved_cexpr.strip()))
        finally:
            self._suppress_cond_trace = False
        self.populate_selector_rows()
        self.populate_var_rows()
        self._validate_condition_ui()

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
                        with OpenOCDSession(timeout=12.0) as ocd:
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
                    with OpenOCDSession(timeout=8.0) as ocd:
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
                        with OpenOCDSession(timeout=sess_to) as ocd:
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
                        self.app.log_msg(f"[Conditional Breakpoint] Kept target HALTED due to evaluation error: {cond_eval_err}")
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
            with self.app.jtag_lock:
                try:
                    with OpenOCDSession(timeout=8.0) as ocd:
                        hart_lbl = get_effective_target_hart()
                        ctx = inspect_halted_execution_context(
                            ocd,
                            func_symbols=self.app.func_symbols,
                            addr_to_line=getattr(self.app, "lst_addr_to_line", None),
                        )
                        results = self._read_watched_vars_locked(ocd)
                except Exception as e:
                    self.after(0, lambda err=str(e): self.app.log_msg(f"Snapshot Read ERROR: {err}"))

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

            self.after(0, _apply_ui)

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
                    with OpenOCDSession(timeout=15.0) as ocd:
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

            self.after(0, _apply_step_ui)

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
                    with OpenOCDSession(timeout=10.0) as ocd:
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
