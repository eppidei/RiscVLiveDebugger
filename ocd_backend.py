# ocd_backend.py
import os
import re
import socket
import subprocess

# Add `import time` at the top of ocd_backend.py
import time

_SESSION_DETACHED = False


def set_session_detached(detached: bool):
    """Blocks stray background/manual widget socket calls while JTAG is handed off."""
    global _SESSION_DETACHED
    _SESSION_DETACHED = bool(detached)

class OpenOCDSession:
    """Context manager for atomic OpenOCD TCL socket transactions (port 6666)."""
    def __init__(self, host="127.0.0.1", port=6666, timeout=2.0, connect_timeout=0.3, ignore_detach=False):
        self.host = host
        self.port = port
        self.timeout = timeout
        self.connect_timeout = connect_timeout
        self.ignore_detach = ignore_detach
        self.sock = None

    def __enter__(self):
        if _SESSION_DETACHED and not self.ignore_detach:
            raise RuntimeError("OpenOCD session is detached. Click 'Resume Session' first.")
        self.sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        # Fast timeout for TCP handshake so a stopped OpenOCD fails in 0.3s instead of 2.0s
        self.sock.settimeout(self.connect_timeout)
        self.sock.connect((self.host, self.port))
        # Restore normal timeout for JTAG commands once connected
        self.sock.settimeout(self.timeout)
        return self
    
    def __exit__(self, exc_type, exc_val, exc_tb):
        if self.sock:
            try:
                self.sock.close()
            except Exception:
                pass

    def send(self, command: str) -> str:
        """Sends a TCL command terminated with 0x1A and returns the response string."""
        if command.strip() == "[[target current] curstate]":
            command = "[target current] curstate"

        self.sock.sendall(command.encode("utf-8") + b"\x1a")
        resp = b""
        while b"\x1a" not in resp:
            chunk = self.sock.recv(1024)
            if not chunk:
                break
            resp += chunk
        return resp.decode("utf-8", errors="ignore").strip("\x1a\r\n")


def start_openocd_console(exe_path: str, cfg_path: str):
    """Spawns OpenOCD in a visible console window with live colorized output on Windows."""
    cfg_dir = os.path.dirname(cfg_path)
    cfg_file = os.path.basename(cfg_path)

    if os.name == "nt":
        ps_script = (
            "$host.UI.RawUI.WindowTitle = 'OpenOCD Live Console'; "
            f"cmd /c '\"\"{exe_path}\" -s \"{cfg_dir}\" -f \"{cfg_file}\" 2>&1\"' | ForEach-Object {{ "
            "$line = $_.ToString(); "
            "if ($line -match 'Error') { Write-Host $line -ForegroundColor Red } "
            "elseif ($line -match 'Warn') { Write-Host $line -ForegroundColor Yellow } "
            "elseif ($line -match 'Info') { Write-Host $line -ForegroundColor Cyan } "
            "else { Write-Host $line -ForegroundColor Gray } }"
        )
        cmd = ["powershell", "-NoLogo", "-NoExit", "-Command", ps_script]
        return subprocess.Popen(cmd, cwd=cfg_dir, creationflags=subprocess.CREATE_NEW_CONSOLE)
    else:
        cmd = [exe_path, "-s", cfg_dir, "-f", cfg_file]
        return subprocess.Popen(cmd, cwd=cfg_dir)


def stop_openocd_console(proc):
    """Cleanly terminates OpenOCD and any wrapper console process."""
    if not proc:
        return
    if os.name == "nt":
        subprocess.run(
            ["taskkill", "/F", "/T", "/PID", str(proc.pid)],
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
        )
    else:
        proc.terminate()
        proc.wait()

def graceful_shutdown_openocd(proc, host="127.0.0.1", port=6666, wait_s=1.5):
    """Waits for OpenOCD to close port 6666 and release USB JTAG drivers after 'shutdown', then closes console."""
    deadline = time.monotonic() + wait_s
    while time.monotonic() < deadline:
        try:
            with socket.create_connection((host, port), timeout=0.15):
                pass
            time.sleep(0.1)
        except OSError:
            break
    # Brief USB handle settle time before terminating the -NoExit PowerShell wrapper
    time.sleep(0.2)
    stop_openocd_console(proc)


