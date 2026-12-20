# core/riscv_stepping.py
"""
RISC-V RV32IMC / RV64IMC instruction decoder, halted execution context predictor,
and source-line / instruction-level Step Over & Step Into engine over OpenOCD TCL.
"""
import bisect
import re
import time

import core.ocd_backend as _ocd
from core.elf_dwarf import read_elf_insn_word


def read_riscv_pc(ocd) -> int:
    """Reads 'reg pc' from an active OpenOCDSession and returns the integer address."""
    pc_out = ocd.send("reg pc")
    m = re.search(r"0x([0-9a-fA-F]+)", pc_out or "")
    if not m:
        raise RuntimeError(f"Could not parse PC from OpenOCD response: {pc_out!r}")
    return int(m.group(1), 16)


def read_riscv_reg(ocd, reg_name: str):
    """Reads an arbitrary RISC-V register (e.g. 'ra', 'sp') and returns int or None."""
    try:
        out = ocd.send(f"reg {reg_name}")
        m = re.search(r"0x([0-9a-fA-F]+)", out or "")
        if m:
            return int(m.group(1), 16)
    except Exception:
        pass
    return None


def _current_xlen_bits(pc_int: int = 0) -> int:
    addr_sz = (_ocd.get_last_elf_info() or {}).get("addr_size")
    if addr_sz == 8 or (isinstance(pc_int, int) and pc_int > 0xFFFFFFFF):
        return 64
    return 32


