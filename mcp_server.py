# mcp_server.py
"""
Headless MCP (Model Context Protocol) server for the RISC-V Live Tuner & Telemetry Debugger.

Built directly over `elf_dwarf.py`, `ocd_backend.py`, and `waveform_analysis.py`
with zero dependency on CustomTkinter/Tkinter or Matplotlib.

Exposes the agreed 11 v1 tools across 4 groups over `stdio` transport:
  Group A — Context, Config & C Source Correlation:
    1. load_firmware_context
    2. get_riscv_config
    3. query_symbols_and_types
    4. inspect_source_context
  Group B — Live Target Status & Coherent Reads:
    5. get_target_status
    6. read_target_values
  Group C — Waveform Capture & Deterministic Post-Analysis:
    7. capture_memory_buffer
    8. capture_time_series
    9. analyze_waveform
  Group D — Policy-Gated Supervisor Write & Rollback:
    10. write_target_values
    11. rollback_target_writes
"""
from __future__ import annotations

import argparse
import bisect
import fnmatch
import inspect
import json
import math
import os
import re
import struct
import sys
import threading
import time
from collections import OrderedDict
from typing import Any, Callable, Dict, List, Literal, Optional, Sequence, Tuple, Union

from elf_dwarf import (
    _ExprParser,
    _extract_elf_sections,
    _parse_abbrev_table,
    _read_dwarf_form,
    _read_uleb128,
    _tokenize_c_expr,
    execute_address_plan,
    find_struct_member,
    get_dwarf_type_size,
    parse_elf_file,
    plan_c_expression,
    unwrap_dwarf_type,
)
from ocd_backend import (
    OpenOCDSession,
    inspect_halted_execution_context,
    parse_lst_file_detailed,
    parse_map_file,
    read_riscv_reg,
    resolve_enclosing_function,
    set_active_elf_info,
    set_active_lst_meta,
)
from waveform_analysis import (
    analyze_capture,
    compute_basic_summary,
    downsample_preview,
    export_capture_csv,
    unwrap_ring_buffer,
)


SERVER_NAME = "riscv-live-debugger-mcp"
SERVER_VERSION = "1.0.0"

ValidVarType = Literal["auto", "uint8", "uint16", "uint32", "int8", "int16", "int32", "float"]
CONCRETE_VAR_TYPES = ("uint8", "uint16", "uint32", "int8", "int16", "int32", "float")

_C_KEYWORDS = {
    "auto", "break", "case", "char", "const", "continue", "default", "do",
    "double", "else", "enum", "extern", "float", "for", "goto", "if",
    "inline", "int", "long", "register", "restrict", "return", "short",
    "signed", "sizeof", "static", "struct", "switch", "typedef", "union",
    "unsigned", "void", "volatile", "while", "_Bool", "_Atomic", "_Static_assert",
    "uint8_t", "uint16_t", "uint32_t", "uint64_t", "int8_t", "int16_t",
    "int32_t", "int64_t", "size_t", "uintptr_t", "intptr_t", "bool", "true", "false",
    "NULL",
}


def _log_stderr(msg: str) -> None:
    """Writes diagnostic logs strictly to stderr so stdio JSON-RPC frames remain clean."""
    try:
        sys.stderr.write(f"[{SERVER_NAME}] {msg}\n")
        sys.stderr.flush()
    except Exception:
        pass


def _json_safe(obj: Any) -> Any:
    """Recursively sanitizes dicts/lists so NaN/Inf floats never violate JSON-RPC."""
    if isinstance(obj, float):
        if not math.isfinite(obj):
            return None
        return 0.0 if abs(obj) < 1e-15 else obj
    if isinstance(obj, dict):
        return {str(k): _json_safe(v) for k, v in obj.items()}
    if isinstance(obj, (list, tuple)):
        return [_json_safe(v) for v in obj]
    return obj


# =========================================================================
# DWARF QUALIFIER & EXPRESSION TYPE INTROSPECTION HELPERS
# =========================================================================

def _scan_dwarf_qualifier_tags(elf_path: str) -> Tuple[set, set, Dict[str, Tuple[int, int]]]:
    """
    Lightweight pass over .debug_info to record:
      - volatile_dies: DIE offsets with DW_TAG_volatile_type (0x35)
      - const_dies:    DIE offsets with DW_TAG_const_type (0x26)
      - var_decl_locs: {var_name: (decl_file_idx, decl_line)} when DW_AT_decl_file/line exist
    """
    volatile_dies: set = set()
    const_dies: set = set()
    var_decl_locs: Dict[str, Tuple[int, int]] = {}

    try:
        with open(elf_path, "rb") as f:
            data = f.read()
        ei_class, endian, byteorder, _, sections_by_name = _extract_elf_sections(data)
        default_addr_size = 4 if ei_class == 1 else 8
        info_sec = sections_by_name.get(".debug_info", {}).get("data", b"")
        abbrev_sec = sections_by_name.get(".debug_abbrev", {}).get("data", b"")
        debug_str = sections_by_name.get(".debug_str", {}).get("data", b"")
        debug_line_str = sections_by_name.get(".debug_line_str", {}).get("data", b"")
        debug_str_offsets = sections_by_name.get(".debug_str_offsets", {}).get("data", b"")
        if not info_sec or not abbrev_sec:
            return volatile_dies, const_dies, var_decl_locs

        abbrev_cache: Dict[int, dict] = {}
        pos = 0
        n = len(info_sec)

        while pos + 11 <= n:
            cu_start = pos
            u_len = struct.unpack_from(f"{endian}I", info_sec, pos)[0]
            pos += 4
            if u_len == 0:
                break
            if u_len == 0xFFFFFFFF:
                u_len = struct.unpack_from(f"{endian}Q", info_sec, pos)[0]
                pos += 8
                offset_size = 8
            else:
                offset_size = 4
            cu_end = pos + u_len
            if cu_end > n:
                break

            try:
                version = struct.unpack_from(f"{endian}H", info_sec, pos)[0]
                pos += 2
                if version not in (2, 3, 4, 5):
                    pos = cu_end
                    continue
                if version >= 5:
                    unit_type = info_sec[pos]
                    addr_size = info_sec[pos + 1]
                    pos += 2
                    abbrev_off = int.from_bytes(info_sec[pos : pos + offset_size], byteorder)
                    pos += offset_size
                    if unit_type in (0x04, 0x05):
                        pos += 8
                    elif unit_type in (0x02, 0x06):
                        pos += 8 + offset_size
                else:
                    abbrev_off = int.from_bytes(info_sec[pos : pos + offset_size], byteorder)
                    pos += offset_size
                    addr_size = info_sec[pos]
                    pos += 1

                if abbrev_off not in abbrev_cache:
                    abbrev_cache[abbrev_off] = _parse_abbrev_table(abbrev_sec, abbrev_off)
                abbrevs = abbrev_cache[abbrev_off]
                str_offsets_base = 8 if offset_size == 4 else 16

                p = pos
                while p < cu_end:
                    die_off = p
                    code, p = _read_uleb128(info_sec, p)
                    if code == 0:
                        continue
                    entry = abbrevs.get(code)
                    if entry is None:
                        break
                    tag, _, attr_specs = entry
                    if tag == 0x35:  # DW_TAG_volatile_type
                        volatile_dies.add(die_off)
                    elif tag == 0x26:  # DW_TAG_const_type
                        const_dies.add(die_off)

                    v_name = None
                    decl_f = None
                    decl_l = None
                    for at_name, at_form, imp_val in attr_specs:
                        val, p = _read_dwarf_form(
                            info_sec, p, at_form, imp_val, endian, byteorder,
                            addr_size, offset_size, version, cu_start, debug_str, debug_line_str,
                        )
                        if tag in (0x11, 0x4A) and at_name == 0x72 and isinstance(val, int):
                            str_offsets_base = val
                        elif tag == 0x34:  # DW_TAG_variable
                            if at_name == 0x03:
                                if isinstance(val, str):
                                    v_name = val
                                elif isinstance(val, tuple) and val[0] == "strx" and debug_str_offsets:
                                    off_p = str_offsets_base + val[1] * offset_size
                                    if 0 <= off_p <= len(debug_str_offsets) - offset_size:
                                        s_off = int.from_bytes(
                                            debug_str_offsets[off_p : off_p + offset_size], byteorder
                                        )
                                        end = debug_str.find(b"\x00", s_off)
                                        v_name = (
                                            debug_str[s_off:end].decode("utf-8", errors="ignore")
                                            if end != -1
                                            else ""
                                        )
                            elif at_name == 0x3A and isinstance(val, int):  # DW_AT_decl_file
                                decl_f = val
                            elif at_name == 0x3B and isinstance(val, int):  # DW_AT_decl_line
                                decl_l = val

                    if tag == 0x34 and v_name and decl_l:
                        var_decl_locs.setdefault(v_name, (decl_f or 0, decl_l))
            except Exception:
                pass
            pos = cu_end
    except Exception:
        pass

    return volatile_dies, const_dies, var_decl_locs


def _type_chain_has_die(types: dict, type_ref: Optional[int], target_dies: set) -> bool:
    cur = type_ref
    seen = set()
    while cur is not None and cur not in seen:
        if cur in target_dies:
            return True
        seen.add(cur)
        t = types.get(cur)
        if not t or t.get("kind") != "qualifier":
            break
        cur = t.get("target")
    return False


def _format_c_type(
    types: dict,
    type_ref: Optional[int],
    volatile_dies: Optional[set] = None,
    const_dies: Optional[set] = None,
    depth: int = 0,
) -> str:
    if type_ref is None or depth > 10:
        return "unknown"
    quals: List[str] = []
    if volatile_dies and _type_chain_has_die(types, type_ref, volatile_dies):
        quals.append("volatile")
    if const_dies and _type_chain_has_die(types, type_ref, const_dies):
        quals.append("const")

    t, disp = unwrap_dwarf_type(types, type_ref)
    if not t:
        base_s = disp or "unknown"
    else:
        kind = t["kind"]
        if kind == "base":
            base_s = disp or t.get("name") or "int"
        elif kind == "pointer":
            tgt_s = _format_c_type(types, t.get("target"), volatile_dies, const_dies, depth + 1)
            base_s = f"{tgt_s} *" if tgt_s != "unknown" else "void *"
        elif kind == "array":
            elem_s = _format_c_type(types, t.get("target"), volatile_dies, const_dies, depth + 1)
            dims_s = "".join(f"[{d}]" if isinstance(d, int) and d > 0 else "[]" for d in t.get("dims", []))
            base_s = f"{elem_s}{dims_s}"
        elif kind in ("struct", "union"):
            nm = t.get("name")
            if disp and disp != nm and disp not in ("struct", "union"):
                base_s = disp
            else:
                base_s = f"{kind} {nm}" if nm else kind
        else:
            base_s = disp or kind

    prefix = " ".join(q for q in quals if q not in base_s.split())
    return f"{prefix} {base_s}".strip() if prefix else base_s


def _dwarf_tref_to_mcp_var_type(types: dict, type_ref: Optional[int]) -> Optional[str]:
    """Maps a DWARF type_ref to an exact MCP scalar var_type including 'float'."""
    if type_ref is None:
        return None
    t, _ = unwrap_dwarf_type(types, type_ref)
    if not t:
        return None
    if t["kind"] == "pointer":
        return "uint32"
    if t["kind"] == "base":
        sz = t.get("byte_size")
        if t.get("is_float"):
            return "float" if sz == 4 else None
        prefix = "int" if t.get("signed") else "uint"
        if sz in (1, 2, 4):
            return f"{prefix}{sz * 8}"
    return None


def _resolve_expression_type_info(
    expr: str,
    elf_info: dict,
    volatile_dies: set,
    const_dies: set,
) -> Dict[str, Any]:
    """
    Walks the C expression AST against DWARF `types` and `var_types` to determine:
      - type_ref: resolved leaf DWARF type_ref (may be synthetic negative key for sub-arrays)
      - root_symbol: base identifier in the expression (if any)
      - is_volatile_dwarf: True if leaf or root variable carries DW_TAG_volatile_type
      - is_const_dwarf: True if leaf or root variable carries DW_TAG_const_type
      - array_count: element count if expression resolves to a 1D/ND DWARF array
      - elem_var_type: MCP var_type of array/pointer target element
      - scalar_var_type: MCP var_type if expression resolves directly to a scalar
    """
    info: Dict[str, Any] = {
        "root_symbol": None,
        "type_ref": None,
        "c_type": None,
        "byte_size": None,
        "is_volatile_dwarf": False,
        "is_const_dwarf": False,
        "scalar_var_type": None,
        "array_count": None,
        "elem_var_type": None,
        "resolved_kind": None,
    }
    types = (elf_info or {}).get("types") or {}
    var_types = (elf_info or {}).get("var_types") or {}
    if not types or not var_types:
        return info

    raw = (expr or "").strip()
    if not raw:
        return info

    # Work on a shallow copy so temporary synthetic sub-array entries never mutate elf_info["types"]
    local_types = dict(types)

    try:
        toks = _tokenize_c_expr(raw)
        parser = _ExprParser(toks)
        ast_root = parser.parse_additive()
        if parser.peek() is not None:
            return info
    except Exception:
        return info

    vol_flag = False
    const_flag = False
    root_sym: Optional[str] = None

    def _walk(node) -> Optional[int]:
        nonlocal vol_flag, const_flag, root_sym
        kind = node[0]
        if kind == "ident":
            sym = node[1]
            if root_sym is None:
                root_sym = sym
            t_ref = var_types.get(sym)
            if _type_chain_has_die(local_types, t_ref, volatile_dies):
                vol_flag = True
            if _type_chain_has_die(local_types, t_ref, const_dies):
                const_flag = True
            return t_ref
        if kind == "binop":
            t_lhs = _walk(node[2])
            t_unw, _ = unwrap_dwarf_type(local_types, t_lhs)
            if t_unw and t_unw["kind"] in ("pointer", "array"):
                tgt = t_unw.get("target")
                if _type_chain_has_die(local_types, tgt, volatile_dies):
                    vol_flag = True
                return tgt
            return None
        if kind == "deref":
            sub = node[1]
            if sub[0] == "binop":
                return _walk(sub)
            t_sub = _walk(sub)
            t_unw, _ = unwrap_dwarf_type(local_types, t_sub)
            if t_unw and t_unw["kind"] == "pointer":
                tgt = t_unw.get("target")
                if _type_chain_has_die(local_types, tgt, volatile_dies):
                    vol_flag = True
                if _type_chain_has_die(local_types, tgt, const_dies):
                    const_flag = True
                return tgt
            if t_unw and t_unw["kind"] == "array":
                dims = t_unw.get("dims", [])
                if len(dims) > 1:
                    synth_id = -abs(hash((raw, "deref", len(dims))))
                    local_types[synth_id] = {"kind": "array", "target": t_unw.get("target"), "dims": dims[1:]}
                    return synth_id
                return t_unw.get("target")
            return None
        if kind == "index":
            t_sub = _walk(node[1])
            t_unw, _ = unwrap_dwarf_type(local_types, t_sub)
            if t_unw and t_unw["kind"] == "array":
                dims = t_unw.get("dims", [])
                elem_t = t_unw.get("target")
                if _type_chain_has_die(local_types, elem_t, volatile_dies):
                    vol_flag = True
                if _type_chain_has_die(local_types, elem_t, const_dies):
                    const_flag = True
                if len(dims) > 1:
                    synth_id = -abs(hash((raw, "idx", len(dims))))
                    local_types[synth_id] = {"kind": "array", "target": elem_t, "dims": dims[1:]}
                    return synth_id
                return elem_t
            if t_unw and t_unw["kind"] == "pointer":
                elem_t = t_unw.get("target")
                if _type_chain_has_die(local_types, elem_t, volatile_dies):
                    vol_flag = True
                return elem_t
            return None
        if kind == "member":
            _, sub, fld, via_arrow = node
            t_sub = _walk(sub)
            t_unw, _ = unwrap_dwarf_type(local_types, t_sub)
            if not t_unw:
                return None
            if via_arrow:
                if t_unw["kind"] != "pointer":
                    return None
                tgt = t_unw.get("target")
                if _type_chain_has_die(local_types, tgt, volatile_dies):
                    vol_flag = True
                if _type_chain_has_die(local_types, tgt, const_dies):
                    const_flag = True
                t_unw, _ = unwrap_dwarf_type(local_types, tgt)
            if not t_unw or t_unw["kind"] not in ("struct", "union"):
                return None
            hit = find_struct_member(local_types, t_unw, fld)
            if not hit:
                return None
            m_tref = hit[1]
            if _type_chain_has_die(local_types, m_tref, volatile_dies):
                vol_flag = True
            if _type_chain_has_die(local_types, m_tref, const_dies):
                const_flag = True
            return m_tref
        return None

    final_tref = _walk(ast_root)
    info["root_symbol"] = root_sym
    info["type_ref"] = final_tref
    info["is_volatile_dwarf"] = vol_flag
    info["is_const_dwarf"] = const_flag

    if final_tref is not None:
        info["c_type"] = _format_c_type(local_types, final_tref, volatile_dies, const_dies)
        info["byte_size"] = get_dwarf_type_size(local_types, final_tref)
        info["scalar_var_type"] = _dwarf_tref_to_mcp_var_type(local_types, final_tref)
        t_unw, _ = unwrap_dwarf_type(local_types, final_tref)
        if t_unw:
            info["resolved_kind"] = t_unw["kind"]
            if t_unw["kind"] == "array":
                dims = [d for d in t_unw.get("dims", []) if isinstance(d, int) and d > 0]
                if dims:
                    total_elems = 1
                    for d in dims:
                        total_elems *= d
                    info["array_count"] = total_elems
                # Unwrap nested array target down to scalar element type
                cur_elem = t_unw.get("target")
                while cur_elem is not None:
                    eu, _ = unwrap_dwarf_type(local_types, cur_elem)
                    if eu and eu["kind"] == "array":
                        cur_elem = eu.get("target")
                    else:
                        break
                info["elem_var_type"] = _dwarf_tref_to_mcp_var_type(local_types, cur_elem)
            elif t_unw["kind"] == "pointer":
                info["elem_var_type"] = _dwarf_tref_to_mcp_var_type(local_types, t_unw.get("target"))

    return info


# =========================================================================
# WORD ENCODING, DECODING & BITFIELD HELPERS
# =========================================================================

def _var_type_elem_bytes(var_type: str) -> int:
    if var_type in ("uint8", "int8"):
        return 1
    if var_type in ("uint16", "int16"):
        return 2
    return 4


