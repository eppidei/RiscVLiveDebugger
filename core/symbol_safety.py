# symbol_safety.py
"""
Headless variable validation, DWARF volatile/const qualifier propagation,
ELF section cacheability advisor, and 4-color GUI legend definitions.
"""
import re

from core.elf_expr_planner import (
    _ExprParser,
    _tokenize_c_expr,
    dwarf_type_to_widget_type,
    find_struct_member,
    inspect_dwarf_qualifiers,
    plan_c_expression,
    unwrap_dwarf_type,
)
from core.ocd_logger import debug_logger

debug_logger.register_module("symbol_safety", __file__)

_RAW_HEX_RE = re.compile(r"^0[xX]([0-9a-fA-F]{1,16})$")
_BARE_NUMBER_OR_HEX_RE = re.compile(r"^[0-9][0-9a-fA-F]*$|^[0-9a-fA-F]{8,}$")

# 4-Color Advisory Palette & Legend (Advisory only — never locks valid variables)
COLOR_SAFE = "#69F0AE"        # Mint-emerald: volatile / uncached-safe
COLOR_ADVISORY = "#FFD740"    # Warm amber: check volatile or DMA cacheability
COLOR_RAW_HEX = "#4DD0E1"     # Cyan: manual 0x hex override
COLOR_UNVERIFIED = "#CFD8DC"  # Silver-gray: .map-only (no DWARF -g) / code targets

BORDER_SAFE = "#2E7D32"
BORDER_ADVISORY = "#F9A825"
BORDER_RAW_HEX = "#00ACC1"
BORDER_UNVERIFIED = "#546E7A"

SAFETY_LEGEND_ITEMS = (
    ("● Green: volatile / uncached", COLOR_SAFE),
    ("● Amber: check volatile / cache", COLOR_ADVISORY),
    ("● Cyan: 0x hex", COLOR_RAW_HEX),
    ("● Gray: .map (no DWARF)", COLOR_UNVERIFIED),
)

SAFETY_LEGEND_TEXT = (
    "Legend: Green = volatile / uncached-safe  •  Amber = check volatile / DMA cache  "
    "•  Cyan = raw 0x hex  •  Gray = .map (no DWARF)"
)

_UNCACHED_SEC_KEYWORDS = (
    "uncach", "noncach", "nocache", "dma", "shared",
    "mmio", "periph", "iomem", "fabric", "fpga",
)


def infer_widget_access_role(owner_widget, explicit_role: str = None) -> str:
    if explicit_role:
        return explicit_role
    if owner_widget is None:
        return "read"
    cls = owner_widget.__class__.__name__
    if cls in ("VarSlider", "EnumSelectorWidget", "RoiCropWidget"):
        return "write"
    if cls == "MemFileLoader":
        return "block_write"
    if cls == "MemBlockPlotter":
        return "block_read"
    return "read"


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