def decode_riscv_insn_details(insn: int, insn_len: int, pc_int: int, xlen: int = None) -> dict:
    """
    Decodes an RV32IMC / RV64IMC 16-bit or 32-bit instruction word into control-flow metadata:
      {'kind': 'call'|'return'|'branch'|'jump'|'other', 'mnemonic': str, 'target_pc': int|None}
    """
    if insn is None:
        return {"kind": "other", "mnemonic": "unknown", "target_pc": None}

    eff_xlen = xlen if xlen in (32, 64) else _current_xlen_bits(pc_int)
    pc_mask = (1 << eff_xlen) - 1

    if insn_len == 2:
        hw0 = insn & 0xFFFF
        op = hw0 & 0x3
        funct3 = (hw0 >> 13) & 0x7

        # Quadrant 01: C.JAL (001 on RV32 ONLY; C.ADDIW on RV64!), C.J (101), C.BEQZ (110), C.BNEZ (111)
        if op == 0x1 and (funct3 == 0x5 or (funct3 == 0x1 and eff_xlen == 32)):
            cj_imm = (
                (((hw0 >> 12) & 0x1) << 11)
                | (((hw0 >> 8) & 0x1) << 10)
                | (((hw0 >> 9) & 0x3) << 8)
                | (((hw0 >> 6) & 0x1) << 7)
                | (((hw0 >> 7) & 0x1) << 6)
                | (((hw0 >> 2) & 0x1) << 5)
                | (((hw0 >> 11) & 0x1) << 4)
                | (((hw0 >> 3) & 0x7) << 1)
            )
            if (hw0 >> 12) & 0x1:
                cj_imm -= 1 << 12
            target = (pc_int + cj_imm) & pc_mask
            if funct3 == 0x1:
                return {"kind": "call", "mnemonic": f"c.jal 0x{target:08X}", "target_pc": target}
            return {"kind": "jump", "mnemonic": f"c.j 0x{target:08X}", "target_pc": target}

        if op == 0x1 and funct3 in (0x6, 0x7):
            cb_imm = (
                (((hw0 >> 12) & 0x1) << 8)
                | (((hw0 >> 5) & 0x3) << 6)
                | (((hw0 >> 2) & 0x1) << 5)
                | (((hw0 >> 10) & 0x3) << 3)
                | (((hw0 >> 3) & 0x3) << 1)
            )
            if (hw0 >> 12) & 0x1:
                cb_imm -= 1 << 9
            target = (pc_int + cb_imm) & pc_mask
            rs1_p = 8 + ((hw0 >> 7) & 0x7)
            b_mn = "c.beqz" if funct3 == 0x6 else "c.bnez"
            return {"kind": "branch", "mnemonic": f"{b_mn} x{rs1_p}, 0x{target:08X}", "target_pc": target}

        # Quadrant 10: C.JR / C.JALR
        if (hw0 & 0xF07F) == 0x9002:
            rs1 = (hw0 >> 7) & 0x1F
            if rs1 != 0:
                return {"kind": "call", "mnemonic": f"c.jalr x{rs1}", "target_pc": None}
            return {"kind": "other", "mnemonic": "c.ebreak", "target_pc": None}

        if (hw0 & 0xF07F) == 0x8002:
            rs1 = (hw0 >> 7) & 0x1F
            if rs1 in (1, 5):
                return {"kind": "return", "mnemonic": "ret (c.jr ra)", "target_pc": None}
            if rs1 != 0:
                return {"kind": "jump", "mnemonic": f"c.jr x{rs1}", "target_pc": None}

        return {"kind": "other", "mnemonic": f"c.inst 0x{hw0:04X}", "target_pc": None}

    # 32-bit RV32I/RV64I instruction
    opcode = insn & 0x7F
    rd = (insn >> 7) & 0x1F
    funct3 = (insn >> 12) & 0x7
    rs1 = (insn >> 15) & 0x1F
    rs2 = (insn >> 20) & 0x1F

    if opcode == 0x6F:  # JAL
        imm20 = (insn >> 31) & 0x1
        imm10_1 = (insn >> 21) & 0x3FF
        imm11 = (insn >> 20) & 0x1
        imm19_12 = (insn >> 12) & 0xFF
        j_imm = (imm20 << 20) | (imm19_12 << 12) | (imm11 << 11) | (imm10_1 << 1)
        if imm20:
            j_imm -= 1 << 21
        target = (pc_int + j_imm) & pc_mask
        if rd in (1, 5):
            return {"kind": "call", "mnemonic": f"jal ra, 0x{target:08X}", "target_pc": target}
        if rd == 0:
            return {"kind": "jump", "mnemonic": f"j 0x{target:08X}", "target_pc": target}
        return {"kind": "jump", "mnemonic": f"jal x{rd}, 0x{target:08X}", "target_pc": target}

    if opcode == 0x67 and funct3 == 0:  # JALR
        i_imm = (insn >> 20) & 0xFFF
        if i_imm & 0x800:
            i_imm -= 1 << 12
        if rd in (1, 5):
            return {"kind": "call", "mnemonic": f"jalr ra, {i_imm}(x{rs1})", "target_pc": None}
        if rd == 0 and rs1 in (1, 5) and i_imm == 0:
            return {"kind": "return", "mnemonic": "ret", "target_pc": None}
        if rd == 0 and rs1 in (1, 5):
            return {"kind": "return", "mnemonic": f"jr {i_imm}(ra)", "target_pc": None}
        return {"kind": "jump", "mnemonic": f"jalr x{rd}, {i_imm}(x{rs1})", "target_pc": None}

    if opcode == 0x63:  # Conditional BRANCH
        imm12 = (insn >> 31) & 0x1
        imm10_5 = (insn >> 25) & 0x3F
        imm4_1 = (insn >> 8) & 0xF
        imm11 = (insn >> 7) & 0x1
        b_imm = (imm12 << 12) | (imm11 << 11) | (imm10_5 << 5) | (imm4_1 << 1)
        if imm12:
            b_imm -= 1 << 13
        target = (pc_int + b_imm) & pc_mask
        b_names = {0: "beq", 1: "bne", 4: "blt", 5: "bge", 6: "bltu", 7: "bgeu"}
        b_mn = b_names.get(funct3, "branch")
        return {"kind": "branch", "mnemonic": f"{b_mn} x{rs1}, x{rs2}, 0x{target:08X}", "target_pc": target}

    if insn in (0x30200073, 0x10200073, 0x00200073):
        ret_mn = {0x30200073: "mret", 0x10200073: "sret", 0x00200073: "uret"}[insn]
        return {"kind": "return", "mnemonic": ret_mn, "target_pc": None}

    op_names = {
        0x03: {0: "lb", 1: "lh", 2: "lw", 4: "lbu", 5: "lhu"}.get(funct3, "load"),
        0x23: {0: "sb", 1: "sh", 2: "sw"}.get(funct3, "store"),
        0x13: "addi" if funct3 == 0 else "alu-imm",
        0x33: "alu-reg",
        0x37: "lui",
        0x17: "auipc",
        0x73: "csr/sys",
    }
    mn = op_names.get(opcode, f"inst 0x{insn:08X}")
    return {"kind": "other", "mnemonic": mn, "target_pc": None}


