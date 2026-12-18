# mcp_support.py
"""
Offline support layer for the RISC-V Live Debugger MCP server:
  - stderr logging & JSON-RPC NaN/Inf sanitization
  - DWARF (.debug_info) volatile/const qualifier scanner & C expression type resolver
  - Scalar word encoder/decoder, Q-format fixed-point scaling, bitfield extractor, & OpenOCD md* parser
  - Startup-controlled supervisor WritePolicy (allowlists, address ranges, & clamps)
"""
from __future__ import annotations

import fnmatch
import json
import math
import os
import re
import struct
import sys
from typing import Any, Dict, List, Literal, Optional, Tuple, Union

from core.elf_dwarf import (
    _ExprParser,
    _extract_elf_sections,
    _parse_abbrev_table,
    _read_dwarf_form,
    _read_uleb128,
    _tokenize_c_expr,
    find_struct_member,
    get_dwarf_type_size,
    unwrap_dwarf_type,
)

SERVER_NAME = "riscv-live-debugger-mcp"
SERVER_VERSION = "1.1.0"

ValidVarType = Literal[
    "auto", "uint8", "uint16", "uint32", "uint64", "int8", "int16", "int32", "int64", "float", "double"
]
CONCRETE_VAR_TYPES = (
    "uint8", "uint16", "uint32", "uint64", "int8", "int16", "int32", "int64", "float", "double"
)

C_KEYWORDS = {
    "auto", "break", "case", "char", "const", "continue", "default", "do",
    "double", "else", "enum", "extern", "float", "for", "goto", "if",
    "inline", "int", "long", "register", "restrict", "return", "short",
    "signed", "sizeof", "static", "struct", "switch", "typedef", "union",
    "unsigned", "void", "volatile", "while", "_Bool", "_Atomic", "_Static_assert",
    "uint8_t", "uint16_t", "uint32_t", "uint64_t", "int8_t", "int16_t",
    "int32_t", "int64_t", "size_t", "uintptr_t", "intptr_t", "bool", "true", "false",
    "NULL",
}


def log_stderr(msg: str) -> None:
    """Writes diagnostic logs strictly to stderr so stdio JSON-RPC frames remain clean."""
    try:
        sys.stderr.write(f"[{SERVER_NAME}] {msg}\n")
        sys.stderr.flush()
    except Exception:
        pass


def json_safe(obj: Any) -> Any:
    """Recursively sanitizes dicts/lists so NaN/Inf floats never violate JSON-RPC."""
    if isinstance(obj, float):
        if not math.isfinite(obj):
            return None
        return 0.0 if abs(obj) < 1e-15 else obj
    if isinstance(obj, dict):
        return {str(k): json_safe(v) for k, v in obj.items()}
    if isinstance(obj, (list, tuple)):
        return [json_safe(v) for v in obj]
    return obj


# =========================================================================
# DWARF QUALIFIER & EXPRESSION TYPE INTROSPECTION HELPERS
# =========================================================================

def scan_dwarf_qualifier_tags(elf_path: str) -> Tuple[set, set, Dict[str, Tuple[int, int]]]:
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
        _, endian, byteorder, _, sections_by_name = _extract_elf_sections(data)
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