def resolve_ast_type_and_quals(node, types: dict, var_types: dict):
    """
    Walks a C expression AST and returns (type_ref, unwrapped_type_dict, is_volatile, is_const, base_sym).
    Follows ISO-C qualifier rules: outer struct/array qualifiers propagate to members/elements,
    while pointer dereferences (*p, p->f, p[i]) inherit qualifiers from the pointee type.
    """
    if not node:
        return None, None, False, False, None

    kind = node[0]
    if kind == "ident":
        sym = node[1]
        if not types or not var_types:
            return None, None, False, False, sym
        t_ref = var_types.get(sym)
        t_unw, _ = unwrap_dwarf_type(types, t_ref)
        q = inspect_dwarf_qualifiers(types, t_ref, check_array_elems=True)
        return t_ref, t_unw, q["is_volatile"], q["is_const"], sym

    if kind == "int":
        return None, None, False, False, None

    if kind == "deref":
        sub = node[1]
        if sub[0] == "binop":
            return resolve_ast_type_and_quals(sub, types, var_types)
        _, t_unw, b_vol, b_const, b_sym = resolve_ast_type_and_quals(sub, types, var_types)
        if not t_unw:
            return None, None, False, False, b_sym
        if t_unw["kind"] == "pointer":
            t_ref = t_unw.get("target")
            uw, _ = unwrap_dwarf_type(types, t_ref)
            q = inspect_dwarf_qualifiers(types, t_ref, check_array_elems=True)
            return t_ref, uw, q["is_volatile"], q["is_const"], None
        if t_unw["kind"] == "array":
            rem = t_unw.get("dims", [])[1:]
            t_ref = t_unw.get("target")
            q = inspect_dwarf_qualifiers(types, t_ref, check_array_elems=True)
            if rem:
                return None, {"kind": "array", "target": t_ref, "dims": rem}, (b_vol or q["is_volatile"]), (b_const or q["is_const"]), b_sym
            uw, _ = unwrap_dwarf_type(types, t_ref)
            return t_ref, uw, (b_vol or q["is_volatile"]), (b_const or q["is_const"]), b_sym
        return None, None, False, False, b_sym

    if kind == "binop":
        _, _, lhs, _ = node
        _, t_unw, b_vol, b_const, b_sym = resolve_ast_type_and_quals(lhs, types, var_types)
        if t_unw and t_unw["kind"] == "pointer":
            t_ref = t_unw.get("target")
            uw, _ = unwrap_dwarf_type(types, t_ref)
            q = inspect_dwarf_qualifiers(types, t_ref, check_array_elems=True)
            return t_ref, uw, q["is_volatile"], q["is_const"], None
        if t_unw and t_unw["kind"] == "array":
            t_ref = t_unw.get("target")
            uw, _ = unwrap_dwarf_type(types, t_ref)
            q = inspect_dwarf_qualifiers(types, t_ref, check_array_elems=True)
            return t_ref, uw, (b_vol or q["is_volatile"]), (b_const or q["is_const"]), b_sym
        return None, None, False, False, None

    if kind == "index":
        _, sub, _ = node
        _, t_unw, b_vol, b_const, b_sym = resolve_ast_type_and_quals(sub, types, var_types)
        if not t_unw:
            return None, None, b_vol, b_const, b_sym
        if t_unw["kind"] == "array":
            rem = t_unw.get("dims", [])[1:]
            t_ref = t_unw.get("target")
            q = inspect_dwarf_qualifiers(types, t_ref, check_array_elems=True)
            vol = b_vol or q["is_volatile"]
            cst = b_const or q["is_const"]
            if rem:
                return None, {"kind": "array", "target": t_ref, "dims": rem}, vol, cst, b_sym
            uw, _ = unwrap_dwarf_type(types, t_ref)
            return t_ref, uw, vol, cst, b_sym
        if t_unw["kind"] == "pointer":
            t_ref = t_unw.get("target")
            uw, _ = unwrap_dwarf_type(types, t_ref)
            q = inspect_dwarf_qualifiers(types, t_ref, check_array_elems=True)
            return t_ref, uw, q["is_volatile"], q["is_const"], None
        return None, None, False, False, b_sym

    if kind == "member":
        _, sub, fld, via_arrow = node
        _, t_unw, b_vol, b_const, b_sym = resolve_ast_type_and_quals(sub, types, var_types)
        if not t_unw:
            return None, None, False, False, (None if via_arrow else b_sym)
        if via_arrow:
            if t_unw["kind"] != "pointer":
                return None, None, False, False, None
            ptr_target = t_unw.get("target")
            pq = inspect_dwarf_qualifiers(types, ptr_target, check_array_elems=False)
            b_vol, b_const, b_sym = pq["is_volatile"], pq["is_const"], None
            t_unw, _ = unwrap_dwarf_type(types, ptr_target)
            if not t_unw:
                return None, None, False, False, None
        elif t_unw["kind"] == "pointer":
            return None, None, False, False, None

        if t_unw["kind"] not in ("struct", "union"):
            return None, None, False, False, b_sym
        hit = find_struct_member(types, t_unw, fld)
        if not hit:
            return None, None, False, False, b_sym
        m_tref = hit[1]
        uw, _ = unwrap_dwarf_type(types, m_tref)
        mq = inspect_dwarf_qualifiers(types, m_tref, check_array_elems=True)
        return m_tref, uw, (b_vol or mq["is_volatile"]), (b_const or mq["is_const"]), b_sym

    return None, None, False, False, None


