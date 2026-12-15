# gui_autocomplete.py
import re
import tkinter as tk
import customtkinter as ctk

from elf_dwarf import (
    _ExprParser,
    _tokenize_c_expr,
    dwarf_type_to_widget_type,
    find_struct_member,
    plan_c_expression,
    unwrap_dwarf_type,
)
from ocd_logger import debug_logger

debug_logger.register_module("gui_autocomplete", __file__)

_RAW_HEX_RE = re.compile(r"^0[xX]([0-9a-fA-F]{1,16})$")
_BARE_NUMBER_OR_HEX_RE = re.compile(r"^[0-9][0-9a-fA-F]*$|^[0-9a-fA-F]{8,}$")
_MEMBER_ACCESS_SPLIT_RE = re.compile(r"^(.*?)(\.|->)([a-zA-Z_]\w*)?$")
_OPEN_INDEX_RE = re.compile(r"^([a-zA-Z_][\w.\->\[\]]*)\[(\d*)$")

_ACTIVE_POPUP_CTRL = None


def _get_allowed_var_tables(app):
    """Returns (allowed_vars, func_only_syms) excluding .text functions from RAM variable lookup."""
    func_syms = getattr(app, "func_symbols", None) or {}
    var_syms = getattr(app, "var_symbols", None) or {}
    sym_tbl = getattr(app, "symbol_table", None) or {}

    if var_syms:
        allowed_vars = dict(var_syms)
        for k, v in sym_tbl.items():
            if k not in func_syms and k not in allowed_vars:
                allowed_vars[k] = v
    else:
        allowed_vars = {k: v for k, v in sym_tbl.items() if k not in func_syms}

    func_only = {k: v for k, v in func_syms.items() if k not in allowed_vars}
    return allowed_vars, func_only


def _describe_dwarf_type(types: dict, type_ref, depth: int = 0) -> str:
    if depth > 8 or not types or type_ref is None:
        return ""
    t, disp = unwrap_dwarf_type(types, type_ref)
    if not t:
        return ""
    kind = t["kind"]
    if kind == "base":
        if t.get("is_float"):
            sz = t.get("byte_size", 4)
            return "float" if sz == 4 else ("double" if sz == 8 else f"float{sz * 8}")
        sz = t.get("byte_size", 4)
        if sz in (1, 2, 4, 8):
            return f"{'int' if t.get('signed') else 'uint'}{sz * 8}"
        return disp or "int"
    if kind == "pointer":
        target_str = _describe_dwarf_type(types, t.get("target"), depth + 1) or "void"
        return f"{target_str}*"
    if kind == "array":
        elem_str = _describe_dwarf_type(types, t.get("target"), depth + 1) or "word"
        dims_str = "".join(f"[{d if isinstance(d, int) else ''}]" for d in t.get("dims", []))
        return f"{elem_str}{dims_str}"
    if kind in ("struct", "union"):
        if disp and disp not in ("struct", "union"):
            return f"{kind} {disp}" if disp == t.get("name") else disp
        return f"{kind} {t.get('name') or 'anon'}"
    return disp or kind


def _iter_struct_members(types: dict, struct_type: dict, depth: int = 0):
    """Yields (member_name, byte_offset, member_type_ref, bit_size), flattening anonymous structs/unions."""
    if not struct_type or depth > 6:
        return
    seen = set()
    for m_name, m_off, m_tref, m_bits in struct_type.get("members", []):
        if m_name:
            if m_name not in seen:
                seen.add(m_name)
                yield m_name, m_off, m_tref, m_bits
        elif m_tref is not None:
            sub_t, _ = unwrap_dwarf_type(types, m_tref)
            if sub_t and sub_t["kind"] in ("struct", "union"):
                for sub_name, sub_off, sub_tref, sub_bits in _iter_struct_members(types, sub_t, depth + 1):
                    if sub_name not in seen:
                        seen.add(sub_name)
                        yield sub_name, m_off + sub_off, sub_tref, sub_bits


def _has_unprefixed_lvalue_int(node) -> bool:
    """Rejects bare decimal numbers used as base memory addresses (requires 0x prefix)."""
    if not node:
        return False
    kind = node[0]
    if kind == "int":
        raw_tok = node[2] if len(node) > 2 else ""
        return not raw_tok.lower().startswith("0x")
    if kind in ("deref", "index", "member"):
        return _has_unprefixed_lvalue_int(node[1])
    if kind == "binop":
        return _has_unprefixed_lvalue_int(node[2])
    return False