def _decode_raw_word(raw_u32: int, var_type: str, frac_bits: int = 0) -> Union[int, float, None]:
    if var_type == "float":
        packed = struct.pack("<I", raw_u32 & 0xFFFFFFFF)
        fval = struct.unpack("<f", packed)[0]
        return round(float(fval), 7) if math.isfinite(fval) else None

    bits = 8 if "8" in var_type else (16 if "16" in var_type else 32)
    mask = (1 << bits) - 1
    val = int(raw_u32) & mask
    if var_type.startswith("int") and (val & (1 << (bits - 1))):
        val -= 1 << bits

    if frac_bits and int(frac_bits) > 0:
        return round(val / float(1 << int(frac_bits)), 7)
    return int(val)


def _encode_value_to_raw(
    eng_value: Union[int, float],
    var_type: str,
    frac_bits: int = 0,
) -> Tuple[str, int, str, Union[int, float], Optional[str]]:
    """
    Encodes an engineering/integer value into:
      (tcl_write_cmd, raw_unsigned_int, raw_hex_str, effective_written_value, clamp_note)
    """
    if not isinstance(eng_value, (int, float)) or isinstance(eng_value, bool) or not math.isfinite(float(eng_value)):
        raise ValueError(f"Non-finite numeric value: {eng_value!r}")

    if var_type == "float":
        fval = float(eng_value)
        packed = struct.pack("<f", fval)
        raw_u32 = struct.unpack("<I", packed)[0]
        eff_val = round(struct.unpack("<f", packed)[0], 7)
        return "mww", raw_u32, f"0x{raw_u32:08X}", eff_val, None

    bits = 8 if "8" in var_type else (16 if "16" in var_type else 32)
    fb = max(0, int(frac_bits or 0))
    scaled_int = int(round(float(eng_value) * (1 << fb))) if fb > 0 else int(round(float(eng_value)))

    if var_type.startswith("int"):
        lo, hi = -(1 << (bits - 1)), (1 << (bits - 1)) - 1
    else:
        lo, hi = 0, (1 << bits) - 1

    clamp_note = None
    if scaled_int < lo or scaled_int > hi:
        clamped_int = max(lo, min(hi, scaled_int))
        clamp_note = f"Type range clamped integer {scaled_int} -> {clamped_int} for {var_type} [{lo}, {hi}]"
        scaled_int = clamped_int

    raw_u = ((1 << bits) + scaled_int) if scaled_int < 0 else scaled_int
    cmd = "mwb" if bits == 8 else ("mwh" if bits == 16 else "mww")
    nibbles = bits // 4
    hex_str = f"0x{raw_u:0{nibbles}X}"
    eff_val: Union[int, float] = round(scaled_int / float(1 << fb), 7) if fb > 0 else scaled_int
    return cmd, raw_u, hex_str, eff_val, clamp_note


def _extract_bitfields(raw_u32: int, bits: int, bitfield_spec: Optional[Dict[str, str]]) -> Optional[Dict[str, Any]]:
    if not bitfield_spec:
        return None
    word = int(raw_u32) & ((1 << bits) - 1)
    out: Dict[str, Any] = {}
    for bf_name, rng_str in bitfield_spec.items():
        s = str(rng_str).strip()
        m = re.match(r"^(\d+)(?:[:-](\d+))?$", s)
        if not m:
            out[bf_name] = f"SYNTAX_ERR({s})"
            continue
        hi = int(m.group(1))
        lo = int(m.group(2)) if m.group(2) is not None else hi
        if lo > hi:
            hi, lo = lo, hi
        if hi >= bits:
            out[bf_name] = f"OUT_OF_RANGE(0..{bits - 1})"
            continue
        width = hi - lo + 1
        out[bf_name] = (word >> lo) & ((1 << width) - 1)
    return out


def _parse_ocd_md_words(raw_text: str) -> List[int]:
    """Parses one or more lines of OpenOCD mdb/mdh/mdw output into unsigned integers."""
    words: List[int] = []
    for line in (raw_text or "").splitlines():
        if ":" not in line:
            continue
        rhs = line.split(":", 1)[1].strip()
        for tok in rhs.split():
            if re.fullmatch(r"(?:0x)?[0-9a-fA-F]+", tok):
                words.append(int(tok, 16))
    return words


# =========================================================================
# STARTUP-CONTROLLED WRITE POLICY MANAGER
# =========================================================================

class WritePolicy:
    """
    Human-controlled supervisor write policy initialized strictly at process startup.
    AI tools can inspect this policy and run `dry_run=True` checks, but cannot unlock it.
    """

    def __init__(self, allow_writes_flag: bool = False, policy_path: Optional[str] = None):
        self.policy_path: Optional[str] = None
        self.load_error: Optional[str] = None
        self.writes_enabled: bool = bool(allow_writes_flag)
        self.require_allowlist: bool = False
        self.allowed_symbols: List[str] = []
        self.denied_symbols: List[str] = []
        self.allowed_address_ranges: List[Tuple[int, int]] = []
        self.clamps: Dict[str, Dict[str, Any]] = {}

        cand_path = policy_path
        if not cand_path and os.path.isfile("mcp_write_policy.json"):
            cand_path = "mcp_write_policy.json"

        if cand_path:
            abs_p = os.path.abspath(cand_path)
            self.policy_path = abs_p
            try:
                with open(abs_p, "r", encoding="utf-8") as f:
                    cfg = json.load(f)
                if "writes_enabled" in cfg:
                    self.writes_enabled = bool(allow_writes_flag or cfg["writes_enabled"])
                self.require_allowlist = bool(cfg.get("require_allowlist", False))
                self.allowed_symbols = [str(s).strip() for s in cfg.get("allowed_symbols", []) if str(s).strip()]
                self.denied_symbols = [str(s).strip() for s in cfg.get("denied_symbols", []) if str(s).strip()]

                for rng in cfg.get("allowed_address_ranges", []):
                    if isinstance(rng, (list, tuple)) and len(rng) == 2:
                        lo = int(str(rng[0]), 0)
                        hi = int(str(rng[1]), 0)
                        self.allowed_address_ranges.append((min(lo, hi), max(lo, hi)))
                    elif isinstance(rng, dict) and "start" in rng and "end" in rng:
                        lo = int(str(rng["start"]), 0)
                        hi = int(str(rng["end"]), 0)
                        self.allowed_address_ranges.append((min(lo, hi), max(lo, hi)))

                raw_clamps = cfg.get("clamps", {})
                if isinstance(raw_clamps, dict):
                    for pat, rule in raw_clamps.items():
                        if isinstance(rule, (list, tuple)) and len(rule) == 2:
                            self.clamps[str(pat)] = {
                                "min": float(rule[0]) if rule[0] is not None else None,
                                "max": float(rule[1]) if rule[1] is not None else None,
                                "action": "clamp",
                            }
                        elif isinstance(rule, dict):
                            self.clamps[str(pat)] = {
                                "min": float(rule["min"]) if rule.get("min") is not None else None,
                                "max": float(rule["max"]) if rule.get("max") is not None else None,
                                "action": str(rule.get("action", "clamp")).lower(),
                            }
            except Exception as e:
                self.load_error = f"Failed to parse write policy '{abs_p}': {e}"
                self.writes_enabled = False

    def to_summary_dict(self) -> Dict[str, Any]:
        return {
            "writes_enabled": self.writes_enabled,
            "policy_path": self.policy_path,
            "require_allowlist": self.require_allowlist,
            "allowed_symbols": list(self.allowed_symbols),
            "denied_symbols": list(self.denied_symbols),
            "allowed_address_ranges": [
                [f"0x{lo:08X}", f"0x{hi:08X}"] for lo, hi in self.allowed_address_ranges
            ],
            "clamps": {
                k: {"min": v["min"], "max": v["max"], "action": v["action"]}
                for k, v in self.clamps.items()
            },
            "load_error": self.load_error,
        }

    def check_target_allowed(
        self,
        expr: str,
        root_symbol: Optional[str],
        addr_int: Optional[int],
        elem_bytes: int,
    ) -> Tuple[bool, Optional[str]]:
        clean_expr = expr.strip()
        candidates = [clean_expr]
        if root_symbol and root_symbol not in candidates:
            candidates.append(root_symbol)

        for pat in self.denied_symbols:
            if any(fnmatch.fnmatchcase(c, pat) for c in candidates):
                return False, f"Expression '{clean_expr}' matches denied_symbols pattern '{pat}'."

        has_allowlist = bool(self.allowed_symbols or self.allowed_address_ranges or self.require_allowlist)
        if not has_allowlist:
            return True, None

        sym_ok = any(
            fnmatch.fnmatchcase(c, pat)
            for pat in self.allowed_symbols
            for c in candidates
        )
        addr_ok = False
        if addr_int is not None and self.allowed_address_ranges:
            end_addr = addr_int + max(1, elem_bytes) - 1
            addr_ok = any(lo <= addr_int and end_addr <= hi for lo, hi in self.allowed_address_ranges)

        if sym_ok or addr_ok:
            return True, None

        return (
            False,
            f"Write to '{clean_expr}' ({f'0x{addr_int:08X}' if addr_int is not None else 'dynamic'}) "
            "is not permitted by write policy allowlist.",
        )

    def apply_clamp(
        self, expr: str, root_symbol: Optional[str], value: Union[int, float]
    ) -> Tuple[Union[int, float], Optional[str], Optional[str]]:
        """Returns (adjusted_value, warning_msg_or_None, reject_err_or_None)."""
        clean_expr = expr.strip()
        matched_rule = None
        matched_pat = None

        if clean_expr in self.clamps:
            matched_pat = clean_expr
            matched_rule = self.clamps[clean_expr]
        else:
            for pat, rule in self.clamps.items():
                if fnmatch.fnmatchcase(clean_expr, pat) or (
                    root_symbol and pat == root_symbol
                ):
                    matched_pat = pat
                    matched_rule = rule
                    break

        if not matched_rule:
            return value, None, None

        fval = float(value)
        lo = matched_rule.get("min")
        hi = matched_rule.get("max")
        action = matched_rule.get("action", "clamp")

        out_of_bounds = (lo is not None and fval < lo) or (hi is not None and fval > hi)
        if not out_of_bounds:
            return value, None, None

        if action == "reject":
            return (
                value,
                None,
                f"Value {value} for '{clean_expr}' violates policy clamp [{lo}, {hi}] (rule '{matched_pat}', action=reject).",
            )

        clamped = fval
        if lo is not None and clamped < lo:
            clamped = lo
        if hi is not None and clamped > hi:
            clamped = hi
        warn = f"Policy clamp '{matched_pat}' adjusted '{clean_expr}' value {value} -> {clamped} (bounds [{lo}, {hi}])."
        return clamped, warn, None


# =========================================================================
# CORE HEADLESS DEBUGGER ENGINE
# =========================================================================

