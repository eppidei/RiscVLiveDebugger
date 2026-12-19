# ocd_backend.py
import bisect
import glob
import os
import re
import shlex
import shutil
import socket
import struct
import subprocess
import tempfile
import threading
import time
from collections import deque

from core.elf_dwarf import plan_c_expression, read_elf_insn_word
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
# RISC-V INSTRUCTION DECODING, EXECUTION CONTEXT PREVIEW & STEP ENGINE
# =========================================================================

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
    addr_sz = (_LAST_ELF_INFO or {}).get("addr_size")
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

    # 32-bit RV32I instruction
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
    if _LAST_ELF_INFO:
        ew, elen = read_elf_insn_word(_LAST_ELF_INFO, pc_int)
        if ew is not None:
            dec = decode_riscv_insn_details(ew, elen, pc_int)
            return ew, elen, dec["kind"]

    resp = ocd.send(f"mdh 0x{pc_int:08X} 2")
    halfwords = [w & 0xFFFF for w in parse_ocd_dump_words(resp)]

    if not halfwords:
        return None, 4, "other"

    hw0 = halfwords[0] & 0xFFFF
    if (hw0 & 0x3) != 0x3:
        dec = decode_riscv_insn_details(hw0, 2, pc_int)
        return hw0, 2, dec["kind"]

    if len(halfwords) < 2:
        resp2 = ocd.send(f"mdh 0x{(pc_int + 2):08X} 1")
        w2 = parse_ocd_scalar_word(resp2)
        hw1 = (w2 & 0xFFFF) if w2 is not None else 0
    else:
        hw1 = halfwords[1] & 0xFFFF

    insn = hw0 | (hw1 << 16)
    dec = decode_riscv_insn_details(insn, 4, pc_int)
    return insn, 4, dec["kind"]


def resolve_enclosing_function(pc_int: int, func_symbols: dict = None, lst_meta: dict = None):
    """
    Finds (func_name, byte_offset) containing pc_int using .lst function labels and .map func_symbols.
    """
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
        lst_meta = _LAST_LST_META or {}
    if not addr_to_line and lst_meta.get("addr_to_line"):
        addr_to_line = lst_meta["addr_to_line"]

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
                elif _LAST_ELF_INFO:
                    ew, elen = read_elf_insn_word(_LAST_ELF_INFO, a)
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
    if not addr_to_line and _LAST_LST_META.get("addr_to_line"):
        addr_to_line = _LAST_LST_META["addr_to_line"]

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

# =========================================================================
# TRIGGER CLEANUP, ELF32/ELF64 LAYOUT INSPECTOR & OPTIONAL OBJCOPY LOADER
# =========================================================================

DEFAULT_SOFTCONSOLE_GCC_BIN = (
    r"C:\Microchip\SoftConsole-v2022.2-RISC-V-747\riscv-unknown-elf-gcc\bin"
)
MAX_FLAT_BIN_SPAN_BYTES = 32 * 1024 * 1024  # 32 MB guard against sparse multi-region padding

_OBJCOPY_CANDIDATE_NAMES = (
    "riscv64-unknown-elf-objcopy.exe",
    "riscv-unknown-elf-objcopy.exe",
    "riscv-none-elf-objcopy.exe",
    "riscv-none-embed-objcopy.exe",
    "riscv32-unknown-elf-objcopy.exe",
    "riscv64-unknown-elf-objcopy",
    "riscv-unknown-elf-objcopy",
    "riscv-none-elf-objcopy",
    "riscv-none-embed-objcopy",
    "riscv32-unknown-elf-objcopy",
)


def clear_all_ocd_triggers(ocd) -> tuple:
    """
    Clears all breakpoints ('rbp all') and any active watchpoints.
    OpenOCD's 'rwp' expects an address rather than 'all', so we query 'wp' first.
    Returns (bp_cleared_bool, wp_removed_count).
    """
    ocd.send("rbp all")
    wp_out = ocd.send("wp") or ""
    wp_addrs = []
    for m in re.finditer(r"address:\s*(0x[0-9a-fA-F]+)", wp_out, re.IGNORECASE):
        addr = m.group(1)
        if addr not in wp_addrs:
            wp_addrs.append(addr)
    for addr in wp_addrs:
        ocd.send(f"rwp {addr}")
    return True, len(wp_addrs)


