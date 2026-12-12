# elf_dwarf.py
"""
Zero-dependency ELF32/ELF64 & DWARF (v2-v5) parser and C expression address planner
for RISC-V (RV32 / RV64) & ARM embedded live telemetry and hardware breakpoint debugging.
"""
import os
import re
import struct
import zlib


_IGNORED_SYM_PREFIXES = (
    "__",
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
    "_impure",
    "_global_impure",
    "_ctype_",
)

_IGNORED_EXACT_SYMS = {
    "gp",
    "end",
    "edata",
    "etext",
    "heap_start",
    "heap_end",
    "stack_top",
    "stack_bottom",
}


# =========================================================================
# LEB128 & LOW-LEVEL BINARY HELPERS
# =========================================================================

def _read_uleb128(buf: bytes, pos: int):
    result = 0
    shift = 0
    n = len(buf)
    while pos < n:
        b = buf[pos]
        pos += 1
        result |= (b & 0x7F) << shift
        if (b & 0x80) == 0:
            break
        shift += 7
    return result, pos


def _read_sleb128(buf: bytes, pos: int):
    result = 0
    shift = 0
    n = len(buf)
    b = 0
    while pos < n:
        b = buf[pos]
        pos += 1
        result |= (b & 0x7F) << shift
        shift += 7
        if (b & 0x80) == 0:
            break
    if b & 0x40:
        result |= -(1 << shift)
    return result, pos


def _read_cstring(buf: bytes, pos: int):
    if pos < 0 or pos >= len(buf):
        return "", max(0, pos)
    end = buf.find(b"\x00", pos)
    if end == -1:
        return buf[pos:].decode("utf-8", errors="ignore"), len(buf)
    return buf[pos:end].decode("utf-8", errors="ignore"), end + 1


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

    # ELF32 offset 32..52: e_shoff(I), e_flags(I), e_ehsize(H), e_phentsize(H), e_phnum(H),
    #                      e_shentsize(H), e_shnum(H), e_shstrndx(H)  -> 2I6H (20 bytes)
    # ELF64 offset 40..64: e_shoff(Q), e_flags(I), e_ehsize(H), e_phentsize(H), e_phnum(H),
    #                      e_shentsize(H), e_shnum(H), e_shstrndx(H)  -> QI6H (24 bytes)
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

    # Support ELF extended section numbering (e_shnum == 0 or e_shstrndx == SHN_XINDEX)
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

        # Transparently decompress SHF_COMPRESSED (0x800) or GNU .zdebug_* sections
        if sec_bytes and (sh_flags & 0x800):
            ch_sz = 12 if ei_class == 1 else 24
            if len(sec_bytes) >= ch_sz:
                ch_type = struct.unpack_from(f"{endian}I", sec_bytes, 0)[0]
                if ch_type == 1:  # ELFCOMPRESS_ZLIB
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
    func_symbols = {}
    func_entries = {}
    addr_to_func = {}
    global_seen = set()

    exec_ranges = []
    exec_sections = []
    sec_kind = {}
    non_var_secs = set()

    for sec in sections_by_idx:
        flags = sec["flags"]
        sname = (sec["name"] or "").lower()
        if sec["size"] <= 0:
            continue

        # Exclude TLS (.tdata/.tbss) and stack/heap reservation blocks from automatic C variable discovery
        if (flags & 0x400) or any(k in sname for k in (".tdata", ".tbss")):  # SHF_TLS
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
            for k in (".data", ".bss", ".sdata", ".sbss", ".rodata", ".srodata", ".uncached", "common", ".noinit", ".l2")
        )

        if is_exec:
            sec_kind[sec["idx"]] = "func"
            exec_ranges.append((sec["addr"], sec["addr"] + sec["size"]))
            if sec["data"]:
                exec_sections.append((sec["addr"], sec["addr"] + len(sec["data"]), sec["data"]))
        elif is_var:
            sec_kind[sec["idx"]] = "var"

    # Prefer SHT_SYMTAB (2); fall back to SHT_DYNSYM (11) only if .symtab was stripped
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

            # Skip undefined (0) and linker-script absolute constants (SHN_ABS = 0xFFF1)
            if st_shndx in (0, 0xFFF1) or st_value == 0 or st_shndx in non_var_secs:
                continue

            st_bind = st_info >> 4   # 0=LOCAL, 1=GLOBAL, 2=WEAK
            st_type = st_info & 0xF  # 0=NOTYPE, 1=OBJECT, 2=FUNC, 3=SECTION, 4=FILE, 6=TLS
            if st_type in (3, 4, 6):
                continue

            sym_name, _ = _read_cstring(strtab, st_name)
            if not sym_name:
                continue

            # Record _start in func_entries/addr_to_func so halted PC banners resolve startup code cleanly
            if sym_name in ("_start", "__start") and sec_kind.get(st_shndx) == "func":
                clean_start = st_value & ~1
                func_entries.setdefault(sym_name, clean_start)
                for a in range(clean_start, clean_start + min(max(st_size, 4), 0x1000), 2):
                    addr_to_func.setdefault(a, sym_name)
                continue

            if sym_name in _IGNORED_EXACT_SYMS or sym_name.startswith(_IGNORED_SYM_PREFIXES):
                continue

            # Map GCC optimization clones (e.g. foo.constprop.0 / foo.isra.0) in addr_to_func without polluting dropdowns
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
            elif st_type == 1 or st_shndx == 0xFFF2:  # STT_OBJECT or SHN_COMMON
                kind = "var"
            elif st_type == 0:
                sk = sec_kind.get(st_shndx)
                if sk == "func":
                    kind = "func"
                elif sk == "var" and st_size > 0:
                    # Require st_size > 0 for STT_NOTYPE in data sections to skip linker boundary labels (_ebss = .)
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

    return symbol_table, var_symbols, func_symbols, func_entries, addr_to_func, exec_ranges, exec_sections


# =========================================================================
# DWARF .debug_line PARSER (v2, v3, v4, v5)
# =========================================================================

def _addr_in_exec_ranges(addr: int, exec_ranges: list) -> bool:
    if addr <= 0 or addr in (0xFFFFFFFF, 0xFFFFFFFFFFFFFFFF):
        return False
    if not exec_ranges:
        return True
    return any(lo <= addr < hi for lo, hi in exec_ranges)