class HeadlessDebuggerCore:
    """
    Stateful headless RISC-V debug & analysis coordinator.
    Enforces process-level JTAG serialization, non-SBA micro-halt slicing,
    halted-target preservation, server-side waveform storage, and write rollback.
    """

    MAX_READS_PER_HALT = 16
    MAX_WORDS_PER_SLICE = 128
    MAX_HALT_SLICE_MS = 45.0
    HALT_BREATHER_S = 0.003
    MAX_JTAG_DUTY_FRAC = 0.65
    MAX_STORED_CAPTURES = 64

    def __init__(
        self,
        write_policy: WritePolicy,
        ocd_host: str = "127.0.0.1",
        ocd_port: int = 6666,
        target_hart: Optional[str] = None,
        context_snapshot_path: Optional[str] = None,
    ):
        self.jtag_lock = threading.RLock()
        self.write_policy = write_policy
        self.ocd_host = ocd_host
        self.ocd_port = int(ocd_port)
        self.target_hart = target_hart
        self.ocd_cfg_path: Optional[str] = None
        self.source_roots: List[str] = []

        self._symbol_sources: Dict[str, Dict[str, Any]] = {}
        self.symbol_table: Dict[str, str] = {}
        self.var_symbols: Dict[str, str] = {}
        self.func_symbols: Dict[str, str] = {}
        self.lst_table: Dict[str, str] = {}
        self.addr_to_line: Dict[int, str] = {}
        self.lst_meta: Dict[str, Any] = {}
        self.elf_info: Dict[str, Any] = {}
        self.elf_sections: List[Dict[str, Any]] = []
        self.volatile_dies: set = set()
        self.const_dies: set = set()
        self.var_decl_locs: Dict[str, Tuple[int, int]] = {}
        self.dwarf_line_files: Dict[str, str] = {}  # basename -> full path hint
        self.build_warnings: List[str] = []

        self._source_file_cache: Dict[str, str] = {}
        self._captures: "OrderedDict[str, Dict[str, Any]]" = OrderedDict()
        self._capture_seq = 0

        # Rollback & write audit state
        self._tx_seq = 0
        self._transactions: List[Dict[str, Any]] = []
        # Keyed by resolved hex address -> baseline record captured BEFORE first session write
        self._initial_baseline: Dict[str, Dict[str, Any]] = {}

        # Optional lightweight handoff file from a human-started session
        snap_candidate = context_snapshot_path or (
            "mcp_context_snapshot.json" if os.path.isfile("mcp_context_snapshot.json") else None
        )
        if snap_candidate and os.path.isfile(snap_candidate):
            try:
                with open(snap_candidate, "r", encoding="utf-8") as f:
                    snap = json.load(f)
                self.load_firmware_context(
                    elf_path=snap.get("elf_path"),
                    map_path=snap.get("map_path"),
                    lst_path=snap.get("lst_path"),
                    ocd_cfg_path=snap.get("ocd_cfg_path"),
                    source_roots=snap.get("source_roots") or [],
                    ocd_host=snap.get("ocd_host", self.ocd_host),
                    ocd_port=int(snap.get("ocd_port", self.ocd_port)),
                    target_hart=snap.get("target_hart", self.target_hart),
                )
            except Exception as e:
                _log_stderr(f"Ignored context snapshot '{snap_candidate}': {e}")

    # ---------------------------------------------------------------------
    # INTERNAL SYMBOL, SECTION & SOURCE FILE HELPERS
    # ---------------------------------------------------------------------

    def _extract_elf_section_summary(self, elf_path: str) -> Tuple[List[Dict[str, Any]], Dict[str, str]]:
        """Extracts allocatable ELF sections and DWARF file path hints."""
        sec_summary: List[Dict[str, Any]] = []
        dwarf_files: Dict[str, str] = {}
        with open(elf_path, "rb") as f:
            data = f.read()
        _, _, _, sections_by_idx, _ = _extract_elf_sections(data)
        for sec in sections_by_idx:
            name = sec.get("name") or ""
            sz = int(sec.get("size") or 0)
            flags = int(sec.get("flags") or 0)
            addr = int(sec.get("addr") or 0)
            if not name or sz <= 0:
                continue
            if not (flags & 0x2) and not name.startswith((".entry", ".text", ".data", ".bss", ".rodata", ".uncached")):
                continue
            low_n = name.lower()
            if any(k in low_n for k in (".heap", ".stack")):
                kind = "stack_heap"
            elif (flags & 0x4) or any(k in low_n for k in (".entry", ".text", ".init", ".fini", ".ram_code", ".itim", ".vector")):
                kind = "exec"
            elif not (flags & 0x1) and any(k in low_n for k in (".rodata", ".srodata")):
                kind = "rodata"
            else:
                kind = "var"
            sec_summary.append(
                {
                    "name": name,
                    "addr": f"0x{addr:08X}",
                    "addr_int": addr,
                    "size": sz,
                    "flags": f"0x{flags:X}",
                    "writable": bool(flags & 0x1) or ("rodata" not in low_n and kind == "var"),
                    "kind": kind,
                }
            )

        # Also harvest candidate source directories near the ELF binary
        elf_dir = os.path.dirname(os.path.abspath(elf_path))
        for root_cand in (elf_dir, os.path.abspath(os.path.join(elf_dir, ".."))):
            if os.path.isdir(root_cand):
                for dirpath, dirnames, filenames in os.walk(root_cand):
                    dirnames[:] = [
                        d for d in dirnames
                        if not d.startswith(".") and d.lower() not in ("debug", "release", "__pycache__", "build")
                    ][:24]
                    for fn in filenames:
                        if fn.lower().endswith((".c", ".h", ".cpp", ".hpp", ".s")):
                            dwarf_files.setdefault(fn, os.path.join(dirpath, fn))
        return sec_summary, dwarf_files

    def _refresh_if_recompiled(self) -> None:
        """Reloads any tracked .elf/.map/.lst file whose mtime changed on disk."""
        changed = False
        for kind, src in list(self._symbol_sources.items()):
            fp = src.get("filepath")
            if not fp or not os.path.isfile(fp):
                continue
            cur_mtime = os.path.getmtime(fp)
            if abs(cur_mtime - src.get("mtime", 0.0)) > 0.01:
                try:
                    if kind == "elf":
                        self._load_single_elf(fp)
                    elif kind == "map":
                        self._load_single_map(fp)
                    elif kind == "lst":
                        self._load_single_lst(fp)
                    changed = True
                except Exception as e:
                    _log_stderr(f"Auto-reload of '{fp}' failed: {e}")
        if changed:
            self._rebuild_merged_tables()

    def _load_single_elf(self, elf_path: str) -> None:
        abs_p = os.path.abspath(elf_path)
        info = parse_elf_file(abs_p)
        info["mtime"] = os.path.getmtime(abs_p)
        sec_summary, dwarf_files = self._extract_elf_section_summary(abs_p)
        vol_dies, const_dies, decl_locs = _scan_dwarf_qualifier_tags(abs_p)
        info["_sec_summary"] = sec_summary
        info["_dwarf_files"] = dwarf_files
        info["_vol_dies"] = vol_dies
        info["_const_dies"] = const_dies
        info["_decl_locs"] = decl_locs
        self._symbol_sources["elf"] = info

    def _load_single_map(self, map_path: str) -> None:
        abs_p = os.path.abspath(map_path)
        sym_all, sym_vars, sym_funcs = parse_map_file(abs_p)
        self._symbol_sources["map"] = {
            "filepath": abs_p,
            "mtime": os.path.getmtime(abs_p),
            "symbol_table": sym_all,
            "var_symbols": sym_vars,
            "func_symbols": sym_funcs,
        }

    def _load_single_lst(self, lst_path: str) -> None:
        abs_p = os.path.abspath(lst_path)
        lst_tbl, addr_map, lmeta = parse_lst_file_detailed(abs_p)
        fn_syms = {fn: f"0x{addr:08X}" for fn, addr in lmeta.get("func_entries", {}).items()}
        self._symbol_sources["lst"] = {
            "filepath": abs_p,
            "mtime": os.path.getmtime(abs_p),
            "symbol_table": fn_syms,
            "lst_table": lst_tbl,
            "addr_to_line": addr_map,
            "lst_meta": lmeta,
        }

    def _rebuild_merged_tables(self) -> None:
        warnings: List[str] = []
        sources = list(self._symbol_sources.items())
        for i in range(len(sources)):
            k1, s1 = sources[i]
            for j in range(i + 1, len(sources)):
                k2, s2 = sources[j]
                dt_min = abs(s1["mtime"] - s2["mtime"]) / 60.0
                if dt_min > 5.0:
                    warnings.append(
                        f"Timestamp difference ({dt_min:.1f} min) between {k1} "
                        f"('{os.path.basename(s1['filepath'])}') and {k2} ('{os.path.basename(s2['filepath'])}')."
                    )
                syms1 = s1.get("symbol_table") or {}
                syms2 = s2.get("symbol_table") or {}
                shared = sorted(set(syms1.keys()) & set(syms2.keys()))
                for sym in shared:
                    if syms1[sym] != syms2[sym]:
                        warnings.append(
                            f"Symbol address mismatch on '{sym}': {k1}={syms1[sym]} vs {k2}={syms2[sym]} (ELF takes priority)."
                        )
                        break

        elf_src = self._symbol_sources.get("elf")
        map_src = self._symbol_sources.get("map")
        lst_src = self._symbol_sources.get("lst")

        sym_all: Dict[str, str] = {}
        sym_vars: Dict[str, str] = {}
        sym_funcs: Dict[str, str] = {}

        if map_src:
            sym_all.update(map_src["symbol_table"])
            sym_vars.update(map_src["var_symbols"])
            sym_funcs.update(map_src["func_symbols"])
        if elf_src:
            sym_all.update(elf_src["symbol_table"])
            sym_vars.update(elf_src["var_symbols"])
            sym_funcs.update(elf_src["func_symbols"])

        lst_tbl: Dict[str, str] = {}
        addr_to_line: Dict[int, str] = {}
        merged_meta: Dict[str, Any] = {
            "addr_to_line": {},
            "addr_to_asm": {},
            "addr_to_func": {},
            "func_entries": {},
            "line_to_src": {},
            "sorted_addrs": [],
        }

        if lst_src:
            lst_tbl.update(lst_src["lst_table"])
            addr_to_line.update(lst_src["addr_to_line"])
            lmeta = lst_src["lst_meta"]
            merged_meta["addr_to_asm"].update(lmeta.get("addr_to_asm", {}))
            merged_meta["addr_to_func"].update(lmeta.get("addr_to_func", {}))
            merged_meta["func_entries"].update(lmeta.get("func_entries", {}))
            merged_meta["line_to_src"].update(lmeta.get("line_to_src", {}))

        if elf_src:
            if elf_src.get("has_dwarf_lines"):
                lst_tbl.update(elf_src["lst_table"])
                addr_to_line.update(elf_src["addr_to_line"])
                emeta = elf_src["lst_meta"]
                merged_meta["addr_to_func"].update(emeta.get("addr_to_func", {}))
                merged_meta["func_entries"].update(emeta.get("func_entries", {}))
                for k, v in emeta.get("line_to_src", {}).items():
                    merged_meta["line_to_src"].setdefault(k, v)
            else:
                emeta = elf_src["lst_meta"]
                merged_meta["addr_to_func"].update(emeta.get("addr_to_func", {}))
                merged_meta["func_entries"].update(emeta.get("func_entries", {}))
            if not elf_src.get("has_dwarf_types"):
                warnings.append("Loaded .elf has no DWARF type info (compile with '-g' for struct/pointer layout).")

        all_addrs = set(addr_to_line.keys()) | set(merged_meta["addr_to_asm"].keys())
        merged_meta["addr_to_line"] = addr_to_line
        merged_meta["sorted_addrs"] = sorted(all_addrs)

        self.symbol_table = sym_all
        self.var_symbols = sym_vars
        self.func_symbols = sym_funcs
        self.lst_table = lst_tbl
        self.addr_to_line = addr_to_line
        self.lst_meta = merged_meta
        self.elf_info = elf_src or {}
        self.elf_sections = list(elf_src.get("_sec_summary", [])) if elf_src else []
        self.volatile_dies = set(elf_src.get("_vol_dies", set())) if elf_src else set()
        self.const_dies = set(elf_src.get("_const_dies", set())) if elf_src else set()
        self.var_decl_locs = dict(elf_src.get("_decl_locs", {})) if elf_src else {}
        self.dwarf_line_files = dict(elf_src.get("_dwarf_files", {})) if elf_src else {}
        self.build_warnings = warnings
        self._source_file_cache.clear()

        set_active_elf_info(self.elf_info)
        set_active_lst_meta(self.lst_meta)

    def _section_for_addr(self, addr_int: Optional[int]) -> Optional[Dict[str, Any]]:
        if addr_int is None:
            return None
        for sec in self.elf_sections:
            lo = sec["addr_int"]
            hi = lo + sec["size"]
            if lo <= addr_int < hi:
                return sec
        return None

    def _is_uncached_addr(self, addr_int: Optional[int], section_name: Optional[str]) -> bool:
        if section_name and "uncached" in section_name.lower():
            return True
        # PolarFire Mi-V conventional uncached LSRAM / fabric aperture (0x60000000..0x6FFFFFFF)
        if addr_int is not None and (0x60000000 <= addr_int <= 0x6FFFFFFF):
            return True
        return False

    def _find_source_file(self, file_hint: str) -> Optional[str]:
        if not file_hint:
            return None
        norm_hint = file_hint.replace("\\", "/").strip()
        if norm_hint in self._source_file_cache:
            return self._source_file_cache[norm_hint]

        if os.path.isabs(file_hint) and os.path.isfile(file_hint):
            abs_f = os.path.abspath(file_hint)
            self._source_file_cache[norm_hint] = abs_f
            return abs_f

        bname = os.path.basename(norm_hint)
        search_dirs = list(self.source_roots)
        if self.elf_info.get("filepath"):
            elf_dir = os.path.dirname(os.path.abspath(self.elf_info["filepath"]))
            search_dirs.extend([elf_dir, os.path.abspath(os.path.join(elf_dir, ".."))])
        search_dirs.append(os.getcwd())

        for root in search_dirs:
            if not root or not os.path.isdir(root):
                continue
            direct = os.path.join(root, file_hint)
            if os.path.isfile(direct):
                abs_f = os.path.abspath(direct)
                self._source_file_cache[norm_hint] = abs_f
                return abs_f
            by_base = os.path.join(root, bname)
            if os.path.isfile(by_base):
                abs_f = os.path.abspath(by_base)
                self._source_file_cache[norm_hint] = abs_f
                return abs_f
            # Bounded walk under explicit source_roots
            for dirpath, dirnames, filenames in os.walk(root):
                dirnames[:] = [d for d in dirnames if not d.startswith(".") and d != "__pycache__"][:30]
                if bname in filenames:
                    cand = os.path.abspath(os.path.join(dirpath, bname))
                    if norm_hint.endswith(bname):
                        self._source_file_cache[norm_hint] = cand
                        return cand

        if bname in self.dwarf_line_files and os.path.isfile(self.dwarf_line_files[bname]):
            abs_f = os.path.abspath(self.dwarf_line_files[bname])
            self._source_file_cache[norm_hint] = abs_f
            return abs_f

        return None

    def _audit_symbol_in_source(
        self,
        root_sym: Optional[str],
        addr_int: Optional[int],
        sec_name: Optional[str],
        is_volatile_dwarf: bool,
    ) -> Dict[str, Any]:
        in_uncached = self._is_uncached_addr(addr_int, sec_name)
        found_decl = False
        is_vol_src = False
        decl_loc = None

        if root_sym:
            # Search candidate C/H files under source_roots & DWARF file map
            candidate_files: List[str] = []
            seen_f: set = set()
            for root in self.source_roots:
                if os.path.isdir(root):
                    for dp, dns, fns in os.walk(root):
                        dns[:] = [d for d in dns if not d.startswith(".")][:25]
                        for fn in fns:
                            if fn.lower().endswith((".c", ".h", ".cpp", ".hpp")):
                                fp = os.path.abspath(os.path.join(dp, fn))
                                if fp not in seen_f:
                                    seen_f.add(fp)
                                    candidate_files.append(fp)
            for fp in self.dwarf_line_files.values():
                afp = os.path.abspath(fp)
                if afp not in seen_f and os.path.isfile(afp):
                    seen_f.add(afp)
                    candidate_files.append(afp)

            decl_re = re.compile(
                rf"^\s*(?!return\b|if\b|while\b|for\b|switch\b)(?:[a-zA-Z_][\w\s\*\(\)\"\.]*?)\b{re.escape(root_sym)}\b\s*(?:\[[^;]*\])?\s*(?:=|;)"
            )
            for fp in candidate_files[:80]:
                try:
                    with open(fp, "r", encoding="utf-8", errors="ignore") as sf:
                        for lnum, line in enumerate(sf, start=1):
                            stripped = line.strip()
                            if not stripped or stripped.startswith(("//", "/*", "*")):
                                continue
                            if root_sym not in line:
                                continue
                            if decl_re.search(line):
                                is_extern = bool(re.match(r"^\s*extern\b", stripped))
                                if not found_decl or not is_extern:
                                    found_decl = True
                                    decl_loc = f"{os.path.basename(fp)}:{lnum}"
                                    if re.search(r"\b(volatile|__IO|__IOM|__I|__O)\b", line):
                                        is_vol_src = True
                                    if not is_extern:
                                        break
                except Exception:
                    pass
                if found_decl and decl_loc and not is_vol_src and is_volatile_dwarf:
                    break

        if not found_decl and root_sym and root_sym in self.var_decl_locs:
            _, dl = self.var_decl_locs[root_sym]
            found_decl = True
            decl_loc = f"line:{dl}"

        return {
            "found_decl": found_decl or bool(is_volatile_dwarf),
            "is_volatile": bool(is_volatile_dwarf or is_vol_src),
            "volatile_via_dwarf": bool(is_volatile_dwarf),
            "in_uncached_region": in_uncached,
            "decl_loc": decl_loc,
        }

    # ---------------------------------------------------------------------
    # OPENOCD CONNECTION & TARGET HART HELPERS
    # ---------------------------------------------------------------------

    def _open_ocd(self, timeout: float = 2.5, connect_timeout: float = 0.35) -> OpenOCDSession:
        return OpenOCDSession(
            host=self.ocd_host,
            port=self.ocd_port,
            timeout=timeout,
            connect_timeout=connect_timeout,
        )

    def _select_hart_if_needed(self, ocd: OpenOCDSession, target_hart: Optional[str]) -> str:
        eff_hart = (target_hart or self.target_hart or "").strip()
        if eff_hart:
            resp = (ocd.send(f"targets {eff_hart}") or "").strip()
            if any(err in resp.lower() for err in ("invalid target", "error:", "no target")):
                raise RuntimeError(f"OpenOCD rejected target_hart '{eff_hart}': {resp}")
        cur = (ocd.send("target current") or "").strip()
        return cur or eff_hart or "default"

    @staticmethod
    def _query_active_triggers(ocd: OpenOCDSession) -> List[Dict[str, Any]]:
        triggers: List[Dict[str, Any]] = []
        bp_out = ocd.send("bp") or ""
        for line in bp_out.splitlines():
            m = re.search(r"0x([0-9a-fA-F]+)\s*,\s*(0x[0-9a-fA-F]+|\d+)", line)
            if m:
                addr_int = int(m.group(1), 16)
                triggers.append({"kind": "breakpoint", "addr": f"0x{addr_int:08X}", "raw": line.strip()})
            else:
                m2 = re.match(r"^\s*0x([0-9a-fA-F]+)\b", line)
                if m2:
                    addr_int = int(m2.group(1), 16)
                    triggers.append({"kind": "breakpoint", "addr": f"0x{addr_int:08X}", "raw": line.strip()})

        wp_out = ocd.send("wp") or ""
        for line in wp_out.splitlines():
            m_wp = re.search(r"address:\s*0x([0-9a-fA-F]+).*?(?:len|length):\s*(0x[0-9a-fA-F]+|\d+).*?(?:r/w|type|access)\s*[:=]?\s*([rwa0-9]+)", line, re.IGNORECASE)
            if m_wp:
                addr_int = int(m_wp.group(1), 16)
                triggers.append(
                    {
                        "kind": "watchpoint",
                        "addr": f"0x{addr_int:08X}",
                        "access": m_wp.group(3).lower(),
                        "raw": line.strip(),
                    }
                )
            else:
                m2 = re.search(r"0x([0-9a-fA-F]+)", line)
                if m2 and ("watch" in line.lower() or "r/w" in line.lower() or "len" in line.lower()):
                    addr_int = int(m2.group(1), 16)
                    triggers.append({"kind": "watchpoint", "addr": f"0x{addr_int:08X}", "raw": line.strip()})
        return triggers

    # =====================================================================
    # GROUP A — CONTEXT, CONFIG & C SOURCE CORRELATION
    # =====================================================================

    def load_firmware_context(
        self,
        elf_path: Optional[str] = None,
        map_path: Optional[str] = None,
        lst_path: Optional[str] = None,
        ocd_cfg_path: Optional[str] = None,
        source_roots: Optional[Sequence[str]] = None,
        ocd_host: str = "127.0.0.1",
        ocd_port: int = 6666,
        target_hart: Optional[str] = None,
    ) -> Dict[str, Any]:
        try:
            if ocd_host:
                self.ocd_host = str(ocd_host).strip()
            if ocd_port:
                self.ocd_port = int(ocd_port)
            if target_hart is not None:
                self.target_hart = str(target_hart).strip() or None

            if ocd_cfg_path is not None:
                if ocd_cfg_path.strip():
                    if not os.path.isfile(ocd_cfg_path):
                        return {"ok": False, "error": f"ocd_cfg_path not found: {ocd_cfg_path!r}"}
                    self.ocd_cfg_path = os.path.abspath(ocd_cfg_path)
                else:
                    self.ocd_cfg_path = None

            if source_roots is not None:
                valid_roots: List[str] = []
                for sr in source_roots:
                    if sr and os.path.isdir(sr):
                        valid_roots.append(os.path.abspath(sr))
                    elif sr:
                        return {"ok": False, "error": f"source_roots directory not found: {sr!r}"}
                self.source_roots = valid_roots

            if elf_path:
                if not os.path.isfile(elf_path):
                    return {"ok": False, "error": f"elf_path not found: {elf_path!r}"}
                self._load_single_elf(elf_path)

            if map_path:
                if not os.path.isfile(map_path):
                    return {"ok": False, "error": f"map_path not found: {map_path!r}"}
                self._load_single_map(map_path)

            if lst_path:
                if not os.path.isfile(lst_path):
                    return {"ok": False, "error": f"lst_path not found: {lst_path!r}"}
                self._load_single_lst(lst_path)

            self._rebuild_merged_tables()

            arch_bits = (self.elf_info.get("addr_size", 4) * 8) if self.elf_info else 32
            loaded_sources = {
                "elf": self._symbol_sources["elf"]["filepath"] if "elf" in self._symbol_sources else None,
                "map": self._symbol_sources["map"]["filepath"] if "map" in self._symbol_sources else None,
                "lst": self._symbol_sources["lst"]["filepath"] if "lst" in self._symbol_sources else None,
                "ocd_cfg": self.ocd_cfg_path,
            }
            counts = {
                "vars": len(self.var_symbols),
                "funcs": len(self.func_symbols),
                "dwarf_lines": len(self.lst_table),
                "structs": int(self.elf_info.get("struct_count", 0)) if self.elf_info else 0,
            }
            public_sections = [
                {
                    "name": s["name"],
                    "addr": s["addr"],
                    "size": s["size"],
                    "kind": s["kind"],
                    "writable": s["writable"],
                }
                for s in self.elf_sections
            ]

            return {
                "ok": True,
                "arch_bits": arch_bits,
                "ocd_endpoint": f"{self.ocd_host}:{self.ocd_port}",
                "target_hart": self.target_hart,
                "source_roots": list(self.source_roots),
                "loaded_sources": loaded_sources,
                "counts": counts,
                "sections": public_sections,
                "build_warnings": list(self.build_warnings),
                "write_policy": self.write_policy.to_summary_dict(),
                "error": None,
            }
        except Exception as e:
            return {
                "ok": False,
                "arch_bits": None,
                "loaded_sources": {},
                "counts": {},
                "sections": [],
                "build_warnings": [],
                "write_policy": self.write_policy.to_summary_dict(),
                "error": str(e),
            }

    def get_riscv_config(
        self,
        include_cfg_text: bool = False,
        target_hart: Optional[str] = None,
    ) -> Dict[str, Any]:
        cfg_text: Optional[str] = None
        parsed_targets: List[str] = []
        smp_enabled = False
        hints: Dict[str, Any] = {
            "ocd_host": self.ocd_host,
            "ocd_port": self.ocd_port,
            "adapter_driver": None,
            "adapter_speed_khz": None,
            "transport": None,
            "prefer_sba": None,
            "mem_access_order": None,
            "non_sba_micro_halt_required": True,
            "live_ocd_queried": False,
        }

        if self.ocd_cfg_path and os.path.isfile(self.ocd_cfg_path):
            try:
                with open(self.ocd_cfg_path, "r", encoding="utf-8", errors="ignore") as f:
                    raw_cfg = f.read()
                if include_cfg_text:
                    cfg_text = raw_cfg

                for raw_line in raw_cfg.splitlines():
                    line = raw_line.split("#", 1)[0].strip()
                    if not line:
                        continue
                    m_drv = re.match(r"^(?:adapter\s+driver|interface)\s+(\S+)", line)
                    if m_drv:
                        hints["adapter_driver"] = m_drv.group(1)
                    m_spd = re.match(r"^adapter\s+speed\s+(\d+)", line)
                    if m_spd:
                        hints["adapter_speed_khz"] = int(m_spd.group(1))
                    m_tr = re.match(r"^transport\s+select\s+(\S+)", line)
                    if m_tr:
                        hints["transport"] = m_tr.group(1)
                    m_tc = re.match(r"^target\s+create\s+(\S+)\s+(\S+)", line)
                    if m_tc:
                        t_name = m_tc.group(1)
                        if not t_name.startswith("$"):
                            parsed_targets.append(t_name)
                    if re.match(r"^target\s+smp\b", line):
                        smp_enabled = True
                    m_sba = re.match(r"^riscv\s+set_prefer_sba\s+(\S+)", line)
                    if m_sba:
                        val_s = m_sba.group(1).lower()
                        hints["prefer_sba"] = val_s in ("on", "1", "true", "yes")
                    m_ma = re.match(r"^riscv\s+set_mem_access\s+(.+)$", line)
                    if m_ma:
                        order = m_ma.group(1).split()
                        hints["mem_access_order"] = order
                        hints["non_sba_micro_halt_required"] = ("sysbus" not in [x.lower() for x in order])
            except Exception as e:
                return {
                    "ok": False,
                    "cfg_path": self.ocd_cfg_path,
                    "targets": [],
                    "current_target": None,
                    "smp_enabled": False,
                    "sba_or_access_hints": hints,
                    "cfg_text": None,
                    "error": f"Failed reading ocd_cfg_path: {e}",
                }

        live_targets: List[str] = []
        current_target: Optional[str] = None
        with self.jtag_lock:
            try:
                with self._open_ocd(timeout=1.8, connect_timeout=0.3) as ocd:
                    current_target = self._select_hart_if_needed(ocd, target_hart)
                    tnames_raw = (ocd.send("target names") or "").strip()
                    if tnames_raw:
                        live_targets = [t for t in tnames_raw.split() if t]
                    spd_raw = (ocd.send("adapter speed") or "").strip()
                    m_live_spd = re.search(r"(\d+)", spd_raw)
                    if m_live_spd and hints["adapter_speed_khz"] is None:
                        hints["adapter_speed_khz"] = int(m_live_spd.group(1))
                    hints["live_ocd_queried"] = True
            except Exception as e:
                hints["live_ocd_note"] = f"OpenOCD port {self.ocd_port} not currently connected ({e})"

        final_targets = live_targets or parsed_targets
        if not current_target and (target_hart or self.target_hart):
            current_target = target_hart or self.target_hart
        elif not current_target and final_targets:
            current_target = final_targets[0]

        if hints["prefer_sba"] is True and hints["mem_access_order"] is None:
            hints["non_sba_micro_halt_required"] = False

        return {
            "ok": True,
            "cfg_path": self.ocd_cfg_path,
            "targets": final_targets,
            "current_target": current_target,
            "smp_enabled": smp_enabled,
            "sba_or_access_hints": hints,
            "cfg_text": cfg_text,
            "error": None,
        }

    def query_symbols_and_types(
        self,
        query: str = "",
        kind: str = "all",
        expressions: Optional[Sequence[str]] = None,
        limit: int = 50,
    ) -> Dict[str, Any]:
        self._refresh_if_recompiled()
        lim = max(1, min(500, int(limit or 50)))
        kind_norm = (kind or "all").strip().lower()
        if kind_norm not in ("all", "vars", "funcs", "structs"):
            return {"ok": False, "matches": {}, "resolved_expressions": [], "error": f"Invalid kind '{kind}'."}

        q_str = (query or "").strip()
        if q_str:
            try:
                pat = re.compile(q_str, re.IGNORECASE)
            except re.error:
                pat = re.compile(re.escape(q_str), re.IGNORECASE)
        else:
            pat = None

        def _matches_q(name: str) -> bool:
            return True if pat is None else bool(pat.search(name))

        types = self.elf_info.get("types") or {}
        var_types = self.elf_info.get("var_types") or {}

        matched_vars: List[Dict[str, Any]] = []
        if kind_norm in ("all", "vars"):
            for vname in sorted(self.var_symbols.keys()):
                if not _matches_q(vname):
                    continue
                vaddr = self.var_symbols[vname]
                addr_int = int(vaddr, 16)
                t_ref = var_types.get(vname)
                sec = self._section_for_addr(addr_int)
                matched_vars.append(
                    {
                        "name": vname,
                        "addr": vaddr,
                        "c_type": _format_c_type(types, t_ref, self.volatile_dies, self.const_dies)
                        if t_ref is not None
                        else "unknown",
                        "byte_size": get_dwarf_type_size(types, t_ref) if t_ref is not None else None,
                        "section": sec["name"] if sec else None,
                    }
                )
                if len(matched_vars) >= lim:
                    break

        matched_funcs: List[Dict[str, Any]] = []
        if kind_norm in ("all", "funcs"):
            for fname in sorted(self.func_symbols.keys()):
                if not _matches_q(fname):
                    continue
                faddr = self.func_symbols[fname]
                f_int = int(faddr, 16)
                matched_funcs.append(
                    {
                        "name": fname,
                        "addr": faddr,
                        "file_line": self.addr_to_line.get(f_int),
                    }
                )
                if len(matched_funcs) >= lim:
                    break

        matched_structs: List[Dict[str, Any]] = []
        if kind_norm in ("all", "structs") and types:
            seen_structs: set = set()
            for t in types.values():
                if t.get("kind") not in ("struct", "union") or not t.get("members"):
                    continue
                sname = t.get("name") or f"<anonymous_{t['kind']}>"
                skey = (t["kind"], sname)
                if skey in seen_structs or not _matches_q(sname):
                    continue
                seen_structs.add(skey)
                members_out = []
                for m_name, m_off, m_tref, m_bits in t.get("members", []):
                    members_out.append(
                        {
                            "name": m_name or "<anon>",
                            "offset": m_off,
                            "c_type": _format_c_type(types, m_tref, self.volatile_dies, self.const_dies),
                            "byte_size": get_dwarf_type_size(types, m_tref) if m_tref is not None else None,
                            "bit_size": m_bits,
                        }
                    )
                matched_structs.append(
                    {
                        "kind": t["kind"],
                        "name": sname,
                        "byte_size": t.get("byte_size", 0),
                        "members": members_out,
                    }
                )
                if len(matched_structs) >= lim:
                    break

        resolved_exprs: List[Dict[str, Any]] = []
        for expr in (expressions or []):
            plan, err = plan_c_expression(
                expr,
                symbol_table=self.symbol_table,
                var_symbols=self.var_symbols,
                func_symbols=self.func_symbols,
                elem_bytes=4,
                lst_table=self.lst_table,
                elf_info=self.elf_info,
            )
            if not plan:
                resolved_exprs.append({"expr": expr, "ok": False, "error": err})
                continue

            t_info = _resolve_expression_type_info(expr, self.elf_info, self.volatile_dies, self.const_dies)
            addr_int = int(plan["static_addr"], 16) if plan["is_static"] and plan["static_addr"] else plan["base_addr"]
            sec = self._section_for_addr(addr_int)
            sec_name = sec["name"] if sec else None
            audit = self._audit_symbol_in_source(
                root_sym=t_info["root_symbol"],
                addr_int=addr_int,
                sec_name=sec_name,
                is_volatile_dwarf=t_info["is_volatile_dwarf"],
            )
            resolved_exprs.append(
                {
                    "expr": expr,
                    "ok": True,
                    "is_static": plan["is_static"],
                    "static_addr": plan["static_addr"],
                    "base_addr": f"0x{plan['base_addr']:08X}",
                    "steps": [list(s) for s in plan["steps"]],
                    "c_type": t_info["c_type"] or plan.get("suggested_type") or "unknown",
                    "var_type": t_info["scalar_var_type"] or plan.get("suggested_type") or "uint32",
                    "widget_type": plan.get("suggested_type"),
                    "byte_size": t_info["byte_size"],
                    "array_count": t_info["array_count"],
                    "bit_size": plan.get("bit_size"),
                    "section": sec_name,
                    "source_audit": audit,
                }
            )

        return {
            "ok": True,
            "matches": {
                "vars": matched_vars,
                "funcs": matched_funcs,
                "structs": matched_structs,
            },
            "resolved_expressions": resolved_exprs,
            "error": None,
        }

    def inspect_source_context(
        self,
        function_name: Optional[str] = None,
        file_line: Optional[str] = None,
        pc_addr: Optional[str] = None,
        context_lines: int = 15,
    ) -> Dict[str, Any]:
        self._refresh_if_recompiled()
        radius = max(1, min(60, int(context_lines or 15)))

        if not any([function_name, file_line, pc_addr]):
            return {
                "ok": False,
                "resolved_file": None,
                "focus_line": None,
                "enclosing_function": None,
                "source_window": [],
                "referenced_global_symbols": [],
                "unmapped_identifiers": [],
                "error": "Provide at least one of function_name, file_line ('file.c:line'), or pc_addr ('0x...').",
            }

        target_pc: Optional[int] = None
        target_file_hint: Optional[str] = None
        focus_line: Optional[int] = None
        enclosing_fn: Optional[str] = None

        # 1. Resolve via pc_addr
        if pc_addr:
            try:
                target_pc = int(str(pc_addr).strip(), 0)
            except ValueError:
                return {
                    "ok": False,
                    "resolved_file": None,
                    "focus_line": None,
                    "enclosing_function": None,
                    "source_window": [],
                    "referenced_global_symbols": [],
                    "unmapped_identifiers": [],
                    "error": f"Invalid pc_addr: {pc_addr!r}",
                }

        # 2. Resolve via function_name
        if function_name and target_pc is None and not file_line:
            fn_clean = function_name.strip()
            fn_hex = self.func_symbols.get(fn_clean)
            if fn_hex is None and fn_clean in self.lst_meta.get("func_entries", {}):
                fn_hex = f"0x{self.lst_meta['func_entries'][fn_clean]:08X}"
            if fn_hex is not None:
                target_pc = int(fn_hex, 16)
                enclosing_fn = fn_clean
            else:
                # Fallback: search C source files directly for function definition even without ELF/MAP!
                hit_fp, hit_ln = self._search_c_function_in_sources(fn_clean)
                if hit_fp:
                    target_file_hint = hit_fp
                    focus_line = hit_ln
                    enclosing_fn = fn_clean
                else:
                    return {
                        "ok": False,
                        "resolved_file": None,
                        "focus_line": None,
                        "enclosing_function": None,
                        "source_window": [],
                        "referenced_global_symbols": [],
                        "unmapped_identifiers": [],
                        "error": f"Function '{fn_clean}' not found in loaded symbols or source_roots.",
                    }

        # 3. Resolve via file_line
        if file_line:
            if ":" not in file_line:
                return {
                    "ok": False,
                    "resolved_file": None,
                    "focus_line": None,
                    "enclosing_function": None,
                    "source_window": [],
                    "referenced_global_symbols": [],
                    "unmapped_identifiers": [],
                    "error": f"file_line must use 'filename.c:line' format (got {file_line!r}).",
                }
            f_part, l_part = file_line.rsplit(":", 1)
            try:
                focus_line = int(l_part.strip())
            except ValueError:
                return {
                    "ok": False,
                    "resolved_file": None,
                    "focus_line": None,
                    "enclosing_function": None,
                    "source_window": [],
                    "referenced_global_symbols": [],
                    "unmapped_identifiers": [],
                    "error": f"Invalid line number in file_line {file_line!r}.",
                }
            target_file_hint = f_part.strip()
            norm_fhint = target_file_hint.replace("\\", "/")
            bkey = f"{os.path.basename(norm_fhint)}:{focus_line}"
            if bkey in self.lst_table and target_pc is None:
                target_pc = int(self.lst_table[bkey], 16)

        # Map target_pc -> file_line & enclosing function
        if target_pc is not None:
            fn_base, fn_off = resolve_enclosing_function(target_pc, self.func_symbols, self.lst_meta)
            if fn_base:
                enclosing_fn = f"{fn_base}+0x{fn_off:X}" if fn_off > 0 else fn_base

            if focus_line is None:
                lk = self.addr_to_line.get(target_pc)
                if not lk and self.lst_meta.get("sorted_addrs"):
                    s_addrs = self.lst_meta["sorted_addrs"]
                    idx = bisect.bisect_left(s_addrs, target_pc)
                    for cand_i in (idx, idx - 1, idx + 1):
                        if 0 <= cand_i < len(s_addrs):
                            cand_a = s_addrs[cand_i]
                            if abs(cand_a - target_pc) <= 64 and cand_a in self.addr_to_line:
                                lk = self.addr_to_line[cand_a]
                                break
                if lk and ":" in lk:
                    f_part, l_part = lk.rsplit(":", 1)
                    target_file_hint = f_part
                    focus_line = int(l_part)

        resolved_path = self._find_source_file(target_file_hint) if target_file_hint else None
        base_fname = os.path.basename((resolved_path or target_file_hint or "").replace("\\", "/"))

        window: List[Dict[str, Any]] = []
        if resolved_path and focus_line is not None:
            try:
                with open(resolved_path, "r", encoding="utf-8", errors="ignore") as sf:
                    all_lines = sf.readlines()
                lo_ln = max(1, focus_line - radius)
                hi_ln = min(len(all_lines), focus_line + radius)
                for ln in range(lo_ln, hi_ln + 1):
                    key = f"{base_fname}:{ln}"
                    window.append(
                        {
                            "line": ln,
                            "code": all_lines[ln - 1].rstrip("\r\n"),
                            "addr": self.lst_table.get(key),
                            "is_focus": (ln == focus_line),
                        }
                    )
            except Exception as e:
                return {
                    "ok": False,
                    "resolved_file": resolved_path,
                    "focus_line": focus_line,
                    "enclosing_function": enclosing_fn,
                    "source_window": [],
                    "referenced_global_symbols": [],
                    "unmapped_identifiers": [],
                    "error": f"Failed reading source file '{resolved_path}': {e}",
                }
        elif base_fname and focus_line is not None and self.lst_meta.get("line_to_src"):
            # Fallback to snippets embedded in .lst / DWARF cache if source file isn't mounted locally
            line_to_src = self.lst_meta["line_to_src"]
            lo_ln = max(1, focus_line - radius)
            hi_ln = focus_line + radius
            for ln in range(lo_ln, hi_ln + 1):
                key = f"{base_fname}:{ln}"
                if key in line_to_src or key in self.lst_table:
                    window.append(
                        {
                            "line": ln,
                            "code": line_to_src.get(key, "<source line not cached in .lst>"),
                            "addr": self.lst_table.get(key),
                            "is_focus": (ln == focus_line),
                        }
                    )

        if not window:
            return {
                "ok": False,
                "resolved_file": resolved_path or target_file_hint,
                "focus_line": focus_line,
                "enclosing_function": enclosing_fn,
                "source_window": [],
                "referenced_global_symbols": [],
                "unmapped_identifiers": [],
                "error": (
                    "Could not resolve C source lines (ensure firmware was compiled with '-g' / load .lst, "
                    "and pass source_roots in load_firmware_context if source files moved)."
                ),
            }

        # Extract referenced global symbols vs local/unmapped identifiers
        ref_globals: List[str] = []
        unmapped_idents: List[str] = []
        seen_g: set = set()
        seen_u: set = set()

        for row in window:
            # Strip comments and string literals before tokenizing identifiers
            code_clean = re.sub(r"//.*$", "", row["code"])
            code_clean = re.sub(r"\".*?\"", "", code_clean)
            for tok in re.findall(r"\b[a-zA-Z_]\w*\b", code_clean):
                if tok in _C_KEYWORDS:
                    continue
                if tok in self.var_symbols or tok in self.func_symbols or tok in self.symbol_table:
                    if tok not in seen_g:
                        seen_g.add(tok)
                        ref_globals.append(tok)
                else:
                    if tok not in seen_u:
                        seen_u.add(tok)
                        unmapped_idents.append(tok)

        return {
            "ok": True,
            "resolved_file": resolved_path or base_fname,
            "focus_line": focus_line,
            "enclosing_function": enclosing_fn,
            "source_window": window,
            "referenced_global_symbols": ref_globals,
            "unmapped_identifiers": unmapped_idents[:60],
            "error": None,
        }

    def _search_c_function_in_sources(self, func_name: str) -> Tuple[Optional[str], Optional[int]]:
        fn_re = re.compile(rf"\b{re.escape(func_name)}\s*\([^;]*\)\s*\{{?")
        for root in self.source_roots:
            if not os.path.isdir(root):
                continue
            for dp, dns, fns in os.walk(root):
                dns[:] = [d for d in dns if not d.startswith(".")][:25]
                for fn in fns:
                    if not fn.lower().endswith((".c", ".cpp", ".h")):
                        continue
                    fp = os.path.abspath(os.path.join(dp, fn))
                    try:
                        with open(fp, "r", encoding="utf-8", errors="ignore") as sf:
                            for idx, line in enumerate(sf, start=1):
                                if func_name in line and not line.strip().startswith(("//", "*")) and fn_re.search(line):
                                    return fp, idx
                    except Exception:
                        pass
        return None, None

    # =====================================================================
    # GROUP B — LIVE TARGET STATUS & READS
    # =====================================================================

    def get_target_status(
        self,
        include_halt_source_window: bool = True,
        target_hart: Optional[str] = None,
    ) -> Dict[str, Any]:
        self._refresh_if_recompiled()
        with self.jtag_lock:
            try:
                with self._open_ocd(timeout=2.5, connect_timeout=0.35) as ocd:
                    cur_hart = self._select_hart_if_needed(ocd, target_hart)
                    raw_state = (ocd.send("[target current] curstate") or "").strip().lower()
                    triggers = self._query_active_triggers(ocd)
                    trigger_addrs = [t["addr"] for t in triggers]

                    if "halted" not in raw_state:
                        return {
                            "ok": True,
                            "connected": True,
                            "target_hart": cur_hart,
                            "state": raw_state or "unknown",
                            "active_hw_triggers": trigger_addrs,
                            "active_hw_triggers_detail": triggers,
                            "halt_context": None,
                            "error": None,
                        }

                    # Target IS already halted — inspect context WITHOUT resuming!
                    exec_ctx = inspect_halted_execution_context(
                        ocd,
                        func_symbols=self.func_symbols,
                        addr_to_line=self.addr_to_line,
                        lst_meta=self.lst_meta,
                    )
                    sp_int = read_riscv_reg(ocd, "sp")
                    pc_hex = exec_ctx["pc_hex"]
                    ra_hex = f"0x{exec_ctx['ra']:08X}" if exec_ctx.get("ra") is not None else None
                    sp_hex = f"0x{sp_int:08X}" if sp_int is not None else None

                    src_win: List[Dict[str, Any]] = []
                    ref_var_snapshot: Dict[str, Any] = {}
                    if include_halt_source_window and (exec_ctx.get("line_key") or exec_ctx.get("pc")):
                        src_res = self.inspect_source_context(
                            file_line=exec_ctx.get("line_key"),
                            pc_addr=pc_hex,
                            context_lines=6,
                        )
                        if src_res.get("ok"):
                            src_win = src_res["source_window"]
                            # Read up to 8 referenced scalar global variables while already halted
                            for gsym in src_res.get("referenced_global_symbols", []):
                                if gsym not in self.var_symbols or len(ref_var_snapshot) >= 8:
                                    continue
                                t_info = _resolve_expression_type_info(
                                    gsym, self.elf_info, self.volatile_dies, self.const_dies
                                )
                                vt = t_info.get("scalar_var_type")
                                if not vt and t_info.get("resolved_kind") in ("array", "struct", "union"):
                                    continue
                                vt = vt or "uint32"
                                eb = _var_type_elem_bytes(vt)
                                vaddr = self.var_symbols[gsym]
                                if eb > 1 and (int(vaddr, 16) % eb) != 0:
                                    continue
                                cmd = "mdb" if eb == 1 else ("mdh" if eb == 2 else "mdw")
                                words = _parse_ocd_md_words(ocd.send(f"{cmd} {vaddr}"))
                                if words:
                                    ref_var_snapshot[gsym] = _decode_raw_word(words[0], vt)

                    advisory = self._build_advisory_break_correlation(
                        exec_ctx=exec_ctx,
                        triggers=triggers,
                        ref_var_snapshot=ref_var_snapshot,
                    )

                    halt_context = {
                        "pc": pc_hex,
                        "ra": ra_hex,
                        "sp": sp_hex,
                        "function": exec_ctx.get("func_label") or None,
                        "file_line": exec_ctx.get("line_key"),
                        "src_line": exec_ctx.get("src_text"),
                        "asm": exec_ctx.get("asm_text"),
                        "insn_kind": exec_ctx.get("insn_kind"),
                        "next_preview": exec_ctx.get("next_preview_text"),
                        "source_window": src_win,
                        "advisory_break_correlation": advisory,
                    }

                    return {
                        "ok": True,
                        "connected": True,
                        "target_hart": cur_hart,
                        "state": raw_state,
                        "active_hw_triggers": trigger_addrs,
                        "active_hw_triggers_detail": triggers,
                        "halt_context": halt_context,
                        "error": None,
                    }
            except Exception as e:
                return {
                    "ok": False,
                    "connected": False,
                    "target_hart": target_hart or self.target_hart,
                    "state": "disconnected",
                    "active_hw_triggers": [],
                    "halt_context": None,
                    "error": f"OpenOCD connection failed ({self.ocd_host}:{self.ocd_port}): {e}",
                }

    def _build_advisory_break_correlation(
        self,
        exec_ctx: Dict[str, Any],
        triggers: List[Dict[str, Any]],
        ref_var_snapshot: Dict[str, Any],
    ) -> Dict[str, Any]:
        """Builds the structured advisory_only break correlation/guidance object."""
        pc_hex = exec_ctx["pc_hex"]
        matched_trig = next(
            (t for t in triggers if t.get("kind") == "breakpoint" and t.get("addr", "").upper() == pc_hex.upper()),
            None,
        )
        watch_trigs = [t for t in triggers if t.get("kind") == "watchpoint"]

        next_over = exec_ctx.get("next_over_pc")
        next_over_hex = f"0x{next_over:08X}" if isinstance(next_over, int) else None
        next_line = self.addr_to_line.get(next_over) if isinstance(next_over, int) else None

        if next_line:
            rec_trigger = {
                "type": "line",
                "target": next_line,
                "access": None,
                "resolved_addr": next_over_hex,
            }
            rationale = (
                f"Target is halted at {exec_ctx.get('line_key') or pc_hex}; human can step in GUI or arm "
                f"a hardware line breakpoint at {next_line} ({next_over_hex}) to verify post-line state."
            )
        elif exec_ctx.get("func_base"):
            fn = exec_ctx["func_base"]
            rec_trigger = {
                "type": "func",
                "target": fn,
                "access": None,
                "resolved_addr": self.func_symbols.get(fn),
            }
            rationale = f"Target is halted inside '{exec_ctx.get('func_label')}'; human retains step/resume control."
        else:
            rec_trigger = {
                "type": None,
                "target": pc_hex,
                "access": None,
                "resolved_addr": pc_hex,
            }
            rationale = "Target is halted at raw unmapped PC; load .elf/.lst for C line correlation."

        if matched_trig:
            stop_reason = f"PC matches active hardware breakpoint at {pc_hex}."
        elif watch_trigs:
            wp_addrs = ", ".join(w["addr"] for w in watch_trigs)
            stop_reason = f"Halted with active data watchpoint(s) armed at [{wp_addrs}] (or manual halt/step)."
        else:
            stop_reason = "Manual halt or single-step pause (no active hardware trigger at current PC)."

        return {
            "mode": "advisory_only",
            "recommended_trigger": rec_trigger,
            "rationale": rationale,
            "halt_snapshot": {
                "stop_correlation": stop_reason,
                "matched_hw_breakpoint": matched_trig["addr"] if matched_trig else None,
                "active_watchpoints": [w["addr"] for w in watch_trigs],
                "pc": pc_hex,
                "function": exec_ctx.get("func_label") or None,
                "file_line": exec_ctx.get("line_key"),
                "referenced_global_values": _json_safe(ref_var_snapshot),
            },
        }

    def _prepare_read_item(self, raw_item: Union[str, Dict[str, Any]]) -> Dict[str, Any]:
        if isinstance(raw_item, str):
            item = {"expr": raw_item, "var_type": "auto", "frac_bits": 0, "bitfields": None}
        elif isinstance(raw_item, dict):
            item = {
                "expr": str(raw_item.get("expr", "")).strip(),
                "var_type": str(raw_item.get("var_type", "auto") or "auto").strip().lower(),
                "frac_bits": int(raw_item.get("frac_bits", 0) or 0),
                "bitfields": raw_item.get("bitfields"),
            }
        else:
            raise ValueError(f"Invalid ReadItem: {raw_item!r}")

        expr = item["expr"]
        if not expr:
            return {**item, "ok": False, "status": "ERR", "error": "Empty expression."}

        req_vt = item["var_type"]
        if req_vt != "auto" and req_vt not in CONCRETE_VAR_TYPES:
            return {
                **item,
                "ok": False,
                "status": "ERR",
                "error": f"Unsupported var_type '{req_vt}'. Allowed: auto, {', '.join(CONCRETE_VAR_TYPES)}",
            }

        t_info = _resolve_expression_type_info(expr, self.elf_info, self.volatile_dies, self.const_dies)
        eff_vt = req_vt
        if eff_vt == "auto":
            eff_vt = t_info.get("scalar_var_type") or "uint32"

        eb = _var_type_elem_bytes(eff_vt)
        plan, err = plan_c_expression(
            expr,
            symbol_table=self.symbol_table,
            var_symbols=self.var_symbols,
            func_symbols=self.func_symbols,
            elem_bytes=eb,
            lst_table=self.lst_table,
            elf_info=self.elf_info,
        )
        if not plan:
            return {**item, "var_type": eff_vt, "ok": False, "status": "ERR", "error": err}

        if req_vt == "auto" and t_info.get("scalar_var_type") is None and plan.get("suggested_type"):
            eff_vt = plan["suggested_type"]
            eb = _var_type_elem_bytes(eff_vt)

        if plan["is_static"] and eb > 1 and (int(plan["static_addr"], 16) % eb) != 0:
            return {
                **item,
                "var_type": eff_vt,
                "ok": False,
                "status": "UNALIGNED",
                "resolved_addr": plan["static_addr"],
                "error": f"Address {plan['static_addr']} is not {eb}-byte aligned for {eff_vt}.",
            }

        cmd = "mdb" if eb == 1 else ("mdh" if eb == 2 else "mdw")
        return {
            **item,
            "ok": True,
            "var_type": eff_vt,
            "elem_bytes": eb,
            "mem_cmd": cmd,
            "plan": plan,
        }

    def read_target_values(
        self,
        items: Sequence[Union[str, Dict[str, Any]]],
        target_hart: Optional[str] = None,
    ) -> Dict[str, Any]:
        self._refresh_if_recompiled()
        if not items or len(items) > 32:
            return {
                "ok": False,
                "target_was_running": None,
                "halt_slices": 0,
                "jtag_elapsed_ms": 0.0,
                "results": [],
                "error": "items must contain between 1 and 32 ReadItems.",
            }

        prepared = [self._prepare_read_item(it) for it in items]
        valid_jobs = [p for p in prepared if p.get("ok")]

        if not valid_jobs:
            results_err = [
                {
                    "expr": p["expr"],
                    "status": p.get("status", "ERR"),
                    "resolved_addr": p.get("resolved_addr"),
                    "var_type": p.get("var_type"),
                    "raw_hex": None,
                    "value": None,
                    "bitfields": None,
                    "error": p.get("error"),
                }
                for p in prepared
            ]
            return {
                "ok": False,
                "target_was_running": None,
                "halt_slices": 0,
                "jtag_elapsed_ms": 0.0,
                "results": results_err,
                "error": prepared[0].get("error") if prepared else "No valid expressions.",
            }

        # Deduplicate static scalar reads
        unique_static: List[Tuple[str, str]] = []
        seen_static: set = set()
        dyn_indices: List[int] = []
        for idx, p in enumerate(prepared):
            if not p.get("ok"):
                continue
            if p["plan"]["is_static"]:
                key = (p["plan"]["static_addr"], p["mem_cmd"])
                if key not in seen_static:
                    seen_static.add(key)
                    unique_static.append(key)
            else:
                dyn_indices.append(idx)

        static_raw_out: Dict[Tuple[str, str], str] = {}
        dyn_raw_out: Dict[int, Tuple[Optional[str], Optional[str], str]] = {}
        halt_slices = 0
        was_running = False

        with self.jtag_lock:
            t_jtag0 = time.perf_counter()
            try:
                total_ops = len(unique_static) + 2 * len(dyn_indices)
                with self._open_ocd(timeout=max(2.5, 1.5 + total_ops * 0.05)) as ocd:
                    self._select_hart_if_needed(ocd, target_hart)
                    state = (ocd.send("[target current] curstate") or "").strip().lower()
                    was_running = "halted" not in state

                    if not was_running:
                        # Target already halted — read in place and NEVER resume!
                        for addr, cmd in unique_static:
                            static_raw_out[(addr, cmd)] = ocd.send(f"{cmd} {addr}")
                        for d_idx in dyn_indices:
                            p = prepared[d_idx]
                            a_hex, p_err = execute_address_plan(p["plan"], ocd, final_align=p["elem_bytes"])
                            resp = ocd.send(f"{p['mem_cmd']} {a_hex}") if a_hex else ""
                            dyn_raw_out[d_idx] = (a_hex, p_err, resp)
                    else:
                        # Running target — apply micro-halt slicing (<= 16 scalar reads / <= 45 ms per slice)
                        currently_halted = False
                        slice_ops = 0
                        slice_t0 = 0.0

                        def _close_slice() -> None:
                            nonlocal currently_halted
                            if currently_halted:
                                ocd.send("resume")
                                currently_halted = False

                        def _open_slice(ops_needed: int = 1) -> None:
                            nonlocal currently_halted, halt_slices, slice_ops, slice_t0
                            if currently_halted:
                                held_ms = (time.perf_counter() - slice_t0) * 1000.0
                                if (slice_ops + ops_needed) > self.MAX_READS_PER_HALT or held_ms >= self.MAX_HALT_SLICE_MS:
                                    _close_slice()
                            if not currently_halted:
                                if halt_slices > 0:
                                    time.sleep(self.HALT_BREATHER_S)
                                ocd.send("halt; wait_halt")
                                currently_halted = True
                                halt_slices += 1
                                slice_ops = 0
                                slice_t0 = time.perf_counter()

                        try:
                            for addr, cmd in unique_static:
                                _open_slice(1)
                                static_raw_out[(addr, cmd)] = ocd.send(f"{cmd} {addr}")
                                slice_ops += 1
                            for d_idx in dyn_indices:
                                p = prepared[d_idx]
                                ops_est = 1 + sum(1 for s in p["plan"]["steps"] if s[0] == "deref")
                                _open_slice(min(ops_est, self.MAX_READS_PER_HALT))
                                a_hex, p_err = execute_address_plan(p["plan"], ocd, final_align=p["elem_bytes"])
                                resp = ocd.send(f"{p['mem_cmd']} {a_hex}") if a_hex else ""
                                dyn_raw_out[d_idx] = (a_hex, p_err, resp)
                                slice_ops += ops_est
                        finally:
                            _close_slice()
            except Exception as e:
                return {
                    "ok": False,
                    "target_was_running": was_running,
                    "halt_slices": halt_slices,
                    "jtag_elapsed_ms": round((time.perf_counter() - t_jtag0) * 1000.0, 2),
                    "results": [],
                    "error": f"JTAG read failed: {e}",
                }
            jtag_ms = round((time.perf_counter() - t_jtag0) * 1000.0, 2)

        results: List[Dict[str, Any]] = []
        for idx, p in enumerate(prepared):
            if not p.get("ok"):
                results.append(
                    {
                        "expr": p["expr"],
                        "status": p.get("status", "ERR"),
                        "resolved_addr": p.get("resolved_addr"),
                        "var_type": p.get("var_type"),
                        "raw_hex": None,
                        "value": None,
                        "bitfields": None,
                        "error": p.get("error"),
                    }
                )
                continue

            vt = p["var_type"]
            bits = _var_type_elem_bytes(vt) * 8
            nibbles = bits // 4
            if p["plan"]["is_static"]:
                res_addr = p["plan"]["static_addr"]
                raw_resp = static_raw_out.get((res_addr, p["mem_cmd"]), "")
                p_err = None
            else:
                res_addr, p_err, raw_resp = dyn_raw_out.get(idx, (None, "ERR", ""))

            if p_err in ("NULL", "UNALIGNED", "ERR") or not res_addr:
                results.append(
                    {
                        "expr": p["expr"],
                        "status": p_err or "ERR",
                        "resolved_addr": res_addr,
                        "var_type": vt,
                        "raw_hex": None,
                        "value": None,
                        "bitfields": None,
                    }
                )
                continue

            words = _parse_ocd_md_words(raw_resp)
            if not words:
                results.append(
                    {
                        "expr": p["expr"],
                        "status": "PARSE_ERR",
                        "resolved_addr": res_addr,
                        "var_type": vt,
                        "raw_hex": None,
                        "value": None,
                        "bitfields": None,
                    }
                )
                continue

            raw_word = words[0] & ((1 << bits) - 1)
            val = _decode_raw_word(raw_word, vt, frac_bits=p["frac_bits"])
            bf_map = _extract_bitfields(raw_word, bits, p.get("bitfields"))
            results.append(
                {
                    "expr": p["expr"],
                    "status": "OK",
                    "resolved_addr": res_addr,
                    "var_type": vt,
                    "raw_hex": f"0x{raw_word:0{nibbles}X}",
                    "value": val,
                    "bitfields": bf_map,
                }
            )

        return _json_safe(
            {
                "ok": True,
                "target_was_running": was_running,
                "halt_slices": halt_slices,
                "jtag_elapsed_ms": jtag_ms,
                "results": results,
                "error": None,
            }
        )

    # =====================================================================
    # GROUP C — WAVEFORM CAPTURE & POST-ANALYSIS
    # =====================================================================

    def _register_capture(self, record: Dict[str, Any]) -> str:
        self._capture_seq += 1
        cap_id = f"cap_{self._capture_seq:03d}"
        record["capture_id"] = cap_id
        self._captures[cap_id] = record
        while len(self._captures) > self.MAX_STORED_CAPTURES:
            self._captures.popitem(last=False)
        return cap_id

    def capture_memory_buffer(
        self,
        base_expr: str,
        count: Optional[int] = None,
        var_type: str = "auto",
        frac_bits: int = 0,
        sample_rate_hz: Optional[float] = None,
        ring_head_expr: Optional[str] = None,
        save_csv_path: Optional[str] = None,
    ) -> Dict[str, Any]:
        self._refresh_if_recompiled()
        expr_clean = (base_expr or "").strip()
        if not expr_clean:
            return {"ok": False, "capture_id": None, "error": "base_expr cannot be empty."}

        req_vt = (var_type or "auto").strip().lower()
        if req_vt != "auto" and req_vt not in CONCRETE_VAR_TYPES:
            return {"ok": False, "capture_id": None, "error": f"Unsupported var_type '{var_type}'."}

        t_info = _resolve_expression_type_info(expr_clean, self.elf_info, self.volatile_dies, self.const_dies)
        eff_vt = req_vt
        if eff_vt == "auto":
            eff_vt = t_info.get("elem_var_type") or t_info.get("scalar_var_type") or "uint32"

        eff_count = count if count is not None else t_info.get("array_count")
        if eff_count is None:
            return {
                "ok": False,
                "capture_id": None,
                "error": (
                    f"Could not infer array element count for '{expr_clean}' from DWARF — "
                    "pass an explicit `count` (1..16384)."
                ),
            }
        eff_count = int(eff_count)
        if eff_count < 1 or eff_count > 16384:
            return {"ok": False, "capture_id": None, "error": f"count must be in 1..16384 (got {eff_count})."}

        eb = _var_type_elem_bytes(eff_vt)
        plan, err = plan_c_expression(
            expr_clean,
            symbol_table=self.symbol_table,
            var_symbols=self.var_symbols,
            func_symbols=self.func_symbols,
            elem_bytes=eb,
            lst_table=self.lst_table,
            elf_info=self.elf_info,
        )
        if not plan:
            return {"ok": False, "capture_id": None, "error": err}

        # If base_expr is a C pointer (`int16_t *buf_ptr`), plan_c_expression gives the pointer variable's
        # own storage address unless dereferenced; automatically dereference top-level pointer buffers!
        is_top_ptr_buffer = (t_info.get("resolved_kind") == "pointer" and plan["is_static"] and not expr_clean.startswith("&"))

        head_prep = self._prepare_read_item(ring_head_expr) if ring_head_expr else None
        if head_prep is not None and not head_prep.get("ok"):
            return {"ok": False, "capture_id": None, "error": f"ring_head_expr error: {head_prep.get('error')}"}

        cmd = "mdb" if eb == 1 else ("mdh" if eb == 2 else "mdw")
        halt_slices = 0
        was_running = False
        ring_head_val: Optional[int] = None
        raw_chunks: List[str] = []
        resolved_base_hex: Optional[str] = None

        with self.jtag_lock:
            dyn_timeout = min(30.0, max(3.0, 1.5 + eff_count * 0.015))
            try:
                with self._open_ocd(timeout=dyn_timeout) as ocd:
                    self._select_hart_if_needed(ocd, None)
                    state = (ocd.send("[target current] curstate") or "").strip().lower()
                    was_running = "halted" not in state

                    def _resolve_base_and_head() -> Optional[str]:
                        nonlocal resolved_base_hex, ring_head_val
                        a_hex, p_err = execute_address_plan(plan, ocd, final_align=(4 if is_top_ptr_buffer else eb))
                        if not a_hex:
                            return f"Base address resolution failed ({p_err})"
                        if is_top_ptr_buffer:
                            ptr_words = _parse_ocd_md_words(ocd.send(f"mdw {a_hex}"))
                            if not ptr_words or ptr_words[0] == 0:
                                return "NULL pointer buffer"
                            ptr_addr = ptr_words[0]
                            if eb > 1 and (ptr_addr % eb) != 0:
                                return f"Dereferenced buffer pointer 0x{ptr_addr:08X} is unaligned for {eff_vt}"
                            resolved_base_hex = f"0x{ptr_addr:08X}"
                        else:
                            resolved_base_hex = a_hex

                        if head_prep is not None:
                            ha_hex, hp_err = execute_address_plan(
                                head_prep["plan"], ocd, final_align=head_prep["elem_bytes"]
                            )
                            if not ha_hex:
                                return f"ring_head_expr resolution failed ({hp_err})"
                            hw = _parse_ocd_md_words(ocd.send(f"{head_prep['mem_cmd']} {ha_hex}"))
                            if not hw:
                                return "Failed reading ring_head_expr value"
                            ring_head_val = int(_decode_raw_word(hw[0], head_prep["var_type"]) or 0)
                        return None

                    if not was_running:
                        err_rh = _resolve_base_and_head()
                        if err_rh:
                            return {"ok": False, "capture_id": None, "error": err_rh}
                        raw_chunks.append(ocd.send(f"{cmd} {resolved_base_hex} {eff_count}"))
                    else:
                        # First micro-halt resolves base/pointer/head + reads first slice
                        ocd.send("halt; wait_halt")
                        halt_slices = 1
                        currently_halted = True
                        try:
                            err_rh = _resolve_base_and_head()
                            if err_rh:
                                return {"ok": False, "capture_id": None, "error": err_rh}
                            base_int = int(resolved_base_hex, 16)
                            offset = 0
                            while offset < eff_count:
                                if not currently_halted:
                                    time.sleep(self.HALT_BREATHER_S)
                                    ocd.send("halt; wait_halt")
                                    currently_halted = True
                                    halt_slices += 1
                                sub_cnt = min(self.MAX_WORDS_PER_SLICE, eff_count - offset)
                                sub_addr = f"0x{(base_int + offset * eb):08X}"
                                raw_chunks.append(ocd.send(f"{cmd} {sub_addr} {sub_cnt}"))
                                offset += sub_cnt
                                if offset < eff_count:
                                    ocd.send("resume")
                                    currently_halted = False
                        finally:
                            if currently_halted:
                                ocd.send("resume")
            except Exception as e:
                return {"ok": False, "capture_id": None, "error": f"Memory buffer capture failed: {e}"}

        raw_words = _parse_ocd_md_words("\n".join(raw_chunks))[:eff_count]
        if not raw_words:
            return {"ok": False, "capture_id": None, "error": "No valid hex words returned from OpenOCD dump."}

        decoded_vals: List[Optional[Union[int, float]]] = [
            _decode_raw_word(w, eff_vt, frac_bits=int(frac_bits or 0)) for w in raw_words
        ]
        if ring_head_val is not None:
            decoded_vals = unwrap_ring_buffer(decoded_vals, ring_head_val)

        fs = float(sample_rate_hz) if (sample_rate_hz is not None and float(sample_rate_hz) > 0) else None
        duration_s = round(len(decoded_vals) / fs, 6) if fs else None

        ch_name = expr_clean
        ch_dict = {ch_name: decoded_vals}
        csv_out: Optional[str] = None
        if save_csv_path:
            csv_out = export_capture_csv(save_csv_path, ch_dict, sample_rate_hz=fs)

        cap_id = self._register_capture(
            {
                "kind": "memory_buffer",
                "base_addr": resolved_base_hex,
                "var_type": eff_vt,
                "sample_rate_hz": fs,
                "timestamps_s": None,
                "data": ch_dict,
                "csv_path": csv_out,
            }
        )

        return _json_safe(
            {
                "ok": True,
                "capture_id": cap_id,
                "kind": "memory_buffer",
                "resolved_base_addr": resolved_base_hex,
                "var_type": eff_vt,
                "channels": [ch_name],
                "sample_count": len(decoded_vals),
                "sample_rate_hz": fs,
                "duration_s": duration_s,
                "ring_head_index": ring_head_val,
                "is_single_cycle_coherent": (not was_running) or (halt_slices <= 1),
                "halt_slices": halt_slices,
                "summary": compute_basic_summary(decoded_vals),
                "preview_downsampled_32": downsample_preview(decoded_vals, max_points=32),
                "csv_path": csv_out,
                "error": None,
            }
        )

    def capture_time_series(
        self,
        channels: Sequence[Union[str, Dict[str, Any]]],
        num_samples: int = 100,
        interval_ms: int = 100,
        save_csv_path: Optional[str] = None,
    ) -> Dict[str, Any]:
        self._refresh_if_recompiled()
        if not channels or len(channels) > 8:
            return {"ok": False, "capture_id": None, "error": "channels must contain 1..8 ReadItems."}

        n_samp = max(2, min(1000, int(num_samples or 100)))
        eff_interval_ms = max(50, int(interval_ms or 100))

        prepared = [self._prepare_read_item(ch) for ch in channels]
        bad = [p for p in prepared if not p.get("ok")]
        if bad:
            return {
                "ok": False,
                "capture_id": None,
                "error": f"Channel '{bad[0]['expr']}' invalid: {bad[0].get('error')}",
            }

        ch_names = [p["expr"] for p in prepared]
        series_map: Dict[str, List[Optional[Union[int, float]]]] = {nm: [] for nm in ch_names}
        timestamps_s: List[float] = []
        total_jtag_s = 0.0
        overrun_streak = 0

        t_capture_start = time.perf_counter()

        for s_idx in range(n_samp):
            tick_t0 = time.perf_counter()

            with self.jtag_lock:
                jtag_t0 = time.perf_counter()
                try:
                    with self._open_ocd(timeout=2.5) as ocd:
                        self._select_hart_if_needed(ocd, None)
                        state = (ocd.send("[target current] curstate") or "").strip().lower()
                        was_running = "halted" not in state
                        if was_running:
                            ocd.send("halt; wait_halt")
                        try:
                            sample_ts = time.perf_counter()
                            static_cache: Dict[Tuple[str, str], List[int]] = {}
                            for p in prepared:
                                vt = p["var_type"]
                                eb = p["elem_bytes"]
                                cmd = p["mem_cmd"]
                                if p["plan"]["is_static"]:
                                    a_hex = p["plan"]["static_addr"]
                                    key = (a_hex, cmd)
                                    if key not in static_cache:
                                        static_cache[key] = _parse_ocd_md_words(ocd.send(f"{cmd} {a_hex}"))
                                    words = static_cache[key]
                                else:
                                    a_hex, _ = execute_address_plan(p["plan"], ocd, final_align=eb)
                                    words = _parse_ocd_md_words(ocd.send(f"{cmd} {a_hex}")) if a_hex else []

                                if words:
                                    val = _decode_raw_word(words[0], vt, frac_bits=p["frac_bits"])
                                else:
                                    val = None
                                series_map[p["expr"]].append(val)
                            timestamps_s.append(sample_ts - t_capture_start)
                        finally:
                            if was_running:
                                ocd.send("resume")
                except Exception as e:
                    return {
                        "ok": False,
                        "capture_id": None,
                        "error": f"Time-series JTAG read failed at sample {s_idx}: {e}",
                    }
                jtag_dt = time.perf_counter() - jtag_t0
                total_jtag_s += jtag_dt

            # Duty-cycle guard: auto-throttle interval_ms if JTAG busy time exceeds 65% of period
            period_s = eff_interval_ms / 1000.0
            if jtag_dt > self.MAX_JTAG_DUTY_FRAC * period_s:
                overrun_streak += 1
                if overrun_streak >= 2:
                    overrun_streak = 0
                    eff_interval_ms = min(
                        5000,
                        max(eff_interval_ms + 25, int(math.ceil((jtag_dt * 1000.0 / 0.45) / 25.0) * 25)),
                    )
                    period_s = eff_interval_ms / 1000.0
            else:
                overrun_streak = 0

            if s_idx < n_samp - 1:
                elapsed_tick = time.perf_counter() - tick_t0
                rem_sleep = period_s - elapsed_tick
                if rem_sleep > 0.0:
                    time.sleep(rem_sleep)

        duration_s = timestamps_s[-1] - timestamps_s[0] if len(timestamps_s) >= 2 else 0.0
        eff_fs = ((len(timestamps_s) - 1) / duration_s) if duration_s > 0.0 else None
        wall_total_s = max(1e-6, time.perf_counter() - t_capture_start)
        duty_pct = min(100.0, (total_jtag_s / wall_total_s) * 100.0)

        csv_out: Optional[str] = None
        if save_csv_path:
            csv_out = export_capture_csv(
                save_csv_path, series_map, sample_rate_hz=eff_fs, timestamps_s=timestamps_s
            )

        cap_id = self._register_capture(
            {
                "kind": "time_series",
                "sample_rate_hz": eff_fs,
                "effective_sample_rate_hz": eff_fs,
                "timestamps_s": timestamps_s,
                "data": series_map,
                "csv_path": csv_out,
            }
        )

        summary_by_ch = {nm: compute_basic_summary(vals) for nm, vals in series_map.items()}
        preview_by_ch = {nm: downsample_preview(vals, max_points=32) for nm, vals in series_map.items()}

        return _json_safe(
            {
                "ok": True,
                "capture_id": cap_id,
                "kind": "time_series",
                "channels": ch_names,
                "sample_count": len(timestamps_s),
                "requested_interval_ms": int(interval_ms or 100),
                "effective_interval_ms": eff_interval_ms,
                "effective_sample_rate_hz": round(eff_fs, 4) if eff_fs else None,
                "duration_s": round(duration_s, 5),
                "jtag_duty_pct": round(duty_pct, 2),
                "summary_by_channel": summary_by_ch,
                "preview_downsampled_32": preview_by_ch,
                "csv_path": csv_out,
                "error": None,
            }
        )

    def analyze_waveform(
        self,
        capture_id: str,
        signal_channel: Optional[str] = None,
        sample_rate_hz: Optional[float] = None,
        setpoint: Optional[Union[float, int, str]] = None,
        expected_spec: Optional[Dict[str, Any]] = None,
    ) -> Dict[str, Any]:
        cid = (capture_id or "").strip()
        cap = self._captures.get(cid)
        if not cap:
            avail = list(self._captures.keys())
            return {
                "ok": False,
                "capture_id": cid,
                "channel": signal_channel,
                "stats": None,
                "signal_health": None,
                "step_response": None,
                "spectral": None,
                "spec_verdict": None,
                "error": f"Unknown capture_id '{cid}'. Active captures: {avail}",
            }
        return _json_safe(
            analyze_capture(
                capture=cap,
                signal_channel=signal_channel,
                sample_rate_hz=sample_rate_hz,
                setpoint=setpoint,
                expected_spec=expected_spec,
            )
        )

    # =====================================================================
    # GROUP D — POLICY-GATED SUPERVISOR WRITE & ROLLBACK
    # =====================================================================

    def write_target_values(
        self,
        writes: Sequence[Dict[str, Any]],
        verify_readback: bool = True,
        dry_run: bool = False,
        reason: str = "",
    ) -> Dict[str, Any]:
        self._refresh_if_recompiled()
        if not writes or len(writes) > 16:
            return {
                "ok": False,
                "dry_run": bool(dry_run),
                "transaction_id": None,
                "applied": [],
                "warnings": [],
                "error": "writes must contain between 1 and 16 WriteItems.",
            }

        if not dry_run and not self.write_policy.writes_enabled:
            return {
                "ok": False,
                "dry_run": False,
                "transaction_id": None,
                "applied": [],
                "warnings": [],
                "error": (
                    "Target writes are disabled by server startup policy. "
                    "Relaunch mcp_server.py with --allow-writes (or a policy JSON with writes_enabled=true), "
                    "or call write_target_values(..., dry_run=True) to validate & preview TCL commands."
                ),
            }

        warnings: List[str] = []
        staged: List[Dict[str, Any]] = []

        for w_item in writes:
            if not isinstance(w_item, dict) or "expr" not in w_item or "value" not in w_item:
                return {
                    "ok": False,
                    "dry_run": bool(dry_run),
                    "transaction_id": None,
                    "applied": [],
                    "warnings": warnings,
                    "error": f"Each WriteItem must be a dict with 'expr' and 'value' (got {w_item!r}).",
                }

            expr = str(w_item["expr"]).strip()
            raw_val = w_item["value"]
            req_vt = str(w_item.get("var_type", "auto") or "auto").strip().lower()
            fb = int(w_item.get("frac_bits", 0) or 0)

            if req_vt != "auto" and req_vt not in CONCRETE_VAR_TYPES:
                return {
                    "ok": False,
                    "dry_run": bool(dry_run),
                    "transaction_id": None,
                    "applied": [],
                    "warnings": warnings,
                    "error": f"Unsupported var_type '{req_vt}' for '{expr}'.",
                }

            t_info = _resolve_expression_type_info(expr, self.elf_info, self.volatile_dies, self.const_dies)
            if req_vt == "auto" and t_info.get("resolved_kind") in ("struct", "union", "array"):
                return {
                    "ok": False,
                    "dry_run": bool(dry_run),
                    "transaction_id": None,
                    "applied": [],
                    "warnings": warnings,
                    "error": (
                        f"'{expr}' resolves to composite {t_info['resolved_kind']} ({t_info.get('c_type')}); "
                        "specify a scalar field/element (e.g. '.field' or '[idx]')."
                    ),
                }

            eff_vt = req_vt if req_vt != "auto" else (t_info.get("scalar_var_type") or "uint32")
            eb = _var_type_elem_bytes(eff_vt)

            plan, err = plan_c_expression(
                expr,
                symbol_table=self.symbol_table,
                var_symbols=self.var_symbols,
                func_symbols=self.func_symbols,
                elem_bytes=eb,
                lst_table=self.lst_table,
                elf_info=self.elf_info,
            )
            if not plan:
                return {
                    "ok": False,
                    "dry_run": bool(dry_run),
                    "transaction_id": None,
                    "applied": [],
                    "warnings": warnings,
                    "error": err,
                }

            if req_vt == "auto" and t_info.get("scalar_var_type") is None and plan.get("suggested_type"):
                eff_vt = plan["suggested_type"]
                eb = _var_type_elem_bytes(eff_vt)

            static_addr_int = int(plan["static_addr"], 16) if plan["is_static"] and plan["static_addr"] else None
            if static_addr_int is not None and eb > 1 and (static_addr_int % eb) != 0:
                return {
                    "ok": False,
                    "dry_run": bool(dry_run),
                    "transaction_id": None,
                    "applied": [],
                    "warnings": warnings,
                    "error": f"Address {plan['static_addr']} for '{expr}' is not {eb}-byte aligned for {eff_vt}.",
                }

            # Block writes into .text / .rodata ELF sections unless explicitly whitelisted by address range
            if static_addr_int is not None:
                sec = self._section_for_addr(static_addr_int)
                if sec and (sec["kind"] in ("exec", "rodata") or not sec["writable"]):
                    explicitly_ranged = any(
                        lo <= static_addr_int and (static_addr_int + eb - 1) <= hi
                        for lo, hi in self.write_policy.allowed_address_ranges
                    )
                    if not explicitly_ranged:
                        return {
                            "ok": False,
                            "dry_run": bool(dry_run),
                            "transaction_id": None,
                            "applied": [],
                            "warnings": warnings,
                            "error": (
                                f"Refusing write to non-writable/code section '{sec['name']}' "
                                f"({plan['static_addr']}) for '{expr}'."
                            ),
                        }

            if t_info.get("is_const_dwarf"):
                warnings.append(f"'{expr}' is qualified `const` in DWARF debug info.")

            # Policy allowlist & clamp checks
            allowed, deny_msg = self.write_policy.check_target_allowed(
                expr, t_info.get("root_symbol"), static_addr_int, eb
            )
            if not allowed and not dry_run:
                return {
                    "ok": False,
                    "dry_run": False,
                    "transaction_id": None,
                    "applied": [],
                    "warnings": warnings,
                    "error": deny_msg,
                }
            if not allowed and dry_run:
                warnings.append(f"[Policy Check] {deny_msg}")

            adj_val, clamp_warn, reject_err = self.write_policy.apply_clamp(
                expr, t_info.get("root_symbol"), raw_val
            )
            if reject_err:
                return {
                    "ok": False,
                    "dry_run": bool(dry_run),
                    "transaction_id": None,
                    "applied": [],
                    "warnings": warnings,
                    "error": reject_err,
                }
            if clamp_warn:
                warnings.append(clamp_warn)

            try:
                w_cmd, raw_u, hex_str, eff_val, type_clamp_note = _encode_value_to_raw(adj_val, eff_vt, frac_bits=fb)
            except Exception as e:
                return {
                    "ok": False,
                    "dry_run": bool(dry_run),
                    "transaction_id": None,
                    "applied": [],
                    "warnings": warnings,
                    "error": f"Value encoding error for '{expr}': {e}",
                }
            if type_clamp_note:
                warnings.append(f"'{expr}': {type_clamp_note}")

            r_cmd = "mdb" if eb == 1 else ("mdh" if eb == 2 else "mdw")
            staged.append(
                {
                    "expr": expr,
                    "root_symbol": t_info.get("root_symbol"),
                    "plan": plan,
                    "var_type": eff_vt,
                    "frac_bits": fb,
                    "elem_bytes": eb,
                    "read_cmd": r_cmd,
                    "write_cmd": w_cmd,
                    "raw_u": raw_u,
                    "raw_hex": hex_str,
                    "written_value": eff_val,
                    "policy_allowed": allowed,
                }
            )

        # Dry-run preview returns exact encoded TCL commands without opening JTAG
        if dry_run:
            if not self.write_policy.writes_enabled:
                warnings.append("Note: Server writes_enabled=False; live writes will require --allow-writes or policy unlock.")
            preview_applied = []
            for st in staged:
                addr_disp = st["plan"]["static_addr"] if st["plan"]["is_static"] else "<dynamic_ptr>"
                preview_applied.append(
                    {
                        "expr": st["expr"],
                        "resolved_addr": st["plan"]["static_addr"],
                        "var_type": st["var_type"],
                        "policy_allowed": st["policy_allowed"],
                        "before_value": None,
                        "written_value": st["written_value"],
                        "readback_value": None,
                        "verified": None,
                        "tcl_cmd": f"{st['write_cmd']} {addr_disp} {st['raw_hex']}",
                    }
                )
            return _json_safe(
                {
                    "ok": True,
                    "dry_run": True,
                    "transaction_id": None,
                    "applied": preview_applied,
                    "warnings": warnings,
                    "error": None,
                }
            )

        # Live atomic write + before/after readback inside a single JTAG halt
        applied_records: List[Dict[str, Any]] = []
        tx_rollback_entries: List[Dict[str, Any]] = []

        with self.jtag_lock:
            try:
                with self._open_ocd(timeout=3.5) as ocd:
                    self._select_hart_if_needed(ocd, None)
                    state = (ocd.send("[target current] curstate") or "").strip().lower()
                    was_running = "halted" not in state
                    if was_running:
                        ocd.send("halt; wait_halt")
                    try:
                        # 1. Resolve any dynamic pointer addresses and verify policy address ranges first
                        resolved_addrs: List[str] = []
                        for st in staged:
                            a_hex, p_err = execute_address_plan(st["plan"], ocd, final_align=st["elem_bytes"])
                            if not a_hex:
                                raise RuntimeError(f"Address resolution failed for '{st['expr']}': {p_err}")
                            a_int = int(a_hex, 16)
                            if not st["plan"]["is_static"]:
                                sec = self._section_for_addr(a_int)
                                if sec and (sec["kind"] in ("exec", "rodata") or not sec["writable"]):
                                    raise RuntimeError(
                                        f"Dynamic pointer '{st['expr']}' resolved into non-writable section '{sec['name']}' ({a_hex})."
                                    )
                                ok_dyn, dyn_msg = self.write_policy.check_target_allowed(
                                    st["expr"], st["root_symbol"], a_int, st["elem_bytes"]
                                )
                                if not ok_dyn:
                                    raise RuntimeError(dyn_msg)
                            resolved_addrs.append(a_hex)

                        # 2. Snapshot `before` values, execute write, and verify readback
                        for st, a_hex in zip(staged, resolved_addrs):
                            bits = st["elem_bytes"] * 8
                            nibbles = bits // 4
                            before_words = _parse_ocd_md_words(ocd.send(f"{st['read_cmd']} {a_hex}"))
                            before_raw = (before_words[0] & ((1 << bits) - 1)) if before_words else None
                            before_hex = f"0x{before_raw:0{nibbles}X}" if before_raw is not None else None
                            before_val = (
                                _decode_raw_word(before_raw, st["var_type"], frac_bits=st["frac_bits"])
                                if before_raw is not None
                                else None
                            )

                            # Record pre-session baseline on very first modification of this address
                            if before_hex is not None and a_hex not in self._initial_baseline:
                                self._initial_baseline[a_hex] = {
                                    "expr": st["expr"],
                                    "addr": a_hex,
                                    "var_type": st["var_type"],
                                    "frac_bits": st["frac_bits"],
                                    "read_cmd": st["read_cmd"],
                                    "write_cmd": st["write_cmd"],
                                    "elem_bytes": st["elem_bytes"],
                                    "before_raw": before_raw,
                                    "before_raw_hex": before_hex,
                                    "before_value": before_val,
                                }

                            tcl_cmd = f"{st['write_cmd']} {a_hex} {st['raw_hex']}"
                            ocd.send(tcl_cmd)

                            rb_val = None
                            verified: Optional[bool] = None
                            if verify_readback:
                                rb_words = _parse_ocd_md_words(ocd.send(f"{st['read_cmd']} {a_hex}"))
                                if rb_words:
                                    rb_raw = rb_words[0] & ((1 << bits) - 1)
                                    rb_val = _decode_raw_word(rb_raw, st["var_type"], frac_bits=st["frac_bits"])
                                    verified = (rb_raw == st["raw_u"])
                                    if not verified:
                                        warnings.append(
                                            f"Readback mismatch on '{st['expr']}' @ {a_hex}: "
                                            f"wrote {st['raw_hex']}, read back 0x{rb_raw:0{nibbles}X}."
                                        )
                                else:
                                    verified = False

                            tx_rollback_entries.append(
                                {
                                    "expr": st["expr"],
                                    "addr": a_hex,
                                    "var_type": st["var_type"],
                                    "frac_bits": st["frac_bits"],
                                    "read_cmd": st["read_cmd"],
                                    "write_cmd": st["write_cmd"],
                                    "elem_bytes": st["elem_bytes"],
                                    "before_raw": before_raw,
                                    "before_raw_hex": before_hex,
                                    "before_value": before_val,
                                }
                            )
                            applied_records.append(
                                {
                                    "expr": st["expr"],
                                    "resolved_addr": a_hex,
                                    "var_type": st["var_type"],
                                    "before_value": before_val,
                                    "written_value": st["written_value"],
                                    "readback_value": rb_val,
                                    "verified": verified,
                                    "tcl_cmd": tcl_cmd,
                                }
                            )
                    finally:
                        if was_running:
                            ocd.send("resume")
            except Exception as e:
                return {
                    "ok": False,
                    "dry_run": False,
                    "transaction_id": None,
                    "applied": applied_records,
                    "warnings": warnings,
                    "error": f"JTAG write transaction failed: {e}",
                }

        self._tx_seq += 1
        tx_id = f"tx_{self._tx_seq:03d}"
        self._transactions.append(
            {
                "transaction_id": tx_id,
                "timestamp": time.time(),
                "reason": reason,
                "entries": tx_rollback_entries,
            }
        )

        return _json_safe(
            {
                "ok": True,
                "dry_run": False,
                "transaction_id": tx_id,
                "reason": reason,
                "applied": applied_records,
                "warnings": warnings,
                "error": None,
            }
        )

    def rollback_target_writes(
        self,
        mode: str = "all_to_initial",
        symbols: Optional[Sequence[str]] = None,
    ) -> Dict[str, Any]:
        if not self.write_policy.writes_enabled:
            return {
                "ok": False,
                "restored_count": 0,
                "restored": [],
                "error": "Target writes are disabled; cannot execute hardware rollback.",
            }

        mode_norm = (mode or "all_to_initial").strip().lower()
        if mode_norm not in ("all_to_initial", "last_transaction"):
            return {
                "ok": False,
                "restored_count": 0,
                "restored": [],
                "error": f"Invalid rollback mode '{mode}'. Use 'all_to_initial' or 'last_transaction'.",
            }

        sym_filter = {s.strip() for s in symbols if s and s.strip()} if symbols else None

        def _matches_filter(entry: Dict[str, Any]) -> bool:
            if not sym_filter:
                return True
            return (entry["expr"] in sym_filter) or (entry["addr"] in sym_filter)

        targets_to_restore: List[Dict[str, Any]] = []
        popped_last_tx = False

        if mode_norm == "all_to_initial":
            for entry in self._initial_baseline.values():
                if entry.get("before_raw_hex") is not None and _matches_filter(entry):
                    targets_to_restore.append(entry)
        else:
            if not self._transactions:
                return {
                    "ok": True,
                    "restored_count": 0,
                    "restored": [],
                    "error": None,
                }
            last_tx = self._transactions[-1]
            # Restore in reverse order within the transaction so repeated touches unwind cleanly
            seen_addrs: set = set()
            for entry in reversed(last_tx["entries"]):
                if entry["addr"] in seen_addrs:
                    continue
                if entry.get("before_raw_hex") is not None and _matches_filter(entry):
                    seen_addrs.add(entry["addr"])
                    targets_to_restore.append(entry)
            targets_to_restore.reverse()
            popped_last_tx = (sym_filter is None)

        if not targets_to_restore:
            return {
                "ok": True,
                "restored_count": 0,
                "restored": [],
                "error": None,
            }

        restored_out: List[Dict[str, Any]] = []
        with self.jtag_lock:
            try:
                with self._open_ocd(timeout=3.0) as ocd:
                    self._select_hart_if_needed(ocd, None)
                    state = (ocd.send("[target current] curstate") or "").strip().lower()
                    was_running = "halted" not in state
                    if was_running:
                        ocd.send("halt; wait_halt")
                    try:
                        for entry in targets_to_restore:
                            a_hex = entry["addr"]
                            raw_hex = entry["before_raw_hex"]
                            ocd.send(f"{entry['write_cmd']} {a_hex} {raw_hex}")
                            bits = entry["elem_bytes"] * 8
                            rb_words = _parse_ocd_md_words(ocd.send(f"{entry['read_cmd']} {a_hex}"))
                            verified = bool(rb_words and ((rb_words[0] & ((1 << bits) - 1)) == entry["before_raw"]))
                            restored_out.append(
                                {
                                    "expr": entry["expr"],
                                    "addr": a_hex,
                                    "var_type": entry["var_type"],
                                    "restored_raw_hex": raw_hex,
                                    "restored_value": entry["before_value"],
                                    "verified": verified,
                                }
                            )
                    finally:
                        if was_running:
                            ocd.send("resume")
            except Exception as e:
                return {
                    "ok": False,
                    "restored_count": len(restored_out),
                    "restored": restored_out,
                    "error": f"JTAG rollback failed: {e}",
                }

        if mode_norm == "all_to_initial" and sym_filter is None:
            self._transactions.clear()
            self._initial_baseline.clear()
        elif mode_norm == "all_to_initial" and sym_filter is not None:
            for entry in targets_to_restore:
                self._initial_baseline.pop(entry["addr"], None)
        elif popped_last_tx and self._transactions:
            self._transactions.pop()
            if not self._transactions:
                self._initial_baseline.clear()

        return _json_safe(
            {
                "ok": True,
                "mode": mode_norm,
                "restored_count": len(restored_out),
                "restored": restored_out,
                "error": None,
            }
        )