def _find_objcopy_in_dir(dir_path: str) -> str:
    """Searches a directory (and common toolchain bin/ subfolders) for a RISC-V objcopy binary."""
    if not dir_path:
        return ""
    norm_d = os.path.normpath(dir_path)
    search_Subdirs = [
        norm_d,
        os.path.join(norm_d, "bin"),
        os.path.join(norm_d, "riscv-unknown-elf-gcc", "bin"),
        os.path.join(norm_d, "riscv64-unknown-elf-gcc", "bin"),
    ]
    for sub in search_Subdirs:
        if not os.path.isdir(sub):
            continue
        for name in _OBJCOPY_CANDIDATE_NAMES:
            cand = os.path.join(sub, name)
            if os.path.isfile(cand):
                return os.path.normpath(cand)
        pattern = "*objcopy*.exe" if os.name == "nt" else "*objcopy*"
        hits = sorted(glob.glob(os.path.join(sub, pattern)))
        for h in hits:
            if os.path.isfile(h):
                return os.path.normpath(h)
    return ""


def resolve_riscv_objcopy(user_path: str = "", ocd_exe_path: str = "") -> tuple:
    """
    Resolves a RISC-V GNU objcopy executable.
    Accepts an explicit file path OR toolchain 'bin' directory in user_path,
    falling back to SoftConsole sibling/default directories and system PATH.
    Returns (resolved_exe_or_None, source_label, error_or_None).
    """
    raw_user = (user_path or "").strip().strip('"').strip("'")
    if raw_user:
        expanded = os.path.normpath(os.path.expanduser(os.path.expandvars(raw_user)))
        if os.path.isfile(expanded):
            base_low = os.path.basename(expanded).lower()
            if "objcopy" not in base_low:
                return (
                    None,
                    "invalid_user_file",
                    f"Selected file '{expanded}' is not an objcopy executable (expected *objcopy.exe).",
                )
            return expanded, "custom file", None

        if os.path.isdir(expanded):
            found = _find_objcopy_in_dir(expanded)
            if found:
                return found, "custom directory", None
            return (
                None,
                "invalid_user_dir",
                f"No RISC-V *objcopy executable found inside '{expanded}'.",
            )

        return (
            None,
            "missing_user_path",
            f"Configured objcopy path does not exist: '{expanded}'.",
        )

    # 1. Derive sibling toolchain folder from selected OpenOCD executable (e.g. <SoftConsole>/openocd/bin/openocd.exe)
    raw_ocd = (ocd_exe_path or "").strip().strip('"').strip("'")
    if raw_ocd and ("/" in raw_ocd or "\\" in raw_ocd):
        ocd_abs = os.path.normpath(os.path.abspath(raw_ocd))
        cur = os.path.dirname(ocd_abs)
        for _ in range(4):
            if not cur:
                break
            found = _find_objcopy_in_dir(cur)
            if found:
                return found, "SoftConsole (via OpenOCD path)", None
            parent = os.path.dirname(cur)
            if parent == cur:
                break
            cur = parent

    # 2. Check standard Microchip SoftConsole installation paths
    found_def = _find_objcopy_in_dir(DEFAULT_SOFTCONSOLE_GCC_BIN)
    if found_def:
        return found_def, "SoftConsole default path", None

    if os.name == "nt":
        for drive in ("C:", "D:"):
            sc_dirs = sorted(
                glob.glob(os.path.join(drive + os.sep, "Microchip", "SoftConsole*")),
                reverse=True,
            )
            for sc_root in sc_dirs:
                found = _find_objcopy_in_dir(sc_root)
                if found:
                    return found, f"SoftConsole ({os.path.basename(sc_root)})", None

    # 3. Check system PATH
    for name in _OBJCOPY_CANDIDATE_NAMES:
        which_hit = shutil.which(name)
        if which_hit:
            return os.path.normpath(which_hit), "system PATH", None

    return (
        None,
        "not_found",
        (
            "Could not auto-detect RISC-V objcopy. Browse to 'riscv64-unknown-elf-objcopy.exe' "
            f"(typically in '{DEFAULT_SOFTCONSOLE_GCC_BIN}') in the ELF64 BIN row."
        ),
    )