def wait_for_openocd_ready(proc=None, timeout=8.0):
    """Polls port 6666 until OpenOCD finishes JTAG target examination and reports curstate."""
    deadline = time.monotonic() + timeout
    last_err = "Timed out waiting for OpenOCD TCL port 6666"
    valid_states = ("halted", "running", "reset", "debug-running")

    while time.monotonic() < deadline:
        if proc is not None and proc.poll() is not None:
            return False, "OpenOCD process exited prematurely (check console / USB JTAG driver)."
        try:
            with OpenOCDSession(timeout=1.5, connect_timeout=0.25, ignore_detach=True) as ocd:
                state = ocd.send("[target current] curstate").strip().lower()
                if any(s in state for s in valid_states):
                    return True, state
                if state:
                    last_err = f"Unexpected target state: {state}"
        except Exception as e:
            last_err = str(e)
        time.sleep(0.25)

    return False, last_err

def parse_map_file(filepath: str):
    """
    Parses a GNU ld .map file and returns:
      (symbol_table, var_symbols, func_symbols)
    """
    symbol_table = {}
    var_symbols = {}
    func_symbols = {}

    top_section = ""
    sub_section = ""
    pending_sub_sym = None
    pending_sub_kind = None

    ignored_prefixes = (
        "__", "_start", "_end", "_edata", "_fbss", "_sdata", "_etext",
        "_heap", "_stack", "_impure", "_global_impure", "_ctype_"
    )
    ignored_subsections = {"unlikely", "exit", "startup", "hot", "stub"}

    def classify_section(sec_str):
        if any(k in sec_str for k in (".text", ".init", ".ram_code", ".itim", ".fast_code", ".vector")):
            return "func"
        if any(
            k in sec_str
            for k in (".data", ".bss", ".sdata", ".sbss", ".rodata", ".srodata", ".uncached", "COMMON", ".noinit", ".l2")
        ):
            return "var"
        return None

    with open(filepath, "r", errors="ignore") as f:
        for raw_line in f:
            line = raw_line.rstrip("\r\n")
            stripped = line.strip()
            if not stripped:
                continue

            # 1. Top-level output section (column 0)
            if not line[0].isspace():
                m_top = re.match(r"^(\.[a-zA-Z0-9_.*]+|COMMON)\b", stripped)
                if m_top:
                    top_section = m_top.group(1)
                    sub_section = top_section
                    pending_sub_sym = None
                    pending_sub_kind = None

            # 2. Input subsection (e.g. " .text.my_func" or " .bss.myarray")
            m_sub = re.match(
                r"^\s+(\.[a-zA-Z0-9_.$*]+|COMMON)(?:\s+(0x[0-9a-fA-F]+)\s+(0x[0-9a-fA-F]+))?",
                line,
            )
            if m_sub:
                sub_section = m_sub.group(1)
                kind = classify_section(sub_section) or classify_section(top_section)

                sub_sym = None
                for prefix in (".text.", ".data.", ".bss.", ".sdata.", ".sbss.", ".rodata.", ".srodata.", ".uncached_lsram."):
                    if sub_section.startswith(prefix):
                        candidate = sub_section[len(prefix):]
                        if candidate not in ignored_subsections and re.match(r"^[a-zA-Z_]\w*$", candidate):
                            sub_sym = candidate
                        break

                if m_sub.group(2) and m_sub.group(3):
                    addr_int = int(m_sub.group(2), 16)
                    size_int = int(m_sub.group(3), 16)
                    if addr_int > 0 and size_int > 0 and sub_sym and not sub_sym.startswith(ignored_prefixes):
                        norm_addr = f"0x{addr_int:08X}"
                        symbol_table[sub_sym] = norm_addr
                        if kind == "func":
                            func_symbols[sub_sym] = norm_addr
                        elif kind == "var":
                            var_symbols[sub_sym] = norm_addr
                    pending_sub_sym = None
                    pending_sub_kind = None
                else:
                    pending_sub_sym = sub_sym
                    pending_sub_kind = kind
                continue

            # 3. Wrapped subsection continuation line
            if pending_sub_sym:
                m_wrap = re.match(r"^\s+(0x[0-9a-fA-F]+)\s+(0x[0-9a-fA-F]+)\s+\S+", line)
                if m_wrap:
                    addr_int = int(m_wrap.group(1), 16)
                    size_int = int(m_wrap.group(2), 16)
                    if addr_int > 0 and size_int > 0 and not pending_sub_sym.startswith(ignored_prefixes):
                        norm_addr = f"0x{addr_int:08X}"
                        symbol_table[pending_sub_sym] = norm_addr
                        if pending_sub_kind == "func":
                            func_symbols[pending_sub_sym] = norm_addr
                        elif pending_sub_kind == "var":
                            var_symbols[pending_sub_sym] = norm_addr
                    pending_sub_sym = None
                    pending_sub_kind = None
                    continue
                pending_sub_sym = None
                pending_sub_kind = None

            # 4. Standard Global Symbol Line
            m_sym = re.match(r"^\s+(0x[0-9a-fA-F]+)\s+([a-zA-Z_]\w*)$", line)
            if m_sym:
                addr_str, sym_name = m_sym.group(1), m_sym.group(2)
                if sym_name.startswith(ignored_prefixes):
                    continue
                addr_int = int(addr_str, 16)
                if addr_int == 0:
                    continue
                norm_addr = f"0x{addr_int:08X}"
                symbol_table[sym_name] = norm_addr

                kind = classify_section(sub_section) or classify_section(top_section)
                if kind == "func":
                    func_symbols[sym_name] = norm_addr
                elif kind == "var":
                    var_symbols[sym_name] = norm_addr

    if not var_symbols:
        var_symbols.update(symbol_table)
    if not func_symbols:
        func_symbols.update(symbol_table)

    return symbol_table, var_symbols, func_symbols


