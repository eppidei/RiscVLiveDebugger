# ocd_backend.py
import os
import re
import shlex
import socket
import subprocess
import threading
import time
from collections import deque

from core.elf_dwarf import plan_c_expression
from core.ocd_logger import debug_logger, spawn_console_viewer_window

debug_logger.register_module("ocd_backend", __file__)

AUTO_HART_LABEL = "Auto (OCD Current)"

_SESSION_DETACHED = False
_LAST_LST_META = {}
_LAST_ELF_INFO = {}

_REQUESTED_TARGET_HART = "auto"   # "auto" or user-selected hart name / index
_PINNED_TARGET_NAME = None        # Verified OpenOCD target name when pinned (None in "auto")
_RESOLVED_TARGET_HART = None      # Most recently verified active OpenOCD target name
_KNOWN_TARGETS = []               # Ordered list of OpenOCD `target names`
_TARGET_STATES = {}               # Cached {target_name: state_str}
_HART_EVENT_CB = None             # Optional GUI callback: fn(event_dict)
_TARGET_CACHE_LOCK = threading.RLock()

_OCD_HEX_DUMP_LINE_RE = re.compile(r"^\s*0x[0-9a-fA-F]+\s*:\s*(.+)$")
_OCD_SCALAR_WORD_RE = re.compile(r"^\s*0x[0-9a-fA-F]+\s*:\s*([0-9a-fA-F]+)\b", re.MULTILINE)


def parse_ocd_scalar_word(resp: str, bits: int = 32):
    """Extracts a scalar unsigned integer from an OpenOCD 'mdb/mdh/mdw/mdd' dump line.
    When bits == 64, reassembles two little-endian 32-bit words from 'mdw <addr> 2'
    (or accepts a single 64-bit hex token if 'mdd' was used).
    Rejects 'Error: Failed...' lines so English words like 'Failed' never parse as 0xFA.
    """
    if not resp:
        return None
    if bits == 64:
        words = parse_ocd_dump_words(resp)
        if len(words) >= 2:
            return ((words[1] & 0xFFFFFFFF) << 32) | (words[0] & 0xFFFFFFFF)
        # Fallback: single 64-bit token (e.g. >8 hex digits from 'mdd')
        m = _OCD_SCALAR_WORD_RE.search(resp)
        if m and len(m.group(1)) > 8:
            return int(m.group(1), 16) & 0xFFFFFFFFFFFFFFFF
        return None
    m = _OCD_SCALAR_WORD_RE.search(resp)
    return int(m.group(1), 16) if m else None


def parse_ocd_dump_words(resp: str, bits: int = 32) -> list:
    """Extracts all hex words from OpenOCD 'mdw/mdh/mdb' dump lines ('0xADDR: WORD0 WORD1 ...').
    When bits == 64, pairs adjacent little-endian 32-bit words into 64-bit unsigned ints.
    """
    words = []
    if not resp:
        return words
    for line in resp.splitlines():
        m = _OCD_HEX_DUMP_LINE_RE.match(line)
        if not m:
            continue
        for tok in m.group(1).split():
            if re.fullmatch(r"(?:0[xX])?[0-9a-fA-F]+", tok):
                words.append(int(tok, 16))
            else:
                break
    if bits == 64:
        paired = []
        for i in range(0, len(words) - 1, 2):
            paired.append(((words[i + 1] & 0xFFFFFFFF) << 32) | (words[i] & 0xFFFFFFFF))
        return paired
    return words


def format_ocd_read_cmd(addr_hex_or_int, bits: int = 32, count: int = 1) -> str:
    """Builds an OpenOCD memory-read Tcl command safe across OpenOCD 0.10+ (uses 'mdw <addr> <2*N>' for 64-bit)."""
    addr_s = addr_hex_or_int if isinstance(addr_hex_or_int, str) else f"0x{int(addr_hex_or_int):08X}"
    n = max(1, int(count))
    if bits == 8:
        return f"mdb {addr_s}" if n == 1 else f"mdb {addr_s} {n}"
    if bits == 16:
        return f"mdh {addr_s}" if n == 1 else f"mdh {addr_s} {n}"
    if bits == 64:
        return f"mdw {addr_s} {n * 2}"
    return f"mdw {addr_s}" if n == 1 else f"mdw {addr_s} {n}"


def format_ocd_write_cmd(addr_hex_or_int, raw_uval: int, bits: int = 32) -> str:
    """Builds an OpenOCD memory-write Tcl command (uses paired little-endian 'mww' in one halt for 64-bit)."""
    addr_int = int(addr_hex_or_int, 16) if isinstance(addr_hex_or_int, str) else int(addr_hex_or_int)
    addr_s = f"0x{addr_int:08X}"
    if bits == 8:
        return f"mwb {addr_s} 0x{int(raw_uval) & 0xFF:02X}"
    if bits == 16:
        return f"mwh {addr_s} 0x{int(raw_uval) & 0xFFFF:04X}"
    if bits == 64:
        val64 = int(raw_uval) & 0xFFFFFFFFFFFFFFFF
        lo = val64 & 0xFFFFFFFF
        hi = (val64 >> 32) & 0xFFFFFFFF
        return f"mww {addr_s} 0x{lo:08X}; mww 0x{(addr_int + 4):08X} 0x{hi:08X}"
    return f"mww {addr_s} 0x{int(raw_uval) & 0xFFFFFFFF:08X}"


