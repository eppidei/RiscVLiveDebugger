# elf_dwarf.py
"""
Zero-dependency ELF32/ELF64 & DWARF (v2-v5) parser for RISC-V (RV32 / RV64) & ARM
live telemetry, symbol safety/cache classification, and hardware breakpoint debugging.
"""
import os
import re
import struct
import zlib

from core.dwarf_lines import (
    _addr_in_exec_ranges,
    _insn_step_at,
    _parse_dwarf_lines,
    _read_cstring,
    _read_sleb128,
    _read_uleb128,
)
from core.elf_expr_planner import (
    _ExprParser,
    _tokenize_c_expr,
    dwarf_type_to_widget_type,
    execute_address_plan,
    find_struct_member,
    get_dwarf_type_size,
    inspect_dwarf_qualifiers,
    plan_c_expression,
    unwrap_dwarf_type,
)

_IGNORED_SYM_PREFIXES = (
    "__",
    "_impure",
    "_global_impure",
    "_ctype_",
)

_IGNORED_EXACT_SYMS = {
    "_start",
    "_end",
    "_edata",
    "_fbss",
    "_ebss",
    "_sbss",
    "_sdata",
    "_sidata",
    "_etext",
    "_stext",
    "_srodata",
    "_erodata",
    "_sinit",
    "_einit",
    "_heap",
    "_stack",
    "_estack",
    "_sstack",
    "_gp",
    "gp",
    "end",
    "edata",
    "etext",
    "heap_start",
    "heap_end",
    "stack_top",
    "stack_bottom",
}

_DWARF_QUAL_MAP = {
    0x16: "typedef",
    0x26: "const",
    0x35: "volatile",
    0x37: "restrict",
    0x47: "atomic",
}


# =========================================================================
# ELF SECTION & SYMBOL TABLE PARSER (ELF32 & ELF64)
# =========================================================================

def _extract_elf_sections(data: bytes):
    if len(data) < 52 or data[:4] != b"\x7fELF":
        raise ValueError("Not a valid ELF binary file.")

    ei_class = data[4]  # 1 = ELF32, 2 = ELF64
    ei_data = data[5]   # 1 = little-endian, 2 = big-endian
    if ei_class == 2 and len(data) < 64:
        raise ValueError("Truncated ELF64 header.")

    if ei_class not in (1, 2) or ei_data not in (1, 2):
        raise ValueError("Unsupported ELF class or endianness.")

    endian = "<" if ei_data == 1 else ">"
    byteorder = "little" if ei_data == 1 else "big"

    if ei_class == 1:
        e_shoff, _, _, _, _, e_shentsize, e_shnum, e_shstrndx = struct.unpack_from(f"{endian}2I6H", data, 32)
        min_shdr_sz = 40
    else:
        e_shoff, _, _, _, _, e_shentsize, e_shnum, e_shstrndx = struct.unpack_from(f"{endian}QI6H", data, 40)
        min_shdr_sz = 64

    if e_shoff == 0 or e_shentsize < min_shdr_sz or e_shoff >= len(data):
        raise ValueError("ELF file contains no valid section header table.")

    def _unpack_shdr(off: int):
        if ei_class == 1:
            return struct.unpack_from(f"{endian}10I", data, off)
        return struct.unpack_from(f"{endian}2I4Q2I2Q", data, off)

    if e_shnum == 0 or e_shstrndx == 0xFFFF:
        if e_shoff + min_shdr_sz > len(data):
            raise ValueError("Truncated ELF section header 0.")
        sh0 = _unpack_shdr(e_shoff)
        if e_shnum == 0:
            e_shnum = sh0[5]
        if e_shstrndx == 0xFFFF:
            e_shstrndx = sh0[6]

    if e_shnum == 0:
        raise ValueError("ELF file contains zero section headers.")

    raw_shdrs = []
    for i in range(e_shnum):
        off = e_shoff + i * e_shentsize
        if off + min_shdr_sz > len(data):
            break
        raw_shdrs.append(_unpack_shdr(off))

    shstr_data = b""
    if 0 <= e_shstrndx < len(raw_shdrs):
        _, _, _, _, s_off, s_sz, _, _, _, _ = raw_shdrs[e_shstrndx]
        if 0 <= s_off < len(data):
            shstr_data = data[s_off : min(len(data), s_off + s_sz)]

    sections_by_idx = []
    sections_by_name = {}

    for idx, sh in enumerate(raw_shdrs):
        sh_name, sh_type, sh_flags, sh_addr, sh_offset, sh_size, sh_link, sh_info, _, sh_entsize = sh
        name, _ = _read_cstring(shstr_data, sh_name)

        if sh_type == 8 or sh_size == 0 or sh_offset >= len(data):  # 8 = SHT_NOBITS (.bss)
            sec_bytes = b""
        else:
            sec_bytes = data[sh_offset : min(len(data), sh_offset + sh_size)]

        if sec_bytes and (sh_flags & 0x800):
            ch_sz = 12 if ei_class == 1 else 24
            if len(sec_bytes) >= ch_sz:
                ch_type = struct.unpack_from(f"{endian}I", sec_bytes, 0)[0]
                if ch_type == 1:
                    try:
                        sec_bytes = zlib.decompress(sec_bytes[ch_sz:])
                    except zlib.error:
                        sec_bytes = b""
        elif name.startswith(".zdebug_") and sec_bytes[:4] == b"ZLIB" and len(sec_bytes) >= 12:
            try:
                sec_bytes = zlib.decompress(sec_bytes[12:])
                name = "." + name[2:]
            except zlib.error:
                sec_bytes = b""

        sec_obj = {
            "idx": idx,
            "name": name,
            "type": sh_type,
            "flags": sh_flags,
            "addr": sh_addr,
            "size": sh_size,
            "link": sh_link,
            "info": sh_info,
            "entsize": sh_entsize,
            "data": sec_bytes,
        }
        sections_by_idx.append(sec_obj)
        if name not in sections_by_name or sec_bytes:
            sections_by_name[name] = sec_obj

    return ei_class, endian, byteorder, sections_by_idx, sections_by_name