def parse_lst_file_with_addrs(filepath: str):
    """
    Parses a GNU objdump -S disassembly .lst file and returns:
      (lst_table, addr_to_line)
    where:
      lst_table:    {"filename.c:line": "0x80001234"} (first instruction of each source line)
      addr_to_line: {0x80001234: "filename.c:line"}  (every instruction address mapped to its source line)
    """
    lst_table = {}
    addr_to_line = {}
    current_line_key = None

    with open(filepath, "r", errors="ignore") as f:
        for line in f:
            stripped = line.strip()
            if not stripped:
                continue

            # Reset line association on section boundaries or new function labels
            if stripped.startswith("Disassembly of section") or re.match(
                r"^[0-9a-fA-F]{4,16}\s+<[^>]+>:$", stripped
            ):
                current_line_key = None
                continue

            m_src = re.match(r"^(.+?\.[cChHsS](?:pp)?):(\d+)\b", stripped)
            if m_src:
                base_file = os.path.basename(m_src.group(1).replace("\\", "/"))
                line_num = m_src.group(2)
                current_line_key = f"{base_file}:{line_num}"
                continue

            if current_line_key:
                m_inst = re.match(
                    r"^\s*([0-9a-fA-F]{4,16}):\s+[0-9a-fA-F]{4,8}(?:\s+|$)",
                    line,
                )
                if m_inst:
                    addr_int = int(m_inst.group(1), 16)
                    if current_line_key not in lst_table:
                        lst_table[current_line_key] = f"0x{addr_int:08X}"
                    addr_to_line[addr_int] = current_line_key

    return lst_table, addr_to_line


def parse_lst_file(filepath: str):
    """Backwards-compatible wrapper returning lst_table: {'filename.c:line': '0x80001234'}."""
    lst_table, _ = parse_lst_file_with_addrs(filepath)
    return lst_table


def _lookup_base_symbol_or_hex(name: str, symbol_table: dict, var_symbols: dict, func_symbols: dict):
    """Resolves a base C symbol name or hex literal to a canonical '0xXXXXXXXX' address string."""
    if var_symbols and name in var_symbols:
        return var_symbols[name]
    if symbol_table and name in symbol_table:
        return symbol_table[name]
    if func_symbols and name in func_symbols:
        return func_symbols[name]

    # Accept 0x-prefixed hex, digit-leading hex, or full 8+ digit hex addresses
    # (prevents short variable names like 'adc0' from being misread as 0x0000ADC0 when .map isn't loaded)
    if re.fullmatch(r"0[xX][0-9a-fA-F]+|\d[0-9a-fA-F]*|[0-9a-fA-F]{8,}", name):
        return f"0x{int(name, 16):08X}"
    return None