def fetch_riscv_insn_at_pc(ocd, pc_int: int):
    """
    Fetches the 16-bit or 32-bit RISC-V instruction at 2-byte-aligned pc_int.
    Uses loaded .elf .text bytes when available (zero JTAG round-trips), falling back to 'mdh'.
    Returns (insn_word, insn_len_bytes, kind).
    """
    elf_info = _ocd.get_last_elf_info()
    if elf_info:
        ew, elen = read_elf_insn_word(elf_info, pc_int)
        if ew is not None:
            dec = decode_riscv_insn_details(ew, elen, pc_int)
            return ew, elen, dec["kind"]

    resp = ocd.send(f"mdh 0x{pc_int:08X} 2")
    halfwords = [w & 0xFFFF for w in _ocd.parse_ocd_dump_words(resp)]

    if not halfwords:
        return None, 4, "other"

    hw0 = halfwords[0] & 0xFFFF
    if (hw0 & 0x3) != 0x3:
        dec = decode_riscv_insn_details(hw0, 2, pc_int)
        return hw0, 2, dec["kind"]

    if len(halfwords) < 2:
        resp2 = ocd.send(f"mdh 0x{(pc_int + 2):08X} 1")
        w2 = _ocd.parse_ocd_scalar_word(resp2)
        hw1 = (w2 & 0xFFFF) if w2 is not None else 0
    else:
        hw1 = halfwords[1] & 0xFFFF

    insn = hw0 | (hw1 << 16)
    dec = decode_riscv_insn_details(insn, 4, pc_int)
    return insn, 4, dec["kind"]


def resolve_enclosing_function(pc_int: int, func_symbols: dict = None, lst_meta: dict = None):
    """Finds (func_name, byte_offset) containing pc_int using .lst function labels and .map func_symbols."""
    if pc_int is None:
        return None, 0

    entries = {}
    if func_symbols:
        for fn, hex_a in func_symbols.items():
            try:
                entries[int(hex_a, 16)] = fn
            except ValueError:
                pass
    if lst_meta and lst_meta.get("func_entries"):
        for fn, int_a in lst_meta["func_entries"].items():
            entries[int_a] = fn

    if lst_meta and lst_meta.get("addr_to_func") and pc_int in lst_meta["addr_to_func"]:
        fn = lst_meta["addr_to_func"][pc_int]
        base = lst_meta.get("func_entries", {}).get(fn)
        if base is None and func_symbols and fn in func_symbols:
            try:
                base = int(func_symbols[fn], 16)
            except ValueError:
                base = pc_int
        offset = max(0, pc_int - base) if base is not None else 0
        return fn, offset

    if not entries:
        return None, 0

    sorted_starts = sorted(entries.keys())
    idx = bisect.bisect_right(sorted_starts, pc_int) - 1
    if idx >= 0:
        base_addr = sorted_starts[idx]
        offset = pc_int - base_addr
        if 0 <= offset <= 0x10000:
            return entries[base_addr], offset
    return None, 0