def _parse_elf_symtab(ei_class: int, endian: str, sections_by_idx: list):
    symbol_table = {}
    var_symbols = {}
    var_sections = {}
    func_symbols = {}
    func_entries = {}
    addr_to_func = {}
    global_seen = set()

    exec_ranges = []
    exec_sections = []
    data_sections = []
    sec_kind = {}
    non_var_secs = set()

    for sec in sections_by_idx:
        flags = sec["flags"]
        sname = (sec["name"] or "").lower()
        if sec["size"] <= 0:
            continue

        if (flags & 0x400) or any(k in sname for k in (".tdata", ".tbss")):
            non_var_secs.add(sec["idx"])
            continue
        if any(k in sname for k in (".heap", ".stack")):
            non_var_secs.add(sec["idx"])
            continue

        is_exec = bool(flags & 0x4) or any(
            k in sname for k in (".entry", ".text", ".init", ".fini", ".ram_code", ".itim", ".fast_code", ".vector")
        )
        is_var = bool(flags & 0x2) or any(
            k in sname
            for k in (
                ".data", ".bss", ".sdata", ".sbss", ".rodata", ".srodata",
                ".uncached", "nocache", "noncache", "common", ".noinit", ".l2", ".dma",
            )
        )

        if is_exec:
            sec_kind[sec["idx"]] = "func"
            exec_ranges.append((sec["addr"], sec["addr"] + sec["size"]))
            if sec["data"]:
                exec_sections.append((sec["addr"], sec["addr"] + len(sec["data"]), sec["data"]))
        elif is_var:
            sec_kind[sec["idx"]] = "var"
            data_sections.append(
                {
                    "name": sec["name"] or "",
                    "addr": sec["addr"],
                    "size": sec["size"],
                    "type": sec["type"],
                    "flags": flags,
                }
            )

    sym_secs = [s for s in sections_by_idx if s["type"] == 2]
    if not sym_secs:
        sym_secs = [s for s in sections_by_idx if s["type"] == 11]

    default_ent_sz = 16 if ei_class == 1 else 24

    for sec in sym_secs:
        str_idx = sec["link"]
        if not (0 <= str_idx < len(sections_by_idx)):
            continue
        strtab = sections_by_idx[str_idx]["data"]
        sym_data = sec["data"]
        ent_sz = sec["entsize"] if (sec["entsize"] and sec["entsize"] >= default_ent_sz) else default_ent_sz

        for off in range(0, len(sym_data) - ent_sz + 1, ent_sz):
            if ei_class == 1:
                st_name, st_value, st_size, st_info, _, st_shndx = struct.unpack_from(f"{endian}3I2BH", sym_data, off)
            else:
                st_name, st_info, _, st_shndx, st_value, st_size = struct.unpack_from(f"{endian}I2BH2Q", sym_data, off)

            if st_shndx in (0, 0xFFF1) or st_value == 0 or st_shndx in non_var_secs:
                continue

            st_bind = st_info >> 4
            st_type = st_info & 0xF
            if st_type in (3, 4, 6):
                continue

            sym_name, _ = _read_cstring(strtab, st_name)
            if not sym_name:
                continue

            if sym_name in ("_start", "__start") and sec_kind.get(st_shndx) == "func":
                clean_start = st_value & ~1
                func_entries.setdefault(sym_name, clean_start)
                for a in range(clean_start, clean_start + min(max(st_size, 4), 0x1000), 2):
                    addr_to_func.setdefault(a, sym_name)
                continue

            if sym_name in _IGNORED_EXACT_SYMS or sym_name.startswith(_IGNORED_SYM_PREFIXES):
                continue

            if "." in sym_name:
                base_fn = sym_name.split(".", 1)[0]
                if st_type == 2 and st_size > 0 and re.match(r"^[a-zA-Z_]\w*$", base_fn):
                    clean_c = st_value & ~1
                    func_entries.setdefault(base_fn, clean_c)
                    for a in range(clean_c, clean_c + min(st_size, 0x20000), 2):
                        addr_to_func.setdefault(a, base_fn)
                continue

            if not re.match(r"^[a-zA-Z_]\w*$", sym_name):
                continue

            if st_type == 2:
                kind = "func"
            elif st_type == 1 or st_shndx == 0xFFF2:
                kind = "var"
            elif st_type == 0:
                sk = sec_kind.get(st_shndx)
                if sk == "func":
                    kind = "func"
                elif sk == "var" and st_size > 0:
                    kind = "var"
                else:
                    kind = None
            else:
                kind = None

            if kind is None:
                continue

            is_global = st_bind in (1, 2)
            if not is_global and sym_name in global_seen:
                continue
            if is_global:
                global_seen.add(sym_name)

            clean_addr = (st_value & ~1) if kind == "func" else st_value
            norm_addr = f"0x{clean_addr:08X}"

            symbol_table[sym_name] = norm_addr
            if kind == "func":
                func_symbols[sym_name] = norm_addr
                func_entries[sym_name] = clean_addr
                if st_size > 0:
                    for a in range(clean_addr, clean_addr + min(st_size, 0x20000), 2):
                        addr_to_func[a] = sym_name
            else:
                var_symbols[sym_name] = norm_addr
                if 0 <= st_shndx < len(sections_by_idx):
                    var_sections[sym_name] = sections_by_idx[st_shndx]["name"] or ""
                elif st_shndx == 0xFFF2:
                    var_sections[sym_name] = "COMMON"

    return (
        symbol_table,
        var_symbols,
        func_symbols,
        func_entries,
        addr_to_func,
        exec_ranges,
        exec_sections,
        var_sections,
        data_sections,
    )