def _resolve_ast_dwarf_type(node, types: dict, var_types: dict):
    """Walks a parsed C expression AST and returns (type_ref_or_None, unwrapped_type_dict_or_None)."""
    if not node or not types or not var_types:
        return None, None

    kind = node[0]
    if kind == "ident":
        t_ref = var_types.get(node[1])
        t_unw, _ = unwrap_dwarf_type(types, t_ref)
        return t_ref, t_unw

    if kind == "int":
        return None, None

    if kind == "deref":
        sub = node[1]
        if sub[0] == "binop":
            return _resolve_ast_dwarf_type(sub, types, var_types)
        _, t_unw = _resolve_ast_dwarf_type(sub, types, var_types)
        if not t_unw:
            return None, None
        if t_unw["kind"] == "pointer":
            t_ref = t_unw.get("target")
            uw, _ = unwrap_dwarf_type(types, t_ref)
            return t_ref, uw
        if t_unw["kind"] == "array":
            rem = t_unw.get("dims", [])[1:]
            if rem:
                return None, {"kind": "array", "target": t_unw.get("target"), "dims": rem}
            t_ref = t_unw.get("target")
            uw, _ = unwrap_dwarf_type(types, t_ref)
            return t_ref, uw
        return None, None

    if kind == "binop":
        _, _, lhs, _ = node
        _, t_unw = _resolve_ast_dwarf_type(lhs, types, var_types)
        if t_unw and t_unw["kind"] in ("pointer", "array"):
            t_ref = t_unw.get("target")
            uw, _ = unwrap_dwarf_type(types, t_ref)
            return t_ref, uw
        return None, None

    if kind == "index":
        _, sub, _ = node
        _, t_unw = _resolve_ast_dwarf_type(sub, types, var_types)
        if not t_unw:
            return None, None
        if t_unw["kind"] == "array":
            rem = t_unw.get("dims", [])[1:]
            if rem:
                return None, {"kind": "array", "target": t_unw.get("target"), "dims": rem}
            t_ref = t_unw.get("target")
            uw, _ = unwrap_dwarf_type(types, t_ref)
            return t_ref, uw
        if t_unw["kind"] == "pointer":
            t_ref = t_unw.get("target")
            uw, _ = unwrap_dwarf_type(types, t_ref)
            return t_ref, uw
        return None, None

    if kind == "member":
        _, sub, fld, via_arrow = node
        _, t_unw = _resolve_ast_dwarf_type(sub, types, var_types)
        if not t_unw:
            return None, None
        if via_arrow:
            if t_unw["kind"] != "pointer":
                return None, None
            t_unw, _ = unwrap_dwarf_type(types, t_unw.get("target"))
            if not t_unw:
                return None, None
        elif t_unw["kind"] == "pointer":
            return None, None
        if t_unw["kind"] not in ("struct", "union"):
            return None, None
        hit = find_struct_member(types, t_unw, fld)
        if not hit:
            return None, None
        m_tref = hit[1]
        uw, _ = unwrap_dwarf_type(types, m_tref)
        return m_tref, uw

    return None, None


def _extract_type_suggestions(types: dict, t_ref, t_unw: dict) -> dict:
    """Computes widget Type/Fmt/Count metadata from a resolved DWARF type."""
    meta = {
        "suggested_type": None,
        "suggested_monitor_type": None,
        "is_float": False,
        "suggested_elem_bits": None,
        "array_len": None,
    }
    if not t_unw:
        return meta

    kind = t_unw["kind"]
    if kind == "array":
        total_elems = 1
        valid_len = True
        for d in t_unw.get("dims", []):
            if isinstance(d, int) and d > 0:
                total_elems *= d
            else:
                valid_len = False
        if valid_len and total_elems > 0:
            meta["array_len"] = total_elems

        # Unwrap leaf element type for block plotters/loaders
        cur_ref = t_unw.get("target")
        cur_uw, _ = unwrap_dwarf_type(types, cur_ref)
        depth = 0
        while cur_uw and cur_uw["kind"] == "array" and depth < 6:
            cur_ref = cur_uw.get("target")
            cur_uw, _ = unwrap_dwarf_type(types, cur_ref)
            depth += 1
        leaf_meta = _extract_type_suggestions(types, cur_ref, cur_uw)
        meta["suggested_type"] = leaf_meta["suggested_type"]
        meta["suggested_monitor_type"] = leaf_meta["suggested_monitor_type"]
        meta["is_float"] = leaf_meta["is_float"]
        meta["suggested_elem_bits"] = leaf_meta["suggested_elem_bits"]
        return meta

    if kind == "base":
        sz = t_unw.get("byte_size", 4)
        if sz in (1, 2, 4):
            meta["suggested_elem_bits"] = str(sz * 8)
        if t_unw.get("is_float") and sz == 4:
            meta["is_float"] = True
            meta["suggested_type"] = "float"
            meta["suggested_monitor_type"] = "uint32"
        elif sz in (1, 2, 4):
            wt = f"{'int' if t_unw.get('signed') else 'uint'}{sz * 8}"
            meta["suggested_type"] = wt
            meta["suggested_monitor_type"] = wt
        return meta

    if kind == "pointer":
        wt = dwarf_type_to_widget_type(types, t_ref) or "uint32"
        meta["suggested_type"] = wt
        meta["suggested_monitor_type"] = wt
        meta["suggested_elem_bits"] = "32"
        return meta

    if kind == "union":
        sz = t_unw.get("byte_size", 0)
        if sz in (1, 2, 4):
            wt = f"uint{sz * 8}"
            meta["suggested_type"] = wt
            meta["suggested_monitor_type"] = wt
            meta["suggested_elem_bits"] = str(sz * 8)

    return meta