def _classify_lst_asm_line(asm_text: str):
    """Fast pure-Python control-flow classifier for upcoming objdump RISC-V assembly lines."""
    if not asm_text:
        return "other", None
    clean = asm_text.split("#", 1)[0].strip()
    parts = clean.split(None, 1)
    mn = parts[0].lower() if parts else ""
    ops = parts[1].strip() if len(parts) > 1 else ""

    def _extract_target_addr(operands: str):
        m_sym = re.search(r"\b([0-9a-fA-F]{4,16})\s*<([^>]+)>", operands)
        if m_sym:
            return int(m_sym.group(1), 16)
        m_hex = re.search(r"\b0x([0-9a-fA-F]+)\b", operands)
        if m_hex:
            return int(m_hex.group(1), 16)
        toks = [t.strip() for t in operands.split(",")]
        if toks and re.fullmatch(r"[0-9a-fA-F]{4,16}", toks[-1]):
            return int(toks[-1], 16)
        return None

    if mn in ("ret", "mret", "sret", "uret") or (mn in ("jr", "c.jr") and ops in ("ra", "x1", "t0", "x5")):
        return "return", None
    if mn in ("call", "c.jal", "c.jalr", "jal", "jalr"):
        if mn == "jal" and ops.startswith(("zero,", "x0,")):
            return "jump", _extract_target_addr(ops)
        if mn == "jalr" and ops.startswith(("zero,", "x0,")):
            return "jump", None
        return "call", _extract_target_addr(ops)
    if mn in ("beq", "bne", "blt", "bge", "bltu", "bgeu", "ble", "bgt", "bleu", "bgtu", "beqz", "bnez", "blez", "bgez", "bltz", "bgtz", "c.beqz", "c.bnez"):
        return "branch", _extract_target_addr(ops)
    if mn in ("j", "c.j", "jr", "c.jr", "tail"):
        return "jump", _extract_target_addr(ops)
    return "other", None