# =========================================================================
# DWARF .debug_info TYPE, VARIABLE & SUBPROGRAM PARSER (v2, v3, v4, v5)
# =========================================================================

def _parse_abbrev_table(abbrev_sec: bytes, start_off: int) -> dict:
    table = {}
    pos = start_off
    n = len(abbrev_sec)
    while pos < n:
        code, pos = _read_uleb128(abbrev_sec, pos)
        if code == 0:
            break
        tag, pos = _read_uleb128(abbrev_sec, pos)
        if pos >= n:
            break
        has_children = bool(abbrev_sec[pos])
        pos += 1
        attrs = []
        while pos < n:
            at_name, pos = _read_uleb128(abbrev_sec, pos)
            at_form, pos = _read_uleb128(abbrev_sec, pos)
            if at_name == 0 and at_form == 0:
                break
            imp_val = None
            if at_form == 0x21:  # DW_FORM_implicit_const
                imp_val, pos = _read_sleb128(abbrev_sec, pos)
            attrs.append((at_name, at_form, imp_val))
        table[code] = (tag, has_children, attrs)
    return table


def _read_dwarf_form(
    buf: bytes,
    pos: int,
    form: int,
    imp_val,
    endian: str,
    byteorder: str,
    addr_size: int,
    offset_size: int,
    version: int,
    cu_start: int,
    debug_str: bytes,
    debug_line_str: bytes,
):
    if form == 0x01:
        val = int.from_bytes(buf[pos : pos + addr_size], byteorder)
        return val, pos + addr_size
    if form == 0x03:
        ln = struct.unpack_from(f"{endian}H", buf, pos)[0]
        return buf[pos + 2 : pos + 2 + ln], pos + 2 + ln
    if form == 0x04:
        ln = struct.unpack_from(f"{endian}I", buf, pos)[0]
        return buf[pos + 4 : pos + 4 + ln], pos + 4 + ln
    if form == 0x05:
        return struct.unpack_from(f"{endian}H", buf, pos)[0], pos + 2
    if form == 0x06:
        return struct.unpack_from(f"{endian}I", buf, pos)[0], pos + 4
    if form == 0x07:
        return struct.unpack_from(f"{endian}Q", buf, pos)[0], pos + 8
    if form == 0x08:
        return _read_cstring(buf, pos)
    if form in (0x09, 0x18):
        ln, pos = _read_uleb128(buf, pos)
        return buf[pos : pos + ln], pos + ln
    if form == 0x0A:
        ln = buf[pos]
        return buf[pos + 1 : pos + 1 + ln], pos + 1 + ln
    if form == 0x0B:
        return buf[pos], pos + 1
    if form == 0x0C:
        return bool(buf[pos]), pos + 1
    if form == 0x0D:
        return _read_sleb128(buf, pos)
    if form == 0x0E:
        s_off = int.from_bytes(buf[pos : pos + offset_size], byteorder)
        s, _ = _read_cstring(debug_str, s_off)
        return s, pos + offset_size
    if form == 0x0F:
        return _read_uleb128(buf, pos)
    if form == 0x10:
        rsz = addr_size if version == 2 else offset_size
        return ("ref", int.from_bytes(buf[pos : pos + rsz], byteorder)), pos + rsz
    if form == 0x11:
        return ("ref", cu_start + buf[pos]), pos + 1
    if form == 0x12:
        return ("ref", cu_start + struct.unpack_from(f"{endian}H", buf, pos)[0]), pos + 2
    if form == 0x13:
        return ("ref", cu_start + struct.unpack_from(f"{endian}I", buf, pos)[0]), pos + 4
    if form == 0x14:
        return ("ref", cu_start + struct.unpack_from(f"{endian}Q", buf, pos)[0]), pos + 8
    if form == 0x15:
        v, pos = _read_uleb128(buf, pos)
        return ("ref", cu_start + v), pos
    if form == 0x16:
        actual_form, pos = _read_uleb128(buf, pos)
        return _read_dwarf_form(
            buf, pos, actual_form, None, endian, byteorder, addr_size, offset_size, version, cu_start, debug_str, debug_line_str
        )
    if form == 0x17:
        return int.from_bytes(buf[pos : pos + offset_size], byteorder), pos + offset_size
    if form == 0x19:
        return True, pos
    if form in (0x1A, 0x1F02):
        idx, pos = _read_uleb128(buf, pos)
        return ("strx", idx), pos
    if form in (0x1B, 0x1F01):
        idx, pos = _read_uleb128(buf, pos)
        return ("addrx", idx), pos
    if form in (0x22, 0x23):
        _, pos = _read_uleb128(buf, pos)
        return None, pos
    if form == 0x1C:
        return None, pos + 4
    if form in (0x1D, 0x1F20, 0x1F21):
        return None, pos + offset_size
    if form == 0x1E:
        return buf[pos : pos + 16], pos + 16
    if form == 0x1F:
        s_off = int.from_bytes(buf[pos : pos + offset_size], byteorder)
        s, _ = _read_cstring(debug_line_str, s_off)
        return s, pos + offset_size
    if form in (0x20, 0x24):
        return None, pos + 8
    if form == 0x21:
        return imp_val, pos
    if form in (0x25, 0x26, 0x27, 0x28):
        sz = form - 0x24
        idx = int.from_bytes(buf[pos : pos + sz], byteorder)
        return ("strx", idx), pos + sz
    if form in (0x29, 0x2A, 0x2B, 0x2C):
        sz = form - 0x28
        idx = int.from_bytes(buf[pos : pos + sz], byteorder)
        return ("addrx", idx), pos + sz
    raise ValueError(f"Unknown DWARF form 0x{form:X}")