def _insn_step_at(addr: int, exec_sections: list, byteorder: str) -> int:
    """Returns exact 2-byte or 4-byte RISC-V instruction length at addr using loaded .text bytes."""
    for lo, hi, sec_bytes in exec_sections:
        if lo <= addr < hi:
            off = addr - lo
            if off + 2 <= len(sec_bytes):
                hw0 = int.from_bytes(sec_bytes[off : off + 2], byteorder)
                return 2 if (hw0 & 0x3) != 0x3 else 4
            break
    return 2


def _read_lnct_form(
    buf: bytes,
    pos: int,
    form: int,
    endian: str,
    byteorder: str,
    offset_size: int,
    debug_str: bytes,
    debug_line_str: bytes,
    debug_str_offsets: bytes,
    str_offsets_base: int,
):
    if form == 0x08:  # DW_FORM_string
        return _read_cstring(buf, pos)
    if form == 0x0E:  # DW_FORM_strp
        s_off = int.from_bytes(buf[pos : pos + offset_size], byteorder)
        s, _ = _read_cstring(debug_str, s_off)
        return s, pos + offset_size
    if form == 0x1F:  # DW_FORM_line_strp
        s_off = int.from_bytes(buf[pos : pos + offset_size], byteorder)
        s, _ = _read_cstring(debug_line_str, s_off)
        return s, pos + offset_size
    if form in (0x1A, 0x25, 0x26, 0x27, 0x28):  # DW_FORM_strx / strx1..4
        if form == 0x1A:
            idx, pos = _read_uleb128(buf, pos)
        else:
            sz = form - 0x24
            idx = int.from_bytes(buf[pos : pos + sz], byteorder)
            pos += sz
        s = ""
        if debug_str_offsets:
            off_pos = str_offsets_base + idx * offset_size
            if 0 <= off_pos <= len(debug_str_offsets) - offset_size:
                s_off = int.from_bytes(debug_str_offsets[off_pos : off_pos + offset_size], byteorder)
                s, _ = _read_cstring(debug_str, s_off)
        return s, pos
    if form == 0x0F:  # DW_FORM_udata
        return _read_uleb128(buf, pos)
    if form == 0x0D:  # DW_FORM_sdata
        return _read_sleb128(buf, pos)
    if form == 0x0B:  # DW_FORM_data1
        return buf[pos], pos + 1
    if form == 0x05:  # DW_FORM_data2
        return struct.unpack_from(f"{endian}H", buf, pos)[0], pos + 2
    if form == 0x06:  # DW_FORM_data4
        return struct.unpack_from(f"{endian}I", buf, pos)[0], pos + 4
    if form == 0x07:  # DW_FORM_data8
        return struct.unpack_from(f"{endian}Q", buf, pos)[0], pos + 8
    if form == 0x1E:  # DW_FORM_data16
        return buf[pos : pos + 16], pos + 16
    if form == 0x17:  # DW_FORM_sec_offset
        return int.from_bytes(buf[pos : pos + offset_size], byteorder), pos + offset_size
    if form == 0x19:  # DW_FORM_flag_present
        return True, pos
    if form == 0x09:  # DW_FORM_block
        ln, pos = _read_uleb128(buf, pos)
        return buf[pos : pos + ln], pos + ln
    raise ValueError(f"Unsupported .debug_line form 0x{form:X}")