def set_active_elf_info(elf_info: dict):
    """Registers or clears the active parsed .elf metadata dict."""
    global _LAST_ELF_INFO
    _LAST_ELF_INFO = elf_info or {}


def set_active_lst_meta(lst_meta: dict):
    """Updates the active disassembly/line metadata dict (merged from .lst and/or .elf)."""
    global _LAST_LST_META
    _LAST_LST_META = lst_meta or {}


def set_session_detached(detached: bool):
    """Blocks stray background/manual widget socket calls while JTAG is handed off."""
    global _SESSION_DETACHED
    _SESSION_DETACHED = bool(detached)


def get_last_lst_meta() -> dict:
    """Returns the rich metadata dict from the most recently loaded .lst file."""
    return _LAST_LST_META


def get_last_elf_info() -> dict:
    """Returns the parsed DWARF/ELF metadata dict from the most recently loaded .elf file."""
    return _LAST_ELF_INFO


def normalize_hart_spec(hart_spec: str) -> str:
    """Normalizes UI / user hart strings into 'auto' or a trimmed target token."""
    raw = (hart_spec or "").strip()
    if not raw or raw.lower() in ("auto", AUTO_HART_LABEL.lower(), "current", "default"):
        return "auto"
    return raw


def set_hart_event_callback(cb):
    """Registers an optional GUI callback receiving target discovery & fallback dicts."""
    global _HART_EVENT_CB
    _HART_EVENT_CB = cb


def set_requested_target_hart(hart_spec: str) -> str:
    """Sets the global target hart preference ('auto', target name, or hart index)."""
    global _REQUESTED_TARGET_HART, _PINNED_TARGET_NAME
    norm = normalize_hart_spec(hart_spec)
    with _TARGET_CACHE_LOCK:
        if norm != _REQUESTED_TARGET_HART:
            _PINNED_TARGET_NAME = None
        _REQUESTED_TARGET_HART = norm
        if norm == "auto":
            _PINNED_TARGET_NAME = None
        return _REQUESTED_TARGET_HART


def get_requested_target_hart() -> str:
    with _TARGET_CACHE_LOCK:
        return _REQUESTED_TARGET_HART


def get_effective_target_hart() -> str:
    """Returns the currently verified OpenOCD target name (or '' if offline/unknown)."""
    with _TARGET_CACHE_LOCK:
        return _PINNED_TARGET_NAME or _RESOLVED_TARGET_HART or ""


def get_known_targets() -> list:
    with _TARGET_CACHE_LOCK:
        return list(_KNOWN_TARGETS)


def clear_openocd_target_cache():
    """Clears live discovered target cache on OpenOCD stop/restart while keeping user preference."""
    global _PINNED_TARGET_NAME, _RESOLVED_TARGET_HART
    with _TARGET_CACHE_LOCK:
        _PINNED_TARGET_NAME = None
        _RESOLVED_TARGET_HART = None
        _KNOWN_TARGETS.clear()
        _TARGET_STATES.clear()


def _is_ocd_target_error(resp: str) -> bool:
    low = (resp or "").strip().lower()
    if not low:
        return False
    return any(
        k in low
        for k in (
            "unknown command",
            "unknown target",
            "invalid target",
            "invalid command",
            "could not be found",
            "no target",
            "error:",
            "try one of",
        )
    )


def match_requested_hart(requested: str, target_names: list):
    """
    Matches a requested hart name, alias, or numeric index against OpenOCD `target names`.
    Returns the exact OpenOCD target name, or None if not present.
    """
    norm = normalize_hart_spec(requested)
    if norm == "auto" or not target_names:
        return None

    # 1. Exact match (case-sensitive then case-insensitive)
    if norm in target_names:
        return norm
    req_low = norm.lower()
    for t in target_names:
        if t.lower() == req_low:
            return t

    # 2. Dotted suffix match (e.g. 'hart1_u54_1' -> 'MPFS.hart1_u54_1', 'cpu0' -> 'riscv.cpu0')
    suffix_hits = [t for t in target_names if t.split(".")[-1].lower() == req_low]
    if len(suffix_hits) == 1:
        return suffix_hits[0]

    # 3. Numeric index or hartN / cpuN / coreN match
    m_idx = re.fullmatch(r"#?(\d+)|(?:hart|cpu|core)[_.-]?(\d+)", req_low)
    if m_idx:
        want_id = int(m_idx.group(1) if m_idx.group(1) is not None else m_idx.group(2))
        explicit_map = {}
        for t in target_names:
            m_tid = re.search(r"(?:^|[._-])(?:hart|cpu|core)[_]?(\d+)(?:$|[._-])", t, re.IGNORECASE)
            if m_tid:
                explicit_map.setdefault(int(m_tid.group(1)), []).append(t)

        if explicit_map:
            hits = explicit_map.get(want_id, [])
            return hits[0] if len(hits) == 1 else None

        if 0 <= want_id < len(target_names):
            return target_names[want_id]
        return None

    # 4. Unique token match (e.g. 'e51' -> 'MPFS.hart0_e51', 'u54_2' -> 'MPFS.hart2_u54_2')
    tok_hits = [
        t for t in target_names
        if re.search(rf"(?:^|[._-]){re.escape(req_low)}(?:$|[._-])", t.lower())
    ]
    if len(tok_hits) == 1:
        return tok_hits[0]

    return None