def _decode_member_offset(val) -> int:
    if isinstance(val, int):
        return max(0, val)
    if isinstance(val, (bytes, bytearray)):
        if not val:
            return 0
        op = val[0]
        if op in (0x23, 0x10):
            off, _ = _read_uleb128(val, 1)
            return off
        if 0x30 <= op <= 0x4F:
            return op - 0x30
    return 0


def _decode_static_location_addr(loc_val, addr_size: int, byteorder: str, debug_addr: bytes, addr_base: int):
    if not isinstance(loc_val, (bytes, bytearray)) or not loc_val:
        return None

    op = loc_val[0]
    addr = None
    next_p = 1

    if op == 0x03 and len(loc_val) >= 1 + addr_size:
        addr = int.from_bytes(loc_val[1 : 1 + addr_size], byteorder)
        next_p = 1 + addr_size
    elif op == 0xA1 and debug_addr:
        idx, next_p = _read_uleb128(loc_val, 1)
        off = addr_base + idx * addr_size
        if 0 <= off <= len(debug_addr) - addr_size:
            addr = int.from_bytes(debug_addr[off : off + addr_size], byteorder)

    if addr is None or addr <= 0 or addr in (0xFFFFFFFF, 0xFFFFFFFFFFFFFFFF):
        return None

    if next_p < len(loc_val):
        if loc_val[next_p] == 0x23:
            off_add, end_p = _read_uleb128(loc_val, next_p + 1)
            if end_p == len(loc_val):
                return addr + off_add
        return None

    return addr