# =========================================================================
# TOOL SPECIFICATIONS & ANNOTATIONS (SHARED BY SDK & STDLIB STDIO FALLBACK)
# =========================================================================

_READ_ITEM_SCHEMA: Dict[str, Any] = {
    "type": "object",
    "properties": {
        "expr": {
            "type": "string",
            "description": "C variable, struct.field, ptr->field, array[idx], or 0x hex RAM address.",
        },
        "var_type": {
            "type": "string",
            "enum": ["auto", "uint8", "uint16", "uint32", "int8", "int16", "int32", "float"],
            "default": "auto",
        },
        "frac_bits": {
            "type": "integer",
            "default": 0,
            "description": "Optional Q-format fixed-point fractional bits (value / 2^frac_bits).",
        },
        "bitfields": {
            "type": ["object", "null"],
            "additionalProperties": {"type": "string"},
            "default": None,
            "description": "Optional named bitfield slices, e.g. {'fault_code': '7:4', 'overcurrent': '0'}.",
        },
    },
    "required": ["expr"],
}

_WRITE_ITEM_SCHEMA: Dict[str, Any] = {
    "type": "object",
    "properties": {
        "expr": {
            "type": "string",
            "description": "Target C variable, struct.field, ptr->field, array[idx], or 0x hex RAM address.",
        },
        "value": {
            "type": "number",
            "description": "Numeric engineering or integer value to write.",
        },
        "var_type": {
            "type": "string",
            "enum": ["auto", "uint8", "uint16", "uint32", "int8", "int16", "int32", "float"],
            "default": "auto",
        },
        "frac_bits": {
            "type": "integer",
            "default": 0,
            "description": "Encodes engineering value into fixed-point integer round(value * 2^frac_bits) when > 0.",
        },
    },
    "required": ["expr", "value"],
}