def _query_targets_on_session(ocd):
    """Queries OpenOCD target names, active target, and per-target state table."""
    names = []
    states = {}

    raw_names = (ocd.send("target names") or "").strip()
    if raw_names and not _is_ocd_target_error(raw_names):
        names = [tok for tok in raw_names.split() if tok]

    cur_name = (ocd.send("target current") or "").strip()
    if _is_ocd_target_error(cur_name):
        cur_name = ""

    raw_tbl = ocd.send("targets") or ""
    for line in raw_tbl.splitlines():
        s = line.strip()
        if not s or s.startswith("--") or s.lower().startswith("targetname"):
            continue
        m_row = re.match(r"^(\d+)\s*(\*)?\s+(\S+)\s+\S+\s+\S+\s+(.+?)\s*$", s)
        if m_row:
            t_name = m_row.group(3)
            tail = m_row.group(4).strip().lower()
            t_state = "unknown"
            for st_kw in ("examine deferred", "debug-running", "halted", "running", "reset", "unknown"):
                if tail.endswith(st_kw):
                    t_state = st_kw
                    break
            else:
                parts = tail.split()
                if len(parts) >= 2:
                    t_state = parts[-1]
            states[t_name] = t_state
            if t_name not in names:
                names.append(t_name)
            if m_row.group(2) == "*" and not cur_name:
                cur_name = t_name

    if cur_name and cur_name not in names:
        names.append(cur_name)

    return names, cur_name, states


def _sync_target_hart_on_session(ocd, force_probe: bool = False, emit_event: bool = True) -> dict:
    """
    Ensures the OpenOCD socket session targets the requested global hart.
    Falls back safely to OpenOCD's active target ('auto') if the requested hart is absent.
    """
    global _REQUESTED_TARGET_HART, _PINNED_TARGET_NAME, _RESOLVED_TARGET_HART

    with _TARGET_CACHE_LOCK:
        req = _REQUESTED_TARGET_HART
        pinned = _PINNED_TARGET_NAME
        resolved = _RESOLVED_TARGET_HART
        cached_targets = list(_KNOWN_TARGETS)
        cached_states = dict(_TARGET_STATES)
        has_cb = _HART_EVENT_CB is not None

    # Fast path 1: Auto mode once targets are already known (or headless without GUI callback)
    if not force_probe and req == "auto":
        if cached_targets or not has_cb:
            return {
                "ok": True,
                "event": "cached",
                "mode": "auto",
                "requested_hart": "auto",
                "active_hart": resolved or "",
                "state": cached_states.get(resolved or "", ""),
                "targets": cached_targets,
                "states": cached_states,
                "fallback": False,
                "failed_hart": None,
            }

    # Fast path 2: Pinned mode with an already-verified target name
    if not force_probe and req != "auto" and pinned:
        resp = ocd.send(f"targets {{{pinned}}}")
        if not _is_ocd_target_error(resp):
            return {
                "ok": True,
                "event": "cached",
                "mode": "pinned",
                "requested_hart": req,
                "active_hart": pinned,
                "state": cached_states.get(pinned, ""),
                "targets": cached_targets,
                "states": cached_states,
                "fallback": False,
                "failed_hart": None,
            }
        # Stale target list (e.g. OpenOCD restarted with a different .cfg) -> full probe below
        with _TARGET_CACHE_LOCK:
            if _PINNED_TARGET_NAME == pinned:
                _PINNED_TARGET_NAME = None

    names, cur_name, states = _query_targets_on_session(ocd)

    if req == "auto":
        active = cur_name or (names[0] if names else "")
        cur_st = (ocd.send("[target current] curstate") or "").strip().lower()
        if _is_ocd_target_error(cur_st):
            cur_st = ""
        if active and cur_st:
            states[active] = cur_st
        with _TARGET_CACHE_LOCK:
            _KNOWN_TARGETS[:] = names
            _TARGET_STATES.clear()
            _TARGET_STATES.update(states)
            if _REQUESTED_TARGET_HART == "auto":
                _PINNED_TARGET_NAME = None
                _RESOLVED_TARGET_HART = active
        evt = {
            "ok": True,
            "event": "synced",
            "mode": "auto",
            "requested_hart": "auto",
            "active_hart": active,
            "state": cur_st or states.get(active, "unknown"),
            "targets": list(names),
            "states": dict(states),
            "fallback": False,
            "failed_hart": None,
        }
    else:
        matched = match_requested_hart(req, names)
        switch_ok = False
        if matched:
            resp = ocd.send(f"targets {{{matched}}}")
            if not _is_ocd_target_error(resp):
                switch_ok = True

        if switch_ok:
            cur_st = (ocd.send("[target current] curstate") or "").strip().lower()
            if _is_ocd_target_error(cur_st):
                cur_st = ""
            if cur_st:
                states[matched] = cur_st
            with _TARGET_CACHE_LOCK:
                _KNOWN_TARGETS[:] = names
                _TARGET_STATES.clear()
                _TARGET_STATES.update(states)
                if _REQUESTED_TARGET_HART == req:
                    _PINNED_TARGET_NAME = matched
                _RESOLVED_TARGET_HART = matched
            evt = {
                "ok": True,
                "event": "synced",
                "mode": "pinned",
                "requested_hart": req,
                "active_hart": matched,
                "state": cur_st or states.get(matched, "unknown"),
                "targets": list(names),
                "states": dict(states),
                "fallback": False,
                "failed_hart": None,
            }
        else:
            # Graceful fallback: requested hart/index is not present on target
            failed_req = req
            active = (ocd.send("target current") or "").strip()
            if _is_ocd_target_error(active) or not active:
                active = cur_name or (names[0] if names else "")
            cur_st = (ocd.send("[target current] curstate") or "").strip().lower()
            if _is_ocd_target_error(cur_st):
                cur_st = ""
            if active and cur_st:
                states[active] = cur_st
            with _TARGET_CACHE_LOCK:
                _KNOWN_TARGETS[:] = names
                _TARGET_STATES.clear()
                _TARGET_STATES.update(states)
                if _REQUESTED_TARGET_HART == failed_req:
                    _REQUESTED_TARGET_HART = "auto"
                    _PINNED_TARGET_NAME = None
                _RESOLVED_TARGET_HART = active
            evt = {
                "ok": True,
                "event": "fallback",
                "mode": "auto",
                "requested_hart": "auto",
                "active_hart": active,
                "state": cur_st or states.get(active, "unknown"),
                "targets": list(names),
                "states": dict(states),
                "fallback": True,
                "failed_hart": failed_req,
            }

    cb = _HART_EVENT_CB
    if emit_event and cb is not None:
        try:
            cb(evt)
        except Exception:
            pass
    return evt