def _parse_dwarf_types_and_vars(
    info_sec: bytes,
    abbrev_sec: bytes,
    debug_str: bytes,
    debug_line_str: bytes,
    debug_str_offsets: bytes,
    debug_addr: bytes,
    endian: str,
    byteorder: str,
    default_addr_size: int,
    exec_ranges: list,
):
    types = {}
    named_structs = {}
    var_decls = {}
    subprog_decls = {}
    var_types = {}
    var_type_has_def = set()
    var_addrs = {}
    dwarf_funcs = {}
    global_var_names = set()
    abbrev_cache = {}

    _WANTED_ATTRS = {
        0x02, 0x03, 0x0B, 0x0D, 0x11, 0x12, 0x2F, 0x31, 0x37,
        0x38, 0x3C, 0x3E, 0x3F, 0x47, 0x49, 0x6B, 0x72, 0x73,
    }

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
            addr_base = 8 if addr_size == 4 else 16

            def _resolve_str(val):
                if isinstance(val, str):
                    return val
                if isinstance(val, tuple) and val[0] == "strx" and debug_str_offsets:
                    off_pos = str_offsets_base + val[1] * offset_size
                    if 0 <= off_pos <= len(debug_str_offsets) - offset_size:
                        s_off = int.from_bytes(debug_str_offsets[off_pos : off_pos + offset_size], byteorder)
                        s, _ = _read_cstring(debug_str, s_off)
                        return s
                return None

            def _resolve_addr(val):
                if isinstance(val, int):
                    return val
                if isinstance(val, tuple) and val[0] == "addrx" and debug_addr:
                    off_pos = addr_base + val[1] * addr_size
                    if 0 <= off_pos <= len(debug_addr) - addr_size:
                        return int.from_bytes(debug_addr[off_pos : off_pos + addr_size], byteorder)
                return None

            parent_stack = []
            p = pos

            while p < cu_end:
                die_off = p
                code, p = _read_uleb128(info_sec, p)
                if code == 0:
                    if parent_stack:
                        popped_tag, popped_off = parent_stack.pop()
                        if popped_tag in (0x13, 0x17) and popped_off in types:
                            st_obj = types[popped_off]
                            if st_obj.get("name") and not st_obj.get("declaration") and st_obj.get("members"):
                                named_structs[(st_obj["kind"], st_obj["name"])] = popped_off
                    continue

                entry = abbrevs.get(code)
                if entry is None:
                    break
                tag, has_children, attr_specs = entry

                attrs = {}
                for at_name, at_form, imp_val in attr_specs:
                    val, p = _read_dwarf_form(
                        info_sec, p, at_form, imp_val, endian, byteorder,
                        addr_size, offset_size, version, cu_start, debug_str, debug_line_str,
                    )
                    if at_name in _WANTED_ATTRS:
                        attrs[at_name] = val

                if tag in (0x11, 0x4A):
                    if isinstance(attrs.get(0x72), int):
                        str_offsets_base = attrs[0x72]
                    if isinstance(attrs.get(0x73), int):
                        addr_base = attrs[0x73]

                name = _resolve_str(attrs.get(0x03))
                t_ref_raw = attrs.get(0x49)
                t_ref = t_ref_raw[1] if (isinstance(t_ref_raw, tuple) and t_ref_raw[0] == "ref") else None
                byte_sz = attrs.get(0x0B) if isinstance(attrs.get(0x0B), int) else None
                is_decl = bool(attrs.get(0x3C))
                parent_tag, parent_off = parent_stack[-1] if parent_stack else (0, None)
                in_subprogram = any(pt in (0x2E, 0x1D) for pt, _ in parent_stack)

                # 1. Base & Enum Types
                if tag in (0x24, 0x04):
                    enc = attrs.get(0x3E, 0)
                    types[die_off] = {
                        "kind": "base",
                        "name": name or ("enum" if tag == 0x04 else "int"),
                        "byte_size": byte_sz or 4,
                        "signed": enc in (5, 6),
                        "is_float": enc == 4,
                    }

                # 2. Qualifiers & Typedefs (preserves volatile / const / restrict / atomic / typedef)
                elif tag in _DWARF_QUAL_MAP:
                    types[die_off] = {
                        "kind": "qualifier",
                        "qual": _DWARF_QUAL_MAP[tag],
                        "tag": tag,
                        "name": name,
                        "target": t_ref,
                    }

                # 3. Pointer Type
                elif tag == 0x0F:
                    types[die_off] = {
                        "kind": "pointer",
                        "byte_size": byte_sz or addr_size or default_addr_size,
                        "target": t_ref,
                    }

                # 4. Array Type & Subrange Bounds
                elif tag == 0x01:
                    types[die_off] = {
                        "kind": "array",
                        "target": t_ref,
                        "dims": [],
                    }
                elif tag == 0x21 and parent_tag == 0x01 and parent_off in types:
                    cnt = attrs.get(0x37)
                    if not isinstance(cnt, int):
                        ub = attrs.get(0x2F)
                        if isinstance(ub, int) and 0 <= ub < 0xFFFFFFFF:
                            cnt = ub + 1
                        elif ub in (0xFFFFFFFF, 0xFFFFFFFFFFFFFFFF, -1):
                            cnt = 0
                        else:
                            cnt = None
                    types[parent_off]["dims"].append(cnt)

                # 5. Struct & Union Types + Members
                elif tag in (0x13, 0x17):
                    types[die_off] = {
                        "kind": "struct" if tag == 0x13 else "union",
                        "name": name,
                        "byte_size": byte_sz or 0,
                        "declaration": is_decl,
                        "members": [],
                    }
                elif tag == 0x0D and parent_tag in (0x13, 0x17) and parent_off in types:
                    if 0x38 in attrs:
                        m_off = _decode_member_offset(attrs[0x38])
                    elif 0x6B in attrs and isinstance(attrs[0x6B], int):
                        m_off = max(0, attrs[0x6B]) // 8
                    else:
                        m_off = 0
                    bit_sz = attrs.get(0x0D) if isinstance(attrs.get(0x0D), int) else None
                    types[parent_off]["members"].append((name, m_off, t_ref, bit_sz))

                # 6. Subprograms
                elif tag == 0x2E:
                    spec_raw = attrs.get(0x47) or attrs.get(0x31)
                    spec_off = spec_raw[1] if (isinstance(spec_raw, tuple) and spec_raw[0] == "ref") else None
                    if not name and spec_off in subprog_decls:
                        name = subprog_decls[spec_off]
                    if name:
                        subprog_decls[die_off] = name
                    low_pc = _resolve_addr(attrs.get(0x11))
                    if (
                        name
                        and low_pc
                        and _addr_in_exec_ranges(low_pc, exec_ranges)
                        and name not in _IGNORED_EXACT_SYMS
                        and not name.startswith(_IGNORED_SYM_PREFIXES)
                        and re.match(r"^[a-zA-Z_]\w*$", name)
                    ):
                        high_raw = attrs.get(0x12)
                        fn_sz = 0
                        if isinstance(high_raw, int):
                            fn_sz = (high_raw - low_pc) if high_raw >= low_pc else high_raw
                        elif isinstance(high_raw, tuple) and high_raw[0] == "addrx":
                            hi_a = _resolve_addr(high_raw)
                            if hi_a and hi_a > low_pc:
                                fn_sz = hi_a - low_pc
                        dwarf_funcs[name] = (low_pc & ~1, max(0, fn_sz))

                # 7. Global & Static RAM Variables
                elif tag == 0x34:
                    spec_raw = attrs.get(0x47) or attrs.get(0x31)
                    spec_off = spec_raw[1] if (isinstance(spec_raw, tuple) and spec_raw[0] == "ref") else None
                    is_ext = bool(attrs.get(0x3F))
                    static_addr = _decode_static_location_addr(
                        attrs.get(0x02), addr_size, byteorder, debug_addr, addr_base
                    )

                    if spec_off and spec_off in var_decls:
                        decl = var_decls[spec_off]
                        name = name or decl["name"]
                        t_ref = t_ref or decl["type_ref"]
                        is_ext = is_ext or decl["external"]
                        in_subprogram = in_subprogram and not decl["file_scope"]

                    var_decls[die_off] = {
                        "name": name,
                        "type_ref": t_ref,
                        "external": is_ext,
                        "file_scope": not in_subprogram,
                    }

                    if (
                        name
                        and t_ref is not None
                        and not name.startswith(_IGNORED_SYM_PREFIXES)
                        and name not in _IGNORED_EXACT_SYMS
                        and (not in_subprogram or is_ext or static_addr is not None)
                    ):
                        is_def = (not is_decl) or (static_addr is not None)
                        can_set_type = (
                            (is_def and (is_ext or (name not in global_var_names and name not in var_type_has_def)))
                            or (not is_def and name not in var_type_has_def and (is_ext or name not in global_var_names))
                        )
                        if can_set_type:
                            var_types[name] = t_ref
                            if is_def:
                                var_type_has_def.add(name)
                            if is_ext:
                                global_var_names.add(name)
                        if static_addr is not None and (is_ext or name not in var_addrs):
                            var_addrs[name] = f"0x{static_addr:08X}"

                if has_children:
                    parent_stack.append((tag, die_off))
        except Exception:
            pass

        pos = cu_end

    if named_structs:
        for t in types.values():
            if t["kind"] in ("struct", "union") and (t.get("declaration") or not t.get("members")):
                full_off = named_structs.get((t["kind"], t.get("name")))
                if full_off is not None and full_off in types:
                    full_t = types[full_off]
                    t["byte_size"] = full_t["byte_size"]
                    t["members"] = full_t["members"]
                    t["declaration"] = False

    return types, var_types, var_addrs, dwarf_funcs