def inspect_elf_binary_layout(filepath: str) -> dict:
    """
    Parses the ELF header and PT_LOAD program headers directly from disk to detect
    ELF32 vs ELF64, entry PC, lowest load LMA (base_lma for objcopy -O binary),
    flat binary span, padding gaps, and expected 16-bit halfword at entry.
    """
    if not filepath or not os.path.isfile(filepath):
        return {"ok": False, "error": f"ELF file not found: {filepath!r}"}

    try:
        with open(filepath, "rb") as f:
            ident = f.read(16)
            if len(ident) < 16 or ident[:4] != b"\x7fELF":
                return {"ok": False, "error": "File is not a valid ELF binary."}

            ei_class = ident[4]  # 1 = ELF32, 2 = ELF64
            ei_data = ident[5]   # 1 = little-endian, 2 = big-endian
            if ei_class not in (1, 2):
                return {"ok": False, "error": f"Unsupported ELF class ({ei_class})."}
            endian = "<" if ei_data == 1 else (">" if ei_data == 2 else None)
            if endian is None:
                return {"ok": False, "error": f"Unsupported ELF endianness ({ei_data})."}

            is_64 = (ei_class == 2)
            f.seek(0)
            if is_64:
                ehdr = f.read(64)
                if len(ehdr) < 64:
                    return {"ok": False, "error": "Truncated ELF64 header."}
                e_type, e_machine, _, e_entry, e_phoff, _, _, _, e_phentsize, e_phnum = struct.unpack(
                    endian + "HHIQQQIHHH", ehdr[16:58]
                )
            else:
                ehdr = f.read(52)
                if len(ehdr) < 52:
                    return {"ok": False, "error": "Truncated ELF32 header."}
                e_type, e_machine, _, e_entry, e_phoff, _, _, _, e_phentsize, e_phnum = struct.unpack(
                    endian + "HHIIIIIHHH", ehdr[16:46]
                )

            pt_loads = []
            non_empty_loads = []
            entry_hw0 = None

            if e_phoff > 0 and e_phnum > 0 and e_phentsize > 0:
                for idx in range(e_phnum):
                    f.seek(e_phoff + idx * e_phentsize)
                    raw_ph = f.read(e_phentsize)
                    if is_64:
                        if len(raw_ph) < 56:
                            break
                        p_type, p_flags, p_offset, p_vaddr, p_paddr, p_filesz, p_memsz, p_align = (
                            struct.unpack(endian + "IIQQQQQQ", raw_ph[:56])
                        )
                    else:
                        if len(raw_ph) < 32:
                            break
                        p_type, p_offset, p_vaddr, p_paddr, p_filesz, p_memsz, p_flags, p_align = (
                            struct.unpack(endian + "IIIIIIII", raw_ph[:32])
                        )

                    if p_type != 1:  # PT_LOAD
                        continue

                    seg = {
                        "index": idx,
                        "offset": p_offset,
                        "vaddr": p_vaddr,
                        "paddr": p_paddr,
                        "filesz": p_filesz,
                        "memsz": p_memsz,
                        "flags": p_flags,
                        "align": p_align,
                    }
                    pt_loads.append(seg)
                    if p_filesz > 0:
                        non_empty_loads.append(seg)
                        if entry_hw0 is None:
                            for base_a in (p_vaddr, p_paddr):
                                if base_a <= e_entry and (e_entry + 2) <= (base_a + p_filesz):
                                    saved = f.tell()
                                    f.seek(p_offset + (e_entry - base_a))
                                    hw_b = f.read(2)
                                    f.seek(saved)
                                    if len(hw_b) == 2:
                                        entry_hw0 = struct.unpack(endian + "H", hw_b)[0]
                                    break

            payload_bytes = sum(s["filesz"] for s in non_empty_loads)
            if non_empty_loads:
                base_lma = min(s["paddr"] for s in non_empty_loads)
                end_lma = max(s["paddr"] + s["filesz"] for s in non_empty_loads)
                flat_span_bytes = end_lma - base_lma
                gap_bytes = max(0, flat_span_bytes - payload_bytes)
            else:
                base_lma = e_entry
                end_lma = e_entry
                flat_span_bytes = 0
                gap_bytes = 0

            return {
                "ok": True,
                "is_64": is_64,
                "bits": 64 if is_64 else 32,
                "e_type": e_type,
                "e_machine": e_machine,
                "entry_pc": e_entry,
                "pt_loads": pt_loads,
                "non_empty_loads": non_empty_loads,
                "base_lma": base_lma,
                "end_lma": end_lma,
                "payload_bytes": payload_bytes,
                "flat_span_bytes": flat_span_bytes,
                "gap_bytes": gap_bytes,
                "entry_halfword": entry_hw0,
            }
    except Exception as exc:
        return {"ok": False, "error": f"Failed to inspect ELF header: {exc}"}


