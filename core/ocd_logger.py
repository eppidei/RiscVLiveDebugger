# ocd_logger.py
import ctypes
import datetime
import os
import platform
import subprocess
import sys
import threading
import traceback
from collections import deque

_MAX_LOG_BYTES = 5 * 1024 * 1024  # 5 MB auto-rotation cap
PROJECT_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))


def _is_control_tcl_cmd(cmd: str) -> bool:
    """Distinguishes state-changing/diagnostic TCL commands from routine background polls."""
    s = (cmd or "").strip()
    if not s:
        return False
    low = s.lower()
    if low in (
        "[target current] curstate",
        "[[target current] curstate]",
        "target current",
        "target names",
        "targets",
        "bp",
    ):
        return False
    first_tok = low.split(None, 1)[0]
    if first_tok in ("mdw", "mdh", "mdb"):
        return False
    if low.startswith("targets {") or low.startswith("targets "):
        return False
    return True


def _is_error_tcl_resp(resp: str) -> bool:
    low = (resp or "").strip().lower()
    if not low:
        return False
    return any(
        k in low
        for k in (
            "error:",
            "error ",
            "invalid command",
            "unknown command",
            "failed",
            "timed out",
            "abort",
            "can't ",
            "could not ",
        )
    )


class OCDDebugLogger:
    """Thread-safe, optional diagnostic logger with pre-enable flight-recorder ring buffer."""

    def __init__(self):
        self.enabled = False
        self.verbose_tcl = False
        self.log_filepath = None

        self._lock = threading.RLock()
        self._fh = None
        self._bytes_written = 0
        self._suppressed_polls = 0
        self._recent_events = deque(maxlen=60)
        self._registered_modules = {"ocd_logger": os.path.abspath(__file__)}

        if "--console-view" not in sys.argv:
            env_mode = os.environ.get("RISCV_OCD_LOG", "").strip().lower()
            env_file = os.environ.get("RISCV_OCD_LOG_FILE", "").strip() or None
            if env_mode in ("1", "true", "yes", "on", "info", "standard"):
                self.enable(filepath=env_file, verbose_tcl=False)
            elif env_mode in ("2", "trace", "verbose", "debug", "all"):
                self.enable(filepath=env_file, verbose_tcl=True)

    def register_module(self, name: str, filepath: str):
        with self._lock:
            abs_fp = os.path.abspath(filepath) if filepath else "unknown"
            self._registered_modules[name] = abs_fp
            if self.enabled:
                self._write_line_unlocked(
                    self._fmt("INFO", "MODULE", f"Loaded {name} from {abs_fp}")
                )

    @staticmethod
    def _fmt(level: str, category: str, message: str) -> str:
        ts = datetime.datetime.now().strftime("%Y-%m-%d %H:%M:%S.%f")[:-3]
        return f"{ts} [{level:<5}] [{category:<8}] {message}"

    def _default_log_dir(self) -> str:
        return os.path.join(PROJECT_ROOT, "logs")

    def enable(self, log_dir: str = None, filepath: str = None, verbose_tcl: bool = None) -> str:
        with self._lock:
            if verbose_tcl is not None:
                self.verbose_tcl = bool(verbose_tcl)

            if self.enabled and self._fh is not None:
                mode_lbl = "Verbose TCL" if self.verbose_tcl else "Standard"
                self._write_line_unlocked(self._fmt("INFO", "LOGGER", f"Logger mode -> {mode_lbl}"))
                return self.log_filepath

            if filepath:
                target_fp = os.path.abspath(filepath)
                os.makedirs(os.path.dirname(target_fp) or ".", exist_ok=True)
            elif self.log_filepath:
                target_fp = self.log_filepath
                os.makedirs(os.path.dirname(target_fp) or ".", exist_ok=True)
            else:
                d = os.path.abspath(log_dir or self._default_log_dir())
                os.makedirs(d, exist_ok=True)
                stamp = datetime.datetime.now().strftime("%Y%m%d_%H%M%S")
                target_fp = os.path.join(d, f"ocd_debug_{stamp}.log")

            self._fh = open(target_fp, "a", encoding="utf-8", errors="replace")
            try:
                self._bytes_written = os.path.getsize(target_fp)
            except OSError:
                self._bytes_written = 0

            self.log_filepath = target_fp
            self.enabled = True
            self._suppressed_polls = 0

            mode_lbl = "Verbose TCL (all TX/RX)" if self.verbose_tcl else "Standard (control, console & errors)"
            header = [
                "=" * 86,
                f"RISC-V Live Debugger Diagnostic Log — Enabled ({mode_lbl})",
                f"Timestamp : {datetime.datetime.now().isoformat(timespec='milliseconds')}",
                f"Platform  : {platform.platform()} | Python {sys.version.split()[0]} ({sys.executable})",
                f"Process   : PID={os.getpid()} | CWD={os.getcwd()}",
            ]
            for mod_name, mod_fp in sorted(self._registered_modules.items()):
                header.append(f"Module    : {mod_name:<12} -> {mod_fp}")
            header.append("=" * 86)

            for h in header:
                self._write_line_unlocked(h)

            if self._recent_events:
                self._write_line_unlocked(
                    f"--- Flushing {len(self._recent_events)} Pre-Enable Event(s) From Ring Buffer ---"
                )
                while self._recent_events:
                    self._write_line_unlocked(self._recent_events.popleft())
                self._write_line_unlocked("--- Live Diagnostic Stream ---")

            return self.log_filepath

    def disable(self):
        with self._lock:
            if not self.enabled:
                return
            self._flush_suppressed_unlocked()
            self._write_line_unlocked(self._fmt("INFO", "LOGGER", "Diagnostic file logging disabled by user."))
            self.enabled = False
            if self._fh is not None:
                try:
                    self._fh.flush()
                    self._fh.close()
                except Exception:
                    pass
                self._fh = None

    def close_on_exit(self):
        with self._lock:
            if self.enabled and self._fh is not None:
                self._flush_suppressed_unlocked()
                self._write_line_unlocked(self._fmt("INFO", "LOGGER", "Application shutting down."))
                try:
                    self._fh.flush()
                    self._fh.close()
                except Exception:
                    pass
                self._fh = None
            self.enabled = False

    def set_verbose_tcl(self, verbose: bool):
        with self._lock:
            new_v = bool(verbose)
            if new_v == self.verbose_tcl:
                return
            if self.enabled:
                self._flush_suppressed_unlocked()
            self.verbose_tcl = new_v
            if self.enabled:
                lbl = "Verbose TCL (all TX/RX)" if new_v else "Standard (polls coalesced)"
                self._write_line_unlocked(self._fmt("INFO", "LOGGER", f"Verbosity changed -> {lbl}"))

    def _rotate_if_needed_unlocked(self):
        if self._fh is None or self._bytes_written < _MAX_LOG_BYTES or not self.log_filepath:
            return
        try:
            self._fh.flush()
            self._fh.close()
        except OSError:
            pass
        self._fh = None
        try:
            bak = self.log_filepath + ".1"
            if os.path.exists(bak):
                os.remove(bak)
            os.replace(self.log_filepath, bak)
        except OSError:
            pass
        try:
            self._fh = open(self.log_filepath, "a", encoding="utf-8", errors="replace")
            self._bytes_written = 0
            self._write_line_unlocked(self._fmt("INFO", "LOGGER", "Rotated log file at 5 MB limit."))
        except OSError:
            self._fh = None
            self.enabled = False

    def _write_line_unlocked(self, text: str):
        if self._fh is None:
            return
        try:
            self._rotate_if_needed_unlocked()
            line = text if text.endswith("\n") else (text + "\n")
            self._fh.write(line)
            self._fh.flush()
            self._bytes_written += len(line.encode("utf-8", errors="ignore"))
        except Exception:
            pass

    def _flush_suppressed_unlocked(self):
        if self._suppressed_polls > 0 and self._fh is not None:
            cnt = self._suppressed_polls
            self._suppressed_polls = 0
            self._write_line_unlocked(
                self._fmt("DEBUG", "TCL-POLL", f"... coalesced {cnt} routine successful poll command(s) ...")
            )

    def log_event(self, category: str, message: str, level: str = "INFO", record_when_off: bool = True):
        line = self._fmt(level, category, message)
        if not self.enabled:
            if record_when_off:
                with self._lock:
                    self._recent_events.append(line)
            return
        with self._lock:
            if self.enabled:
                self._flush_suppressed_unlocked()
                self._write_line_unlocked(line)

    def log_exception(self, category: str, context: str, exc: BaseException = None):
        if exc is not None and exc.__traceback__ is not None:
            tb = "".join(traceback.format_exception(type(exc), exc, exc.__traceback__)).strip()
        else:
            tb = traceback.format_exc().strip()
        detail = f"{context}: {exc!r}" if exc is not None else context
        if tb and tb != "NoneType: None":
            detail = f"{detail}\n{tb}"
        self.log_event(category, detail, level="ERROR", record_when_off=True)

    def log_gui_message(self, msg: str):
        clean = (msg or "").strip()
        if not clean:
            return
        low = clean.lower()
        lvl = "ERROR" if ("error" in low or "failed" in low) else ("WARN" if "warn" in low else "INFO")
        self.log_event("GUI", clean, level=lvl, record_when_off=True)

    def log_process_launch(self, cmd_list: list, work_dir: str, extra_meta: dict = None):
        lines = [
            f"Spawning OpenOCD: cwd={work_dir!r} | meta={extra_meta or {}}",
            f"  Flat preview : {subprocess.list2cmdline(cmd_list)}",
        ]
        for idx, arg in enumerate(cmd_list):
            lines.append(f"  argv[{idx:02d}]     : {arg!r}")
        self.log_event("PROC", "\n".join(lines), level="INFO", record_when_off=True)

    def log_openocd_output(self, line: str):
        s = (line or "").rstrip("\r\n")
        if not s:
            return
        low = s.lower()
        if "error" in low:
            lvl = "ERROR"
            keep_off = True
        elif "warn" in low:
            lvl = "WARN"
            keep_off = True
        else:
            lvl = "INFO"
            keep_off = False
        self.log_event("OCD-OUT", s, level=lvl, record_when_off=keep_off)

    def log_elf_load_plan(self, elf_info: dict, load_mode: str):
        if not elf_info:
            return
        fp = elf_info.get("filepath", "")
        entry = elf_info.get("entry_pc", 0)
        tot = elf_info.get("total_load_bytes", 0)
        segs = elf_info.get("load_segments") or []
        lines = [
            f"ELF Load Plan: file={fp!r} | mode={load_mode} | entry=0x{int(entry):08X} | total_bytes={tot} | segments={len(segs)}"
        ]
        for idx, seg in enumerate(segs):
            if isinstance(seg, dict):
                paddr = seg.get("paddr", seg.get("p_paddr", seg.get("lma")))
                vaddr = seg.get("vaddr", seg.get("p_vaddr", seg.get("vma")))
                fsz = seg.get("filesz", seg.get("p_filesz", seg.get("size")))
                msz = seg.get("memsz", seg.get("p_memsz"))
                pa_s = f"0x{int(paddr):08X}" if isinstance(paddr, int) else str(paddr)
                va_s = f"0x{int(vaddr):08X}" if isinstance(vaddr, int) else str(vaddr)
                lines.append(f"  PT_LOAD[{idx}]: LMA(paddr)={pa_s} | VMA(vaddr)={va_s} | filesz={fsz} | memsz={msz}")
            else:
                lines.append(f"  PT_LOAD[{idx}]: {seg!r}")
        self.log_event("ELF-LOAD", "\n".join(lines), level="INFO", record_when_off=True)

    def log_tcl_transaction(
        self,
        cmd: str,
        resp: str = None,
        elapsed_ms: float = 0.0,
        error: BaseException = None,
        host: str = "127.0.0.1",
        port: int = 6666,
    ):
        is_err = (error is not None) or _is_error_tcl_resp(resp)
        is_ctrl = _is_control_tcl_cmd(cmd)
        is_slow = elapsed_ms >= 200.0

        if not self.enabled:
            if is_err or is_ctrl:
                msg = self._format_tcl_msg(cmd, resp, elapsed_ms, error, host, port)
                lvl = "ERROR" if error is not None else ("WARN" if is_err else "INFO")
                with self._lock:
                    self._recent_events.append(self._fmt(lvl, "TCL", msg))
            return

        with self._lock:
            if not self.enabled:
                return
            if not (self.verbose_tcl or is_err or is_ctrl or is_slow):
                self._suppressed_polls += 1
                return

            self._flush_suppressed_unlocked()
            msg = self._format_tcl_msg(cmd, resp, elapsed_ms, error, host, port)
            lvl = "ERROR" if error is not None else ("WARN" if is_err else "INFO")
            self._write_line_unlocked(self._fmt(lvl, "TCL", msg))

    @staticmethod
    def _format_tcl_msg(cmd, resp, elapsed_ms, error, host, port) -> str:
        clean_cmd = (cmd or "").strip()
        if error is not None:
            return f"TX ({host}:{port}, {elapsed_ms:.1f} ms) {clean_cmd!r} ==> SOCKET ERROR: {error!r}"
        r = (resp or "").strip()
        if len(r) > 500:
            r = r[:500] + f" ... [+{len(r) - 500} chars]"
        r_one = " | ".join(r.splitlines()) if r else "<empty>"
        return f"TX ({elapsed_ms:.1f} ms) {clean_cmd}  ==>  RX: {r_one}"