def resolve_symbol_section_info(app, base_sym: str = None, addr_hex: str = None) -> dict:
    """Identifies the ELF section and likely memory cacheability region for a variable or address."""
    elf_info = getattr(app, "elf_info", None) or {}
    var_sections = elf_info.get("var_sections") or {}
    data_sections = elf_info.get("data_sections") or []

    sec_name = var_sections.get(base_sym, "") if base_sym else ""
    sec_flags = None

    addr_int = None
    if addr_hex:
        try:
            addr_int = int(addr_hex, 16)
        except ValueError:
            addr_int = None

    if addr_int is not None and data_sections:
        for dsec in data_sections:
            if dsec["addr"] <= addr_int < (dsec["addr"] + dsec["size"]):
                if not sec_name:
                    sec_name = dsec["name"]
                sec_flags = dsec.get("flags")
                break

    sl = (sec_name or "").lower()
    is_ro = any(k in sl for k in (".rodata", ".srodata")) or (sec_flags is not None and not (sec_flags & 0x1))

    if is_ro:
        region_kind = "rodata"
    elif any(k in sl for k in _UNCACHED_SEC_KEYWORDS):
        region_kind = "uncached"
    elif addr_int is not None and (
        0x40000000 <= addr_int < 0x80000000 or 0xA0000000 <= addr_int < 0xC0000000
    ):
        # RISC-V / Microchip PolarFire MMIO & FPGA fabric (0x4000_0000..0x7FFF_FFFF) or uncached DDR alias (0xA000_0000+)
        region_kind = "uncached"
    elif addr_int is not None and 0x80000000 <= addr_int < 0xA0000000:
        region_kind = "cached_ddr"
    else:
        region_kind = "ram"

    return {
        "section": sec_name,
        "region_kind": region_kind,
        "is_rodata": is_ro,
    }