def probe_openocd_targets(ocd=None, host="127.0.0.1", port=6666, emit_event: bool = True) -> dict:
    """Explicitly probes OpenOCD target list, applies/verifies active hart, and returns status dict."""
    try:
        if ocd is not None:
            return _sync_target_hart_on_session(ocd, force_probe=True, emit_event=emit_event)
        with OpenOCDSession(
            host=host,
            port=port,
            timeout=5.0,
            connect_timeout=1.5,
            apply_hart=False,
        ) as sess:
            return _sync_target_hart_on_session(sess, force_probe=True, emit_event=emit_event)
    except Exception as e:
        return {"ok": False, "error": str(e), "targets": list(_KNOWN_TARGETS)}


class OpenOCDSession:
    """Context manager for atomic OpenOCD TCL socket transactions (port 6666)."""

    def __init__(
        self,
        host="127.0.0.1",
        port=6666,
        timeout=5.0,
        connect_timeout=1.5,
        ignore_detach=False,
        apply_hart=True,
    ):
        self.host = host
        self.port = port
        self.timeout = timeout
        self.connect_timeout = connect_timeout
        self.ignore_detach = ignore_detach
        self.apply_hart = apply_hart
        self.sock = None

    def __enter__(self):
        if _SESSION_DETACHED and not self.ignore_detach:
            raise RuntimeError("OpenOCD session is detached. Click 'Resume Session' first.")
        self.sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        try:
            self.sock.settimeout(self.connect_timeout)
            self.sock.connect((self.host, self.port))
            self.sock.settimeout(self.timeout)
            if self.apply_hart:
                _sync_target_hart_on_session(self, force_probe=False, emit_event=True)
        except Exception as exc:
            if debug_logger.enabled and debug_logger.verbose_tcl:
                debug_logger.log_event(
                    "TCL-CONN",
                    f"Connect {self.host}:{self.port} failed: {exc!r}",
                    level="DEBUG",
                    record_when_off=False,
                )
            self.__exit__(None, None, None)
            raise
        return self

    def __exit__(self, exc_type, exc_val, exc_tb):
        if self.sock:
            try:
                self.sock.close()
            except Exception:
                pass
            self.sock = None

    def send(self, command: str) -> str:
        """Sends a TCL command terminated with 0x1A and returns the response string."""
        if command.strip() == "[[target current] curstate]":
            command = "[target current] curstate"

        t0 = time.perf_counter()
        cmd_low = command.strip().lower()
        try:
            self.sock.sendall(command.encode("utf-8") + b"\x1a")
            chunks = []
            got_terminator = False
            while True:
                chunk = self.sock.recv(4096)
                if not chunk:
                    break
                chunks.append(chunk)
                if b"\x1a" in chunk:
                    got_terminator = True
                    break
            if not got_terminator and cmd_low not in ("shutdown", "exit"):
                raise ConnectionError("OpenOCD closed TCL socket unexpectedly before command completed.")
            resp = b"".join(chunks)
        except Exception as exc:
            dt_ms = (time.perf_counter() - t0) * 1000.0
            debug_logger.log_tcl_transaction(
                command, resp=None, elapsed_ms=dt_ms, error=exc, host=self.host, port=self.port
            )
            raise

        decoded = resp.decode("utf-8", errors="ignore").strip("\x1a\r\n")
        dt_ms = (time.perf_counter() - t0) * 1000.0
        debug_logger.log_tcl_transaction(
            command, resp=decoded, elapsed_ms=dt_ms, host=self.host, port=self.port
        )
        return decoded

