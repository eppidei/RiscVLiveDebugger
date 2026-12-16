# dwarf_lines.py
"""
Low-level LEB128/string binary readers and DWARF (v2-v5) .debug_line state-machine parser.
"""
import os
import re
import struct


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
            files = []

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

                if opcode == 0:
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

                elif opcode < opcode_base:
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
                else:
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