# =========================================================================
# ELF INSTRUCTION READER & PUBLIC ELF LOADER
# =========================================================================

def read_elf_insn_word(elf_info: dict, pc_int: int):
    """Reads a 16-bit or 32-bit RISC-V instruction word directly from loaded .elf .text bytes."""
    if not elf_info or pc_int is None:
        return None, 4
    byteorder = elf_info.get("byteorder", "little")
    for lo, hi, sec_bytes in elf_info.get("exec_sections", []):
        if lo <= pc_int < hi:
            off = pc_int - lo
            if off + 2 <= len(sec_bytes):
                hw0 = int.from_bytes(sec_bytes[off : off + 2], byteorder)
                if (hw0 & 0x3) != 0x3:
                    return hw0, 2
                if off + 4 <= len(sec_bytes):
                    hw1 = int.from_bytes(sec_bytes[off + 2 : off + 4], byteorder)
                    return hw0 | (hw1 << 16), 4
    return None, 4


def _extract_elf_load_metadata(data: bytes, func_symbols: dict, func_entries: dict = None) -> dict:
    """Extracts ELF header entry point (e_entry) and PT_LOAD program segments for OpenOCD load_image."""
    ei_class = data[4]
    endian = "<" if data[5] == 1 else ">"
    byteorder = "little" if data[5] == 1 else "big"

    if ei_class == 1:
        e_type, e_machine, _, e_entry, e_phoff, _, _, _, e_phentsize, e_phnum = struct.unpack_from(
            f"{endian}2H5I3H", data, 16
        )
    else:
        e_type, e_machine, _, e_entry, e_phoff, _, _, _, e_phentsize, e_phnum = struct.unpack_from(
            f"{endian}2HI3QI3H", data, 16
        )

    load_segments = []
    noload_segments = []
    if e_phoff > 0 and e_phnum > 0 and e_phentsize > 0:
        for i in range(e_phnum):
            off = e_phoff + i * e_phentsize
            if off + e_phentsize > len(data):
                break
            if ei_class == 1:
                p_type, p_offset, p_vaddr, p_paddr, p_filesz, p_memsz, p_flags, _ = struct.unpack_from(
                    f"{endian}8I", data, off
                )
            else:
                p_type, p_flags, p_offset, p_vaddr, p_paddr, p_filesz, p_memsz, _ = struct.unpack_from(
                    f"{endian}2I6Q", data, off
                )
            if p_type == 1:
                if p_filesz > 0:
                    load_segments.append(
                        {
                            "paddr": p_paddr,
                            "vaddr": p_vaddr,
                            "filesz": p_filesz,
                            "memsz": p_memsz,
                            "flags": p_flags,
                            "file_offset": p_offset,
                        }
                    )
                elif p_memsz > 0:
                    noload_segments.append({"paddr": p_paddr, "vaddr": p_vaddr, "memsz": p_memsz})

    entry_pc = (e_entry & ~1) if e_machine == 40 else e_entry
    if entry_pc == 0:
        for cand_sym in ("_start", "Reset_Handler", "__start", "entry", "main"):
            if func_entries and cand_sym in func_entries:
                entry_pc = func_entries[cand_sym]
                break
            if func_symbols and cand_sym in func_symbols:
                entry_pc = int(func_symbols[cand_sym], 16)
                break
        if entry_pc == 0 and load_segments:
            entry_pc = load_segments[0]["paddr"]

    total_load_bytes = sum(seg["filesz"] for seg in load_segments)
    is_loadable = (e_type in (2, 3)) and (total_load_bytes > 0) and (entry_pc > 0)

    entry_halfword = None
    for seg in load_segments:
        for base in (seg["paddr"], seg["vaddr"]):
            if base <= entry_pc and (entry_pc + 2) <= (base + seg["filesz"]):
                fpos = seg["file_offset"] + (entry_pc - base)
                if fpos + 2 <= len(data):
                    entry_halfword = int.from_bytes(data[fpos : fpos + 2], byteorder)
                break
        if entry_halfword is not None:
            break

    return {
        "e_type": e_type,
        "e_machine": e_machine,
        "entry_pc": entry_pc,
        "entry_pc_hex": f"0x{entry_pc:08X}" if entry_pc else "0x00000000",
        "load_segments": load_segments,
        "noload_segments": noload_segments,
        "total_load_bytes": total_load_bytes,
        "entry_halfword": entry_halfword,
        "is_loadable": is_loadable,
    }