def build_tool_registry(core: HeadlessDebuggerCore) -> List[Dict[str, Any]]:
    """
    Defines the 11 agreed v1 MCP tools, their typed callables, MCP ToolAnnotations,
    and JSON Schema definitions.
    """

    def load_firmware_context(
        elf_path: Optional[str] = None,
        map_path: Optional[str] = None,
        lst_path: Optional[str] = None,
        ocd_cfg_path: Optional[str] = None,
        source_roots: List[str] = [],
        ocd_host: str = "127.0.0.1",
        ocd_port: int = 6666,
        target_hart: Optional[str] = None,
    ) -> Dict[str, Any]:
        """Load .elf / .map / .lst firmware symbols, OpenOCD .cfg path, C source roots, and OpenOCD TCL host/port/hart."""
        return core.load_firmware_context(
            elf_path=elf_path,
            map_path=map_path,
            lst_path=lst_path,
            ocd_cfg_path=ocd_cfg_path,
            source_roots=source_roots,
            ocd_host=ocd_host,
            ocd_port=ocd_port,
            target_hart=target_hart,
        )

    def get_riscv_config(
        include_cfg_text: bool = False,
        target_hart: Optional[str] = None,
    ) -> Dict[str, Any]:
        """Inspect OpenOCD RISC-V target/hart configuration, SMP status, and SBA vs. non-SBA Program Buffer access hints."""
        return core.get_riscv_config(include_cfg_text=include_cfg_text, target_hart=target_hart)

    def query_symbols_and_types(
        query: str = "",
        kind: Literal["all", "vars", "funcs", "structs"] = "all",
        expressions: List[str] = [],
        limit: int = 50,
    ) -> Dict[str, Any]:
        """Search variables, functions, and DWARF structs/unions, resolve C expressions, and audit volatile/uncached placement."""
        return core.query_symbols_and_types(query=query, kind=kind, expressions=expressions, limit=limit)

    def inspect_source_context(
        function_name: Optional[str] = None,
        file_line: Optional[str] = None,
        pc_addr: Optional[str] = None,
        context_lines: int = 15,
    ) -> Dict[str, Any]:
        """Read a C source code window around a function, file.c:line, or PC hex address and correlate referenced global symbols."""
        return core.inspect_source_context(
            function_name=function_name,
            file_line=file_line,
            pc_addr=pc_addr,
            context_lines=context_lines,
        )

    def get_target_status(
        include_halt_source_window: bool = True,
        target_hart: Optional[str] = None,
    ) -> Dict[str, Any]:
        """Check OpenOCD connection, target running/halted state, active hardware triggers, and halted PC/RA/SP/C-source context without resuming."""
        return core.get_target_status(
            include_halt_source_window=include_halt_source_window,
            target_hart=target_hart,
        )

    def read_target_values(
        items: List[Dict[str, Any]],
        target_hart: Optional[str] = None,
    ) -> Dict[str, Any]:
        """Batch-read 1..32 C expressions (globals, struct.field, ptr->field, array[idx], hex) with DWARF auto-typing, Q-format scaling, and micro-halt slicing."""
        return core.read_target_values(items=items, target_hart=target_hart)

    def capture_memory_buffer(
        base_expr: str,
        count: Optional[int] = None,
        var_type: ValidVarType = "auto",
        frac_bits: int = 0,
        sample_rate_hz: Optional[float] = None,
        ring_head_expr: Optional[str] = None,
        save_csv_path: Optional[str] = None,
    ) -> Dict[str, Any]:
        """Burst-dump a contiguous RAM array or circular DMA/ISR ring buffer into a server-side capture_id with summary stats and 32-point preview."""
        return core.capture_memory_buffer(
            base_expr=base_expr,
            count=count,
            var_type=var_type,
            frac_bits=frac_bits,
            sample_rate_hz=sample_rate_hz,
            ring_head_expr=ring_head_expr,
            save_csv_path=save_csv_path,
        )

    def capture_time_series(
        channels: List[Dict[str, Any]],
        num_samples: int = 100,
        interval_ms: int = 100,
        save_csv_path: Optional[str] = None,
    ) -> Dict[str, Any]:
        """Sample 1..8 C expressions in lockstep over time (interval_ms >= 50, JTAG duty-cycle guarded) into a server-side capture_id."""
        return core.capture_time_series(
            channels=channels,
            num_samples=num_samples,
            interval_ms=interval_ms,
            save_csv_path=save_csv_path,
        )

    def analyze_waveform(
        capture_id: str,
        signal_channel: Optional[str] = None,
        sample_rate_hz: Optional[float] = None,
        setpoint: Optional[Union[float, str]] = None,
        expected_spec: Optional[Dict[str, Any]] = None,
    ) -> Dict[str, Any]:
        """Compute deterministic waveform stats, signal health, step-response metrics (overshoot %, rise/settling time, steady-state error, damping), FFT oscillation, and spec pass/fail verdict."""
        return core.analyze_waveform(
            capture_id=capture_id,
            signal_channel=signal_channel,
            sample_rate_hz=sample_rate_hz,
            setpoint=setpoint,
            expected_spec=expected_spec,
        )

    def write_target_values(
        writes: List[Dict[str, Any]],
        verify_readback: bool = True,
        dry_run: bool = False,
        reason: str = "",
    ) -> Dict[str, Any]:
        """Policy-gated atomic RAM parameter write (1..16 items) with dry_run preview, clamping, before/after readback verification, and rollback logging."""
        return core.write_target_values(
            writes=writes,
            verify_readback=verify_readback,
            dry_run=dry_run,
            reason=reason,
        )

    def rollback_target_writes(
        mode: Literal["all_to_initial", "last_transaction"] = "all_to_initial",
        symbols: Optional[List[str]] = None,
    ) -> Dict[str, Any]:
        """Atomically restore modified target RAM variables to their pre-session initial baseline or undo the last write transaction."""
        return core.rollback_target_writes(mode=mode, symbols=symbols)

    return [
        {
            "name": "load_firmware_context",
            "fn": load_firmware_context,
            "annotations": {
                "title": "Load Firmware & OpenOCD Context",
                "readOnlyHint": False,
                "destructiveHint": False,
                "idempotentHint": True,
                "openWorldHint": False,
            },
            "inputSchema": {
                "type": "object",
                "properties": {
                    "elf_path": {"type": ["string", "null"], "default": None},
                    "map_path": {"type": ["string", "null"], "default": None},
                    "lst_path": {"type": ["string", "null"], "default": None},
                    "ocd_cfg_path": {"type": ["string", "null"], "default": None},
                    "source_roots": {"type": "array", "items": {"type": "string"}, "default": []},
                    "ocd_host": {"type": "string", "default": "127.0.0.1"},
                    "ocd_port": {"type": "integer", "default": 6666},
                    "target_hart": {"type": ["string", "null"], "default": None},
                },
            },
        },
        {
            "name": "get_riscv_config",
            "fn": get_riscv_config,
            "annotations": {
                "title": "Get RISC-V & OpenOCD Configuration",
                "readOnlyHint": True,
                "destructiveHint": False,
                "idempotentHint": True,
                "openWorldHint": False,
            },
            "inputSchema": {
                "type": "object",
                "properties": {
                    "include_cfg_text": {"type": "boolean", "default": False},
                    "target_hart": {"type": ["string", "null"], "default": None},
                },
            },
        },
        {
            "name": "query_symbols_and_types",
            "fn": query_symbols_and_types,
            "annotations": {
                "title": "Query Symbols, Structs & C Expressions",
                "readOnlyHint": True,
                "destructiveHint": False,
                "idempotentHint": True,
                "openWorldHint": False,
            },
            "inputSchema": {
                "type": "object",
                "properties": {
                    "query": {"type": "string", "default": ""},
                    "kind": {"type": "string", "enum": ["all", "vars", "funcs", "structs"], "default": "all"},
                    "expressions": {"type": "array", "items": {"type": "string"}, "default": []},
                    "limit": {"type": "integer", "default": 50},
                },
            },
        },
        {
            "name": "inspect_source_context",
            "fn": inspect_source_context,
            "annotations": {
                "title": "Inspect C Source Window & Symbol Correlation",
                "readOnlyHint": True,
                "destructiveHint": False,
                "idempotentHint": True,
                "openWorldHint": False,
            },
            "inputSchema": {
                "type": "object",
                "properties": {
                    "function_name": {"type": ["string", "null"], "default": None},
                    "file_line": {"type": ["string", "null"], "default": None},
                    "pc_addr": {"type": ["string", "null"], "default": None},
                    "context_lines": {"type": "integer", "default": 15},
                },
            },
        },
        {
            "name": "get_target_status",
            "fn": get_target_status,
            "annotations": {
                "title": "Get Live RISC-V Target Status & Halt Context",
                "readOnlyHint": True,
                "destructiveHint": False,
                "idempotentHint": True,
                "openWorldHint": False,
            },
            "inputSchema": {
                "type": "object",
                "properties": {
                    "include_halt_source_window": {"type": "boolean", "default": True},
                    "target_hart": {"type": ["string", "null"], "default": None},
                },
            },
        },
        {
            "name": "read_target_values",
            "fn": read_target_values,
            "annotations": {
                "title": "Read Target RAM Variables & Expressions",
                "readOnlyHint": True,
                "destructiveHint": False,
                "idempotentHint": True,
                "openWorldHint": False,
            },
            "inputSchema": {
                "type": "object",
                "properties": {
                    "items": {
                        "type": "array",
                        "minItems": 1,
                        "maxItems": 32,
                        "items": _READ_ITEM_SCHEMA,
                    },
                    "target_hart": {"type": ["string", "null"], "default": None},
                },
                "required": ["items"],
            },
        },
        {
            "name": "capture_memory_buffer",
            "fn": capture_memory_buffer,
            "annotations": {
                "title": "Capture In-RAM Array / Ring Buffer Waveform",
                "readOnlyHint": True,
                "destructiveHint": False,
                "idempotentHint": False,
                "openWorldHint": False,
            },
            "inputSchema": {
                "type": "object",
                "properties": {
                    "base_expr": {"type": "string"},
                    "count": {"type": ["integer", "null"], "default": None},
                    "var_type": {
                        "type": "string",
                        "enum": ["auto", "uint8", "uint16", "uint32", "int8", "int16", "int32", "float"],
                        "default": "auto",
                    },
                    "frac_bits": {"type": "integer", "default": 0},
                    "sample_rate_hz": {"type": ["number", "null"], "default": None},
                    "ring_head_expr": {"type": ["string", "null"], "default": None},
                    "save_csv_path": {"type": ["string", "null"], "default": None},
                },
                "required": ["base_expr"],
            },
        },
        {
            "name": "capture_time_series",
            "fn": capture_time_series,
            "annotations": {
                "title": "Capture Multi-Channel Lockstep Time Series",
                "readOnlyHint": True,
                "destructiveHint": False,
                "idempotentHint": False,
                "openWorldHint": False,
            },
            "inputSchema": {
                "type": "object",
                "properties": {
                    "channels": {
                        "type": "array",
                        "minItems": 1,
                        "maxItems": 8,
                        "items": _READ_ITEM_SCHEMA,
                    },
                    "num_samples": {"type": "integer", "default": 100},
                    "interval_ms": {"type": "integer", "default": 100},
                    "save_csv_path": {"type": ["string", "null"], "default": None},
                },
                "required": ["channels"],
            },
        },
        {
            "name": "analyze_waveform",
            "fn": analyze_waveform,
            "annotations": {
                "title": "Analyze Captured Waveform & Verify Physical Spec",
                "readOnlyHint": True,
                "destructiveHint": False,
                "idempotentHint": True,
                "openWorldHint": False,
            },
            "inputSchema": {
                "type": "object",
                "properties": {
                    "capture_id": {"type": "string"},
                    "signal_channel": {"type": ["string", "null"], "default": None},
                    "sample_rate_hz": {"type": ["number", "null"], "default": None},
                    "setpoint": {"type": ["number", "string", "null"], "default": None},
                    "expected_spec": {
                        "type": ["object", "null"],
                        "default": None,
                        "description": (
                            "Optional spec rules: max_overshoot_pct, max_settling_time_s, settling_band_pct, "
                            "max_rise_time_s, max_steady_state_error_pct, max_steady_state_error, "
                            "valid_range ([min, max]), allow_sustained_oscillation, target_freq_hz."
                        ),
                    },
                },
                "required": ["capture_id"],
            },
        },
        {
            "name": "write_target_values",
            "fn": write_target_values,
            "annotations": {
                "title": "Write Policy-Gated Target RAM Values",
                "readOnlyHint": False,
                "destructiveHint": True,
                "idempotentHint": False,
                "openWorldHint": False,
            },
            "inputSchema": {
                "type": "object",
                "properties": {
                    "writes": {
                        "type": "array",
                        "minItems": 1,
                        "maxItems": 16,
                        "items": _WRITE_ITEM_SCHEMA,
                    },
                    "verify_readback": {"type": "boolean", "default": True},
                    "dry_run": {"type": "boolean", "default": False},
                    "reason": {"type": "string", "default": ""},
                },
                "required": ["writes"],
            },
        },
        {
            "name": "rollback_target_writes",
            "fn": rollback_target_writes,
            "annotations": {
                "title": "Rollback Target RAM Writes",
                "readOnlyHint": False,
                "destructiveHint": True,
                "idempotentHint": False,
                "openWorldHint": False,
            },
            "inputSchema": {
                "type": "object",
                "properties": {
                    "mode": {
                        "type": "string",
                        "enum": ["all_to_initial", "last_transaction"],
                        "default": "all_to_initial",
                    },
                    "symbols": {
                        "type": ["array", "null"],
                        "items": {"type": "string"},
                        "default": None,
                    },
                },
            },
        },
    ]


