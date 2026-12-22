# gui_autocomplete.py
"""
Floating dark-mode autocomplete dropdown with per-row volatile/cache color coding,
embedded 4-color legend bar, hover safety explanations, and invalid-input border locking.
"""
import re
import tkinter as tk
import customtkinter as ctk

from core.elf_expr_planner import _ExprParser, _tokenize_c_expr, inspect_dwarf_qualifiers, unwrap_dwarf_type
from core.ocd_logger import debug_logger
from core.symbol_safety import (
    COLOR_ADVISORY,
    COLOR_SAFE,
    COLOR_UNVERIFIED,
    SAFETY_LEGEND_ITEMS,
    SAFETY_LEGEND_TEXT,
    _RAW_HEX_RE,
    _describe_dwarf_type,
    _get_allowed_var_tables,
    _iter_struct_members,
    classify_symbol_safety,
    get_safety_legend_items,
    get_safety_legend_text,
    infer_widget_access_role,
    resolve_ast_type_and_quals,
    validate_symbol_input,
)

debug_logger.register_module("gui_autocomplete", __file__)

_MEMBER_ACCESS_SPLIT_RE = re.compile(r"^(.*?)(\.|->)([a-zA-Z_]\w*)?$")
_OPEN_INDEX_RE = re.compile(r"^([a-zA-Z_][\w.\->\[\]]*)\[(\d*)$")

_ACTIVE_POPUP_CTRL = None