def parse_jtag_speed_khz(speed_spec) -> tuple:
    """
    Parses an optional pre-start JTAG clock override in kHz.
    Returns (khz_int_or_None, error_or_None).
    """
    if speed_spec is None:
        return None, None
    raw = str(speed_spec).strip()
    if not raw or raw.lower() in ("default", "default (.cfg)", "auto", ".cfg", "cfg"):
        return None, None
    m = re.fullmatch(r"(\d+)\s*(?:khz)?", raw, re.IGNORECASE)
    if not m:
        return None, (
            f"Invalid JTAG speed '{raw}'. Enter an integer in kHz (e.g. 2000) "
            "or select 'Default (.cfg)'."
        )
    khz = int(m.group(1))
    if not (1 <= khz <= 100000):
        return None, f"JTAG speed {khz} kHz is out of range (1..100000 kHz)."
    return khz, None


def parse_extra_ocd_args(extra_cmds: str) -> tuple:
    """
    Parses Extra OpenOCD input into a CLI argument list placed BEFORE '-f <cfg>'.
    Accepts either:
      1. Raw Tcl command(s):   set DEVICE MPFS  -> ['-c', 'set DEVICE MPFS']
      2. CLI flags (SoftConsole style): --command "set DEVICE MPFS" -s C:/scripts
    Returns (arg_list, error_or_None).
    """
    raw = " ".join((extra_cmds or "").strip().splitlines()).strip()
    if not raw:
        return [], None

    # Mode 1: Raw Tcl snippet (does not start with a '-' CLI option)
    if not raw.startswith("-"):
        if len(raw) >= 2 and raw[0] == raw[-1] and raw[0] in ('"', "'"):
            raw = raw[1:-1].strip()
        return (["-c", raw] if raw else []), None

    # Mode 2: Explicit OpenOCD CLI flags (-c / --command / -s / --search / -f / --file / -d)
    try:
        tokens = shlex.split(raw, posix=False)
    except ValueError as exc:
        return None, f"Quote error in Extra OCD Cmds: {exc}"

    out = []
    for tok in tokens:
        if tok.startswith("-") and "=" in tok:
            flag, val = tok.split("=", 1)
            if val and val[0] in ('"', "'"):
                if len(val) < 2 or val[-1] != val[0]:
                    return None, f"Unclosed quote in Extra OCD Cmds near '{tok}'."
                val = val[1:-1]
            out.extend([flag, val])
            continue

        if tok[0] in ('"', "'"):
            if len(tok) < 2 or tok[-1] != tok[0]:
                return None, f"Unclosed quote in Extra OCD Cmds near '{tok}'."
            tok = tok[1:-1]
        out.append(tok)

    if out and out[-1] in ("-c", "--command", "-f", "--file", "-s", "--search"):
        return None, f"Trailing OpenOCD flag '{out[-1]}' in Extra OCD Cmds is missing its value."

    return out, None


def build_openocd_command(
    exe_path: str,
    cfg_path: str = "",
    extra_cmds: str = "",
    jtag_speed_khz=None,
) -> tuple:
    """
    Builds the OpenOCD argv list and working directory:
      openocd [-s <dirs>...] [extra pre-cfg args] [-f <cfg_file>] [-c "adapter speed <khz>"]
    Returns (cmd_list, work_dir, error_or_None, notes_list).
    """
    exe = (exe_path or "").strip().strip('"').strip("'")
    cfg = (cfg_path or "").strip().strip('"').strip("'")
    notes = []

    if not exe:
        return None, None, "Must select the OpenOCD executable path.", notes

    if "/" in exe or "\\" in exe:
        exe = os.path.normpath(exe)

    extra_args, extra_err = parse_extra_ocd_args(extra_cmds)
    if extra_err:
        return None, None, extra_err, notes

    khz, spd_err = parse_jtag_speed_khz(jtag_speed_khz)
    if spd_err:
        return None, None, spd_err, notes

    extra_files = [
        extra_args[i + 1]
        for i in range(len(extra_args) - 1)
        if extra_args[i] in ("-f", "--file")
    ]
    if not cfg and not extra_files:
        return (
            None,
            None,
            "Must select an OpenOCD .cfg file (or specify --file in Extra Cmds).",
            notes,
        )

    search_dirs = []
    cfg_file = ""
    if cfg:
        cfg_abs = os.path.normpath(os.path.abspath(cfg))
        cfg_dir = os.path.dirname(cfg_abs)
        cfg_file = os.path.basename(cfg_abs)
        work_dir = cfg_dir
        if cfg_dir:
            search_dirs.append(cfg_dir)
            # If user picked scripts/board/*.cfg, include parent scripts/ root for portable installs
            if os.path.basename(cfg_dir).lower() in ("board", "target", "interface"):
                parent_scripts = os.path.dirname(cfg_dir)
                if parent_scripts and os.path.isdir(parent_scripts) and parent_scripts not in search_dirs:
                    search_dirs.append(parent_scripts)
    else:
        exe_dir = os.path.dirname(os.path.abspath(exe))
        candidates = [
            os.path.abspath(os.path.join(exe_dir, "..", "share", "openocd", "scripts")),
            os.path.abspath(os.path.join(exe_dir, "scripts")),
            exe_dir,
        ]
        work_dir = next((d for d in candidates if d and os.path.isdir(d)), os.getcwd())
        if os.path.isdir(work_dir):
            search_dirs.append(work_dir)

    # Deduplicate --file / -f in Extra Cmds if it matches the file already chosen in CFG
    filtered_extra = []
    i = 0
    while i < len(extra_args):
        if (
            cfg_file
            and extra_args[i] in ("-f", "--file")
            and (i + 1) < len(extra_args)
            and os.path.basename(extra_args[i + 1].replace("\\", "/")).lower() == cfg_file.lower()
        ):
            notes.append(f"Deduplicated '{extra_args[i]} {extra_args[i + 1]}' (already selected in CFG).")
            i += 2
            continue
        if extra_args[i] in ("-s", "--search") and (i + 1) < len(extra_args):
            filtered_extra.extend([extra_args[i], os.path.normpath(extra_args[i + 1])])
            i += 2
            continue
        filtered_extra.append(extra_args[i])
        i += 1

    cmd = [exe]
    for s_dir in search_dirs:
        cmd.extend(["-s", s_dir])
    cmd.extend(filtered_extra)
    if cfg_file:
        cmd.extend(["-f", cfg_file])
    if khz is not None:
        cmd.extend(["-c", f"adapter_khz {khz}"])

    return cmd, work_dir, None, notes