def parse_elf_file(filepath: str) -> dict:
    """
    Parses an ELF32/ELF64 firmware binary and returns a unified dictionary containing:
      symbol_table, var_symbols, var_sections, data_sections, func_symbols, lst_table,
      addr_to_line, lst_meta, types, var_types, has_dwarf_lines, has_dwarf_types,
      exec_sections, byteorder
    """
    with open(filepath, "rb") as f:
        data = f.read()

    ei_class, endian, byteorder, sections_by_idx, sections_by_name = _extract_elf_sections(data)
    default_addr_size = 4 if ei_class == 1 else 8

    (
        symbol_table,
        var_symbols,
        func_symbols,
        func_entries,
        addr_to_func,
        exec_ranges,
        exec_sections,
        var_sections,
        data_sections,
    ) = _parse_elf_symtab(ei_class, endian, sections_by_idx)

    debug_str = sections_by_name.get(".debug_str", {}).get("data", b"")
    debug_line_str = sections_by_name.get(".debug_line_str", {}).get("data", b"")
    debug_str_offsets = sections_by_name.get(".debug_str_offsets", {}).get("data", b"")
    debug_addr = sections_by_name.get(".debug_addr", {}).get("data", b"")
    debug_line = sections_by_name.get(".debug_line", {}).get("data", b"")
    debug_info = sections_by_name.get(".debug_info", {}).get("data", b"")
    debug_abbrev = sections_by_name.get(".debug_abbrev", {}).get("data", b"")

    elf_dir = os.path.dirname(os.path.abspath(filepath))

    if debug_line:
        lst_table, addr_to_line, line_to_src, sorted_addrs = _parse_dwarf_lines(
            debug_line, endian, byteorder, default_addr_size,
            exec_ranges, exec_sections, debug_str, debug_line_str, debug_str_offsets, elf_dir,
        )
    else:
        lst_table, addr_to_line, line_to_src, sorted_addrs = {}, {}, {}, []

    if debug_info and debug_abbrev:
        types, var_types, dwarf_var_addrs, dwarf_funcs = _parse_dwarf_types_and_vars(
            debug_info, debug_abbrev, debug_str, debug_line_str, debug_str_offsets, debug_addr,
            endian, byteorder, default_addr_size, exec_ranges,
        )
        for vname, vaddr in dwarf_var_addrs.items():
            var_symbols.setdefault(vname, vaddr)
            symbol_table.setdefault(vname, vaddr)
            if vname not in var_sections:
                try:
                    va_int = int(vaddr, 16)
                    for dsec in data_sections:
                        if dsec["addr"] <= va_int < (dsec["addr"] + dsec["size"]):
                            var_sections[vname] = dsec["name"]
                            break
                except ValueError:
                    pass
        for fname, (faddr, fsz) in dwarf_funcs.items():
            fhex = f"0x{faddr:08X}"
            func_symbols.setdefault(fname, fhex)
            symbol_table.setdefault(fname, fhex)
            func_entries.setdefault(fname, faddr)
            if fsz > 0:
                for a in range(faddr, faddr + min(fsz, 0x20000), 2):
                    addr_to_func.setdefault(a, fname)
    else:
        types, var_types = {}, {}

    struct_count = sum(1 for t in types.values() if t["kind"] in ("struct", "union") and t.get("members"))

    lst_meta = {
        "addr_to_line": addr_to_line,
        "addr_to_asm": {},
        "addr_to_func": addr_to_func,
        "func_entries": func_entries,
        "line_to_src": line_to_src,
        "sorted_addrs": sorted_addrs,
    }

    load_meta = _extract_elf_load_metadata(data, func_symbols, func_entries)

    res = {
        "filepath": filepath,
        "byteorder": byteorder,
        "addr_size": default_addr_size,
        "symbol_table": symbol_table,
        "var_symbols": var_symbols,
        "var_sections": var_sections,
        "data_sections": data_sections,
        "func_symbols": func_symbols,
        "lst_table": lst_table,
        "addr_to_line": addr_to_line,
        "lst_meta": lst_meta,
        "types": types,
        "var_types": var_types,
        "struct_count": struct_count,
        "has_dwarf_lines": bool(lst_table),
        "has_dwarf_types": bool(types and var_types),
        "exec_sections": exec_sections,
    }
    res.update(load_meta)
    return res


__all__ = [
    "_ExprParser",
    "_IGNORED_EXACT_SYMS",
    "_IGNORED_SYM_PREFIXES",
    "_insn_step_at",
    "_read_cstring",
    "_read_sleb128",
    "_read_uleb128",
    "_tokenize_c_expr",
    "dwarf_type_to_widget_type",
    "execute_address_plan",
    "find_struct_member",
    "get_dwarf_type_size",
    "inspect_dwarf_qualifiers",
    "parse_elf_file",
    "plan_c_expression",
    "read_elf_insn_word",
    "unwrap_dwarf_type",
]