def resolve_array_or_symbol(
    expr: str,
    symbol_table: dict,
    var_symbols: dict = None,
    func_symbols: dict = None,
    elem_bytes: int = 4,
    lst_table: dict = None,
):
    """
    Resolves:
      - Plain symbol or hex address: 'status_flags', '0x60000000'
      - 1D array element: 'myarray[3]', 'myarray [3]', 'myarray[0x03]', '0x60000000[3]'
    Returns:
      (resolved_addr_hex_or_None, tip_or_error_msg_or_None)
    """
    raw = (expr or "").strip()
    if not raw:
        return None, "Wait: Enter a variable name, array element (e.g. myarray[3]), or 0x hex address."

    # 1. Direct scalar symbol or plain hex address
    direct = _lookup_base_symbol_or_hex(raw, symbol_table, var_symbols, func_symbols)
    if direct:
        return direct, None

    # 2. Tip if user types struct field or pointer dereference syntax
    if "." in raw or "->" in raw or raw.startswith("*"):
        if not symbol_table and not lst_table:
            return None, (
                f"Tip: Cannot resolve '{raw}' (no .map/.lst loaded). Note: .lst only maps code lines; "
                "struct fields & pointers require .elf DWARF info. Right now 1D arrays like myarray[3] work with .map."
            )
        return None, (
            f"Tip: Struct/pointer syntax '{raw}' needs C type layouts from an .elf file "
            "(.map and .lst don't store struct member offsets). Right now 1D arrays like myarray[3] are supported."
        )

    # 3. 1D array indexing: 'myarray[3]' or 'myarray [3]'
    if "[" in raw or "]" in raw:
        if raw.count("[") > 1 or raw.count("]") > 1:
            return None, (
                f"Tip: Multi-dimensional indexing '{raw}' isn't supported yet — "
                "use a flat 1D index (e.g. myarray[row * COLS + col])."
            )

        m_arr = re.fullmatch(r"([^\[\]]+?)\s*\[\s*([^\]]*)\s*\]", raw)
        if not m_arr:
            return None, f"Array Syntax Error in '{raw}': use 'myarray[index]', e.g. myarray[3]."

        base_name = m_arr.group(1).strip()
        idx_str = m_arr.group(2).strip()
        if not idx_str:
            return None, f"Array Syntax Error: Empty index in '{raw}'. Use e.g. {base_name}[0]."

        try:
            idx = int(idx_str, 0)
        except ValueError:
            return None, f"Array Index Error: '{idx_str}' in '{raw}' must be an integer (e.g. 3 or 0x3)."

        if idx < 0:
            return None, f"Array Index Error: Negative index ({idx}) is not valid in '{raw}'."

        base_addr = _lookup_base_symbol_or_hex(base_name, symbol_table, var_symbols, func_symbols)
        if not base_addr:
            if not symbol_table:
                lst_note = (
                    " (.lst only maps code lines, not RAM arrays)"
                    if lst_table
                    else f" (no .lst needed for 1D arrays; element size uses Type = {elem_bytes} B)"
                )
                return None, (
                    f"Tip: Cannot resolve '{raw}' because no .map file is loaded. "
                    f"Click 'Load .map' first{lst_note}."
                )
            return None, (
                f"Wait: Base array '{base_name}' (from '{raw}') was not found in the loaded .map file! "
                "(Ensure it is a global non-static array.)"
            )

        addr_int = int(base_addr, 16) + idx * max(1, int(elem_bytes))
        return f"0x{addr_int:08X}", None

    # 4. Unresolved plain symbol
    if not symbol_table:
        return None, f"Tip: Cannot resolve '{raw}' — click 'Load .map' first (or enter a 0x hex address)."
    return None, f"Wait: '{raw}' is not a valid .map symbol or hex address!"

def read_riscv_pc(ocd) -> int:
    """Reads 'reg pc' from an active OpenOCDSession and returns the integer address."""
    pc_out = ocd.send("reg pc")
    m = re.search(r"0x([0-9a-fA-F]+)", pc_out or "")
    if not m:
        raise RuntimeError(f"Could not parse PC from OpenOCD response: {pc_out!r}")
    return int(m.group(1), 16)