debug_logger = OCDDebugLogger()


def open_log_file_external(filepath: str) -> tuple:
    """Opens the active diagnostic log file (or its directory) in the OS default viewer."""
    target = filepath
    if not target or not os.path.exists(target):
        default_dir = debug_logger._default_log_dir()
        if os.path.isdir(default_dir):
            target = default_dir
        else:
            return False, "No debug log file created yet. Toggle 'Debug Log' ON first."
    try:
        if os.name == "nt":
            os.startfile(target)  # type: ignore[attr-defined]
        elif sys.platform == "darwin":
            subprocess.Popen(["open", target])
        else:
            subprocess.Popen(["xdg-open", target])
        return True, target
    except Exception as exc:
        return False, str(exc)


def resolve_console_python_exe() -> str:
    """Finds console-capable python.exe even if the GUI was started under pythonw.exe."""
    exe = sys.executable or "python"
    if os.name == "nt" and exe.lower().endswith("pythonw.exe"):
        cand = os.path.join(os.path.dirname(exe), "python.exe")
        if os.path.isfile(cand):
            return cand
    return exe


def spawn_console_viewer_window():
    """Spawns a lightweight pure-Python ANSI console window (no cmd.exe / PowerShell)."""
    if os.name != "nt":
        return None
    py_exe = resolve_console_python_exe()
    cmd = [py_exe, "-u", os.path.abspath(__file__), "--console-view"]
    try:
        return subprocess.Popen(
            cmd,
            stdin=subprocess.PIPE,
            text=True,
            encoding="utf-8",
            errors="replace",
            bufsize=1,
            creationflags=subprocess.CREATE_NEW_CONSOLE,
        )
    except Exception as exc:
        debug_logger.log_exception("PROC", "Could not open auxiliary console viewer window", exc)
        return None