# =========================================================================
# ZERO-DEPENDENCY STDIO JSON-RPC 2.0 MCP FALLBACK SERVER
# =========================================================================

class StdlibStdioMCPServer:
    """
    Spec-compliant MCP JSON-RPC 2.0 `stdio` server used automatically whenever
    the external `mcp` / `fastmcp` package is not installed in the Python runtime.
    Supports standard newline-delimited JSON-RPC as well as Content-Length framing.
    """

    SUPPORTED_PROTOCOLS = ("2025-06-18", "2025-03-26", "2024-11-05")

    def __init__(self, tools: List[Dict[str, Any]]):
        self._tools = tools
        self._tool_map: Dict[str, Dict[str, Any]] = {t["name"]: t for t in tools}

    def handle_rpc_dict(self, msg: Dict[str, Any]) -> Optional[Dict[str, Any]]:
        method = msg.get("method")
        msg_id = msg.get("id")
        params = msg.get("params") or {}

        # Notifications have no `id` and expect no response
        if "id" not in msg:
            return None

        if method == "initialize":
            client_proto = str(params.get("protocolVersion") or "2025-03-26")
            negotiated = (
                client_proto if client_proto in self.SUPPORTED_PROTOCOLS else self.SUPPORTED_PROTOCOLS[0]
            )
            return {
                "jsonrpc": "2.0",
                "id": msg_id,
                "result": {
                    "protocolVersion": negotiated,
                    "capabilities": {"tools": {"listChanged": False}},
                    "serverInfo": {"name": SERVER_NAME, "version": SERVER_VERSION},
                },
            }

        if method == "ping":
            return {"jsonrpc": "2.0", "id": msg_id, "result": {}}

        if method == "tools/list":
            tool_list = []
            for t in self._tools:
                fn_doc = (inspect.getdoc(t["fn"]) or "").strip()
                tool_list.append(
                    {
                        "name": t["name"],
                        "description": fn_doc,
                        "inputSchema": t["inputSchema"],
                        "annotations": t["annotations"],
                    }
                )
            return {"jsonrpc": "2.0", "id": msg_id, "result": {"tools": tool_list}}

        if method == "tools/call":
            t_name = params.get("name")
            t_args = params.get("arguments") or {}
            spec = self._tool_map.get(str(t_name))
            if not spec:
                return {
                    "jsonrpc": "2.0",
                    "id": msg_id,
                    "error": {"code": -32602, "message": f"Unknown tool: {t_name!r}"},
                }
            try:
                sig = inspect.signature(spec["fn"])
                filtered_kwargs = {k: v for k, v in t_args.items() if k in sig.parameters}
                raw_res = _json_safe(spec["fn"](**filtered_kwargs))
                text_json = json.dumps(raw_res, ensure_ascii=False, allow_nan=False)
                return {
                    "jsonrpc": "2.0",
                    "id": msg_id,
                    "result": {
                        "content": [{"type": "text", "text": text_json}],
                        "structuredContent": raw_res,
                        "isError": not bool(raw_res.get("ok", True)) if isinstance(raw_res, dict) else False,
                    },
                }
            except Exception as e:
                err_obj = {"ok": False, "error": str(e)}
                return {
                    "jsonrpc": "2.0",
                    "id": msg_id,
                    "result": {
                        "content": [{"type": "text", "text": json.dumps(err_obj)}],
                        "structuredContent": err_obj,
                        "isError": True,
                    },
                }

        if method in ("resources/list",):
            return {"jsonrpc": "2.0", "id": msg_id, "result": {"resources": []}}

        if method in ("prompts/list",):
            return {"jsonrpc": "2.0", "id": msg_id, "result": {"prompts": []}}

        return {
            "jsonrpc": "2.0",
            "id": msg_id,
            "error": {"code": -32601, "message": f"Method not found: {method}"},
        }

    def run_stdio(self) -> None:
        in_stream = sys.stdin.buffer
        out_stream = sys.stdout.buffer

        while True:
            raw_line = in_stream.readline()
            if not raw_line:
                break

            stripped = raw_line.strip()
            if not stripped:
                continue

            use_content_length = False
            if stripped.lower().startswith(b"content-length:"):
                use_content_length = True
                length = int(stripped.split(b":", 1)[1].strip())
                # Consume remaining headers up to blank line
                while True:
                    hdr = in_stream.readline()
                    if not hdr or hdr in (b"\r\n", b"\n"):
                        break
                body = in_stream.read(length)
            else:
                body = stripped

            try:
                payload = json.loads(body.decode("utf-8"))
            except Exception as e:
                err_resp = {
                    "jsonrpc": "2.0",
                    "id": None,
                    "error": {"code": -32700, "message": f"JSON parse error: {e}"},
                }
                self._write_frame(out_stream, err_resp, use_content_length)
                continue

            if isinstance(payload, list):
                responses = [r for item in payload if isinstance(item, dict) for r in [self.handle_rpc_dict(item)] if r is not None]
                if responses:
                    self._write_frame(out_stream, responses, use_content_length)
            elif isinstance(payload, dict):
                resp = self.handle_rpc_dict(payload)
                if resp is not None:
                    self._write_frame(out_stream, resp, use_content_length)

    @staticmethod
    def _write_frame(out_stream, obj: Any, use_content_length: bool) -> None:
        encoded = json.dumps(_json_safe(obj), ensure_ascii=False, allow_nan=False).encode("utf-8")
        if use_content_length:
            header = f"Content-Length: {len(encoded)}\r\n\r\n".encode("ascii")
            out_stream.write(header + encoded)
        else:
            out_stream.write(encoded + b"\n")
        out_stream.flush()