def validate_symbol_input(
    expr: str,
    app,
    mode: str = "var_static",
    allow_raw_hex: bool = True,
    allow_aggregate_base: bool = False,
    allow_empty: bool = False,
    elem_bytes: int = 4,
):
    """
    Validates a widget symbol/expression against loaded symbols and raw 0x hex rules.
    mode:
      - 'var_static': Loaded RAM variables & static struct/array offsets + optional raw 0x hex
      - 'var_any':    Same as 'var_static' plus dynamic pointer dereferences (*ptr, ptr->field)
      - 'func':       Loaded C functions (.elf/.map) + optional raw 0x hex
      - 'line':       Loaded C source lines (file.c:line in .elf/.lst) + optional raw 0x hex
    Returns (is_valid: bool, reason: str, info: dict | None).
    """
    raw = (expr or "").strip()
    if not raw:
        if allow_empty:
            return True, "Optional unused slot (empty).", {"expr": "", "is_empty": True}
        return False, "Empty target — select a loaded symbol (press ↓) or enter a 0x hex address.", None

    # 1. Explicit Raw Hex Address (e.g. 0x60000000)
    m_hex = _RAW_HEX_RE.match(raw)
    if m_hex:
        if not allow_raw_hex:
            return False, "Raw hex addresses are disabled for this field.", None
        addr_int = int(m_hex.group(1), 16)
        norm_hex = f"0x{addr_int:08X}"
        return (
            True,
            f"Raw Hex Address: {norm_hex} (direct memory access enabled)",
            {
                "expr": raw,
                "is_raw_hex": True,
                "is_static": True,
                "static_addr": norm_hex,
                "suggested_type": None,
                "suggested_monitor_type": None,
                "is_float": False,
                "suggested_elem_bits": None,
                "array_len": None,
                "type_display": "raw hex",
            },
        )

    if raw.lower() == "0x":
        return False, "Incomplete hex address '0x' — append hex digits (e.g. 0x60000000).", None

    # 2. Function Breakpoint Mode
    if mode == "func":
        func_syms = getattr(app, "func_symbols", None) or {}
        if raw in func_syms:
            addr = func_syms[raw]
            return (
                True,
                f"Resolved Function: {raw} -> {addr}",
                {"expr": raw, "is_raw_hex": False, "is_static": True, "static_addr": addr},
            )
        if not func_syms:
            return False, f"Cannot resolve '{raw}' — load a .elf or .map file first (or enter 0x hex).", None
        return False, f"Function '{raw}' is not in loaded .elf/.map symbols (or enter 0x hex).", None

    # 3. Source Line Breakpoint Mode
    if mode == "line":
        lst_tbl = getattr(app, "lst_table", None) or {}
        addr = lst_tbl.get(raw)
        matched_key = raw
        if not addr and lst_tbl:
            low = raw.lower()
            for k, v in lst_tbl.items():
                if k.lower() == low:
                    addr = v
                    matched_key = k
                    break
        if addr:
            return (
                True,
                f"Resolved Source Line: {matched_key} -> {addr}",
                {"expr": matched_key, "is_raw_hex": False, "is_static": True, "static_addr": addr},
            )
        if not lst_tbl:
            return False, f"Cannot resolve '{raw}' — load a .elf (with -g) or .lst file (or enter 0x hex).", None
        return False, f"Source line '{raw}' not found in loaded .elf/.lst line table (or enter 0x hex).", None

    # 4. Variable Modes ('var_static' & 'var_any')
    allowed_vars, func_only = _get_allowed_var_tables(app)
    elf_info = getattr(app, "elf_info", None) or {}
    types = elf_info.get("types") or {}
    var_types = elf_info.get("var_types") or {}

    if raw in func_only:
        return (
            False,
            f"'{raw}' is a code function in .text ({func_only[raw]}), not a RAM variable "
            "(enter raw 0x hex if intentional).",
            None,
        )

    if raw not in allowed_vars and _BARE_NUMBER_OR_HEX_RE.match(raw):
        return (
            False,
            f"'{raw}' looks like an unprefixed number — add '0x' for raw hex addresses (e.g. 0x{raw}).",
            None,
        )

    try:
        toks = _tokenize_c_expr(raw)
        parser = _ExprParser(toks)
        ast_root = parser.parse_additive()
        if parser.peek() is not None:
            return False, f"Syntax error near '{parser.peek()}' in '{raw}'.", None
    except ValueError as e:
        return False, f"Invalid C expression: {e}", None

    if _has_unprefixed_lvalue_int(ast_root):
        return False, f"Raw memory addresses in '{raw}' must start with '0x'.", None

    plan, err_msg = plan_c_expression(
        raw,
        symbol_table=allowed_vars,
        var_symbols=allowed_vars,
        func_symbols={},
        elem_bytes=max(1, int(elem_bytes)),
        lst_table=getattr(app, "lst_table", None),
        elf_info=elf_info,
    )
    if not plan:
        return False, err_msg or f"'{raw}' is not a loaded RAM variable or valid 0x hex address.", None

    if mode == "var_static" and not plan["is_static"]:
        return (
            False,
            f"'{raw}' dereferences a runtime pointer — dynamic pointer chains are only supported in Read Var.",
            None,
        )

    t_ref, t_unw = _resolve_ast_dwarf_type(ast_root, types, var_types)
    t_disp = _describe_dwarf_type(types, t_ref) if t_ref is not None else (t_unw.get("kind", "") if t_unw else "")

    # Block bare struct/array names in scalar widgets when DWARF confirms an aggregate layout
    if t_unw and not allow_aggregate_base:
        if t_unw["kind"] == "struct":
            return (
                False,
                f"'{raw}' is a {t_disp or 'struct'} — type '{raw}.' to select a scalar member field.",
                None,
            )
        if t_unw["kind"] == "array":
            return (
                False,
                f"'{raw}' is an array ({t_disp or 'array'}) — specify an element index like '{raw}[0]'.",
                None,
            )
        if t_unw["kind"] == "union" and int(t_unw.get("byte_size") or 0) > 8:
            return (
                False,
                f"'{raw}' is a {t_unw.get('byte_size')}B union — type '{raw}.' to select a scalar member.",
                None,
            )

    type_meta = _extract_type_suggestions(types, t_ref, t_unw)
    if not type_meta["suggested_type"] and plan.get("suggested_type"):
        type_meta["suggested_type"] = plan["suggested_type"]
        type_meta["suggested_monitor_type"] = plan["suggested_type"]

    info = dict(plan)
    info.update(type_meta)
    info["is_raw_hex"] = False
    info["type_display"] = t_disp

    type_tag = f" [{t_disp}]" if t_disp else (f" [{info['suggested_type']}]" if info.get("suggested_type") else "")
    if plan["is_static"]:
        reason = f"Resolved: {raw} -> {plan['static_addr']}{type_tag}"
    else:
        reason = f"Dynamic Pointer Expression: {raw} (base 0x{plan['base_addr']:08X}){type_tag}"

    return True, reason, info