def inspect_halted_execution_context(
    ocd,
    func_symbols: dict = None,
    addr_to_line: dict = None,
    lst_meta: dict = None,
) -> dict:
    """
    Captures complete halted execution context (PC, function+offset, C line/snippet, assembly)
    and computes a static/live preview of the NEXT step (Step Over & Step Into).
    """
    if lst_meta is None:
        lst_meta = _ocd.get_last_lst_meta() or {}
    if not addr_to_line and lst_meta.get("addr_to_line"):
        addr_to_line = lst_meta["addr_to_line"]

    elf_info = _ocd.get_last_elf_info()
    pc_int = read_riscv_pc(ocd)
    ra_int = read_riscv_reg(ocd, "ra")
    insn_word, insn_len, _ = fetch_riscv_insn_at_pc(ocd, pc_int)
    dec = decode_riscv_insn_details(insn_word, insn_len, pc_int)
    kind = dec["kind"]

    func_base, func_offset = resolve_enclosing_function(pc_int, func_symbols, lst_meta)
    if func_base:
        func_label = f"{func_base}+0x{func_offset:X}" if func_offset > 0 else func_base
    else:
        func_label = ""

    line_to_src = lst_meta.get("line_to_src", {})
    addr_to_asm = lst_meta.get("addr_to_asm", {})
    sorted_addrs = lst_meta.get("sorted_addrs", [])

    line_key = addr_to_line.get(pc_int) if addr_to_line else None
    src_text = line_to_src.get(line_key) if line_key else None
    asm_text = addr_to_asm.get(pc_int) or dec["mnemonic"]

    def _short(txt: str, limit: int = 38) -> str:
        if not txt:
            return ""
        return (txt[: limit - 3] + "...") if len(txt) > limit else txt

    def _describe_target(addr: int, prefer_func: bool = False) -> str:
        if addr is None:
            return "indirect target"
        fn_b, fn_off = resolve_enclosing_function(addr, func_symbols, lst_meta)
        lk = addr_to_line.get(addr) if addr_to_line else None
        st = _short(line_to_src.get(lk, ""), 30) if lk else ""
        if prefer_func and fn_b and fn_off == 0:
            return f"{fn_b} (0x{addr:08X}{f', {lk}' if lk else ''})"
        if lk:
            code_part = f": {st}" if st else ""
            return f"0x{addr:08X} ({lk}{code_part})"
        if fn_b:
            fn_tag = fn_b if fn_off == 0 else f"{fn_b}+0x{fn_off:X}"
            return f"0x{addr:08X} ({fn_tag})"
        return f"0x{addr:08X}"

    pc_mask = (1 << _current_xlen_bits(pc_int)) - 1
    next_over_pc = None
    next_into_pc = None

    # 1. Instruction-level preview (no .lst line mapped at current PC)
    if not line_key or not sorted_addrs:
        if kind == "call":
            ret_pc = (pc_int + insn_len) & pc_mask
            callee_pc = dec["target_pc"]
            next_over_pc = ret_pc
            next_into_pc = callee_pc
            callee_desc = _describe_target(callee_pc, prefer_func=True) if callee_pc else "indirect call (jalr)"
            preview = f"Step Over -> {_describe_target(ret_pc)}  |  Step Into -> {callee_desc}"
        elif kind == "return":
            next_over_pc = ra_int
            next_into_pc = ra_int
            preview = f"Return -> {_describe_target(ra_int)} [via RA]" if ra_int else "Return -> caller [via RA]"
        elif kind == "branch":
            ft_pc = (pc_int + insn_len) & pc_mask
            bt_pc = dec["target_pc"]
            preview = f"Branch -> fall-through {_describe_target(ft_pc)} or jump {_describe_target(bt_pc)}"
        elif kind == "jump":
            jt_pc = dec["target_pc"]
            next_over_pc = jt_pc
            next_into_pc = jt_pc
            preview = f"Jump -> {_describe_target(jt_pc)}" if jt_pc else "Indirect Jump -> register target"
        else:
            ft_pc = (pc_int + insn_len) & pc_mask
            next_over_pc = ft_pc
            next_into_pc = ft_pc
            preview = f"Next Inst -> {_describe_target(ft_pc)} [+{insn_len}B]"
    else:
        # 2. Source-line-aware preview using .lst instruction sequence
        if kind == "return":
            next_over_pc = ra_int
            next_into_pc = ra_int
            preview = f"Return -> {_describe_target(ra_int)} [via RA]" if ra_int else "Return -> caller [via RA]"
        else:
            pos = bisect.bisect_left(sorted_addrs, pc_int)
            first_call_pc = None
            first_call_indirect = False
            branch_info = None
            epilogue_return = False
            jump_out_pc = None
            landed_next_pc = None
            insts_on_line = 0

            idx = pos
            while idx < len(sorted_addrs) and insts_on_line < 24:
                a = sorted_addrs[idx]
                if idx > pos and addr_to_line.get(a) != line_key:
                    landed_next_pc = a
                    break

                insts_on_line += 1
                if a == pc_int:
                    a_kind, a_tgt = kind, dec["target_pc"]
                elif a in addr_to_asm:
                    a_kind, a_tgt = _classify_lst_asm_line(addr_to_asm[a])
                elif elf_info:
                    ew, elen = read_elf_insn_word(elf_info, a)
                    edec = decode_riscv_insn_details(ew, elen, a)
                    a_kind, a_tgt = edec["kind"], edec["target_pc"]
                else:
                    a_kind, a_tgt = "other", None

                if a_kind == "call" and first_call_pc is None and not first_call_indirect:
                    if a_tgt is not None:
                        first_call_pc = a_tgt
                    else:
                        first_call_indirect = True
                elif a_kind == "branch":
                    ft_a = sorted_addrs[idx + 1] if (idx + 1) < len(sorted_addrs) else (a + 4)
                    branch_info = (ft_a, a_tgt)
                    break
                elif a_kind == "return":
                    epilogue_return = True
                    break
                elif a_kind == "jump":
                    if a_tgt is not None and addr_to_line.get(a_tgt) != line_key:
                        jump_out_pc = a_tgt
                    break
                idx += 1

            has_call = (first_call_pc is not None) or first_call_indirect
            callee_desc = (
                _describe_target(first_call_pc, prefer_func=True)
                if first_call_pc is not None
                else "indirect call (jalr)"
            )

            if branch_info is not None:
                ft_a, bt_a = branch_info
                next_over_pc = None
                next_into_pc = first_call_pc if first_call_pc is not None else None
                call_prefix = f"Calls {callee_desc}, then " if has_call else ""
                preview = (
                    f"{call_prefix}Branch -> {_describe_target(ft_a)} or {_describe_target(bt_a)}"
                )
            elif epilogue_return:
                next_over_pc = None
                next_into_pc = first_call_pc
                preview = "Function Epilogue -> restores stack frame & returns to caller"
            elif jump_out_pc is not None:
                next_over_pc = jump_out_pc
                next_into_pc = first_call_pc if has_call else jump_out_pc
                if has_call:
                    preview = f"Step Over -> {_describe_target(jump_out_pc)}  |  Step Into -> {callee_desc}"
                else:
                    preview = f"Loop / Jump -> {_describe_target(jump_out_pc)}"
            elif landed_next_pc is not None:
                next_over_pc = landed_next_pc
                next_into_pc = first_call_pc if has_call else landed_next_pc
                if has_call:
                    preview = f"Step Over -> {_describe_target(landed_next_pc)}  |  Step Into -> {callee_desc}"
                else:
                    cnt_note = f" [{insts_on_line} insts]" if insts_on_line > 1 else ""
                    preview = f"Next Line -> {_describe_target(landed_next_pc)}{cnt_note}"
            else:
                ft_pc = (pc_int + insn_len) & pc_mask
                next_over_pc = None
                next_into_pc = first_call_pc if has_call else ft_pc
                preview = f"Advances within {line_key} -> 0x{ft_pc:08X}"

    return {
        "pc": pc_int,
        "pc_hex": f"0x{pc_int:08X}",
        "ra": ra_int,
        "func_base": func_base,
        "func_offset": func_offset,
        "func_label": func_label,
        "line_key": line_key,
        "src_text": src_text,
        "asm_text": asm_text,
        "insn_kind": kind,
        "insn_len": insn_len,
        "next_over_pc": next_over_pc,
        "next_into_pc": next_into_pc,
        "next_preview_text": preview,
    }