def fetch_riscv_insn_at_pc(ocd, pc_int: int):
    """
    Fetches the 16-bit or 32-bit RISC-V instruction at 2-byte-aligned pc_int via 'mdh'
    (safe on RV32IMC cores without unaligned 32-bit load hardware).
    Returns:
      (insn_word, insn_len_bytes, kind)  where kind in ('call', 'return', 'other')
    """
    resp = ocd.send(f"mdh 0x{pc_int:08X} 2")
    halfwords = []
    for line in (resp or "").splitlines():
        if ":" in line:
            rhs = line.split(":", 1)[1].strip()
            for tok in rhs.split():
                if re.fullmatch(r"[0-9a-fA-F]{1,4}", tok):
                    halfwords.append(int(tok, 16))

    if not halfwords:
        return None, 4, "other"

    hw0 = halfwords[0] & 0xFFFF

    # 16-bit Compressed Instruction (RV32C)
    if (hw0 & 0x3) != 0x3:
        # C.JAL (RV32C: funct3=001, op=01 -> links PC+2 into ra)
        if pc_int <= 0xFFFFFFFF and (hw0 & 0xE003) == 0x2001:
            return hw0, 2, "call"
        # C.JALR rs1 (funct4=1001, rs1!=0, rs2=0, op=10; excludes C.EBREAK where rs1=0)
        if (hw0 & 0xF07F) == 0x9002 and ((hw0 >> 7) & 0x1F) != 0:
            return hw0, 2, "call"
        # C.JR ra / t0 (funct4=1000, rs1 in (1,5), rs2=0, op=10)
        if (hw0 & 0xF07F) == 0x8002 and ((hw0 >> 7) & 0x1F) in (1, 5):
            return hw0, 2, "return"
        return hw0, 2, "other"

    # 32-bit Standard Instruction (RV32I)
    if len(halfwords) < 2:
        resp2 = ocd.send(f"mdh 0x{(pc_int + 2):08X} 1")
        m2 = re.search(r":\s*([0-9a-fA-F]{1,4})", resp2 or "")
        hw1 = int(m2.group(1), 16) if m2 else 0
    else:
        hw1 = halfwords[1] & 0xFFFF

    insn = hw0 | (hw1 << 16)
    opcode = insn & 0x7F
    rd = (insn >> 7) & 0x1F
    funct3 = (insn >> 12) & 0x7
    rs1 = (insn >> 15) & 0x1F

    # JAL rd, offset -> subroutine call when linking into ra (x1) or t0 (x5)
    if opcode == 0x6F and rd in (1, 5):
        return insn, 4, "call"
    # JALR rd, rs1, offset
    if opcode == 0x67 and funct3 == 0:
        if rd in (1, 5):
            return insn, 4, "call"
        if rd == 0 and rs1 in (1, 5):
            return insn, 4, "return"
    # MRET / SRET / URET
    if insn in (0x30200073, 0x10200073, 0x00200073):
        return insn, 4, "return"

    return insn, 4, "other"


def get_active_ocd_bp_addrs(ocd) -> set:
    """Returns a set of integer addresses currently registered in OpenOCD's breakpoint list."""
    bp_out = ocd.send("bp") or ""
    return {
        int(m.group(1), 16)
        for m in re.finditer(r"^\s*0x([0-9a-fA-F]+)", bp_out, re.MULTILINE)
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
    """
    Runs a call instruction at full speed until ret_addr using a temporary hardware breakpoint.
    If the callee does not return within timeout_s, halts the CPU safely and cleans up the trigger.
    Returns (new_pc_int_or_None, note_or_error).
    """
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
                    ocd.send("halt; wait_halt")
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
    call_timeout_s: float = 3.0,
) -> dict:
    """
    Executes 'Step Over' (mode='over') or 'Step Into' (mode='into') on a halted RISC-V target:
      - If addr_to_line maps the current PC to a C source line (.lst loaded), steps until
        execution reaches a different C source line (stepping over calls when mode='over',
        or stopping at the entry of called functions when mode='into').
      - Otherwise steps one machine instruction (or over a single call when mode='over').
    """
    start_pc = read_riscv_pc(ocd)
    has_lst = bool(addr_to_line)
    start_line = addr_to_line.get(start_pc) if has_lst else None
    active_bp_addrs = get_active_ocd_bp_addrs(ocd)

    # 1. Instruction-level step (no .lst loaded or current PC has no source line mapping)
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

    # 2. C source-line step (.lst maps start_pc -> 'file.c:line')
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
        # Stop immediately if a single-line C loop (e.g. 'while (busy);') branches back onto itself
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