def start_openocd_console(
    exe_path: str,
    cfg_path: str,
    extra_cmds: str = "",
    jtag_speed_khz=None,
    show_console: bool = True,
):
    """Spawns openocd.exe directly (no cmd.exe/PowerShell) and streams output to logger + ANSI console."""
    cmd_list, work_dir, err, notes = build_openocd_command(
        exe_path=exe_path,
        cfg_path=cfg_path,
        extra_cmds=extra_cmds,
        jtag_speed_khz=jtag_speed_khz,
    )
    if err:
        debug_logger.log_event("PROC", f"OpenOCD command build error: {err}", level="ERROR")
        raise ValueError(err)

    debug_logger.log_process_launch(
        cmd_list,
        work_dir,
        extra_meta={"extra_cmds": extra_cmds, "jtag_speed_khz": jtag_speed_khz, "notes": notes},
    )

    no_win_flag = getattr(subprocess, "CREATE_NO_WINDOW", 0x08000000) if os.name == "nt" else 0
    try:
        proc = subprocess.Popen(
            cmd_list,
            cwd=work_dir,
            stdin=subprocess.DEVNULL,
            stdout=subprocess.PIPE,
            stderr=subprocess.STDOUT,
            text=True,
            encoding="utf-8",
            errors="replace",
            bufsize=1,
            creationflags=no_win_flag,
        )
    except Exception as exc:
        debug_logger.log_exception("PROC", f"Failed to spawn openocd.exe ({cmd_list[0]!r})", exc)
        raise

    proc._ocd_last_errors = deque(maxlen=6)
    viewer = spawn_console_viewer_window() if (show_console and os.name == "nt") else None
    proc._console_viewer = viewer

    if viewer is not None and viewer.stdin is not None:
        try:
            viewer.stdin.write(f"[Backend] {os.path.abspath(__file__)}\n")
            viewer.stdin.write(f"[CWD]     {work_dir}\n")
            viewer.stdin.write(f"[Launch]  {subprocess.list2cmdline(cmd_list)}\n")
            viewer.stdin.flush()
        except OSError:
            pass

    def _pump_openocd_stream():
        viewer_pipe = viewer.stdin if viewer is not None else None
        try:
            if proc.stdout is not None:
                for raw_line in proc.stdout:
                    line = raw_line.rstrip("\r\n")
                    debug_logger.log_openocd_output(line)
                    if "error" in line.lower() and not line.lower().startswith("error: jtag tap:"):
                        proc._ocd_last_errors.append(line.strip())
                    if viewer_pipe is not None:
                        try:
                            viewer_pipe.write(line + "\n")
                            viewer_pipe.flush()
                        except OSError:
                            viewer_pipe = None
        except Exception as exc:
            debug_logger.log_exception("PROC", "OpenOCD output reader error", exc)
        finally:
            rc = proc.poll()
            if rc is None:
                try:
                    rc = proc.wait(timeout=0.5)
                except Exception:
                    rc = None
            debug_logger.log_event(
                "PROC",
                f"openocd.exe (PID={proc.pid}) exited with return code {rc}",
                level="ERROR" if rc not in (0, None) else "INFO",
            )
            if viewer_pipe is not None:
                try:
                    viewer_pipe.write(f"[Exit] openocd.exe terminated (exit code {rc})\n")
                    viewer_pipe.close()
                except OSError:
                    pass

    threading.Thread(target=_pump_openocd_stream, daemon=True).start()
    return proc