class SymbolAutocomplete:
    """
    Attaches a floating colorized autocomplete popup (with built-in cache/volatile legend)
    and live red-border symbol validator to any CustomTkinter CTkEntry.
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
        access_role: str = None,
        custom_validator=None,
        custom_candidates_getter=None,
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
        self.access_role = infer_widget_access_role(owner_widget, access_role)
        self.custom_validator = custom_validator
        self.custom_candidates_getter = custom_candidates_getter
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
        self._candidates = []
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

    # --- VALIDATION, ADVISORY ENTRY STYLING & LOCKING ---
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

        custom_res = None
        if callable(self.custom_validator):
            try:
                custom_res = self.custom_validator(self.textvariable.get())
            except Exception:
                custom_res = None

        if custom_res is not None:
            ok, reason, info = custom_res
        else:
            ok, reason, info = validate_symbol_input(
                self.textvariable.get(),
                self.app,
                mode=self.mode,
                allow_raw_hex=self.allow_raw_hex,
                allow_aggregate_base=self.allow_aggregate_base,
                allow_empty=self._is_empty_allowed(),
                elem_bytes=self._get_elem_bytes(),
                access_role=self.access_role,
            )
        self.is_valid = ok
        self.validation_reason = reason
        self.last_plan = info

        safety = (info or {}).get("safety") if ok else None

        # 1. Style entry border: Red when locked/invalid; Green/Amber/Cyan/Slate advisory when valid
        if not ok:
            self.entry.configure(border_color="#FF5252", border_width=2)
        elif info and info.get("is_empty"):
            self.entry.configure(border_color=self._orig_border_color, border_width=self._orig_border_width)
        elif safety:
            self.entry.configure(border_color=safety["border_color"], border_width=2)
        else:
            self.entry.configure(border_color="#2E7D32", border_width=2)

        # 2. Rich tooltip with role-aware volatile/cache explanation + color legend
        if self._tip_obj is not None:
            leg_txt = get_safety_legend_text(self.access_role)
            if ok:
                adv_line = f"\n● {safety['advisory']}" if safety and safety.get("advisory") else ""
                self._tip_obj.text = (
                    f"✔ {reason}{adv_line}\n"
                    f"{leg_txt}\n"
                    "(Click or press ↓ to browse color-coded symbols)"
                )
            else:
                self._tip_obj.text = (
                    f"✖ LOCKED — {reason}\n"
                    f"{leg_txt}\n"
                    "Select a loaded symbol from autocomplete (press ↓) or enter a 0x hex address."
                )

        # 3. Outer widget tile border turns red ONLY on invalid/locked entries
        self._refresh_owner_tile_border()

        if callable(self.on_validation_changed):
            self.on_validation_changed(ok, reason, info)

        return ok

    def _refresh_owner_tile_border(self):
        owner = self.owner_widget
        if owner is None or not owner.winfo_exists():
            return
        if getattr(owner, "is_halted_here", False) or getattr(self.app, "session_detached", False):
            return

        ctrls = getattr(owner, "_symbol_controllers", None) or [self]
        any_invalid = any(not getattr(c, "is_valid", True) for c in ctrls)
        base_col = getattr(owner, "_base_border_color", "#383838")
        owner.configure(border_color="#FF5252" if any_invalid else base_col)

    def _on_var_write(self, *_args):
        if not self._cleaned_up:
            self.revalidate()

    # --- COLORIZED CANDIDATE GENERATION ---
    def _inspect_struct_folder_safety(self, sym: str, addr: str, t_ref, t_unw: dict, types: dict) -> tuple:
        """Determines folder color & tag for expandable 'struct.' entries before a field is chosen."""
        outer_q = inspect_dwarf_qualifiers(types, t_ref, check_array_elems=False)
        base_safety = classify_symbol_safety(
            self.app,
            access_role=self.access_role,
            mode=self.mode,
            addr_hex=addr,
            base_sym=sym,
            is_volatile=outer_q["is_volatile"],
            is_const=outer_q["is_const"],
            has_dwarf=True,
        )
        if outer_q["is_volatile"] or base_safety["tier"] == "safe":
            return COLOR_SAFE, base_safety["short_tag"]

        member_vols = [
            inspect_dwarf_qualifiers(types, m_tref, check_array_elems=True)["is_volatile"]
            for _, _, m_tref, _ in _iter_struct_members(types, t_unw)
        ]
        if member_vols and all(member_vols):
            return COLOR_SAFE, "volatile fields"
        if any(member_vols):
            return COLOR_UNVERIFIED, "mixed fields"
        return COLOR_ADVISORY, base_safety["short_tag"]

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
        has_dwarf = bool(types and var_types)
        allow_ptr = self.mode == "var_any"

        # A: Struct / Union / Pointer Member Completion ('cfg.' or 'ptr->')
        m_mem = _MEMBER_ACCESS_SPLIT_RE.match(raw)
        if m_mem and has_dwarf:
            base_expr, op_str, fld_query = m_mem.group(1).strip(), m_mem.group(2), (m_mem.group(3) or "")
            member_res = self._build_member_candidates(base_expr, op_str, fld_query, types, var_types, allow_ptr)
            if member_res[1]:
                return member_res

        # B: Open Array Bracket Indexing ('arr[')
        m_idx = _OPEN_INDEX_RE.match(raw)
        if m_idx:
            base_expr, idx_part = m_idx.group(1), m_idx.group(2)
            idx_res = self._build_array_index_candidates(base_expr, idx_part, allowed_vars, types, var_types)
            if idx_res[1]:
                return idx_res

        # C: Top-Level RAM Variable Completion (+ optional custom tokens such as internal CH1..CH4)
        extra_cands = []
        if callable(self.custom_candidates_getter):
            try:
                extra_cands = list(self.custom_candidates_getter(raw) or [])
            except Exception:
                extra_cands = []

        if not allowed_vars:
            if extra_cands:
                return "Internal Channels (no .elf/.map symbols loaded) — ↑↓ • Tab/Enter", extra_cands
            return "No .elf/.map symbols loaded (raw 0x hex allowed)", []

        ql = raw.lower()
        pre_matched = []
        fallback_syms = []

        for sym, addr in allowed_vars.items():
            sl = sym.lower()
            if show_all_fallback and not ql.startswith("0x"):
                fallback_syms.append((sl, sym, addr))
            if not ql:
                pre_matched.append((2, sl, sym, addr))
                continue
            if ql.startswith("0x"):
                if addr.lower().startswith(ql):
                    pre_matched.append((0, sl, sym, addr))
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
            pre_matched.append((rank, sl, sym, addr))

        def _expand_sym(sym_k: str, addr_k: str):
            t_ref = var_types.get(sym_k)
            t_unw, _ = unwrap_dwarf_type(types, t_ref) if (types and t_ref is not None) else (None, None)
            t_disp = _describe_dwarf_type(types, t_ref) if (types and t_ref is not None) else ""
            return self._format_var_candidate_entries(
                sym_k, addr_k, t_ref, t_unw, t_disp, types, has_dwarf, allow_ptr
            )

        if not pre_matched and show_all_fallback and not ql.startswith("0x"):
            fallback_syms.sort(key=lambda x: x[0])
            cands = list(extra_cands)
            for _, sym_k, addr_k in fallback_syms:
                cands.extend(_expand_sym(sym_k, addr_k))
                if len(cands) >= self.MAX_POPUP_ITEMS:
                    break
            return f"RAM Variables ({len(allowed_vars)} loaded) — ↑↓ • Tab/Enter", cands[: self.MAX_POPUP_ITEMS]

        pre_matched.sort(key=lambda x: (x[0], len(x[1]), x[1]))
        total_matches = len(pre_matched) + len(extra_cands)
        cands = list(extra_cands)
        for _, _, sym_k, addr_k in pre_matched:
            cands.extend(_expand_sym(sym_k, addr_k))
            if len(cands) >= self.MAX_POPUP_ITEMS:
                break
        hdr = f"RAM Variables ({total_matches} match{'es' if total_matches != 1 else ''}) — ↑↓ • Tab/Enter"
        return hdr, cands[: self.MAX_POPUP_ITEMS]

    def _format_var_candidate_entries(
        self, sym: str, addr: str, t_ref, t_unw: dict, t_disp: str, types: dict, has_dwarf: bool, allow_ptr: bool
    ):
        quals = inspect_dwarf_qualifiers(types, t_ref, check_array_elems=True) if t_ref is not None else {
            "is_volatile": False,
            "is_const": False,
        }
        safety = classify_symbol_safety(
            self.app,
            access_role=self.access_role,
            mode=self.mode,
            addr_hex=addr,
            base_sym=sym,
            is_volatile=quals["is_volatile"],
            is_const=quals["is_const"],
            has_dwarf=bool(has_dwarf and t_ref is not None),
        )
        row_col = safety["color"]
        stag = safety["short_tag"]
        meta_str = f"{t_disp} • {stag} @ {addr}" if t_disp else f"{addr} • {stag}"

        if not t_unw:
            return [
                {
                    "insert": sym,
                    "display": f"{sym:<26} [{meta_str}]",
                    "color": row_col,
                    "keep_open": False,
                    "select_index_zero": False,
                }
            ]

        kind = t_unw["kind"]
        if kind == "struct" and not self.allow_aggregate_base:
            ins = f"{sym}."
            f_col, f_tag = self._inspect_struct_folder_safety(sym, addr, t_ref, t_unw, types)
            return [
                {
                    "insert": ins,
                    "display": f"{ins:<26} [{t_disp or 'struct'} • {f_tag} ▸]",
                    "color": f_col,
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
                    "display": f"{ins:<26} [{meta_str}]",
                    "color": row_col,
                    "keep_open": False,
                    "select_index_zero": True,
                }
            ]

        entries = [
            {
                "insert": sym,
                "display": f"{sym:<26} [{meta_str}]",
                "color": row_col,
                "keep_open": False,
                "select_index_zero": False,
            }
        ]
        if kind == "pointer" and allow_ptr:
            ptr_target = t_unw.get("target")
            tgt_uw, _ = unwrap_dwarf_type(types, ptr_target)
            if tgt_uw and tgt_uw["kind"] in ("struct", "union"):
                ins_arrow = f"{sym}->"
                pq = inspect_dwarf_qualifiers(types, ptr_target, check_array_elems=False)
                p_col = COLOR_SAFE if pq["is_volatile"] else COLOR_UNVERIFIED
                p_tag = "volatile*" if pq["is_volatile"] else "deref fields"
                entries.insert(
                    0,
                    {
                        "insert": ins_arrow,
                        "display": f"{ins_arrow:<26} [{t_disp} • {p_tag} ▸]",
                        "color": p_col,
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

        t_ref, t_unw, b_vol, b_cst, b_sym = resolve_ast_type_and_quals(ast_base, types, var_types)
        if not t_unw:
            return "", []

        eff_op = op_str
        st_type = None
        if t_unw["kind"] == "pointer":
            if not allow_ptr:
                return "", []
            eff_op = "->"
            ptr_target = t_unw.get("target")
            pq = inspect_dwarf_qualifiers(types, ptr_target, check_array_elems=False)
            b_vol, b_cst, b_sym = pq["is_volatile"], pq["is_const"], None
            st_type, _ = unwrap_dwarf_type(types, ptr_target)
        elif op_str == "." and t_unw["kind"] in ("struct", "union"):
            st_type = t_unw

        if not st_type or st_type["kind"] not in ("struct", "union"):
            return "", []

        allowed_vars, _ = _get_allowed_var_tables(self.app)
        base_addr = allowed_vars.get(b_sym) if b_sym else None
        st_label = _describe_dwarf_type(types, t_ref) or st_type.get("name") or st_type["kind"]
        ql = fld_query.lower()
        cands = []

        for m_name, m_off, m_tref, _ in _iter_struct_members(types, st_type):
            if ql and not m_name.lower().startswith(ql) and ql not in m_name.lower():
                continue
            m_uw, _ = unwrap_dwarf_type(types, m_tref)
            m_disp = _describe_dwarf_type(types, m_tref) or "field"
            mq = inspect_dwarf_qualifiers(types, m_tref, check_array_elems=True)
            eff_vol = b_vol or mq["is_volatile"]
            eff_cst = b_cst or mq["is_const"]

            m_safety = classify_symbol_safety(
                self.app,
                access_role=self.access_role,
                mode=self.mode,
                addr_hex=base_addr,
                base_sym=b_sym,
                is_volatile=eff_vol,
                is_const=eff_cst,
                has_dwarf=True,
            )
            full_base = f"{base_expr}{eff_op}{m_name}"
            stag = m_safety["short_tag"]
            col = m_safety["color"]

            if m_uw and m_uw["kind"] == "struct" and not self.allow_aggregate_base:
                ins = f"{full_base}."
                if not eff_vol:
                    col, stag = self._inspect_struct_folder_safety(b_sym or "", base_addr or "", m_tref, m_uw, types)
                disp = f"{ins:<28} [{m_disp} • {stag} (+0x{m_off:X}) ▸]"
                keep_open, sel_zero = True, False
            elif m_uw and m_uw["kind"] == "array" and not self.allow_aggregate_base:
                zeros = "".join("[0]" for _ in range(max(1, len(m_uw.get("dims", [])))))
                ins = f"{full_base}{zeros}"
                disp = f"{ins:<28} [{m_disp} • {stag} (+0x{m_off:X})]"
                keep_open, sel_zero = False, True
            else:
                ins = full_base
                disp = f"{ins:<28} [{m_disp} • {stag} (+0x{m_off:X})]"
                keep_open, sel_zero = False, False

            rank = 0 if m_name.lower().startswith(ql) else 1
            cands.append(
                (
                    rank,
                    m_off,
                    m_name,
                    {
                        "insert": ins,
                        "display": disp,
                        "color": col,
                        "keep_open": keep_open,
                        "select_index_zero": sel_zero,
                    },
                )
            )

        cands.sort(key=lambda x: (x[0], x[1], x[2]))
        items = [it for _, _, _, it in cands[: self.MAX_POPUP_ITEMS]]
        return f"Members of {st_label} — ↑↓ • Tab/Enter", items

    def _build_array_index_candidates(
        self, base_expr: str, idx_part: str, allowed_vars: dict, types: dict, var_types: dict
    ):
        try:
            toks = _tokenize_c_expr(base_expr)
            ast_base = _ExprParser(toks).parse_additive()
        except ValueError:
            return "", []

        if ast_base[0] == "ident" and ast_base[1] not in allowed_vars:
            return "", []

        has_dwarf = bool(types and var_types)
        t_ref, t_unw, b_vol, b_cst, b_sym = (
            resolve_ast_type_and_quals(ast_base, types, var_types)
            if has_dwarf
            else (None, None, False, False, ast_base[1] if ast_base[0] == "ident" else None)
        )
        base_addr = allowed_vars.get(b_sym) if b_sym else None
        safety = classify_symbol_safety(
            self.app,
            access_role=self.access_role,
            mode=self.mode,
            addr_hex=base_addr,
            base_sym=b_sym,
            is_volatile=b_vol,
            is_const=b_cst,
            has_dwarf=bool(has_dwarf and (t_ref is not None or t_unw is not None)),
        )

        idx_str = idx_part or "0"
        dim_cap = None
        t_disp = _describe_dwarf_type(types, t_ref) if t_ref is not None else "array"
        if t_unw and t_unw["kind"] == "array":
            dims = t_unw.get("dims", [])
            if dims and isinstance(dims[0], int) and dims[0] > 0:
                dim_cap = dims[0]

        sample_indices = [int(idx_str)] if idx_part.isdigit() else [0]
        if dim_cap and not idx_part:
            sample_indices = list(range(min(dim_cap, 8)))

        cands = []
        for i in sample_indices:
            if dim_cap is not None and i >= dim_cap:
                continue
            ins = f"{base_expr}[{i}]"
            bound_note = f"0..{dim_cap - 1}" if dim_cap else "index"
            cands.append(
                {
                    "insert": ins,
                    "display": f"{ins:<26} [{t_disp} • {safety['short_tag']} ({bound_note})]",
                    "color": safety["color"],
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
                "color": COLOR_UNVERIFIED,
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
                            "color": COLOR_UNVERIFIED,
                            "keep_open": False,
                            "select_index_zero": False,
                        },
                    )
                )

        scored.sort(key=lambda x: (x[0], x[1]))
        return f"{header} ({len(scored)}) — ↑↓ • Tab/Enter", [it for _, _, it in scored[: self.MAX_POPUP_ITEMS]]

    # --- FLOATING POPUP WITH EMBEDDED 4-COLOR LEGEND FOOTER ---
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
            selectbackground="#22384E",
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

        # Embedded Role-Aware Advisory Legend Footer
        leg_bar = tk.Frame(outer, bg="#0E1318", bd=0, highlightthickness=0)
        leg_bar.pack(fill="x")
        for lbl_txt, swatch_col in get_safety_legend_items(self.access_role):
            tk.Label(
                leg_bar,
                text=lbl_txt,
                bg="#0E1318",
                fg=swatch_col,
                font=("Consolas", 8, "bold"),
                padx=5,
                pady=3,
            ).pack(side="left")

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
        for idx, item in enumerate(cands):
            self._listbox.insert("end", f" {item['display']}")
            row_col = item.get("color", COLOR_UNVERIFIED)
            try:
                self._listbox.itemconfig(
                    idx,
                    fg=row_col,
                    selectforeground=row_col,
                    selectbackground="#22384E",
                )
            except tk.TclError:
                self._listbox.itemconfig(idx, fg=row_col)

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
        req_w = self._popup_win.winfo_reqwidth()
        pop_w = max(ew, req_w, 540)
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
            if self.is_valid and not self._user_navigated and (
                _RAW_HEX_RE.match(cur) or self._candidates[idx]["insert"] == cur
            ):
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
        tip_obj = getattr(self, "_tip_obj", None)
        if tip_obj is not None:
            if hasattr(tip_obj, "cleanup"):
                try:
                    tip_obj.cleanup()
                except Exception:
                    pass
            tooltips_list = getattr(self.app, "_tooltips", None)
            if isinstance(tooltips_list, list):
                try:
                    tooltips_list.remove(tip_obj)
                except ValueError:
                    pass
            self._tip_obj = None


__all__ = ["SymbolAutocomplete", "validate_symbol_input"]