# =========================================================================
# OFFICIAL MCP PYTHON SDK (v1 / v2 / FastMCP) ADAPTER
# =========================================================================

def _try_build_sdk_server(tools: List[Dict[str, Any]]):
    """
    Attempts to instantiate the official `mcp` Python SDK server (`MCPServer` in v2,
    `FastMCP` in v1 or standalone `fastmcp`). Returns (sdk_server, sdk_label) or (None, None).
    """
    server_cls = None
    sdk_label = None

    for mod_name, cls_name in (
        ("mcp.server", "MCPServer"),
        ("mcp.server.mcpserver", "MCPServer"),
        ("mcp.server.fastmcp", "FastMCP"),
        ("fastmcp", "FastMCP"),
    ):
        try:
            mod = __import__(mod_name, fromlist=[cls_name])
            cand = getattr(mod, cls_name, None)
            if cand is not None:
                server_cls = cand
                sdk_label = f"{mod_name}.{cls_name}"
                break
        except ImportError:
            continue

    if server_cls is None:
        return None, None

    tool_annot_cls = None
    try:
        from mcp.types import ToolAnnotations  # type: ignore
        tool_annot_cls = ToolAnnotations
    except ImportError:
        pass

    srv = server_cls(SERVER_NAME)
    tool_sig = inspect.signature(srv.tool)
    supports_annotations_kw = "annotations" in tool_sig.parameters
    supports_direct_hints = "readOnlyHint" in tool_sig.parameters

    for t in tools:
        ann_dict = t["annotations"]
        kwargs: Dict[str, Any] = {"name": t["name"], "description": inspect.getdoc(t["fn"]) or ""}
        if supports_annotations_kw:
            if tool_annot_cls is not None:
                try:
                    kwargs["annotations"] = tool_annot_cls(**ann_dict)
                except Exception:
                    kwargs["annotations"] = ann_dict
            else:
                kwargs["annotations"] = ann_dict
        elif supports_direct_hints:
            for hk in ("title", "readOnlyHint", "destructiveHint", "idempotentHint", "openWorldHint"):
                if hk in tool_sig.parameters and hk in ann_dict:
                    kwargs[hk] = ann_dict[hk]

        decorator = srv.tool(**kwargs)
        decorator(t["fn"])

    return srv, sdk_label