def stop_openocd_console(proc):
    """Cleanly terminates OpenOCD and any auxiliary console viewer window."""
    if not proc:
        return
    viewer = getattr(proc, "_console_viewer", None)
    debug_logger.log_event("PROC", f"Stopping OpenOCD (PID={proc.pid})")
    if os.name == "nt":
        for p in (proc, viewer):
            if p is not None and p.poll() is None:
                if getattr(p, "_console_viewer", None) is not None or p is viewer:
                    try:
                        subprocess.run(
                            ["taskkill", "/F", "/T", "/PID", str(p.pid)],
                            stdout=subprocess.DEVNULL,
                            stderr=subprocess.DEVNULL,
                            timeout=2.0,
                        )
                    except Exception:
                        pass
                if p.poll() is None:
                    try:
                        p.terminate()
                        p.wait(timeout=1.0)
                    except Exception:
                        pass
                if p.poll() is None:
                    try:
                        p.kill()
                        p.wait(timeout=1.0)
                    except Exception:
                        pass
    else:
        try:
            proc.terminate()
            proc.wait(timeout=2.0)
        except Exception:
            try:
                proc.kill()
                proc.wait(timeout=1.0)
            except Exception:
                pass
    for stream in (getattr(proc, "stdout", None), getattr(viewer, "stdin", None) if viewer is not None else None):
        if stream is not None:
            try:
                stream.close()
            except Exception:
                pass


def wait_for_openocd_ready(proc=None, timeout=12.0, host="127.0.0.1", port=6666):
    """Polls OpenOCD TCL port until JTAG target examination finishes and curstate is reported."""
    deadline = time.monotonic() + timeout
    last_err = f"Timed out waiting for OpenOCD TCL port {port}"
    valid_states = ("halted", "running", "reset", "debug-running")

    while time.monotonic() < deadline:
        if proc is not None and proc.poll() is not None:
            time.sleep(0.05)  # Let reader thread drain final stderr lines
            errs = list(getattr(proc, "_ocd_last_errors", ()))
            detail = f" — {errs[-1]}" if errs else " (check console / USB JTAG driver)."
            msg = f"OpenOCD exited prematurely (code {proc.returncode}){detail}"
            debug_logger.log_event("PROC", msg, level="ERROR")
            return False, msg
        try:
            with OpenOCDSession(
                host=host, port=port, timeout=1.5, connect_timeout=0.25, ignore_detach=True, apply_hart=False
            ) as ocd:
                state = ocd.send("[target current] curstate").strip().lower()
                if any(s in state for s in valid_states):
                    debug_logger.log_event("PROC", f"OpenOCD ready on {host}:{port} (initial state: {state!r})")
                    return True, state
                if state:
                    last_err = f"Unexpected target state: {state}"
        except Exception as e:
            last_err = str(e)
        time.sleep(0.25)

    errs = list(getattr(proc, "_ocd_last_errors", ())) if proc is not None else []
    if errs:
        last_err = f"{last_err} | OpenOCD reported: {errs[-1]}"
    debug_logger.log_event("PROC", f"OpenOCD readiness failed: {last_err}", level="ERROR")
    return False, last_err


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
    time.sleep(0.2)
    stop_openocd_console(proc)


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
        "__", "_impure", "_global_impure", "_ctype_",
    )
    ignored_exact = {
        "_start", "_end", "_edata", "_fbss", "_ebss", "_sbss", "_sdata",
        "_sidata", "_etext", "_stext", "_srodata", "_erodata", "_sinit",
        "_einit", "_heap", "_stack", "_estack", "_sstack", "_gp",
        "gp", "end", "edata", "etext",
    }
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

            if not line[0].isspace():
                m_top = re.match(r"^(\.[a-zA-Z0-9_.*]+|COMMON)\b", stripped)
                if m_top:
                    top_section = m_top.group(1)
                    sub_section = top_section
                    pending_sub_sym = None
                    pending_sub_kind = None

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
                    if addr_int > 0 and size_int > 0 and sub_sym and sub_sym not in ignored_exact and not sub_sym.startswith(ignored_prefixes):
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

            if pending_sub_sym:
                m_wrap = re.match(r"^\s+(0x[0-9a-fA-F]+)\s+(0x[0-9a-fA-F]+)\s+\S+", line)
                if m_wrap:
                    addr_int = int(m_wrap.group(1), 16)
                    size_int = int(m_wrap.group(2), 16)
                    if addr_int > 0 and size_int > 0 and pending_sub_sym not in ignored_exact and not pending_sub_sym.startswith(ignored_prefixes):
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

            m_sym = re.match(r"^\s+(0x[0-9a-fA-F]+)\s+([a-zA-Z_]\w*)$", line)
            if m_sym:
                addr_str, sym_name = m_sym.group(1), m_sym.group(2)
                if sym_name in ignored_exact or sym_name.startswith(ignored_prefixes):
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

    if not var_symbols and not func_symbols:
        var_symbols.update(symbol_table)
        func_symbols.update(symbol_table)

    return symbol_table, var_symbols, func_symbols