def get_active_ocd_bp_addrs(ocd) -> set:
    """Returns a set of integer addresses currently registered in OpenOCD's breakpoint list."""
    bp_out = ocd.send("bp") or ""
    return {
        int(m.group(1), 16)
        for m in re.finditer(r"(?:^\s*|breakpoint[^:\n]*:\s*)0x([0-9a-fA-F]+)", bp_out, re.IGNORECASE | re.MULTILINE)
    }


def _single_step_past_pc(ocd, cur_pc: int, active_bp_addrs: set):
    """Executes one OpenOCD 'step', temporarily bypassing any other active hw bp on cur_pc."""
    had_bp_here = cur_pc in active_bp_addrs
    cur_hex = f"0x{cur_pc:08X}"
    if had_bp_here:
        ocd.send(f"rbp {cur_hex}")
    try:
        ocd.send("step")
        state = (ocd.send("[target current] curstate") or "").strip().lower()
        if "halted" not in state:
            ocd.send("wait_halt 500")
    finally:
        if had_bp_here:
            ocd.send(f"bp {cur_hex} 2 hw")


def _run_call_to_return_bp(ocd, cur_pc: int, ret_addr: int, active_bp_addrs: set, timeout_s: float = 3.0):
    """Runs a call instruction at full speed until ret_addr using a temporary hardware breakpoint."""
    had_bp_at_cur = cur_pc in active_bp_addrs
    cur_hex = f"0x{cur_pc:08X}"
    ret_hex = f"0x{ret_addr:08X}"
    already_had_ret_bp = ret_addr in active_bp_addrs

    if had_bp_at_cur:
        ocd.send(f"rbp {cur_hex}")

    try:
        if not already_had_ret_bp:
            bp_resp = (ocd.send(f"bp {ret_hex} 2 hw") or "").lower()
            if any(err in bp_resp for err in ("error", "can't add", "failed", "resource")):
                return None, (
                    "No free RISC-V hardware trigger slot for Step Over "
                    "(disarm another breakpoint or use Step Into)."
                )

        timed_out = False
        try:
            ocd.send("resume")
            deadline = time.monotonic() + timeout_s
            while True:
                state = (ocd.send("[target current] curstate") or "").strip().lower()
                if "halted" in state:
                    break
                if time.monotonic() >= deadline:
                    timed_out = True
                    ocd.send("halt; wait_halt 1000")
                    break
                time.sleep(0.02)
        finally:
            if not already_had_ret_bp:
                try:
                    ocd.send(f"rbp {ret_hex}")
                except Exception:
                    pass
    finally:
        if had_bp_at_cur:
            ocd.send(f"bp {cur_hex} 2 hw")

    return read_riscv_pc(ocd), ("timeout" if timed_out else None)