# =========================================================================
# CLI ENTRY POINT
# =========================================================================

def _parse_cli_args(argv: Optional[Sequence[str]] = None) -> argparse.Namespace:
    p = argparse.ArgumentParser(
        description="Headless MCP server (stdio) for the RISC-V Live Tuner & Telemetry Debugger."
    )
    p.add_argument("--ocd-host", default=os.environ.get("RISCV_MCP_OCD_HOST", "127.0.0.1"))
    p.add_argument("--ocd-port", type=int, default=int(os.environ.get("RISCV_MCP_OCD_PORT", "6666")))
    p.add_argument("--target-hart", default=os.environ.get("RISCV_MCP_TARGET_HART") or None)
    p.add_argument("--elf", default=os.environ.get("RISCV_MCP_ELF") or None, help="Optional initial .elf path")
    p.add_argument("--map", default=os.environ.get("RISCV_MCP_MAP") or None, help="Optional initial .map path")
    p.add_argument("--lst", default=os.environ.get("RISCV_MCP_LST") or None, help="Optional initial .lst path")
    p.add_argument("--ocd-cfg", default=os.environ.get("RISCV_MCP_OCD_CFG") or None, help="Optional OpenOCD .cfg path")
    p.add_argument(
        "--source-root",
        action="append",
        default=[],
        help="C source root directory (repeatable)",
    )
    p.add_argument(
        "--allow-writes",
        action="store_true",
        default=(os.environ.get("RISCV_MCP_ALLOW_WRITES", "").strip().lower() in ("1", "true", "yes")),
        help="Enable supervisor RAM writes (controlled strictly at server launch)",
    )
    p.add_argument(
        "--policy",
        default=os.environ.get("RISCV_MCP_WRITE_POLICY") or None,
        help="Optional JSON write-policy file (allowed_symbols, allowed_address_ranges, clamps)",
    )
    p.add_argument(
        "--context-snapshot",
        default=os.environ.get("RISCV_MCP_CONTEXT_SNAPSHOT") or None,
        help="Optional JSON snapshot file from an active human session",
    )
    p.add_argument(
        "--stdlib-stdio",
        action="store_true",
        help="Force built-in zero-dependency stdio JSON-RPC server even if `mcp` package is installed",
    )
    p.add_argument(
        "--self-test",
        action="store_true",
        help="Print registered tool summary & write policy status to stdout and exit",
    )
    return p.parse_args(argv)


def create_core_from_args(args: argparse.Namespace) -> HeadlessDebuggerCore:
    env_roots = [
        r for r in os.environ.get("RISCV_MCP_SOURCE_ROOTS", "").split(os.pathsep) if r.strip()
    ]
    all_roots = list(args.source_root or []) + env_roots

    policy = WritePolicy(allow_writes_flag=args.allow_writes, policy_path=args.policy)
    if policy.load_error:
        _log_stderr(f"WARNING: {policy.load_error}")

    core = HeadlessDebuggerCore(
        write_policy=policy,
        ocd_host=args.ocd_host,
        ocd_port=args.ocd_port,
        target_hart=args.target_hart,
        context_snapshot_path=args.context_snapshot,
    )

    if any([args.elf, args.map, args.lst, args.ocd_cfg, all_roots]):
        res = core.load_firmware_context(
            elf_path=args.elf,
            map_path=args.map,
            lst_path=args.lst,
            ocd_cfg_path=args.ocd_cfg,
            source_roots=all_roots or None,
            ocd_host=args.ocd_host,
            ocd_port=args.ocd_port,
            target_hart=args.target_hart,
        )
        if not res.get("ok"):
            _log_stderr(f"Initial context warning: {res.get('error')}")

    return core


def main(argv: Optional[Sequence[str]] = None) -> int:
    args = _parse_cli_args(argv)
    core = create_core_from_args(args)
    tools = build_tool_registry(core)

    if args.self_test:
        sdk_srv, sdk_lbl = (None, None) if args.stdlib_stdio else _try_build_sdk_server(tools)
        report = {
            "ok": True,
            "server": SERVER_NAME,
            "version": SERVER_VERSION,
            "transport_backend": sdk_lbl or "stdlib_stdio_jsonrpc",
            "tool_count": len(tools),
            "tools": [t["name"] for t in tools],
            "ocd_endpoint": f"{core.ocd_host}:{core.ocd_port}",
            "write_policy": core.write_policy.to_summary_dict(),
        }
        print(json.dumps(report, indent=2))
        return 0

    if not args.stdlib_stdio:
        sdk_srv, sdk_lbl = _try_build_sdk_server(tools)
        if sdk_srv is not None:
            _log_stderr(
                f"Starting {SERVER_NAME} v{SERVER_VERSION} via {sdk_lbl} "
                f"(OCD {core.ocd_host}:{core.ocd_port}, writes_enabled={core.write_policy.writes_enabled})"
            )
            run_sig = inspect.signature(sdk_srv.run)
            if "transport" in run_sig.parameters:
                sdk_srv.run(transport="stdio")
            else:
                sdk_srv.run()
            return 0

    _log_stderr(
        f"Starting {SERVER_NAME} v{SERVER_VERSION} via built-in stdlib stdio JSON-RPC "
        f"(OCD {core.ocd_host}:{core.ocd_port}, writes_enabled={core.write_policy.writes_enabled})"
    )
    StdlibStdioMCPServer(tools).run_stdio()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