def classify_symbol_safety(
    app,
    access_role: str = "read",
    mode: str = "var_static",
    is_raw_hex: bool = False,
    addr_hex: str = None,
    base_sym: str = None,
    is_volatile: bool = False,
    is_const: bool = False,
    has_dwarf: bool = False,
) -> dict:
    """
    Produces a non-blocking 4-color safety/cache classification for GUI rows, borders, and tooltips.
    """
    sec_info = resolve_symbol_section_info(app, base_sym=base_sym, addr_hex=addr_hex)
    sec_name = sec_info["section"]
    region_kind = sec_info["region_kind"]
    is_rodata = sec_info["is_rodata"]
    sec_lbl = f" in {sec_name}" if sec_name else ""

    if is_raw_hex:
        reg_hint = "uncached MMIO/fabric range" if region_kind == "uncached" else (
            "cached DDR range" if region_kind == "cached_ddr" else "direct address"
        )
        return {
            "tier": "raw_hex",
            "color": COLOR_RAW_HEX,
            "border_color": BORDER_RAW_HEX,
            "short_tag": "raw 0x hex",
            "advisory": f"Manual raw hex address ({reg_hint} — unverified against C symbol table).",
            "section": sec_name,
            "region_kind": region_kind,
            "is_volatile": False,
        }

    if mode in ("func", "line"):
        return {
            "tier": "unverified",
            "color": COLOR_UNVERIFIED,
            "border_color": BORDER_SAFE,
            "short_tag": "code",
            "advisory": "Hardware execution breakpoint target in code space.",
            "section": sec_name,
            "region_kind": "code",
            "is_volatile": False,
        }

    # Read-only hazard check for write widgets (works even on stripped .elf via .rodata section)
    if access_role in ("write", "block_write") and (is_rodata or (has_dwarf and is_const and not is_volatile)):
        return {
            "tier": "advisory",
            "color": COLOR_ADVISORY,
            "border_color": BORDER_ADVISORY,
            "short_tag": "const / RO",
            "advisory": (
                f"Good to know: Target{sec_lbl} is const / read-only — live JTAG writes may fail "
                "or be ignored by compiler optimizations."
            ),
            "section": sec_name,
            "region_kind": region_kind,
            "is_volatile": is_volatile,
        }

    if not has_dwarf:
        elf_loaded = bool(getattr(app, "elf_info", None))
        if elf_loaded and region_kind == "uncached" and access_role in ("block_read", "block_write"):
            return {
                "tier": "safe",
                "color": COLOR_SAFE,
                "border_color": BORDER_SAFE,
                "short_tag": "uncached",
                "advisory": f"Guideline-safe: Buffer{sec_lbl} is in uncached memory.",
                "section": sec_name,
                "region_kind": region_kind,
                "is_volatile": False,
            }
        src_tag = "no -g" if elf_loaded else ".map"
        return {
            "tier": "unverified",
            "color": COLOR_UNVERIFIED,
            "border_color": BORDER_UNVERIFIED,
            "short_tag": src_tag,
            "advisory": (
                "Good to know: Address resolved, but no DWARF (-g) type info is loaded "
                "to verify C 'volatile' or section cacheability."
            ),
            "section": sec_name,
            "region_kind": region_kind,
            "is_volatile": False,
        }

    # Block DMA / Buffer widgets (MemBlockPlotter, MemFileLoader) prioritize uncached placement
    if access_role in ("block_read", "block_write"):
        if region_kind == "uncached":
            tag = "volatile • uncached" if is_volatile else "uncached"
            return {
                "tier": "safe",
                "color": COLOR_SAFE,
                "border_color": BORDER_SAFE,
                "short_tag": tag,
                "advisory": f"Guideline-safe: Buffer{sec_lbl} is in uncached/hardware-coherent memory.",
                "section": sec_name,
                "region_kind": region_kind,
                "is_volatile": is_volatile,
            }
        tag = "cached DDR?" if region_kind == "cached_ddr" else "CPU RAM • cache?"
        return {
            "tier": "advisory",
            "color": COLOR_ADVISORY,
            "border_color": BORDER_ADVISORY,
            "short_tag": tag,
            "advisory": (
                f"Good to know: Buffer{sec_lbl} is in standard/cached RAM — fine for CPU-only arrays, "
                "but place in uncached RAM if written/read directly by FPGA fabric or DMA."
            ),
            "section": sec_name,
            "region_kind": region_kind,
            "is_volatile": is_volatile,
        }

    # Scalar Write & Read/Watch widgets prioritize C 'volatile' (+ note uncached status)
    if is_volatile:
        if region_kind == "uncached":
            return {
                "tier": "safe",
                "color": COLOR_SAFE,
                "border_color": BORDER_SAFE,
                "short_tag": "volatile • uncached",
                "advisory": f"Guideline-safe: Declared 'volatile'{sec_lbl} in uncached memory (CPU & DMA/FPGA safe).",
                "section": sec_name,
                "region_kind": region_kind,
                "is_volatile": True,
            }
        return {
            "tier": "safe",
            "color": COLOR_SAFE,
            "border_color": BORDER_SAFE,
            "short_tag": "volatile",
            "advisory": (
                f"Guideline-safe for CPU JTAG tuning/monitoring: Declared 'volatile'{sec_lbl}. "
                "(Note: resides in standard/cached RAM — use uncached RAM only if shared directly with DMA/FPGA)."
            ),
            "section": sec_name,
            "region_kind": region_kind,
            "is_volatile": True,
        }

    tag = "non-volatile • uncached" if region_kind == "uncached" else "non-volatile"
    return {
        "tier": "advisory",
        "color": COLOR_ADVISORY,
        "border_color": BORDER_ADVISORY,
        "short_tag": tag,
        "advisory": (
            f"Good to know: Not declared 'volatile' in C{sec_lbl} — compiler optimizations (-O1/-O2) "
            "may cache this value in a CPU register instead of re-reading or noticing JTAG RAM updates."
        ),
        "section": sec_name,
        "region_kind": region_kind,
        "is_volatile": False,
    }


def _has_unprefixed_lvalue_int(node) -> bool:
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