def _run_ocd_load_image_checked(ocd, load_cmd_inner: str) -> tuple:
    """
    Executes an OpenOCD load_image command inside JimTcl catch + capture so
    errors logged via LOG_ERROR/JIM_ERR are always returned over TCP port 6666.
    Returns (ok_bool, detail_message).
    """
    tcl_wrapped = (
        f'if {{[info commands capture] ne ""}} {{ '
        f'if {{[catch {{capture {{{load_cmd_inner}}}}} _ocd_m]}} '
        f'{{ set _ocd_r "OCD_LOAD_ERR:$_ocd_m" }} else {{ set _ocd_r "OCD_LOAD_OK:$_ocd_m" }} '
        f'}} else {{ '
        f'if {{[catch {{{load_cmd_inner}}} _ocd_m]}} '
        f'{{ set _ocd_r "OCD_LOAD_ERR:$_ocd_m" }} else {{ set _ocd_r "OCD_LOAD_OK:$_ocd_m" }} '
        f'}}'
    )
    raw = (ocd.send(tcl_wrapped) or "").strip()
    if raw.startswith("OCD_LOAD_ERR:"):
        detail = raw[len("OCD_LOAD_ERR:"):].strip() or "OpenOCD load_image returned an error."
        return False, detail
    if not raw.startswith("OCD_LOAD_OK:"):
        return False, raw or "OpenOCD load_image returned an empty/unterminated response."
    detail = raw[len("OCD_LOAD_OK:"):].strip()

    low = detail.lower()
    if any(
        err in low
        for err in (
            "error:",
            "invalid elf",
            "only 32bits",
            "failed",
            "timed out",
            "abort",
            "can't ",
            "unable to",
        )
    ):
        return False, detail
    return True, detail