def _parse_dwarf_lines(
    line_sec: bytes,
    endian: str,
    byteorder: str,
    default_addr_size: int,
    exec_ranges: list,
    exec_sections: list,
    debug_str: bytes,
    debug_line_str: bytes,
    debug_str_offsets: bytes,
    elf_dir: str,
):
    lst_table = {}
    stmt_best_addr = {}
    any_best_addr = {}
    addr_to_line = {}
    line_to_fullpath = {}
    inst_addrs = set()

    pos = 0
    n = len(line_sec)

    while pos + 10 <= n:
        u_len = struct.unpack_from(f"{endian}I", line_sec, pos)[0]
        pos += 4
        if u_len == 0:
            break
        if u_len == 0xFFFFFFFF:
            u_len = struct.unpack_from(f"{endian}Q", line_sec, pos)[0]
            pos += 8
            offset_size = 8
        else:
            offset_size = 4

        unit_end = pos + u_len
        if unit_end > n:
            break

        try:
            version = struct.unpack_from(f"{endian}H", line_sec, pos)[0]
            pos += 2
            if version not in (2, 3, 4, 5):
                pos = unit_end
                continue

            addr_size = default_addr_size
            if version >= 5:
                addr_size = line_sec[pos]
                _seg_sel = line_sec[pos + 1]
                pos += 2

            hdr_fmt = f"{endian}{'Q' if offset_size == 8 else 'I'}"
            header_length = struct.unpack_from(hdr_fmt, line_sec, pos)[0]
            pos += offset_size
            prog_start = pos + header_length

            min_inst_len = max(1, line_sec[pos])
            pos += 1
            max_ops_per_inst = 1
            if version >= 4:
                max_ops_per_inst = max(1, line_sec[pos])
                pos += 1

            default_is_stmt = bool(line_sec[pos])
            line_base = struct.unpack_from("b", line_sec, pos + 1)[0]
            line_range = max(1, line_sec[pos + 2])
            opcode_base = line_sec[pos + 3]
            pos += 4

            std_op_lens = list(line_sec[pos : pos + max(0, opcode_base - 1)])
            pos += max(0, opcode_base - 1)

            str_off_base = 8 if offset_size == 4 else 16
            dirs = []
            files = []  # list of (basename, full_path_candidate)

            if version >= 5:
                dir_fmt_cnt = line_sec[pos]
                pos += 1
                dir_fmts = []
                for _ in range(dir_fmt_cnt):
                    ct, pos = _read_uleb128(line_sec, pos)
                    fm, pos = _read_uleb128(line_sec, pos)
                    dir_fmts.append((ct, fm))
                dir_cnt, pos = _read_uleb128(line_sec, pos)
                for _ in range(dir_cnt):
                    d_path = ""
                    for ct, fm in dir_fmts:
                        val, pos = _read_lnct_form(
                            line_sec, pos, fm, endian, byteorder, offset_size,
                            debug_str, debug_line_str, debug_str_offsets, str_off_base,
                        )
                        if ct == 1 and isinstance(val, str):
                            d_path = val
                    dirs.append(d_path)

                file_fmt_cnt = line_sec[pos]
                pos += 1
                file_fmts = []
                for _ in range(file_fmt_cnt):
                    ct, pos = _read_uleb128(line_sec, pos)
                    fm, pos = _read_uleb128(line_sec, pos)
                    file_fmts.append((ct, fm))
                file_cnt, pos = _read_uleb128(line_sec, pos)
                for _ in range(file_cnt):
                    f_path = ""
                    d_idx = 0
                    for ct, fm in file_fmts:
                        val, pos = _read_lnct_form(
                            line_sec, pos, fm, endian, byteorder, offset_size,
                            debug_str, debug_line_str, debug_str_offsets, str_off_base,
                        )
                        if ct == 1 and isinstance(val, str):
                            f_path = val
                        elif ct == 2 and isinstance(val, int):
                            d_idx = val
                    d_str = dirs[d_idx] if 0 <= d_idx < len(dirs) else ""
                    full_p = os.path.join(d_str, f_path) if (d_str and not os.path.isabs(f_path)) else f_path
                    files.append((os.path.basename(f_path.replace("\\", "/")), full_p))
            else:
                while pos < prog_start:
                    s, pos = _read_cstring(line_sec, pos)
                    if not s:
                        break
                    dirs.append(s)
                while pos < prog_start:
                    f_path, pos = _read_cstring(line_sec, pos)
                    if not f_path:
                        break
                    d_idx, pos = _read_uleb128(line_sec, pos)
                    _, pos = _read_uleb128(line_sec, pos)
                    _, pos = _read_uleb128(line_sec, pos)
                    d_str = dirs[d_idx - 1] if 1 <= d_idx <= len(dirs) else ""
                    full_p = os.path.join(d_str, f_path) if (d_str and not os.path.isabs(f_path)) else f_path
                    files.append((os.path.basename(f_path.replace("\\", "/")), full_p))

            def _get_file_entry(f_reg: int):
                if version >= 5:
                    if 0 <= f_reg < len(files):
                        return files[f_reg]
                    if f_reg == 1 and len(files) == 1:
                        return files[0]
                else:
                    if 1 <= f_reg <= len(files):
                        return files[f_reg - 1]
                return None

            p = prog_start
            address = 0
            op_index = 0
            file_reg = 1
            line_reg = 1
            is_stmt = default_is_stmt
            seq_rows = []

            def _flush_sequence(end_addr: int = None):
                if not seq_rows:
                    return
                for i, (r_addr, r_key, r_stmt, r_full) in enumerate(seq_rows):
                    if not _addr_in_exec_ranges(r_addr, exec_ranges):
                        continue
                    inst_addrs.add(r_addr)
                    addr_to_line[r_addr] = r_key
                    if r_full and r_key not in line_to_fullpath:
                        line_to_fullpath[r_key] = r_full
                    if r_stmt:
                        if r_key not in stmt_best_addr or r_addr < stmt_best_addr[r_key]:
                            stmt_best_addr[r_key] = r_addr
                    if r_key not in any_best_addr or r_addr < any_best_addr[r_key]:
                        any_best_addr[r_key] = r_addr

                    # Walk true 2B/4B instruction boundaries up to next DWARF row for multi-instruction C-line stepping
                    nxt_a = seq_rows[i + 1][0] if (i + 1) < len(seq_rows) else end_addr
                    if nxt_a is not None and r_addr < nxt_a <= (r_addr + 256):
                        fill_a = r_addr + _insn_step_at(r_addr, exec_sections, byteorder)
                        while fill_a < nxt_a:
                            inst_addrs.add(fill_a)
                            addr_to_line.setdefault(fill_a, r_key)
                            fill_a += _insn_step_at(fill_a, exec_sections, byteorder)
                seq_rows.clear()

            def _emit_row():
                fe = _get_file_entry(file_reg)
                if fe and line_reg > 0:
                    bname, full_p = fe
                    if bname:
                        seq_rows.append((address, f"{bname}:{line_reg}", is_stmt, full_p))

            while p < unit_end:
                opcode = line_sec[p]
                p += 1

                if opcode == 0:  # Extended opcode
                    ext_len, p = _read_uleb128(line_sec, p)
                    ext_end = p + ext_len
                    if p >= unit_end or ext_len == 0:
                        p = ext_end
                        continue
                    sub_op = line_sec[p]
                    p += 1
                    if sub_op == 1:  # DW_LNE_end_sequence
                        _flush_sequence(end_addr=address)
                        address = 0
                        op_index = 0
                        file_reg = 1
                        line_reg = 1
                        is_stmt = default_is_stmt
                    elif sub_op == 2:  # DW_LNE_set_address
                        rem = ext_end - p
                        if rem >= 8 and (addr_size == 8 or rem == 8):
                            address = struct.unpack_from(f"{endian}Q", line_sec, p)[0]
                        elif rem >= 4:
                            address = struct.unpack_from(f"{endian}I", line_sec, p)[0]
                        op_index = 0
                    elif sub_op == 3 and version < 5:  # DW_LNE_define_file
                        f_path, p2 = _read_cstring(line_sec, p)
                        d_idx, _ = _read_uleb128(line_sec, p2)
                        d_str = dirs[d_idx - 1] if 1 <= d_idx <= len(dirs) else ""
                        full_p = os.path.join(d_str, f_path) if (d_str and not os.path.isabs(f_path)) else f_path
                        files.append((os.path.basename(f_path.replace("\\", "/")), full_p))
                    p = ext_end

                elif opcode < opcode_base:  # Standard opcode
                    if opcode == 1:  # DW_LNS_copy
                        _emit_row()
                    elif opcode == 2:  # DW_LNS_advance_pc
                        adv, p = _read_uleb128(line_sec, p)
                        op_adv = op_index + adv
                        address += min_inst_len * (op_adv // max_ops_per_inst)
                        op_index = op_adv % max_ops_per_inst
                    elif opcode == 3:  # DW_LNS_advance_line
                        dl, p = _read_sleb128(line_sec, p)
                        line_reg += dl
                    elif opcode == 4:  # DW_LNS_set_file
                        file_reg, p = _read_uleb128(line_sec, p)
                    elif opcode == 5:  # DW_LNS_set_column
                        _, p = _read_uleb128(line_sec, p)
                    elif opcode == 6:  # DW_LNS_negate_stmt
                        is_stmt = not is_stmt
                    elif opcode == 8:  # DW_LNS_const_add_pc
                        adj = 255 - opcode_base
                        op_adv = op_index + (adj // line_range)
                        address += min_inst_len * (op_adv // max_ops_per_inst)
                        op_index = op_adv % max_ops_per_inst
                    elif opcode == 9:  # DW_LNS_fixed_advance_pc
                        f_adv = struct.unpack_from(f"{endian}H", line_sec, p)[0]
                        p += 2
                        address += f_adv
                        op_index = 0
                    elif opcode == 12:  # DW_LNS_set_isa
                        _, p = _read_uleb128(line_sec, p)
                    else:
                        n_args = std_op_lens[opcode - 1] if (opcode - 1) < len(std_op_lens) else 0
                        for _ in range(n_args):
                            _, p = _read_uleb128(line_sec, p)
                else:  # Special opcode
                    adj = opcode - opcode_base
                    op_adv = op_index + (adj // line_range)
                    address += min_inst_len * (op_adv // max_ops_per_inst)
                    op_index = op_adv % max_ops_per_inst
                    line_reg += line_base + (adj % line_range)
                    _emit_row()

            _flush_sequence()
        except Exception:
            pass

        pos = unit_end

    for k, a in any_best_addr.items():
        chosen = stmt_best_addr.get(k, a)
        lst_table[k] = f"0x{chosen:08X}"

    # Opportunistically load C source snippets from disk if DWARF source files exist locally
    line_to_src = {}
    file_cache = {}
    for key, raw_fp in line_to_fullpath.items():
        if ":" not in key:
            continue
        _, lnum_s = key.rsplit(":", 1)
        try:
            lnum = int(lnum_s)
        except ValueError:
            continue

        if raw_fp not in file_cache:
            candidates = [raw_fp]
            if elf_dir and not os.path.isabs(raw_fp):
                candidates.append(os.path.join(elf_dir, raw_fp))
                candidates.append(os.path.join(elf_dir, "..", raw_fp))
            loaded_lines = None
            for cand in candidates:
                if cand and os.path.isfile(cand):
                    try:
                        with open(cand, "r", errors="ignore") as sf:
                            loaded_lines = sf.readlines()
                        break
                    except Exception:
                        pass
            file_cache[raw_fp] = loaded_lines

        src_lines = file_cache.get(raw_fp)
        if src_lines and 1 <= lnum <= len(src_lines):
            txt = re.sub(r"\s+", " ", src_lines[lnum - 1].strip())
            if txt and txt not in ("{", "}"):
                line_to_src[key] = txt

    return lst_table, addr_to_line, line_to_src, sorted(inst_addrs)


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
            if at_form == 0x21:  # DW_FORM_implicit_const (DWARF v5)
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
    if form == 0x01:  # DW_FORM_addr
        val = int.from_bytes(buf[pos : pos + addr_size], byteorder)
        return val, pos + addr_size
    if form == 0x03:  # DW_FORM_block2
        ln = struct.unpack_from(f"{endian}H", buf, pos)[0]
        return buf[pos + 2 : pos + 2 + ln], pos + 2 + ln
    if form == 0x04:  # DW_FORM_block4
        ln = struct.unpack_from(f"{endian}I", buf, pos)[0]
        return buf[pos + 4 : pos + 4 + ln], pos + 4 + ln
    if form == 0x05:  # DW_FORM_data2
        return struct.unpack_from(f"{endian}H", buf, pos)[0], pos + 2
    if form == 0x06:  # DW_FORM_data4
        return struct.unpack_from(f"{endian}I", buf, pos)[0], pos + 4
    if form == 0x07:  # DW_FORM_data8
        return struct.unpack_from(f"{endian}Q", buf, pos)[0], pos + 8
    if form == 0x08:  # DW_FORM_string
        return _read_cstring(buf, pos)
    if form in (0x09, 0x18):  # DW_FORM_block / DW_FORM_exprloc
        ln, pos = _read_uleb128(buf, pos)
        return buf[pos : pos + ln], pos + ln
    if form == 0x0A:  # DW_FORM_block1
        ln = buf[pos]
        return buf[pos + 1 : pos + 1 + ln], pos + 1 + ln
    if form == 0x0B:  # DW_FORM_data1
        return buf[pos], pos + 1
    if form == 0x0C:  # DW_FORM_flag
        return bool(buf[pos]), pos + 1
    if form == 0x0D:  # DW_FORM_sdata
        return _read_sleb128(buf, pos)
    if form == 0x0E:  # DW_FORM_strp
        s_off = int.from_bytes(buf[pos : pos + offset_size], byteorder)
        s, _ = _read_cstring(debug_str, s_off)
        return s, pos + offset_size
    if form == 0x0F:  # DW_FORM_udata
        return _read_uleb128(buf, pos)
    if form == 0x10:  # DW_FORM_ref_addr
        rsz = addr_size if version == 2 else offset_size
        return ("ref", int.from_bytes(buf[pos : pos + rsz], byteorder)), pos + rsz
    if form == 0x11:  # DW_FORM_ref1
        return ("ref", cu_start + buf[pos]), pos + 1
    if form == 0x12:  # DW_FORM_ref2
        return ("ref", cu_start + struct.unpack_from(f"{endian}H", buf, pos)[0]), pos + 2
    if form == 0x13:  # DW_FORM_ref4
        return ("ref", cu_start + struct.unpack_from(f"{endian}I", buf, pos)[0]), pos + 4
    if form == 0x14:  # DW_FORM_ref8
        return ("ref", cu_start + struct.unpack_from(f"{endian}Q", buf, pos)[0]), pos + 8
    if form == 0x15:  # DW_FORM_ref_udata
        v, pos = _read_uleb128(buf, pos)
        return ("ref", cu_start + v), pos
    if form == 0x16:  # DW_FORM_indirect
        actual_form, pos = _read_uleb128(buf, pos)
        return _read_dwarf_form(
            buf, pos, actual_form, None, endian, byteorder, addr_size, offset_size, version, cu_start, debug_str, debug_line_str
        )
    if form == 0x17:  # DW_FORM_sec_offset
        return int.from_bytes(buf[pos : pos + offset_size], byteorder), pos + offset_size
    if form == 0x19:  # DW_FORM_flag_present
        return True, pos
    if form in (0x1A, 0x1F02):  # DW_FORM_strx / DW_FORM_GNU_str_index
        idx, pos = _read_uleb128(buf, pos)
        return ("strx", idx), pos
    if form in (0x1B, 0x1F01):  # DW_FORM_addrx / DW_FORM_GNU_addr_index
        idx, pos = _read_uleb128(buf, pos)
        return ("addrx", idx), pos
    if form in (0x22, 0x23):  # DW_FORM_loclistx / rnglistx
        _, pos = _read_uleb128(buf, pos)
        return None, pos
    if form == 0x1C:  # DW_FORM_ref_sup4
        return None, pos + 4
    if form in (0x1D, 0x1F20, 0x1F21):  # DW_FORM_strp_sup / GNU_ref_alt / GNU_strp_alt
        return None, pos + offset_size
    if form == 0x1E:  # DW_FORM_data16
        return buf[pos : pos + 16], pos + 16
    if form == 0x1F:  # DW_FORM_line_strp
        s_off = int.from_bytes(buf[pos : pos + offset_size], byteorder)
        s, _ = _read_cstring(debug_line_str, s_off)
        return s, pos + offset_size
    if form in (0x20, 0x24):  # DW_FORM_ref_sig8 / ref_sup8
        return None, pos + 8
    if form == 0x21:  # DW_FORM_implicit_const
        return imp_val, pos
    if form in (0x25, 0x26, 0x27, 0x28):  # DW_FORM_strx1..4
        sz = form - 0x24
        idx = int.from_bytes(buf[pos : pos + sz], byteorder)
        return ("strx", idx), pos + sz
    if form in (0x29, 0x2A, 0x2B, 0x2C):  # DW_FORM_addrx1..4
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
        if op in (0x23, 0x10):  # DW_OP_plus_uconst / DW_OP_constu
            off, _ = _read_uleb128(val, 1)
            return off
        if 0x30 <= op <= 0x4F:  # DW_OP_lit0..lit31
            return op - 0x30
    return 0


def _decode_static_location_addr(loc_val, addr_size: int, byteorder: str, debug_addr: bytes, addr_base: int):
    if not isinstance(loc_val, (bytes, bytearray)) or not loc_val:
        return None

    op = loc_val[0]
    addr = None
    next_p = 1

    if op == 0x03 and len(loc_val) >= 1 + addr_size:  # DW_OP_addr
        addr = int.from_bytes(loc_val[1 : 1 + addr_size], byteorder)
        next_p = 1 + addr_size
    elif op == 0xA1 and debug_addr:  # DW_OP_addrx (DWARF v5)
        idx, next_p = _read_uleb128(loc_val, 1)
        off = addr_base + idx * addr_size
        if 0 <= off <= len(debug_addr) - addr_size:
            addr = int.from_bytes(debug_addr[off : off + addr_size], byteorder)

    if addr is None or addr <= 0 or addr in (0xFFFFFFFF, 0xFFFFFFFFFFFFFFFF):
        return None

    # Handle optional trailing DW_OP_plus_uconst offset; reject non-address expressions (e.g. DW_OP_stack_value)
    if next_p < len(loc_val):
        if loc_val[next_p] == 0x23:  # DW_OP_plus_uconst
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
    types = {}            # die_offset -> type dict
    named_structs = {}    # ("struct"|"union", name) -> complete die_offset
    var_decls = {}        # die_offset -> {"name", "type_ref", "external", "file_scope"}
    subprog_decls = {}    # die_offset -> name
    var_types = {}        # var_name -> type_ref
    var_type_has_def = set()
    var_addrs = {}        # var_name -> "0xXXXXXXXX"
    dwarf_funcs = {}      # func_name -> (entry_addr_int, size_int)
    global_var_names = set()
    abbrev_cache = {}

    # Tracked DWARF attribute IDs:
    # 0x02=location, 0x03=name, 0x0B=byte_size, 0x0D=bit_size, 0x11=low_pc, 0x12=high_pc,
    # 0x2F=upper_bound, 0x31=abstract_origin, 0x37=count, 0x38=data_member_location,
    # 0x3C=declaration, 0x3E=encoding, 0x3F=external, 0x47=specification, 0x49=type,
    # 0x6B=data_bit_offset, 0x72=str_offsets_base, 0x73=addr_base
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
                if unit_type in (0x04, 0x05):      # skeleton / split_compile (8B dwo_id)
                    pos += 8
                elif unit_type in (0x02, 0x06):    # type / split_type (8B signature + type_offset)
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

                if tag in (0x11, 0x4A):  # DW_TAG_compile_unit / skeleton_unit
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

                # 2. Qualifiers & Typedefs
                elif tag in (0x16, 0x26, 0x35, 0x37):
                    types[die_off] = {
                        "kind": "qualifier",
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
                        cnt = (ub + 1) if isinstance(ub, int) and ub >= 0 else None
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

                # 6. Subprograms (fallback function discovery if .symtab was stripped)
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
                        and not name.startswith(_IGNORED_SYM_PREFIXES)
                        and re.match(r"^[a-zA-Z_]\w*$", name)
                    ):
                        high_raw = attrs.get(0x12)
                        fn_sz = 0
                        if isinstance(high_raw, int):
                            # In DWARF v4+, DW_FORM_data* high_pc is a byte length; DW_FORM_addr is an end address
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
                        # Never let an extern header forward-declaration overwrite a real variable definition
                        if is_def or (name not in var_type_has_def and (is_ext or name not in global_var_names)):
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

    # Link forward-declared opaque structs/unions to their full definitions across compilation units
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
# TYPE GRAPH QUERIES & PUBLIC ELF LOADER
# =========================================================================

def unwrap_dwarf_type(types: dict, type_ref):
    """Unwraps typedef/const/volatile/restrict qualifiers and returns (resolved_type_dict, display_name)."""
    cur = type_ref
    alias_name = None
    seen = set()
    while cur is not None and cur not in seen:
        seen.add(cur)
        t = types.get(cur)
        if not t:
            return None, alias_name
        if t["kind"] == "qualifier":
            if t.get("name") and not alias_name:
                alias_name = t["name"]
            cur = t.get("target")
            continue
        disp = alias_name or t.get("name") or t["kind"]
        return t, disp
    return None, alias_name


def get_dwarf_type_size(types: dict, type_ref, depth: int = 0) -> int:
    if depth > 12 or type_ref is None:
        return 4
    t, _ = unwrap_dwarf_type(types, type_ref)
    if not t:
        return 4
    k = t["kind"]
    if k in ("base", "pointer", "struct", "union"):
        return max(1, int(t.get("byte_size") or 4))
    if k == "array":
        elem_sz = get_dwarf_type_size(types, t.get("target"), depth + 1)
        total = elem_sz
        for d in t.get("dims", []):
            if isinstance(d, int) and d > 0:
                total *= d
        return max(1, total)
    return 4


def find_struct_member(types: dict, struct_type: dict, field_name: str, depth: int = 0):
    """Finds (total_byte_offset, member_type_ref, bit_size) including inside anonymous structs/unions."""
    if not struct_type or depth > 8:
        return None
    for m_name, m_off, m_tref, m_bits in struct_type.get("members", []):
        if m_name == field_name:
            return m_off, m_tref, m_bits
    for m_name, m_off, m_tref, _ in struct_type.get("members", []):
        if not m_name and m_tref is not None:
            sub_t, _ = unwrap_dwarf_type(types, m_tref)
            if sub_t and sub_t["kind"] in ("struct", "union"):
                sub_hit = find_struct_member(types, sub_t, field_name, depth + 1)
                if sub_hit is not None:
                    return m_off + sub_hit[0], sub_hit[1], sub_hit[2]
    return None


def dwarf_type_to_widget_type(types: dict, type_ref):
    """Maps a resolved primitive DWARF type to ReadMonitor's var_type ('uint8'..'int32') if exact."""
    t, _ = unwrap_dwarf_type(types, type_ref)
    if not t:
        return None
    if t["kind"] == "pointer":
        return "uint32"
    if t["kind"] == "base" and not t.get("is_float"):
        sz = t.get("byte_size")
        prefix = "int" if t.get("signed") else "uint"
        if sz == 1:
            return f"{prefix}8"
        if sz == 2:
            return f"{prefix}16"
        if sz == 4:
            return f"{prefix}32"
    return None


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
            if p_type == 1:  # PT_LOAD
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
      symbol_table, var_symbols, func_symbols, lst_table, addr_to_line, lst_meta,
      types, var_types, has_dwarf_lines, has_dwarf_types, exec_sections, byteorder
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


# =========================================================================
# C EXPRESSION PARSER & STATIC / DYNAMIC POINTER ADDRESS PLANNER
# =========================================================================

_TOK_RE = re.compile(r"\s*(->|\.|\[|\]|\(|\)|\*|&|\+|-|0[xX][0-9a-fA-F]+|\d+|[a-zA-Z_]\w*)")


def _tokenize_c_expr(expr: str):
    tokens = []
    pos = 0
    n = len(expr)
    while pos < n:
        if expr[pos].isspace():
            pos += 1
            continue
        m = _TOK_RE.match(expr, pos)
        if not m:
            raise ValueError(f"Unexpected character '{expr[pos]}' in '{expr}'.")
        tokens.append(m.group(1))
        pos = m.end()
    return tokens


class _ExprParser:
    def __init__(self, tokens: list):
        self.toks = tokens
        self.i = 0

    def peek(self):
        return self.toks[self.i] if self.i < len(self.toks) else None

    def pop(self, expected: str = None):
        t = self.peek()
        if expected is not None and t != expected:
            raise ValueError(f"Expected '{expected}', got '{t or 'end of expression'}'.")
        self.i += 1
        return t

    def parse_additive(self):
        node = self.parse_unary()
        while self.peek() in ("+", "-"):
            op = self.pop()
            rhs = self.parse_unary()
            node = ("binop", op, node, rhs)
        return node

    def parse_unary(self):
        if self.peek() == "&":
            self.pop("&")
            return self.parse_unary()
        if self.peek() == "*":
            self.pop("*")
            return ("deref", self.parse_unary())
        if self.peek() == "-":
            self.pop("-")
            sub = self.parse_unary()
            if sub[0] == "int":
                raw_s = f"-{sub[2]}" if len(sub) > 2 else str(-sub[1])
                return ("int", -sub[1], raw_s)
            raise ValueError("Unary '-' is only valid on integer constants.")
        return self.parse_postfix()

    def parse_postfix(self):
        node = self.parse_primary()
        while True:
            t = self.peek()
            if t == "[":
                self.pop("[")
                if self.peek() == "]":
                    raise ValueError("Empty array index '[]'.")
                idx_node = self.parse_additive()
                self.pop("]")
                if idx_node[0] != "int":
                    raise ValueError("Array index must be an integer constant (e.g. [3] or [0x3]).")
                node = ("index", node, idx_node[1])
            elif t == ".":
                self.pop(".")
                fld = self.pop()
                if not fld or not re.match(r"^[a-zA-Z_]\w*$", fld):
                    raise ValueError(f"Invalid struct member name '{fld or ''}'.")
                node = ("member", node, fld, False)
            elif t == "->":
                self.pop("->")
                fld = self.pop()
                if not fld or not re.match(r"^[a-zA-Z_]\w*$", fld):
                    raise ValueError(f"Invalid pointer member name '{fld or ''}'.")
                node = ("member", node, fld, True)
            else:
                break
        return node

    def parse_primary(self):
        t = self.peek()
        if t is None:
            raise ValueError("Incomplete expression.")
        if t == "(":
            self.pop("(")
            node = self.parse_additive()
            self.pop(")")
            return node
        self.pop()
        if re.fullmatch(r"0[xX][0-9a-fA-F]+|\d+", t):
            return ("int", int(t, 0), t)
        if re.fullmatch(r"[a-zA-Z_]\w*", t):
            return ("ident", t)
        raise ValueError(f"Unexpected token '{t}'.")


def _lookup_symbol_hex(name: str, symbol_table: dict, var_symbols: dict, func_symbols: dict):
    if var_symbols and name in var_symbols:
        return var_symbols[name]
    if symbol_table and name in symbol_table:
        return symbol_table[name]
    if func_symbols and name in func_symbols:
        return func_symbols[name]
    if re.fullmatch(r"0[xX][0-9a-fA-F]+|\d[0-9a-fA-F]*|[0-9a-fA-F]{8,}", name):
        return f"0x{int(name, 16):08X}"
    return None


def _append_offset_step(steps: list, delta: int):
    if delta == 0:
        return
    if steps and steps[-1][0] == "add":
        steps[-1] = ("add", steps[-1][1] + delta)
    else:
        steps.append(("add", delta))


def plan_c_expression(
    expr: str,
    symbol_table: dict,
    var_symbols: dict = None,
    func_symbols: dict = None,
    elem_bytes: int = 4,
    lst_table: dict = None,
    elf_info: dict = None,
):
    """
    Compiles a C variable / array / struct / pointer expression into an execution plan.
    Returns (plan_or_None, error_or_tip_or_None).
    """
    raw = (expr or "").strip()
    if not raw:
        return None, "Wait: Enter a variable name, array[idx], struct.field, *ptr, ptr->field, or 0x hex address."

    types = (elf_info or {}).get("types") or {}
    var_types = (elf_info or {}).get("var_types") or {}
    has_elf = bool(elf_info)
    has_dwarf_types = bool(types and var_types)
    ptr_default_sz = (elf_info or {}).get("addr_size", 4)

    direct = _lookup_symbol_hex(raw, symbol_table, var_symbols, func_symbols)
    if direct:
        t_ref = var_types.get(raw)
        sug = dwarf_type_to_widget_type(types, t_ref) if t_ref is not None else None
        return {
            "expr": raw,
            "base_addr": int(direct, 16),
            "steps": [],
            "is_static": True,
            "static_addr": direct,
            "suggested_type": sug,
            "bit_size": None,
        }, None

    try:
        toks = _tokenize_c_expr(raw)
        parser = _ExprParser(toks)
        ast_root = parser.parse_additive()
        if parser.peek() is not None:
            return None, f"Syntax Error near '{parser.peek()}' in '{raw}'."
    except ValueError as e:
        return None, f"Expression Syntax Error: {e}"

    def _missing_dwarf_tip(feature_desc: str) -> str:
        if not symbol_table and not has_elf:
            lst_hint = " (.lst only maps code lines, not RAM structs/pointers)" if lst_table else ""
            return (
                f"Tip: Cannot resolve '{raw}' — no .elf or .map file is loaded{lst_hint}. "
                f"Click 'Load .elf' to resolve {feature_desc} automatically."
            )
        if has_elf and not has_dwarf_types:
            return (
                f"Tip: Loaded .elf has no DWARF type info (compile firmware with '-g') — "
                f"needed to resolve {feature_desc} in '{raw}'."
            )
        return (
            f"Tip: '{raw}' requires C type layout info for {feature_desc} — "
            "click 'Load .elf' above (.map and .lst do not store struct offsets)."
        )

    def _eval_lvalue(node):
        kind = node[0]

        if kind == "int":
            raw_tok = node[2] if len(node) > 2 else ""
            if not raw_tok.lower().startswith("0x") and len(raw_tok) < 6:
                raise LookupError(f"'{raw_tok}' is an integer literal, not a valid 0x hex RAM address.")
            return node[1], [], None, None

        if kind == "ident":
            sym = node[1]
            hex_a = _lookup_symbol_hex(sym, symbol_table, var_symbols, func_symbols)
            if not hex_a:
                if not symbol_table and not has_elf:
                    lst_note = " (.lst only maps code lines, not RAM variables)" if lst_table else ""
                    raise LookupError(
                        f"Tip: Cannot resolve '{raw}' because no .elf or .map file is loaded{lst_note}. "
                        "Click 'Load .elf' or 'Load .map' first."
                    )
                raise LookupError(f"Wait: Symbol '{sym}' (in '{raw}') was not found in loaded symbols!")
            return int(hex_a, 16), [], var_types.get(sym), None

        if kind == "binop":
            _, op, lhs, rhs = node
            if rhs[0] != "int":
                raise LookupError(f"Pointer arithmetic in '{raw}' only supports '+ N' or '- N' integer offsets.")
            base_a, steps, t_ref, _ = _eval_lvalue(lhs)
            delta_elems = rhs[1] if op == "+" else -rhs[1]
            t_unw, _ = unwrap_dwarf_type(types, t_ref)
            if t_unw and t_unw["kind"] == "pointer":
                psz = t_unw.get("byte_size", ptr_default_sz)
                steps.append(("deref", psz, raw))
                stride = get_dwarf_type_size(types, t_unw.get("target")) if t_unw.get("target") else elem_bytes
                _append_offset_step(steps, delta_elems * stride)
                return base_a, steps, t_unw.get("target"), None
            if t_unw and t_unw["kind"] == "array":
                stride = get_dwarf_type_size(types, t_unw.get("target"))
                _append_offset_step(steps, delta_elems * stride)
                return base_a, steps, t_unw.get("target"), None
            steps.append(("deref", ptr_default_sz, raw))
            _append_offset_step(steps, delta_elems * elem_bytes)
            return base_a, steps, None, None

        if kind == "deref":
            sub = node[1]
            if sub[0] == "binop":
                return _eval_lvalue(sub)
            base_a, steps, t_ref, _ = _eval_lvalue(sub)
            t_unw, _ = unwrap_dwarf_type(types, t_ref)
            if t_unw:
                if t_unw["kind"] == "pointer":
                    steps.append(("deref", t_unw.get("byte_size", ptr_default_sz), raw))
                    return base_a, steps, t_unw.get("target"), None
                if t_unw["kind"] == "array":
                    rem_dims = t_unw.get("dims", [])[1:]
                    if rem_dims:
                        synth = {"kind": "array", "target": t_unw.get("target"), "dims": rem_dims}
                        types[-id(synth)] = synth
                        return base_a, steps, -id(synth), None
                    return base_a, steps, t_unw.get("target"), None
                raise LookupError(f"Type Error: Cannot dereference non-pointer '{raw}' (type is {t_unw['kind']}).")
            steps.append(("deref", ptr_default_sz, raw))
            return base_a, steps, None, None

        if kind == "index":
            _, sub, idx = node
            if idx < 0:
                raise LookupError(f"Array Index Error: Negative index [{idx}] in '{raw}'.")
            base_a, steps, t_ref, _ = _eval_lvalue(sub)
            t_unw, _ = unwrap_dwarf_type(types, t_ref)

            if t_unw:
                if t_unw["kind"] == "array":
                    dims = t_unw.get("dims", [])
                    elem_t = t_unw.get("target")
                    if len(dims) > 1:
                        sub_count = 1
                        for d in dims[1:]:
                            if not isinstance(d, int) or d <= 0:
                                raise LookupError(f"Incomplete multi-dimensional array bounds in '{raw}'.")
                            sub_count *= d
                        stride = sub_count * get_dwarf_type_size(types, elem_t)
                        _append_offset_step(steps, idx * stride)
                        synth = {"kind": "array", "target": elem_t, "dims": dims[1:]}
                        types[-id(synth)] = synth
                        return base_a, steps, -id(synth), None
                    stride = get_dwarf_type_size(types, elem_t)
                    _append_offset_step(steps, idx * stride)
                    return base_a, steps, elem_t, None

                if t_unw["kind"] == "pointer":
                    psz = t_unw.get("byte_size", ptr_default_sz)
                    elem_t = t_unw.get("target")
                    stride = get_dwarf_type_size(types, elem_t) if elem_t is not None else elem_bytes
                    steps.append(("deref", psz, raw))
                    _append_offset_step(steps, idx * stride)
                    return base_a, steps, elem_t, None

                raise LookupError(f"Type Error: '{raw}' indexes a non-array/non-pointer ({t_unw['kind']}).")

            if sub[0] == "index":
                raise LookupError(_missing_dwarf_tip("multi-dimensional array strides"))
            _append_offset_step(steps, idx * max(1, int(elem_bytes)))
            return base_a, steps, None, None

        if kind == "member":
            _, sub, field_name, via_arrow = node
            base_a, steps, t_ref, _ = _eval_lvalue(sub)
            if not has_dwarf_types:
                raise LookupError(_missing_dwarf_tip(f"struct/pointer member '{field_name}'"))
            if t_ref is None:
                raise LookupError(f"Type info not found in .elf for base expression of '.{field_name}' in '{raw}'.")

            t_unw, t_disp = unwrap_dwarf_type(types, t_ref)
            if not t_unw:
                raise LookupError(f"Could not resolve DWARF type definition for '{raw}'.")

            if via_arrow:
                if t_unw["kind"] != "pointer":
                    raise LookupError(
                        f"Tip: Base of '->{field_name}' is a {t_unw['kind']} (not a pointer) — use '.{field_name}' instead."
                    )
                steps.append(("deref", t_unw.get("byte_size", ptr_default_sz), raw))
                t_unw, t_disp = unwrap_dwarf_type(types, t_unw.get("target"))
                if not t_unw:
                    raise LookupError(f"Pointer in '{raw}' has incomplete target struct type (void* or forward decl).")
            elif t_unw["kind"] == "pointer":
                raise LookupError(
                    f"Tip: Base of '.{field_name}' is a pointer in .elf — use '->{field_name}' (or '(*ptr).{field_name}')."
                )

            if t_unw["kind"] not in ("struct", "union"):
                raise LookupError(f"Type Error: '{t_disp}' is not a struct or union (cannot access '.{field_name}').")

            hit = find_struct_member(types, t_unw, field_name)
            if hit is None:
                avail = [m[0] for m in t_unw.get("members", []) if m[0]]
                preview = f" Available: {', '.join(avail[:8])}" if avail else ""
                raise LookupError(f"Member '{field_name}' not found in '{t_disp}'.{preview}")

            m_off, m_tref, m_bits = hit
            _append_offset_step(steps, m_off)
            return base_a, steps, m_tref, m_bits

        raise LookupError(f"Unsupported expression construct in '{raw}'.")

    try:
        base_addr, steps, final_tref, bit_size = _eval_lvalue(ast_root)
    except LookupError as e:
        return None, str(e)

    has_deref = any(s[0] == "deref" for s in steps)
    if not has_deref:
        total_off = sum(s[1] for s in steps if s[0] == "add")
        final_int = base_addr + total_off
        if final_int < 0:
            return None, f"Address Error: Computed negative address for '{raw}'."
        static_hex = f"0x{final_int:08X}"
    else:
        static_hex = None

    sug_type = dwarf_type_to_widget_type(types, final_tref) if final_tref is not None else None

    return {
        "expr": raw,
        "base_addr": base_addr,
        "steps": steps,
        "is_static": not has_deref,
        "static_addr": static_hex,
        "suggested_type": sug_type,
        "bit_size": bit_size,
    }, None


def execute_address_plan(plan: dict, ocd, final_align: int = 1):
    """Executes an address plan over an already-halted OpenOCDSession."""
    if not plan:
        return None, "ERR"
    if plan["is_static"]:
        addr_int = int(plan["static_addr"], 16)
        if final_align > 1 and (addr_int % final_align) != 0:
            return None, "UNALIGNED"
        return plan["static_addr"], None

    cur_addr = plan["base_addr"]
    for op in plan["steps"]:
        if op[0] == "add":
            cur_addr += op[1]
        elif op[0] == "deref":
            ptr_sz = op[1]
            if cur_addr == 0:
                return None, "NULL"
            if (cur_addr % min(4, ptr_sz)) != 0:
                return None, "UNALIGNED"
            resp = ocd.send(f"mdw 0x{cur_addr:08X}")
            m = re.search(r":\s*([0-9a-fA-F]+)", resp or "")
            if not m:
                return None, "ERR"
            ptr_val = int(m.group(1), 16)
            if ptr_sz == 8:
                resp_hi = ocd.send(f"mdw 0x{(cur_addr + 4):08X}")
                m_hi = re.search(r":\s*([0-9a-fA-F]+)", resp_hi or "")
                if m_hi:
                    ptr_val |= int(m_hi.group(1), 16) << 32
            if ptr_val == 0:
                return None, "NULL"
            cur_addr = ptr_val

    if cur_addr <= 0:
        return None, "NULL"
    if final_align > 1 and (cur_addr % final_align) != 0:
        return None, "UNALIGNED"
    return f"0x{cur_addr:08X}", None