def format_c_type(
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
            tgt_s = format_c_type(types, t.get("target"), volatile_dies, const_dies, depth + 1)
            base_s = f"{tgt_s} *" if tgt_s != "unknown" else "void *"
        elif kind == "array":
            elem_s = format_c_type(types, t.get("target"), volatile_dies, const_dies, depth + 1)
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


def dwarf_tref_to_mcp_var_type(types: dict, type_ref: Optional[int]) -> Optional[str]:
    """Maps a DWARF type_ref to an exact MCP scalar var_type including 64-bit ints, 'float', & 'double'."""
    if type_ref is None:
        return None
    t, _ = unwrap_dwarf_type(types, type_ref)
    if not t:
        return None
    if t["kind"] == "pointer":
        return "uint64" if t.get("byte_size") == 8 else "uint32"
    if t["kind"] == "base":
        sz = t.get("byte_size")
        if t.get("is_float"):
            return "float" if sz == 4 else ("double" if sz == 8 else None)
        prefix = "int" if t.get("signed") else "uint"
        if sz in (1, 2, 4, 8):
            return f"{prefix}{sz * 8}"
    return None


def resolve_expression_type_info(
    expr: str,
    elf_info: dict,
    volatile_dies: set,
    const_dies: set,
) -> Dict[str, Any]:
    """
    Walks a C expression AST against DWARF `types` and `var_types` to resolve
    leaf C type, scalar/array element types, byte size, and volatile/const qualifiers.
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
        info["c_type"] = format_c_type(local_types, final_tref, volatile_dies, const_dies)
        info["byte_size"] = get_dwarf_type_size(local_types, final_tref)
        info["scalar_var_type"] = dwarf_tref_to_mcp_var_type(local_types, final_tref)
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
                cur_elem = t_unw.get("target")
                while cur_elem is not None:
                    eu, _ = unwrap_dwarf_type(local_types, cur_elem)
                    if eu and eu["kind"] == "array":
                        cur_elem = eu.get("target")
                    else:
                        break
                info["elem_var_type"] = dwarf_tref_to_mcp_var_type(local_types, cur_elem)
            elif t_unw["kind"] == "pointer":
                info["elem_var_type"] = dwarf_tref_to_mcp_var_type(local_types, t_unw.get("target"))

    return info


# =========================================================================
# WORD ENCODING, DECODING & BITFIELD HELPERS
# =========================================================================

def var_type_elem_bytes(var_type: str) -> int:
    if var_type in ("uint8", "int8"):
        return 1
    if var_type in ("uint16", "int16"):
        return 2
    if var_type in ("uint64", "int64", "double"):
        return 8
    return 4


def _parse_numeric_or_hex_input(val: Union[int, float, str]) -> Union[int, float]:
    """Parses int, float, or exact decimal/0x-hex string without losing 64-bit integer precision."""
    if isinstance(val, bool):
        raise ValueError(f"Boolean is not a valid numeric value: {val!r}")
    if isinstance(val, (int, float)):
        return val
    if isinstance(val, str):
        s = val.strip()
        if not s:
            raise ValueError("Empty string value.")
        if re.fullmatch(r"[+-]?0[xX][0-9a-fA-F_]+", s):
            return int(s.replace("_", ""), 16)
        if re.fullmatch(r"[+-]?\d+", s):
            return int(s, 10)
        return float(s)
    raise ValueError(f"Unsupported value type: {val!r}")


def decode_raw_word(raw_uval: int, var_type: str, frac_bits: int = 0) -> Union[int, float, None]:
    if var_type == "float":
        packed = struct.pack("<I", int(raw_uval) & 0xFFFFFFFF)
        fval = struct.unpack("<f", packed)[0]
        return round(float(fval), 7) if math.isfinite(fval) else None
    if var_type == "double":
        packed = struct.pack("<Q", int(raw_uval) & 0xFFFFFFFFFFFFFFFF)
        dval = struct.unpack("<d", packed)[0]
        return float(dval) if math.isfinite(dval) else None

    bits = 64 if "64" in var_type else (8 if "8" in var_type else (16 if "16" in var_type else 32))
    mask = (1 << bits) - 1
    val = int(raw_uval) & mask
    if var_type.startswith("int") and (val & (1 << (bits - 1))):
        val -= 1 << bits

    if frac_bits:
        fb = int(frac_bits)
        max_fb = bits - 1
        if fb < 0 or fb > max_fb:
            raise ValueError(f"frac_bits must be between 0 and {max_fb} (got {fb}).")
        if fb > 0:
            return round(val / float(1 << fb), 12 if bits == 64 else 7)
    return int(val)


def encode_value_to_raw(
    eng_value: Union[int, float, str],
    var_type: str,
    frac_bits: int = 0,
) -> Tuple[str, int, str, Union[int, float], Optional[str]]:
    """
    Encodes an engineering/integer/hex-string value into:
      (tcl_write_cmd, raw_unsigned_int, raw_hex_str, effective_written_value, clamp_note)
    Note: For 64-bit types ('uint64', 'int64', 'double'), tcl_write_cmd is 'mww2' (paired 32-bit mww in 1 halt).
    """
    parsed_val = _parse_numeric_or_hex_input(eng_value)
    if isinstance(parsed_val, float) and not math.isfinite(parsed_val):
        raise ValueError(f"Non-finite numeric value: {eng_value!r}")

    if var_type == "float":
        fval = float(parsed_val)
        if not math.isfinite(fval):
            raise ValueError(f"Non-finite float value: {eng_value!r}")
        packed = struct.pack("<f", fval)
        raw_u32 = struct.unpack("<I", packed)[0]
        eff_val = round(struct.unpack("<f", packed)[0], 7)
        return "mww", raw_u32, f"0x{raw_u32:08X}", eff_val, None

    if var_type == "double":
        dval = float(parsed_val)
        if not math.isfinite(dval):
            raise ValueError(f"Non-finite double value: {eng_value!r}")
        packed = struct.pack("<d", dval)
        raw_u64 = struct.unpack("<Q", packed)[0]
        eff_val = float(struct.unpack("<d", packed)[0])
        return "mww2", raw_u64, f"0x{raw_u64:016X}", eff_val, None

    bits = 64 if "64" in var_type else (8 if "8" in var_type else (16 if "16" in var_type else 32))
    fb = int(frac_bits or 0)
    max_fb = bits - 1
    if fb < 0 or fb > max_fb:
        raise ValueError(f"frac_bits must be between 0 and {max_fb} (got {fb}).")

    # Preserve exact 64-bit integer precision when frac_bits == 0 and input is an exact int
    if fb == 0 and isinstance(parsed_val, int):
        # Allow unsigned hex literals like "0xFFFFFFFFFFFFFFFF" even for int64 if user passed 0x... string
        if (
            var_type == "int64"
            and isinstance(eng_value, str)
            and eng_value.strip().lower().startswith("0x")
            and (1 << 63) <= parsed_val < (1 << 64)
        ):
            scaled_int = parsed_val - (1 << 64)
        else:
            scaled_int = parsed_val
    else:
        scaled_int = int(round(float(parsed_val) * (1 << fb))) if fb > 0 else int(round(float(parsed_val)))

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
    cmd = "mwb" if bits == 8 else ("mwh" if bits == 16 else ("mww2" if bits == 64 else "mww"))
    nibbles = bits // 4
    hex_str = f"0x{raw_u:0{nibbles}X}"
    eff_val = round(scaled_int / float(1 << fb), 12 if bits == 64 else 7) if fb > 0 else scaled_int
    return cmd, raw_u, hex_str, eff_val, clamp_note


def extract_bitfields(raw_u32: int, bits: int, bitfield_spec: Optional[Dict[str, str]]) -> Optional[Dict[str, Any]]:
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


_OCD_MD_LINE_RE = re.compile(r"^\s*0x[0-9a-fA-F]+\s*:\s*(.+)$")


def parse_ocd_md_words(raw_text: str, bits: int = 32) -> List[int]:
    """Parses one or more lines of OpenOCD mdb/mdh/mdw output ('0xADDR: WORD0 ...') into unsigned integers.
    When bits == 64, pairs adjacent little-endian 32-bit words into 64-bit unsigned ints.
    Rejects 'Error: ...' lines so error addresses or hex-letter words never parse as valid RAM data.
    """
    words: List[int] = []
    for line in (raw_text or "").splitlines():
        m = _OCD_MD_LINE_RE.match(line)
        if not m:
            continue
        for tok in m.group(1).split():
            if re.fullmatch(r"(?:0[xX])?[0-9a-fA-F]+", tok):
                words.append(int(tok, 16))
            else:
                break
    if bits == 64:
        paired: List[int] = []
        for i in range(0, len(words) - 1, 2):
            paired.append(((words[i + 1] & 0xFFFFFFFF) << 32) | (words[i] & 0xFFFFFFFF))
        return paired
    return words


# =========================================================================
# STARTUP-CONTROLLED WRITE POLICY MANAGER
# =========================================================================

class WritePolicy:
    """
    Human-controlled supervisor write policy initialized strictly at process startup.
    AI tools can inspect this policy and run `dry_run=True` checks, but cannot unlock it.
    """

    def __init__(
        self,
        allow_writes_flag: bool = False,
        policy_path: Optional[str] = None,
        auto_discover: bool = True,
    ):
        self.policy_path: Optional[str] = None
        self.load_error: Optional[str] = None
        self.writes_enabled: bool = bool(allow_writes_flag)
        self.require_allowlist: bool = False
        self.allowed_symbols: List[str] = []
        self.denied_symbols: List[str] = []
        self.allowed_address_ranges: List[Tuple[int, int]] = []
        self.clamps: Dict[str, Dict[str, Any]] = {}

        cand_path = policy_path
        if not cand_path and auto_discover and os.path.isfile("mcp_write_policy.json"):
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
                        lo, hi = int(str(rng[0]), 0), int(str(rng[1]), 0)
                        self.allowed_address_ranges.append((min(lo, hi), max(lo, hi)))
                    elif isinstance(rng, dict) and "start" in rng and "end" in rng:
                        lo, hi = int(str(rng["start"]), 0), int(str(rng["end"]), 0)
                        self.allowed_address_ranges.append((min(lo, hi), max(lo, hi)))

                raw_clamps = cfg.get("clamps", {})
                if isinstance(raw_clamps, dict):
                    for pat, rule in raw_clamps.items():
                        if isinstance(rule, (list, tuple)) and len(rule) == 2:
                            self.clamps[str(pat)] = {
                                "min": _parse_numeric_or_hex_input(rule[0]) if rule[0] is not None else None,
                                "max": _parse_numeric_or_hex_input(rule[1]) if rule[1] is not None else None,
                                "action": "clamp",
                            }
                        elif isinstance(rule, dict):
                            self.clamps[str(pat)] = {
                                "min": _parse_numeric_or_hex_input(rule["min"]) if rule.get("min") is not None else None,
                                "max": _parse_numeric_or_hex_input(rule["max"]) if rule.get("max") is not None else None,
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
        root_symbol_bounds: Optional[Tuple[int, int]] = None,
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

        expr_direct_ok = any(fnmatch.fnmatchcase(clean_expr, pat) for pat in self.allowed_symbols)
        root_sym_ok = bool(
            root_symbol
            and any(fnmatch.fnmatchcase(root_symbol, pat) for pat in self.allowed_symbols)
        )
        if root_sym_ok and not expr_direct_ok and addr_int is not None and root_symbol_bounds is not None:
            sym_base, sym_size = root_symbol_bounds
            if sym_size > 0:
                end_w = addr_int + max(1, elem_bytes) - 1
                if addr_int < sym_base or end_w >= (sym_base + sym_size):
                    return (
                        False,
                        f"Write to '{clean_expr}' (0x{addr_int:08X}) falls outside '{root_symbol}' bounds "
                        f"[0x{sym_base:08X}..0x{(sym_base + sym_size - 1):08X}].",
                    )

        sym_ok = expr_direct_ok or root_sym_ok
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
        self, expr: str, root_symbol: Optional[str], value: Union[int, float, str]
    ) -> Tuple[Union[int, float, str], Optional[str], Optional[str]]:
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
                    root_symbol and fnmatch.fnmatchcase(root_symbol, pat)
                ):
                    matched_pat = pat
                    matched_rule = rule
                    break

        if not matched_rule:
            return value, None, None

        num_val = _parse_numeric_or_hex_input(value)
        raw_lo = matched_rule.get("min")
        raw_hi = matched_rule.get("max")
        lo = _parse_numeric_or_hex_input(raw_lo) if raw_lo is not None else None
        hi = _parse_numeric_or_hex_input(raw_hi) if raw_hi is not None else None
        action = matched_rule.get("action", "clamp")

        out_of_bounds = (lo is not None and num_val < lo) or (hi is not None and num_val > hi)
        if not out_of_bounds:
            return value, None, None

        if action == "reject":
            return (
                value,
                None,
                f"Value {value} for '{clean_expr}' violates policy clamp [{raw_lo}, {raw_hi}] "
                f"(rule '{matched_pat}', action=reject).",
            )

        clamped = num_val
        if lo is not None and clamped < lo:
            clamped = lo
        if hi is not None and clamped > hi:
            clamped = hi
        warn = (
            f"Policy clamp '{matched_pat}' adjusted '{clean_expr}' value {value} -> {clamped} "
            f"(bounds [{raw_lo}, {raw_hi}])."
        )
        return clamped, warn, None