class SymbolAutocomplete:
    """
    Attaches a floating dark-mode autocomplete popup and live red-border symbol validator
    to any CustomTkinter CTkEntry inside a dashboard widget.
    """

    MAX_POPUP_ITEMS = 180
    VISIBLE_ROWS = 8

    def __init__(
        self,
        entry: ctk.CTkEntry,
        textvariable: ctk.StringVar,
        app,
        owner_widget=None,
        mode: str = "var_static",
        allow_raw_hex: bool = True,
        allow_aggregate_base: bool = False,
        allow_empty_when=None,
        elem_bytes_getter=None,
        on_validation_changed=None,
        on_commit=None,
    ):
        self.entry = entry
        self.inner_entry = getattr(entry, "_entry", entry)
        self.textvariable = textvariable
        self.app = app
        self.owner_widget = owner_widget
        self.mode = mode
        self.allow_raw_hex = allow_raw_hex
        self.allow_aggregate_base = allow_aggregate_base
        self.allow_empty_when = allow_empty_when
        self.elem_bytes_getter = elem_bytes_getter
        self.on_validation_changed = on_validation_changed
        self.on_commit = on_commit

        self.is_valid = True
        self.validation_reason = ""
        self.last_plan = None

        self._orig_border_color = entry.cget("border_color")
        self._orig_border_width = entry.cget("border_width")
        if owner_widget is not None and not hasattr(owner_widget, "_base_border_color"):
            owner_widget._base_border_color = owner_widget.cget("border_color")

        self._popup_win = None
        self._popup_header = None
        self._listbox = None
        self._candidates = []  # list of dicts: {"insert", "display", "keep_open", "select_index_zero"}
        self._user_navigated = False
        self._suppress_popup_once = False
        self._focus_out_job = None
        self._track_job = None
        self._last_anchor_xy = None
        self._cleaned_up = False

        self._tip_obj = app._tip(entry, "") if hasattr(app, "_tip") else None

        self._trace_id = textvariable.trace_add("write", self._on_var_write)

        self.inner_entry.bind("<KeyRelease>", self._on_key_release, add="+")
        self.inner_entry.bind("<KeyPress-Down>", self._on_key_down, add="+")
        self.inner_entry.bind("<KeyPress-Up>", self._on_key_up, add="+")
        self.inner_entry.bind("<KeyPress-Tab>", self._on_key_tab, add="+")
        self.inner_entry.bind("<KeyPress-Return>", self._on_key_return, add="+")
        self.inner_entry.bind("<KeyPress-Escape>", self._on_key_escape, add="+")
        self.inner_entry.bind("<ButtonRelease-1>", self._on_entry_click, add="+")
        self.inner_entry.bind("<FocusOut>", self._on_focus_out, add="+")

        self._ensure_global_root_bindings()
        self.revalidate()

    def _ensure_global_root_bindings(self):
        if getattr(self.app, "_ac_global_bound", False):
            return
        self.app._ac_global_bound = True

        def _on_global_press(event):
            ctrl = _ACTIVE_POPUP_CTRL
            if ctrl is None or ctrl._popup_win is None:
                return
            w = event.widget
            if w is ctrl.inner_entry or w is ctrl.entry:
                return
            try:
                if str(w).startswith(str(ctrl._popup_win)):
                    return
            except Exception:
                pass
            ctrl.hide_popup()

        self.app.bind_all("<ButtonPress-1>", _on_global_press, add="+")
        self.app.bind("<Unmap>", lambda e: _ACTIVE_POPUP_CTRL and _ACTIVE_POPUP_CTRL.hide_popup(), add="+")

    # --- VALIDATION & VISUAL BORDER LOCKING ---
    def _get_elem_bytes(self) -> int:
        if callable(self.elem_bytes_getter):
            try:
                return max(1, int(self.elem_bytes_getter()))
            except Exception:
                return 4
        if self.owner_widget is not None and hasattr(self.owner_widget, "_get_elem_bytes"):
            try:
                return max(1, int(self.owner_widget._get_elem_bytes()))
            except Exception:
                return 4
        return 4

    def _is_empty_allowed(self) -> bool:
        if callable(self.allow_empty_when):
            try:
                return bool(self.allow_empty_when())
            except Exception:
                return False
        return False

    def revalidate(self):
        if self._cleaned_up or not self.entry.winfo_exists():
            return False

        allow_empty = self._is_empty_allowed()
        ok, reason, info = validate_symbol_input(
            self.textvariable.get(),
            self.app,
            mode=self.mode,
            allow_raw_hex=self.allow_raw_hex,
            allow_aggregate_base=self.allow_aggregate_base,
            allow_empty=allow_empty,
            elem_bytes=self._get_elem_bytes(),
        )
        self.is_valid = ok
        self.validation_reason = reason
        self.last_plan = info

        # 1. Style the entry border
        if not ok:
            self.entry.configure(border_color="#FF5252", border_width=2)
        elif info and info.get("is_empty"):
            self.entry.configure(border_color=self._orig_border_color, border_width=self._orig_border_width)
        elif info and info.get("is_raw_hex"):
            self.entry.configure(border_color="#00ACC1", border_width=2)
        else:
            self.entry.configure(border_color="#2E7D32", border_width=2)

        # 2. Update hover tooltip with resolution details or lock explanation
        if self._tip_obj is not None:
            if ok:
                self._tip_obj.text = f"✔ {reason}\n(Click or press ↓ to browse loaded symbols)"
            else:
                self._tip_obj.text = (
                    f"✖ LOCKED — {reason}\n"
                    "Select a loaded symbol from autocomplete (press ↓) or enter a 0x hex address."
                )

        # 3. Synchronize owner widget outer tile border across all registered controllers
        self._refresh_owner_tile_border()

        # 4. Notify widget so it can lock/unlock JTAG controls
        if callable(self.on_validation_changed):
            self.on_validation_changed(ok, reason, info)

        return ok

    def _refresh_owner_tile_border(self):
        owner = self.owner_widget
        if owner is None or not owner.winfo_exists():
            return
        # Respect active breakpoint halt or detached purple state on breakpoint tiles
        if getattr(owner, "is_halted_here", False) or getattr(self.app, "session_detached", False):
            return

        ctrls = getattr(owner, "_symbol_controllers", None) or [self]
        any_invalid = any(not getattr(c, "is_valid", True) for c in ctrls)
        base_col = getattr(owner, "_base_border_color", "#383838")
        owner.configure(border_color="#FF5252" if any_invalid else base_col)

    def _on_var_write(self, *_args):
        if self._cleaned_up:
            return
        self.revalidate()

    # --- SUGGESTION GENERATION (SYMBOLS, DWARF MEMBERS & ARRAY HINTS) ---
    def _build_candidates(self, show_all_fallback: bool = False):
        raw = self.textvariable.get().strip()

        if self.mode == "func":
            return self._build_dict_candidates(
                raw,
                getattr(self.app, "func_symbols", None) or {},
                header="Functions (.elf / .map)",
                show_all_fallback=show_all_fallback,
            )

        if self.mode == "line":
            return self._build_dict_candidates(
                raw,
                getattr(self.app, "lst_table", None) or {},
                header="Source Lines (.elf DWARF / .lst)",
                show_all_fallback=show_all_fallback,
            )

        allowed_vars, _ = _get_allowed_var_tables(self.app)
        elf_info = getattr(self.app, "elf_info", None) or {}
        types = elf_info.get("types") or {}
        var_types = elf_info.get("var_types") or {}
        allow_ptr = self.mode == "var_any"

        # Context A: Struct / Union / Pointer Member Completion ('base.part' or 'ptr->part')
        m_mem = _MEMBER_ACCESS_SPLIT_RE.match(raw)
        if m_mem and types and var_types:
            base_expr, op_str, fld_query = m_mem.group(1).strip(), m_mem.group(2), (m_mem.group(3) or "")
            member_res = self._build_member_candidates(base_expr, op_str, fld_query, types, var_types, allow_ptr)
            if member_res[1]:
                return member_res

        # Context B: Array Open Bracket Hint ('arr[' or 'arr[0')
        m_idx = _OPEN_INDEX_RE.match(raw)
        if m_idx:
            base_expr, idx_part = m_idx.group(1), m_idx.group(2)
            idx_cands = self._build_array_index_candidates(base_expr, idx_part, allowed_vars, types, var_types)
            if idx_cands[1]:
                return idx_cands

        # Context C: Top-Level RAM Variable Completion
        if not allowed_vars:
            return "No .elf/.map symbols loaded (raw 0x hex allowed)", []

        ql = raw.lower()
        scored = []
        all_items = []

        for sym, addr in allowed_vars.items():
            t_ref = var_types.get(sym)
            t_unw, _ = unwrap_dwarf_type(types, t_ref) if (types and t_ref is not None) else (None, None)
            t_disp = _describe_dwarf_type(types, t_ref) if (types and t_ref is not None) else ""

            cand_entries = self._format_var_candidate_entries(sym, addr, t_unw, t_disp, allow_ptr)
            for entry_item in cand_entries:
                all_items.append((sym.lower(), entry_item))
                if not ql:
                    scored.append((2, sym.lower(), entry_item))
                    continue

                sl = sym.lower()
                al = addr.lower()
                if ql.startswith("0x"):
                    if al.startswith(ql):
                        scored.append((0, sl, entry_item))
                    continue

                if sym == raw:
                    rank = 0
                elif sl == ql:
                    rank = 1
                elif sym.startswith(raw):
                    rank = 2
                elif sl.startswith(ql):
                    rank = 3
                elif f"_{ql}" in sl:
                    rank = 4
                elif ql in sl:
                    rank = 5
                else:
                    continue
                scored.append((rank, sl, entry_item))

        if not scored and show_all_fallback and not ql.startswith("0x"):
            all_items.sort(key=lambda x: x[0])
            cands = [it for _, it in all_items[: self.MAX_POPUP_ITEMS]]
            return f"RAM Variables ({len(allowed_vars)} loaded) — ↑↓ • Tab/Enter", cands

        scored.sort(key=lambda x: (x[0], len(x[1]), x[1]))
        cands = [it for _, _, it in scored[: self.MAX_POPUP_ITEMS]]
        hdr = f"RAM Variables ({len(scored)} match{'es' if len(scored) != 1 else ''}) — ↑↓ • Tab/Enter"
        return hdr, cands

    def _format_var_candidate_entries(self, sym: str, addr: str, t_unw: dict, t_disp: str, allow_ptr: bool):
        tag_type = f"{t_disp} @ {addr}" if t_disp else addr
        if not t_unw:
            return [
                {
                    "insert": sym,
                    "display": f"{sym:<28} [{tag_type}]",
                    "keep_open": False,
                    "select_index_zero": False,
                }
            ]

        kind = t_unw["kind"]
        if kind == "struct" and not self.allow_aggregate_base:
            ins = f"{sym}."
            return [
                {
                    "insert": ins,
                    "display": f"{ins:<28} [{t_disp or 'struct'} ▸ members]",
                    "keep_open": True,
                    "select_index_zero": False,
                }
            ]

        if kind == "array" and not self.allow_aggregate_base:
            dims = t_unw.get("dims", [])
            zeros = "".join("[0]" for _ in range(max(1, len(dims))))
            ins = f"{sym}{zeros}"
            return [
                {
                    "insert": ins,
                    "display": f"{ins:<28} [{tag_type}]",
                    "keep_open": False,
                    "select_index_zero": True,
                }
            ]

        entries = [
            {
                "insert": sym,
                "display": f"{sym:<28} [{tag_type}]",
                "keep_open": False,
                "select_index_zero": False,
            }
        ]
        if kind == "pointer" and allow_ptr:
            types = (getattr(self.app, "elf_info", None) or {}).get("types") or {}
            tgt_uw, _ = unwrap_dwarf_type(types, t_unw.get("target"))
            if tgt_uw and tgt_uw["kind"] in ("struct", "union"):
                ins_arrow = f"{sym}->"
                entries.insert(
                    0,
                    {
                        "insert": ins_arrow,
                        "display": f"{ins_arrow:<28} [{t_disp} ▸ deref fields]",
                        "keep_open": True,
                        "select_index_zero": False,
                    },
                )
        return entries

    def _build_member_candidates(
        self, base_expr: str, op_str: str, fld_query: str, types: dict, var_types: dict, allow_ptr: bool
    ):
        if not base_expr:
            return "", []
        try:
            toks = _tokenize_c_expr(base_expr)
            ast_base = _ExprParser(toks).parse_additive()
        except ValueError:
            return "", []

        t_ref, t_unw = _resolve_ast_dwarf_type(ast_base, types, var_types)
        if not t_unw:
            return "", []

        eff_op = op_str
        st_type = None
        if t_unw["kind"] == "pointer":
            if not allow_ptr:
                return "", []
            eff_op = "->"
            st_type, _ = unwrap_dwarf_type(types, t_unw.get("target"))
        elif op_str == "." and t_unw["kind"] in ("struct", "union"):
            st_type = t_unw

        if not st_type or st_type["kind"] not in ("struct", "union"):
            return "", []

        st_label = _describe_dwarf_type(types, t_ref) or st_type.get("name") or st_type["kind"]
        ql = fld_query.lower()
        cands = []

        for m_name, m_off, m_tref, _ in _iter_struct_members(types, st_type):
            if ql and not m_name.lower().startswith(ql) and ql not in m_name.lower():
                continue
            m_uw, _ = unwrap_dwarf_type(types, m_tref)
            m_disp = _describe_dwarf_type(types, m_tref) or "field"
            full_base = f"{base_expr}{eff_op}{m_name}"

            if m_uw and m_uw["kind"] == "struct" and not self.allow_aggregate_base:
                ins = f"{full_base}."
                disp = f"{ins:<30} [{m_disp} (+0x{m_off:X}) ▸]"
                keep_open = True
                sel_zero = False
            elif m_uw and m_uw["kind"] == "array" and not self.allow_aggregate_base:
                zeros = "".join("[0]" for _ in range(max(1, len(m_uw.get("dims", [])))))
                ins = f"{full_base}{zeros}"
                disp = f"{ins:<30} [{m_disp} (+0x{m_off:X})]"
                keep_open = False
                sel_zero = True
            else:
                ins = full_base
                disp = f"{ins:<30} [{m_disp} (+0x{m_off:X})]"
                keep_open = False
                sel_zero = False

            rank = 0 if m_name.lower().startswith(ql) else 1
            cands.append((rank, m_off, m_name, {"insert": ins, "display": disp, "keep_open": keep_open, "select_index_zero": sel_zero}))

        cands.sort(key=lambda x: (x[0], x[1], x[2]))
        items = [it for _, _, _, it in cands[: self.MAX_POPUP_ITEMS]]
        return f"Members of {st_label} — ↑↓ • Tab/Enter", items

    def _build_array_index_candidates(self, base_expr: str, idx_part: str, allowed_vars: dict, types: dict, var_types: dict):
        try:
            toks = _tokenize_c_expr(base_expr)
            ast_base = _ExprParser(toks).parse_additive()
        except ValueError:
            return "", []

        if ast_base[0] == "ident" and ast_base[1] not in allowed_vars:
            return "", []

        t_ref, t_unw = _resolve_ast_dwarf_type(ast_base, types, var_types) if (types and var_types) else (None, None)
        idx_str = idx_part or "0"
        dim_cap = None
        t_disp = _describe_dwarf_type(types, t_ref) if t_ref is not None else "array"
        if t_unw and t_unw["kind"] == "array":
            dims = t_unw.get("dims", [])
            if dims and isinstance(dims[0], int) and dims[0] > 0:
                dim_cap = dims[0]

        cands = []
        sample_indices = [int(idx_str)] if idx_part.isdigit() else [0]
        if dim_cap and not idx_part:
            sample_indices = list(range(min(dim_cap, 8)))

        for i in sample_indices:
            if dim_cap is not None and i >= dim_cap:
                continue
            ins = f"{base_expr}[{i}]"
            bound_note = f"0..{dim_cap - 1}" if dim_cap else "index"
            cands.append(
                {
                    "insert": ins,
                    "display": f"{ins:<28} [{t_disp} ({bound_note})]",
                    "keep_open": False,
                    "select_index_zero": False,
                }
            )
        return f"Array Indexing ({t_disp}) — ↑↓ • Tab/Enter", cands

    def _build_dict_candidates(self, raw: str, src_dict: dict, header: str, show_all_fallback: bool = False):
        if not src_dict:
            return f"{header} (none loaded — 0x hex allowed)", []
        ql = raw.lower()
        scored = []
        for k, addr in src_dict.items():
            kl = k.lower()
            item = {
                "insert": k,
                "display": f"{k:<30} [{addr}]",
                "keep_open": False,
                "select_index_zero": False,
            }
            if not ql:
                scored.append((2, kl, item))
            elif k == raw:
                scored.append((0, kl, item))
            elif kl == ql:
                scored.append((1, kl, item))
            elif kl.startswith(ql):
                scored.append((2, kl, item))
            elif ql in kl or (ql.startswith("0x") and addr.lower().startswith(ql)):
                scored.append((3, kl, item))

        if not scored and show_all_fallback:
            for k in sorted(src_dict.keys())[: self.MAX_POPUP_ITEMS]:
                scored.append(
                    (
                        4,
                        k.lower(),
                        {
                            "insert": k,
                            "display": f"{k:<30} [{src_dict[k]}]",
                            "keep_open": False,
                            "select_index_zero": False,
                        },
                    )
                )

        scored.sort(key=lambda x: (x[0], x[1]))
        return f"{header} ({len(scored)}) — ↑↓ • Tab/Enter", [it for _, _, it in scored[: self.MAX_POPUP_ITEMS]]

    # --- FLOATING POPUP WINDOW MANAGEMENT ---
    def _ensure_popup_created(self):
        if self._popup_win is not None and self._popup_win.winfo_exists():
            return

        tw = tk.Toplevel(self.app)
        tw.wm_overrideredirect(True)
        tw.wm_attributes("-topmost", True)
        tw.configure(bg="#00ACC1")

        outer = tk.Frame(tw, bg="#141A20", bd=0, highlightthickness=0)
        outer.pack(fill="both", expand=True, padx=1, pady=1)

        hdr = tk.Label(
            outer,
            text="Loaded Symbols",
            bg="#10151A",
            fg="#80DEEA",
            font=("Consolas", 9, "bold"),
            anchor="w",
            padx=8,
            pady=3,
        )
        hdr.pack(fill="x")

        list_frame = tk.Frame(outer, bg="#181E24", bd=0, highlightthickness=0)
        list_frame.pack(fill="both", expand=True)

        lb = tk.Listbox(
            list_frame,
            bg="#181E24",
            fg="#E0E6ED",
            selectbackground="#0277BD",
            selectforeground="#FFFFFF",
            font=("Consolas", 10),
            activestyle="none",
            borderwidth=0,
            highlightthickness=0,
            exportselection=False,
            height=self.VISIBLE_ROWS,
        )
        sb = ctk.CTkScrollbar(list_frame, orientation="vertical", width=12, command=lb.yview)
        lb.configure(yscrollcommand=sb.set)

        lb.pack(side="left", fill="both", expand=True, padx=(4, 0), pady=2)
        sb.pack(side="right", fill="y", padx=2, pady=2)

        lb.bind("<ButtonPress-1>", self._on_listbox_click)
        lb.bind("<Motion>", self._on_listbox_hover)
        lb.bind("<MouseWheel>", self._on_listbox_wheel)

        self._popup_win = tw
        self._popup_header = hdr
        self._listbox = lb

    def show_suggestions(self, show_all_fallback: bool = False):
        global _ACTIVE_POPUP_CTRL
        if self._cleaned_up or not self.entry.winfo_exists():
            return
        if str(self.entry.cget("state")) == "disabled":
            self.hide_popup()
            return

        header_txt, cands = self._build_candidates(show_all_fallback=show_all_fallback)
        if not cands:
            self.hide_popup()
            return

        # Don't pop open a single-item box that merely echoes an already-valid symbol unless requested
        cur_txt = self.textvariable.get().strip()
        if (
            not show_all_fallback
            and len(cands) == 1
            and cands[0]["insert"] == cur_txt
            and not cands[0]["keep_open"]
            and self.is_valid
        ):
            self.hide_popup()
            return

        if _ACTIVE_POPUP_CTRL is not None and _ACTIVE_POPUP_CTRL is not self:
            _ACTIVE_POPUP_CTRL.hide_popup()
        _ACTIVE_POPUP_CTRL = self

        if self._tip_obj is not None:
            self._tip_obj._hide()

        self._ensure_popup_created()
        self._candidates = cands
        self._user_navigated = False

        self._popup_header.configure(text=header_txt)
        self._listbox.delete(0, "end")
        for item in cands:
            self._listbox.insert("end", f" {item['display']}")

        rows = min(self.VISIBLE_ROWS, max(1, len(cands)))
        self._listbox.configure(height=rows)
        self._listbox.selection_clear(0, "end")
        self._listbox.selection_set(0)
        self._listbox.activate(0)
        self._listbox.see(0)

        self._position_popup()
        self._popup_win.deiconify()
        self._popup_win.lift()
        self._start_anchor_tracker()

    def _position_popup(self):
        if self._popup_win is None or not self._popup_win.winfo_exists() or not self.entry.winfo_exists():
            return
        self._popup_win.update_idletasks()
        ex = self.entry.winfo_rootx()
        ey = self.entry.winfo_rooty()
        ew = self.entry.winfo_width()
        eh = self.entry.winfo_height()

        req_h = self._popup_win.winfo_reqheight()
        pop_w = max(ew, 400)
        screen_w = self.entry.winfo_screenwidth()
        screen_h = self.entry.winfo_screenheight()

        x = max(8, min(ex, screen_w - pop_w - 12))
        y = ey + eh + 2
        if (y + req_h) > (screen_h - 36):
            y = max(8, ey - req_h - 2)

        self._popup_win.wm_geometry(f"{pop_w}x{req_h}+{x}+{y}")
        self._last_anchor_xy = (ex, ey)

    def _start_anchor_tracker(self):
        if self._track_job is not None:
            return

        def _tick():
            self._track_job = None
            if self._cleaned_up or not self.is_popup_visible():
                return
            if not self.entry.winfo_exists() or not self.entry.winfo_ismapped():
                self.hide_popup()
                return
            cur_xy = (self.entry.winfo_rootx(), self.entry.winfo_rooty())
            if cur_xy != self._last_anchor_xy:
                self._position_popup()
            self._track_job = self.entry.after(75, _tick)

        self._track_job = self.entry.after(75, _tick)

    def is_popup_visible(self) -> bool:
        return bool(
            self._popup_win is not None
            and self._popup_win.winfo_exists()
            and self._popup_win.wm_state() != "withdrawn"
        )

    def hide_popup(self):
        global _ACTIVE_POPUP_CTRL
        if self._track_job is not None:
            try:
                self.entry.after_cancel(self._track_job)
            except Exception:
                pass
            self._track_job = None

        if self._popup_win is not None and self._popup_win.winfo_exists():
            try:
                self._popup_win.withdraw()
            except Exception:
                pass

        if _ACTIVE_POPUP_CTRL is self:
            _ACTIVE_POPUP_CTRL = None

    def _accept_candidate(self, idx: int, trigger: str = "select"):
        if not (0 <= idx < len(self._candidates)):
            self.hide_popup()
            return

        cand = self._candidates[idx]
        ins_text = cand["insert"]
        self._suppress_popup_once = not cand.get("keep_open", False)
        self.textvariable.set(ins_text)

        try:
            self.inner_entry.focus_set()
            if cand.get("select_index_zero") and ins_text.endswith("[0]"):
                z_start = len(ins_text) - 2
                self.inner_entry.icursor(len(ins_text) - 1)
                self.inner_entry.selection_range(z_start, z_start + 1)
            else:
                self.inner_entry.selection_clear()
                self.inner_entry.icursor("end")
        except Exception:
            pass

        if cand.get("keep_open"):
            self.entry.after(10, lambda: self.show_suggestions(show_all_fallback=True))
            return

        self.hide_popup()
        if self.is_valid and callable(self.on_commit):
            self.on_commit(self.textvariable.get().strip(), self.last_plan, trigger)

    # --- KEYBOARD & MOUSE EVENT HANDLERS ---
    def _on_entry_click(self, _event=None):
        if self._cleaned_up:
            return
        cur = self.textvariable.get().strip()
        if not cur or not self.is_valid:
            self.show_suggestions(show_all_fallback=True)

    def _on_key_release(self, event):
        if self._cleaned_up:
            return
        if self._suppress_popup_once:
            self._suppress_popup_once = False
            return
        ks = getattr(event, "keysym", "")
        if ks in (
            "Up", "Down", "Left", "Right", "Return", "KP_Enter", "Tab", "Escape",
            "Shift_L", "Shift_R", "Control_L", "Control_R", "Alt_L", "Alt_R", "Caps_Lock",
        ):
            return
        self.show_suggestions(show_all_fallback=(not self.textvariable.get().strip()))

    def _on_key_down(self, _event=None):
        if not self.is_popup_visible():
            self.show_suggestions(show_all_fallback=True)
            return "break"
        n = len(self._candidates)
        if n > 0:
            sel = self._listbox.curselection()
            nxt = ((sel[0] + 1) % n) if sel else 0
            self._listbox.selection_clear(0, "end")
            self._listbox.selection_set(nxt)
            self._listbox.activate(nxt)
            self._listbox.see(nxt)
            self._user_navigated = True
        return "break"

    def _on_key_up(self, _event=None):
        if not self.is_popup_visible():
            return None
        n = len(self._candidates)
        if n > 0:
            sel = self._listbox.curselection()
            prv = ((sel[0] - 1) % n) if sel else (n - 1)
            self._listbox.selection_clear(0, "end")
            self._listbox.selection_set(prv)
            self._listbox.activate(prv)
            self._listbox.see(prv)
            self._user_navigated = True
        return "break"

    def _on_key_tab(self, _event=None):
        if self.is_popup_visible() and self._candidates:
            sel = self._listbox.curselection()
            idx = sel[0] if sel else 0
            self._accept_candidate(idx, trigger="tab")
            return "break"
        return None

    def _on_key_return(self, _event=None):
        cur = self.textvariable.get().strip()
        if self.is_popup_visible() and self._candidates:
            sel = self._listbox.curselection()
            idx = sel[0] if sel else 0
            # Keep raw 0x hex or already-valid exact input if user didn't arrow into the list
            if self.is_valid and not self._user_navigated and (_RAW_HEX_RE.match(cur) or self._candidates[idx]["insert"] == cur):
                self.hide_popup()
                if callable(self.on_commit):
                    self.on_commit(cur, self.last_plan, "return")
                return "break"
            self._accept_candidate(idx, trigger="return")
            return "break"

        self.revalidate()
        if self.is_valid and callable(self.on_commit):
            self.on_commit(cur, self.last_plan, "return")
        return "break"

    def _on_key_escape(self, _event=None):
        if self.is_popup_visible():
            self.hide_popup()
            return "break"
        return None

    def _on_listbox_click(self, event):
        if self._listbox is None:
            return "break"
        idx = self._listbox.nearest(event.y)
        self._accept_candidate(idx, trigger="select")
        return "break"

    def _on_listbox_hover(self, event):
        if self._listbox is None or not self._candidates:
            return
        idx = self._listbox.nearest(event.y)
        if 0 <= idx < len(self._candidates):
            self._listbox.selection_clear(0, "end")
            self._listbox.selection_set(idx)
            self._listbox.activate(idx)

    def _on_listbox_wheel(self, event):
        if self._listbox is not None:
            self._listbox.yview_scroll(int(-1 * (event.delta / 120)), "units")
        return "break"

    def _on_focus_out(self, _event=None):
        if self._focus_out_job is not None:
            try:
                self.entry.after_cancel(self._focus_out_job)
            except Exception:
                pass
        self._focus_out_job = self.entry.after(120, self._deferred_focus_check)

    def _deferred_focus_check(self):
        self._focus_out_job = None
        if self._cleaned_up or not self.is_popup_visible():
            return
        try:
            focused = self.app.focus_get()
            if focused is self.inner_entry or focused is self.entry:
                return
            if self._popup_win is not None and focused is not None and str(focused).startswith(str(self._popup_win)):
                return
        except Exception:
            pass
        self.hide_popup()

    def cleanup(self):
        self._cleaned_up = True
        self.hide_popup()
        if self._focus_out_job is not None:
            try:
                self.entry.after_cancel(self._focus_out_job)
            except Exception:
                pass
            self._focus_out_job = None
        if self._trace_id is not None:
            try:
                self.textvariable.trace_remove("write", self._trace_id)
            except Exception:
                pass
            self._trace_id = None
        if self._popup_win is not None:
            try:
                self._popup_win.destroy()
            except Exception:
                pass
            self._popup_win = None