def _run_console_viewer_loop():
    """Entry point for 'python -u ocd_logger.py --console-view' inside CREATE_NEW_CONSOLE."""
    ansi_ok = False
    if os.name == "nt":
        try:
            k32 = ctypes.windll.kernel32
            k32.SetConsoleTitleW("OpenOCD Live Console")
            h_out = k32.GetStdHandle(-11)  # STD_OUTPUT_HANDLE
            mode = ctypes.c_uint32()
            if k32.GetConsoleMode(h_out, ctypes.byref(mode)):
                if k32.SetConsoleMode(h_out, mode.value | 0x0004):  # ENABLE_VIRTUAL_TERMINAL_PROCESSING
                    ansi_ok = True
        except Exception:
            ansi_ok = False

    c_reset = "\033[0m" if ansi_ok else ""
    c_dark = "\033[90m" if ansi_ok else ""
    c_red = "\033[91m" if ansi_ok else ""
    c_yel = "\033[93m" if ansi_ok else ""
    c_cyn = "\033[96m" if ansi_ok else ""
    c_gry = "\033[37m" if ansi_ok else ""

    try:
        for raw in sys.stdin:
            line = raw.rstrip("\r\n")
            low = line.lower()
            if line.startswith(("[Launch]", "[CWD]", "[Backend]")):
                col = c_dark
            elif "error" in low or line.startswith("[Exit]"):
                col = c_red
            elif "warn" in low:
                col = c_yel
            elif "info" in low:
                col = c_cyn
            else:
                col = c_gry
            sys.stdout.write(f"{col}{line}{c_reset}\n")
            sys.stdout.flush()
    except KeyboardInterrupt:
        return

    sys.stdout.write(
        f"\n{c_dark}[Console] OpenOCD stream ended. Close this window or click 'Stop OpenOCD' in GUI.{c_reset}\n"
    )
    sys.stdout.flush()
    try:
        while True:
            threading.Event().wait(1.0)
    except KeyboardInterrupt:
        pass


if __name__ == "__main__":
    if "--console-view" in sys.argv:
        _run_console_viewer_loop()