def perform_riscv_step(
    ocd,
    mode: str = "over",
    addr_to_line: dict = None,
    max_line_steps: int = 24,
    call_timeout_s: float = 5.0,
) -> dict:
    """Executes 'Step Over' (mode='over') or 'Step Into' (mode='into') on a halted RISC-V target."""
    lst_meta = _ocd.get_last_lst_meta() or {}
    if not addr_to_line and lst_meta.get("addr_to_line"):
        addr_to_line = lst_meta["addr_to_line"]

    start_pc = read_riscv_pc(ocd)
    has_lst = bool(addr_to_line)
    start_line = addr_to_line.get(start_pc) if has_lst else None
    active_bp_addrs = get_active_ocd_bp_addrs(ocd)

    if start_line is None:
        if mode == "over":
            _, insn_len, kind = fetch_riscv_insn_at_pc(ocd, start_pc)
            if kind == "call":
                ret_addr = start_pc + insn_len
                end_pc, note = _run_call_to_return_bp(
                    ocd, start_pc, ret_addr, active_bp_addrs, timeout_s=call_timeout_s
                )
                if end_pc is None:
                    return {"error": note, "pc": start_pc, "line": None, "steps": 0, "calls_skipped": 0}
                return {
                    "pc": end_pc,
                    "line": addr_to_line.get(end_pc) if has_lst else None,
                    "steps": 1,
                    "calls_skipped": 1,
                    "note": note,
                }

        _single_step_past_pc(ocd, start_pc, active_bp_addrs)
        end_pc = read_riscv_pc(ocd)
        return {
            "pc": end_pc,
            "line": addr_to_line.get(end_pc) if has_lst else None,
            "steps": 1,
            "calls_skipped": 0,
            "note": None,
        }

    cur_pc = start_pc
    visited_pcs = {cur_pc}
    steps_taken = 0
    calls_skipped = 0
    t_deadline = time.monotonic() + call_timeout_s

    while steps_taken < max_line_steps:
        _, insn_len, kind = fetch_riscv_insn_at_pc(ocd, cur_pc)

        if mode == "over" and kind == "call":
            ret_addr = cur_pc + insn_len
            rem_s = max(0.5, t_deadline - time.monotonic())
            new_pc, note = _run_call_to_return_bp(
                ocd, cur_pc, ret_addr, active_bp_addrs, timeout_s=rem_s
            )
            if new_pc is None:
                if steps_taken == 0:
                    return {"error": note, "pc": cur_pc, "line": start_line, "steps": 0, "calls_skipped": 0}
                return {
                    "pc": cur_pc,
                    "line": addr_to_line.get(cur_pc),
                    "steps": steps_taken,
                    "calls_skipped": calls_skipped,
                    "note": note,
                }
            steps_taken += 1
            calls_skipped += 1
            cur_pc = new_pc
            if note == "timeout" or cur_pc != ret_addr:
                return {
                    "pc": cur_pc,
                    "line": addr_to_line.get(cur_pc),
                    "steps": steps_taken,
                    "calls_skipped": calls_skipped,
                    "note": note,
                }
        else:
            _single_step_past_pc(ocd, cur_pc, active_bp_addrs)
            steps_taken += 1
            cur_pc = read_riscv_pc(ocd)
            if kind == "return":
                break

        cur_line = addr_to_line.get(cur_pc)
        if cur_line != start_line:
            break
        if cur_pc in visited_pcs:
            break
        visited_pcs.add(cur_pc)
        if time.monotonic() >= t_deadline:
            break

    return {
        "pc": cur_pc,
        "line": addr_to_line.get(cur_pc),
        "steps": steps_taken,
        "calls_skipped": calls_skipped,
        "note": None,
    }