def parse_lst_file_detailed(filepath: str):
    """
    Parses a GNU objdump -S disassembly .lst file and extracts:
      - lst_table:    {"file.c:line": "0x80001234"}
      - addr_to_line: {0x80001234: "file.c:line"}
      - lst_meta:     rich lookup tables (assembly text, C source snippets, function names, sorted addrs)
    """
    global _LAST_LST_META

    lst_table = {}
    addr_to_line = {}
    addr_to_asm = {}
    addr_to_func = {}
    func_entries = {}
    line_to_src = {}
    inst_addrs = set()

    current_line_key = None
    current_func = None
    pending_src_lines = []

    with open(filepath, "r", errors="ignore") as f:
        for raw_line in f:
            line = raw_line.rstrip("\r\n")
            stripped = line.strip()
            if not stripped:
                continue

            if stripped.startswith("Disassembly of section"):
                current_line_key = None
                current_func = None
                pending_src_lines.clear()
                continue

            m_fn = re.match(r"^([0-9a-fA-F]{1,16})\s+<([^>]+)>:$", stripped)
            if m_fn:
                fn_addr = int(m_fn.group(1), 16)
                current_func = m_fn.group(2)
                func_entries[current_func] = fn_addr
                current_line_key = None
                pending_src_lines.clear()
                continue

            m_src = re.match(r"^(.+?\.[cChHsS](?:pp)?):(\d+)\b", stripped)
            if m_src:
                base_file = os.path.basename(m_src.group(1).replace("\\", "/"))
                line_num = m_src.group(2)
                current_line_key = f"{base_file}:{line_num}"
                pending_src_lines.clear()
                continue

            m_inst = re.match(
                r"^\s*([0-9a-fA-F]{1,16}):\s+([0-9a-fA-F]{4,8})(?:\s+(.*))?$",
                line,
            )
            if m_inst:
                addr_int = int(m_inst.group(1), 16)
                inst_addrs.add(addr_int)

                asm_raw = (m_inst.group(3) or "").strip()
                if asm_raw:
                    # Strip trailing objdump inline hex comments if overly verbose, normalize whitespace
                    asm_clean = re.sub(r"\s+", " ", asm_raw)
                    addr_to_asm[addr_int] = asm_clean

                if current_func:
                    addr_to_func[addr_int] = current_func

                if current_line_key:
                    if current_line_key not in lst_table:
                        lst_table[current_line_key] = f"0x{addr_int:08X}"
                    addr_to_line[addr_int] = current_line_key
                    if pending_src_lines and current_line_key not in line_to_src:
                        meaningful = [s for s in pending_src_lines if s not in ("{", "}")]
                        chosen = meaningful[-1] if meaningful else pending_src_lines[-1]
                        line_to_src[current_line_key] = re.sub(r"\s+", " ", chosen)
                continue

            if current_line_key and stripped != "..." and not stripped.startswith("file format "):
                pending_src_lines.append(stripped)

    sorted_addrs = sorted(inst_addrs)
    lst_meta = {
        "addr_to_line": addr_to_line,
        "addr_to_asm": addr_to_asm,
        "addr_to_func": addr_to_func,
        "func_entries": func_entries,
        "line_to_src": line_to_src,
        "sorted_addrs": sorted_addrs,
    }
    _LAST_LST_META = lst_meta
    return lst_table, addr_to_line, lst_meta


def resolve_c_address_plan(
    expr: str,
    symbol_table: dict,
    var_symbols: dict = None,
    func_symbols: dict = None,
    elem_bytes: int = 4,
    lst_table: dict = None,
):
    """Compiles C scalar, array, struct.field, *ptr, and ptr->field expressions."""
    return plan_c_expression(
        expr,
        symbol_table=symbol_table,
        var_symbols=var_symbols,
        func_symbols=func_symbols,
        elem_bytes=elem_bytes,
        lst_table=lst_table,
        elf_info=_LAST_ELF_INFO,
    )


def resolve_array_or_symbol(
    expr: str,
    symbol_table: dict,
    var_symbols: dict = None,
    func_symbols: dict = None,
    elem_bytes: int = 4,
    lst_table: dict = None,
):
    """Resolves static expressions (globals, arrays, struct.field) to '0xXXXXXXXX'."""
    plan, err = resolve_c_address_plan(
        expr,
        symbol_table=symbol_table,
        var_symbols=var_symbols,
        func_symbols=func_symbols,
        elem_bytes=elem_bytes,
        lst_table=lst_table,
    )
    if not plan:
        return None, err
    if not plan["is_static"]:
        return None, (
            f"Tip: Pointer expression '{expr.strip()}' requires live RAM dereferencing "
            "(supported in Read Var, Read All, and Align Plots)."
        )
    return plan["static_addr"], None


# =========================================================================
# SUBMODULE RE-EXPORTS (100% BACKWARD COMPATIBILITY)
# =========================================================================
from core.riscv_stepping import (
    _classify_lst_asm_line,
    _current_xlen_bits,
    _run_call_to_return_bp,
    _single_step_past_pc,
    decode_riscv_insn_details,
    fetch_riscv_insn_at_pc,
    get_active_ocd_bp_addrs,
    inspect_halted_execution_context,
    perform_riscv_step,
    read_riscv_pc,
    read_riscv_reg,
    resolve_enclosing_function,
)
from core.ocd_elf_loader import (
    DEFAULT_SOFTCONSOLE_GCC_BIN,
    MAX_FLAT_BIN_SPAN_BYTES,
    _OBJCOPY_CANDIDATE_NAMES,
    _find_objcopy_in_dir,
    _run_ocd_load_image_checked,
    clear_all_ocd_triggers,
    inspect_elf_binary_layout,
    load_elf_to_target,
    resolve_riscv_objcopy,
)