def load_elf_to_target(
    elf_info: dict,
    load_mode: str = "soft_run",
    allow_elf64_bin: bool = False,
    objcopy_path: str = "",
    ocd_exe_path: str = "",
    progress_cb=None,
    launch_profile: dict = None,
) -> dict:
    """
    Downloads an ELF32 binary natively via OpenOCD 'load_image', or (when allow_elf64_bin=True)
    converts an ELF64 binary via RISC-V GNU objcopy into a flat .bin anchored at its lowest
    PT_LOAD LMA ('load_image <bin> <base_lma> bin'), verifies entry RAM, and starts execution.
    """
    def _emit(msg: str):
        debug_logger.log_event("ELF-LOAD", msg)
        if progress_cb is not None:
            try:
                progress_cb(msg)
            except Exception:
                pass

    if not elf_info or not elf_info.get("is_loadable"):
        return {
            "ok": False,
            "error": "Loaded .elf has no executable PT_LOAD segments (is it an unlinked .o file?).",
        }

    filepath = elf_info.get("filepath", "")
    if not filepath or not os.path.isfile(filepath):
        return {"ok": False, "error": f"ELF file not found on disk: {filepath!r}"}

    debug_logger.log_elf_load_plan(elf_info, load_mode)

    layout = inspect_elf_binary_layout(filepath)
    if not layout.get("ok"):
        return {"ok": False, "error": layout.get("error", "Invalid ELF binary header.")}

    is_64 = bool(layout.get("is_64"))
    non_empty_loads = layout.get("non_empty_loads") or []
    if not non_empty_loads:
        return {
            "ok": False,
            "error": "ELF contains no non-empty PT_LOAD segments (all segments have filesz == 0).",
        }

    entry_pc = int(elf_info.get("entry_pc", layout.get("entry_pc", 0)))
    base_lma = int(layout["base_lma"])
    end_lma = int(layout["end_lma"])
    payload_bytes = max(1, int(layout["payload_bytes"]))
    flat_span_bytes = max(1, int(layout["flat_span_bytes"]))
    gap_bytes = int(layout["gap_bytes"])
    exp_hw0 = elf_info.get("entry_halfword")
    if exp_hw0 is None:
        exp_hw0 = layout.get("entry_halfword")

    notes = []
    tmp_bin_path = None
    objcopy_exe = None

    # Pre-validate ELF64 -> flat .bin conversion before halting the target
    if is_64:
        if not allow_elf64_bin:
            return {
                "ok": False,
                "error": (
                    "64-bit ELF (ELF64) detected. SoftConsole's OpenOCD 'load_image' only accepts "
                    "32-bit ELF32 files directly — enable 'ELF64 (.bin)' in the OPENOCD bar to load via objcopy."
                ),
            }

        if flat_span_bytes > MAX_FLAT_BIN_SPAN_BYTES:
            seg_desc = ", ".join(
                f"seg#{s['index']} LMA=0x{s['paddr']:08X} ({s['filesz']}B)" for s in non_empty_loads[:4]
            )
            return {
                "ok": False,
                "error": (
                    f"ELF64 loadable segments span {flat_span_bytes / (1024 * 1024):.1f} MB "
                    f"(0x{base_lma:08X}..0x{end_lma:08X}: {seg_desc}), exceeding the 32 MB flat-binary safety limit. "
                    "Mark non-loadable/fabric sections as (NOLOAD) in your linker script."
                ),
            }

        objcopy_exe, obj_src, obj_err = resolve_riscv_objcopy(
            user_path=objcopy_path,
            ocd_exe_path=ocd_exe_path,
        )
        if not objcopy_exe:
            return {"ok": False, "error": obj_err}

        _emit(
            f"[ELF64 Load 1/4] Converting '{os.path.basename(filepath)}' -> flat .bin via "
            f"{os.path.basename(objcopy_exe)} ({obj_src}) | {len(non_empty_loads)} segment(s), "
            f"LMA 0x{base_lma:08X}..0x{end_lma:08X} "
            f"(payload {payload_bytes / 1024.0:.1f} KB, flat span {flat_span_bytes / 1024.0:.1f} KB)..."
        )

        fd, tmp_bin_path = tempfile.mkstemp(prefix="ocd_elf64_", suffix=".bin")
        os.close(fd)
        no_win = getattr(subprocess, "CREATE_NO_WINDOW", 0x08000000) if os.name == "nt" else 0
        try:
            proc_res = subprocess.run(
                [objcopy_exe, "-O", "binary", filepath, tmp_bin_path],
                capture_output=True,
                text=True,
                timeout=30.0,
                creationflags=no_win,
            )
        except Exception as exc:
            if tmp_bin_path and os.path.exists(tmp_bin_path):
                try:
                    os.remove(tmp_bin_path)
                except OSError:
                    pass
            return {"ok": False, "error": f"Failed to execute objcopy ({objcopy_exe}): {exc}"}

        if proc_res.returncode != 0:
            stderr_txt = (proc_res.stderr or proc_res.stdout or "").strip()
            if tmp_bin_path and os.path.exists(tmp_bin_path):
                try:
                    os.remove(tmp_bin_path)
                except OSError:
                    pass
            return {
                "ok": False,
                "error": f"objcopy failed (code {proc_res.returncode}): {stderr_txt or 'unknown error'}",
            }

        try:
            bin_size = os.path.getsize(tmp_bin_path)
        except OSError:
            bin_size = 0

        if bin_size <= 0:
            if tmp_bin_path and os.path.exists(tmp_bin_path):
                try:
                    os.remove(tmp_bin_path)
                except OSError:
                    pass
            return {
                "ok": False,
                "error": "objcopy produced an empty (0-byte) .bin image — check ELF loadable sections.",
            }

        if gap_bytes > 0:
            notes.append(
                f"Flat .bin includes {gap_bytes} B of inter-section alignment padding between "
                f"0x{base_lma:08X} and 0x{end_lma:08X}."
            )
        if abs(bin_size - flat_span_bytes) > 64:
            notes.append(
                f"objcopy output size ({bin_size} B) differs from PT_LOAD span ({flat_span_bytes} B); "
                "verify all non-loadable sections use (NOLOAD)."
            )
        transfer_bytes = bin_size
    else:
        transfer_bytes = max(1, int(elf_info.get("total_load_bytes", payload_bytes)))

    # Scale socket timeout generously for non-SBA Program Buffer JTAG speeds (~3 KB/s worst-case floor)
    dyn_timeout = max(15.0, min(180.0, 10.0 + (transfer_bytes / 3072.0)))

    try:
        with OpenOCDSession(timeout=dyn_timeout) as ocd:
            active_hart = (ocd.send("target current") or "").strip()
            if _is_ocd_target_error(active_hart) or not active_hart:
                active_hart = get_effective_target_hart() or "target"

            if is_64:
                _emit(
                    f"[ELF64 Load 2/4] Halting target hart '{active_hart}' and clearing active triggers..."
                )

            state = (ocd.send("[target current] curstate") or "").strip().lower()
            if "halted" not in state:
                ocd.send("halt; wait_halt")
            _, wp_cleared = clear_all_ocd_triggers(ocd)
            if wp_cleared > 0:
                notes.append(f"Cleared {wp_cleared} active hardware watchpoint(s) prior to load.")

            prof = launch_profile or {}
            use_launch_prof = (load_mode == "launch_profile")

            want_init_reset = (load_mode == "reset_run") or (
                use_launch_prof and bool(prof.get("do_first_reset", True))
            )
            init_rst_type = (
                (prof.get("first_reset_type") or "init").strip().lower()
                if use_launch_prof
                else "init"
            )
            if init_rst_type not in ("init", "halt", "run"):
                init_rst_type = "init"

            if want_init_reset:
                rst_cmd = "reset init" if init_rst_type == "init" else (
                    "reset halt" if init_rst_type == "halt" else "reset run; halt; wait_halt 1000"
                )
                rst_out = ocd.send(rst_cmd) or ""
                state = (ocd.send("[target current] curstate") or "").strip().lower()
                if "halted" not in state:
                    ocd.send("reset halt")
                    state = (ocd.send("[target current] curstate") or "").strip().lower()
                if "halted" not in state:
                    ocd.send("halt; wait_halt")
                    state = (ocd.send("[target current] curstate") or "").strip().lower()
                    notes.append(
                        f"'{rst_cmd}' did not halt core (ndmreset/TRST unwired?); fell back to Debug Module halt."
                    )
                elif "error" in rst_out.lower():
                    notes.append(f"Initial reset note: {rst_out.strip()}")
            else:
                state = (ocd.send("[target current] curstate") or "").strip().lower()

            if use_launch_prof and prof.get("other_init_tcl"):
                ocd.send(prof["other_init_tcl"])
                notes.append(f"Ran launch init Tcl: {prof['other_init_tcl']}")

            if "halted" not in state:
                return {
                    "ok": False,
                    "error": f"Target '{active_hart}' could not be halted prior to download (state: {state!r}).",
                }

            # Download image to target RAM
            t0 = time.perf_counter()
            if is_64:
                tcl_bin_path = os.path.abspath(tmp_bin_path).replace("\\", "/")
                _emit(
                    f"[ELF64 Load 3/4] Writing {transfer_bytes / 1024.0:.1f} KB flat .bin to RAM "
                    f"@ base LMA 0x{base_lma:08X} (hart: '{active_hart}')..."
                )
                ok_ld, load_out = _run_ocd_load_image_checked(
                    ocd, f"load_image {{{tcl_bin_path}}} 0x{base_lma:08X} bin"
                )
            else:
                tcl_elf_path = os.path.abspath(filepath).replace("\\", "/")
                ok_ld, load_out = _run_ocd_load_image_checked(
                    ocd, f"load_image {{{tcl_elf_path}}}"
                )
            elapsed_s = time.perf_counter() - t0

            if not ok_ld:
                return {"ok": False, "error": f"OpenOCD load_image failed: {load_out}"}

            if load_out:
                first_line = " | ".join(
                    ln.strip() for ln in load_out.splitlines() if ln.strip()
                )
                if first_line:
                    notes.append(f"OpenOCD: {first_line}")

            # Fast 2-byte readback check at entry_pc to catch uninitialized/unclocked RAM or bus faults
            verified_hw = None
            if exp_hw0 is not None and entry_pc >= 0:
                chk_resp = ocd.send(f"mdh 0x{entry_pc:08X} 1") or ""
                got_word = parse_ocd_scalar_word(chk_resp)
                if got_word is None:
                    return {
                        "ok": False,
                        "error": (
                            f"RAM readback failed at entry 0x{entry_pc:08X} "
                            f"(OpenOCD response: {chk_resp.strip()!r})."
                        ),
                    }
                got_hw0 = got_word & 0xFFFF
                if got_hw0 != (exp_hw0 & 0xFFFF):
                    return {
                        "ok": False,
                        "error": (
                            f"RAM verify mismatch at entry 0x{entry_pc:08X} "
                            f"(expected 0x{exp_hw0:04X}, read 0x{got_hw0:04X}). "
                            "Check that target RAM/LIM/DDR is clocked and writable."
                        ),
                    }
                verified_hw = got_hw0

            from core.softconsole_launch import resolve_pc_target_address, set_pc_across_openocd_targets

            if use_launch_prof and prof.get("do_second_reset"):
                sec_t = (prof.get("second_reset_type") or "init").strip().lower()
                if sec_t not in ("init", "halt", "run"):
                    sec_t = "init"
                ocd.send(f"reset {sec_t}")
                st_sec = (ocd.send("[target current] curstate") or "").strip().lower()
                if "halted" not in st_sec:
                    ocd.send("halt; wait_halt 1000")
                notes.append(f"Executed pre-run 'reset {sec_t}'.")

            if use_launch_prof and prof.get("other_run_tcl"):
                ocd.send(prof["other_run_tcl"])
                notes.append(f"Ran post-load Tcl: {prof['other_run_tcl']}")

            target_pc = entry_pc
            if use_launch_prof:
                if prof.get("set_pc_register") and prof.get("pc_register_hex"):
                    ov_pc, _, _ = resolve_pc_target_address(
                        prof["pc_register_hex"], elf_info=elf_info, func_symbols=elf_info.get("func_symbols")
                    )
                    if ov_pc is not None:
                        target_pc = ov_pc
                elif prof.get("pc_mode") in ("all_harts_start", "active_hart_start") and prof.get("pc_symbol"):
                    sym_pc, _, _ = resolve_pc_target_address(
                        prof["pc_symbol"], elf_info=elf_info, func_symbols=elf_info.get("func_symbols")
                    )
                    if sym_pc is not None:
                        target_pc = sym_pc

            pc_all_harts = bool(prof.get("pc_mode") == "all_harts_start")
            restore_hart = active_hart
            if pc_all_harts and get_requested_target_hart() == "auto" and "u54_" in active_hart.lower():
                raw_names = (ocd.send("target names") or "").strip()
                for t in raw_names.split():
                    if "e51" in t.lower() or "hart0" in t.lower():
                        restore_hart = t
                        break

            if not use_launch_prof or prof.get("pc_mode") != "none" or prof.get("set_pc_register"):
                updated_harts, active_hart = set_pc_across_openocd_targets(
                    ocd, target_pc, all_harts=pc_all_harts, preferred_restore_hart=restore_hart
                )
            else:
                updated_harts = [active_hart]

            if is_64:
                ver_txt = f"verified 0x{verified_hw:04X}, " if verified_hw is not None else ""
                hart_scope = f"{len(updated_harts)} harts" if len(updated_harts) > 1 else f"'{active_hart}'"
                _emit(
                    f"[ELF64 Load 4/4] Entry @ 0x{target_pc:08X} ({ver_txt}PC updated on {hart_scope})."
                )

            base_result = {
                "ok": True,
                "mode": load_mode,
                "is_elf64": is_64,
                "load_method": "elf64_objcopy_bin" if is_64 else "elf32_native",
                "objcopy_exe": objcopy_exe or "",
                "active_hart": active_hart,
                "updated_harts": updated_harts,
                "base_lma": base_lma,
                "entry_pc": target_pc,
                "total_bytes": transfer_bytes,
                "elapsed_s": elapsed_s,
                "load_output": load_out.strip(),
                "notes": notes,
            }

            # Mode A / B: Start running immediately from _start
            if load_mode in ("soft_run", "reset_run"):
                ocd.send("resume")
                base_result["halted"] = False
                return base_result

            # Mode C (`break_main`) OR Mode D (`launch_profile`)
            func_syms = elf_info.get("func_symbols") or {}
            if use_launch_prof:
                want_bp = bool(prof.get("set_stop_at")) and bool((prof.get("stop_at") or "").strip())
                stop_sym = (prof.get("stop_at") or "").strip() if want_bp else ""
                do_continue = bool(prof.get("do_continue", True))
            else:
                want_bp = True
                stop_sym = "main" if ("main" in func_syms or "e51" not in func_syms) else "e51"
                do_continue = True

            stop_addr_int = None
            if want_bp and stop_sym:
                stop_addr_int, _, _ = resolve_pc_target_address(
                    stop_sym, elf_info=elf_info, func_symbols=func_syms
                )

            if want_bp and stop_addr_int is not None:
                bp_resp = (ocd.send(f"bp 0x{stop_addr_int:08X} 2 hw") or "").lower()
                if any(err in bp_resp for err in ("error", "can't add", "failed", "resource")):
                    notes.append(f"Could not allocate hardware trigger for '{stop_sym}'; left halted at entry.")
                    base_result.update(
                        {
                            "halted": True,
                            "halt_sym": "_start",
                            "halt_addr": f"0x{target_pc:08X}",
                            "bp_armed": False,
                        }
                    )
                    return base_result

                if not do_continue:
                    notes.append(
                        f"Continue=OFF: Left halted at entry 0x{target_pc:08X} with hw breakpoint armed at '{stop_sym}' (0x{stop_addr_int:08X})."
                    )
                    base_result.update(
                        {
                            "halted": True,
                            "halt_sym": stop_sym,
                            "halt_addr": f"0x{stop_addr_int:08X}",
                            "bp_armed": True,
                        }
                    )
                    return base_result

                if stop_addr_int == target_pc:
                    base_result.update(
                        {
                            "halted": True,
                            "halt_sym": stop_sym,
                            "halt_addr": f"0x{stop_addr_int:08X}",
                            "bp_armed": True,
                        }
                    )
                    return base_result

                ocd.send("resume")
                deadline = time.monotonic() + 2.5
                hit_stop = False
                while time.monotonic() < deadline:
                    st = (ocd.send("[target current] curstate") or "").strip().lower()
                    if "halted" in st:
                        hit_stop = True
                        break
                    time.sleep(0.025)

                if not hit_stop:
                    ocd.send("halt; wait_halt")
                    cur_pc = read_riscv_pc(ocd)
                    notes.append(
                        f"Startup on '{active_hart}' did not reach {stop_sym}() within 2.5s "
                        f"(paused at 0x{cur_pc:08X}; bp @ {stop_sym} kept armed — verify '{active_hart}' executes {stop_sym}())."
                    )
                else:
                    cur_pc = read_riscv_pc(ocd)
                    if cur_pc is not None and abs(cur_pc - stop_addr_int) > 4:
                        notes.append(
                            f"Target halted early at PC=0x{cur_pc:08X} before reaching {stop_sym}() (0x{stop_addr_int:08X}) — "
                            "check for startup ebreak/trap (e.g. Mi-V mtvec / linker address or RVC ISA mismatch)."
                        )

                base_result.update(
                    {
                        "halted": True,
                        "halt_sym": stop_sym,
                        "halt_addr": f"0x{stop_addr_int:08X}",
                        "bp_armed": True,
                    }
                )
                return base_result

            # No breakpoint requested (or symbol absent) in launch_profile / break_main
            if use_launch_prof and not want_bp:
                if do_continue:
                    ocd.send("resume")
                    base_result["halted"] = False
                    return base_result
                base_result.update(
                    {
                        "halted": True,
                        "halt_sym": "_start",
                        "halt_addr": f"0x{target_pc:08X}",
                        "bp_armed": False,
                    }
                )
                return base_result

            notes.append(f"Symbol '{stop_sym or 'main'}' not found in .elf; left halted at entry point.")
            base_result.update(
                {
                    "halted": True,
                    "halt_sym": f"0x{target_pc:08X}",
                    "halt_addr": f"0x{target_pc:08X}",
                    "bp_armed": False,
                }
            )
            return base_result
    finally:
        if tmp_bin_path and os.path.exists(tmp_bin_path):
            try:
                os.remove(tmp_bin_path)
            except OSError:
                pass