def _extract_type_suggestions(types: dict, t_ref, t_unw: dict) -> dict:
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
        if sz in (1, 2, 4, 8):
            meta["suggested_elem_bits"] = str(sz * 8)
        if t_unw.get("is_float") and sz in (4, 8):
            meta["is_float"] = True
            meta["suggested_type"] = "double" if sz == 8 else "float"
            meta["suggested_monitor_type"] = "uint64" if sz == 8 else "uint32"
        elif sz in (1, 2, 4, 8):
            wt = f"{'int' if t_unw.get('signed') else 'uint'}{sz * 8}"
            meta["suggested_type"] = wt
            meta["suggested_monitor_type"] = wt
        return meta

    if kind == "pointer":
        sz = t_unw.get("byte_size", 4)
        wt = dwarf_type_to_widget_type(types, t_ref) or ("uint64" if sz == 8 else "uint32")
        meta["suggested_type"] = wt
        meta["suggested_monitor_type"] = wt
        meta["suggested_elem_bits"] = "64" if sz == 8 else "32"
        return meta

    if kind == "union":
        sz = t_unw.get("byte_size", 0)
        if sz in (1, 2, 4, 8):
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
    access_role: str = "read",
):
    """
    Validates a widget symbol/expression and attaches non-blocking safety/cache metadata.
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
        safety = classify_symbol_safety(
            app, access_role=access_role, mode=mode, is_raw_hex=True, addr_hex=norm_hex
        )
        return (
            True,
            f"Raw Hex Address: {norm_hex}",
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
                "safety": safety,
            },
        )

    if raw.lower() == "0x":
        return False, "Incomplete hex address '0x' — append hex digits (e.g. 0x60000000).", None

    # 2. Function Breakpoint Mode
    if mode == "func":
        func_syms = getattr(app, "func_symbols", None) or {}
        if raw in func_syms:
            addr = func_syms[raw]
            safety = classify_symbol_safety(app, access_role=access_role, mode="func", addr_hex=addr)
            return (
                True,
                f"Resolved Function: {raw} -> {addr}",
                {"expr": raw, "is_raw_hex": False, "is_static": True, "static_addr": addr, "safety": safety},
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
            safety = classify_symbol_safety(app, access_role=access_role, mode="line", addr_hex=addr)
            return (
                True,
                f"Resolved Source Line: {matched_key} -> {addr}",
                {"expr": matched_key, "is_raw_hex": False, "is_static": True, "static_addr": addr, "safety": safety},
            )
        if not lst_tbl:
            return False, f"Cannot resolve '{raw}' — load a .elf (with -g) or .lst file (or enter 0x hex).", None
        return False, f"Source line '{raw}' not found in loaded .elf/.lst line table (or enter 0x hex).", None

    # 4. Variable Modes ('var_static' & 'var_any')
    allowed_vars, func_only = _get_allowed_var_tables(app)
    elf_info = getattr(app, "elf_info", None) or {}
    types = elf_info.get("types") or {}
    var_types = elf_info.get("var_types") or {}
    has_dwarf = bool(types and var_types)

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

    t_ref, t_unw, is_vol, is_cst, base_sym = resolve_ast_type_and_quals(ast_root, types, var_types)
    t_disp = _describe_dwarf_type(types, t_ref) if t_ref is not None else (t_unw.get("kind", "") if t_unw else "")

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

    has_sym_dwarf = bool(has_dwarf and (t_ref is not None or t_unw is not None))
    addr_for_sec = plan["static_addr"] if plan["is_static"] else None
    safety = classify_symbol_safety(
        app,
        access_role=access_role,
        mode=mode,
        is_raw_hex=False,
        addr_hex=addr_for_sec,
        base_sym=base_sym,
        is_volatile=is_vol,
        is_const=is_cst,
        has_dwarf=has_sym_dwarf,
    )

    info = dict(plan)
    info.update(type_meta)
    info["is_raw_hex"] = False
    info["type_display"] = t_disp
    info["safety"] = safety

    type_tag = f" [{t_disp}]" if t_disp else (f" [{info['suggested_type']}]" if info.get("suggested_type") else "")
    if plan["is_static"]:
        reason = f"Resolved: {raw} -> {plan['static_addr']}{type_tag}"
    else:
        reason = f"Dynamic Pointer Expression: {raw} (base 0x{plan['base_addr']:08X}){type_tag}"

    return True, reason, info