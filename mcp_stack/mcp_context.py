# mcp_context.py
"""
Context, OpenOCD Launch Overrides, Global Hart Indicator, and Group A MCP Tools (#1-#4):
  1. load_firmware_context
  2. get_riscv_config
  3. query_symbols_and_types
  4. inspect_source_context

Integrates directly with `ocd_backend.py`'s global hart sync/fallback engine,
pre-CFG Extra OpenOCD Commands, and pre-start JTAG Clock speed overrides.
"""
from __future__ import annotations

import atexit
import bisect
import contextlib
import ctypes
import json
import os
import re
import shutil
import socket
import subprocess
import threading
from typing import Any, Dict, Iterator, List, Optional, Sequence, Tuple, Union

from core.elf_dwarf import (
    _extract_elf_sections,
    get_dwarf_type_size,
    parse_elf_file,
    plan_c_expression,
)
from core.ocd_backend import (
    AUTO_HART_LABEL,
    OpenOCDSession,
    build_openocd_command,
    clear_all_ocd_triggers,
    clear_openocd_target_cache,
    get_effective_target_hart,
    get_known_targets,
    get_requested_target_hart,
    graceful_shutdown_openocd,
    normalize_hart_spec,
    parse_extra_ocd_args,
    parse_jtag_speed_khz,
    parse_lst_file_detailed,
    parse_map_file,
    probe_openocd_targets,
    resolve_enclosing_function,
    set_active_elf_info,
    set_active_lst_meta,
    set_hart_event_callback,
    set_requested_target_hart,
    start_openocd_console,
    stop_openocd_console,
    wait_for_openocd_ready,
)
from core.softconsole_launch import (
    _discover_softconsole_openocd_exe,
    parse_softconsole_launch_file,
)
from mcp_stack.mcp_support import (
    C_KEYWORDS,
    WritePolicy,
    format_c_type,
    log_stderr,
    resolve_expression_type_info,
    scan_dwarf_qualifier_tags,
)


class DebuggerContextBase:
    """
    Manages firmware symbols (.elf/.map/.lst), C source correlation, pre-start OpenOCD
    CLI/JTAG clock overrides, and global target hart discovery & graceful fallback.
    """

    def __init__(
        self,
        write_policy: WritePolicy,
        ocd_host: str = "127.0.0.1",
        ocd_port: int = 6666,
        target_hart: Optional[str] = None,
        extra_ocd_cmds: str = "",
        jtag_speed_khz: Optional[Union[int, str]] = None,
        ocd_exe_path: Optional[str] = None,
        context_snapshot_path: Optional[str] = None,
        auto_start_openocd: bool = False,
    ):
        self.jtag_lock = threading.RLock()
        self.write_policy = write_policy
        self.ocd_host = (ocd_host or "127.0.0.1").strip()
        self.ocd_port = int(ocd_port or 6666)
        self.ocd_exe_path: Optional[str] = (ocd_exe_path or "").strip() or None
        self._startup_ocd_exe_path: Optional[str] = self.ocd_exe_path
        self.ocd_cfg_path: Optional[str] = None
        self.extra_ocd_cmds: str = ""
        self.jtag_speed_khz: Optional[int] = None
        self.source_roots: List[str] = []
        self.launch_path: Optional[str] = None
        self.launch_profile: Optional[Dict[str, Any]] = None
        self.launch_notes: List[str] = []

        # Opt-in headless OpenOCD lifecycle ownership (strictly controlled at server startup)
        self.auto_start_openocd: bool = bool(auto_start_openocd)
        self._managed_ocd_proc: Optional[subprocess.Popen] = None
        self._ocd_lifecycle_state: str = "disabled" if not self.auto_start_openocd else "idle"
        self._ocd_lifecycle_error: Optional[str] = None
        self._atexit_registered: bool = False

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
        self.dwarf_line_files: Dict[str, str] = {}
        self.build_warnings: List[str] = []
        self._source_file_cache: Dict[str, str] = {}

        # Global hart indicator state synchronized with ocd_backend.py
        self._last_hart_event: Optional[Dict[str, Any]] = None
        self._ocd_online: bool = False
        set_hart_event_callback(self._on_backend_hart_event)
        self._set_global_target_hart(target_hart)

        if extra_ocd_cmds:
            _, err = parse_extra_ocd_args(extra_ocd_cmds)
            if err:
                log_stderr(f"Ignored invalid startup extra_ocd_cmds: {err}")
            else:
                self.extra_ocd_cmds = extra_ocd_cmds.strip()

        if jtag_speed_khz is not None:
            khz, err = parse_jtag_speed_khz(jtag_speed_khz)
            if err:
                log_stderr(f"Ignored invalid startup jtag_speed_khz: {err}")
            else:
                self.jtag_speed_khz = khz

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
                    source_roots=snap.get("source_roots") or None,
                    ocd_host=snap.get("ocd_host"),
                    ocd_port=snap.get("ocd_port"),
                    extra_ocd_cmds=snap.get("extra_ocd_cmds"),
                    jtag_speed_khz=snap.get("jtag_speed_khz"),
                    ocd_exe_path=snap.get("ocd_exe_path"),
                    launch_path=snap.get("launch_path"),
                )
            except Exception as e:
                log_stderr(f"Ignored context snapshot '{snap_candidate}': {e}")

    # ---------------------------------------------------------------------
    # GLOBAL HART INDICATOR, EXTRA OCD ARGS & JTAG CLOCK HELPERS
    # ---------------------------------------------------------------------

    @property
    def target_hart(self) -> Optional[str]:
        req = get_requested_target_hart()
        return None if req == "auto" else req

    def _on_backend_hart_event(self, evt: Dict[str, Any]) -> None:
        if evt and evt.get("ok"):
            self._ocd_online = True
            self._last_hart_event = dict(evt)

    def _set_global_target_hart(self, hart_spec: Optional[str]) -> str:
        norm = set_requested_target_hart(hart_spec or "auto")
        if self._last_hart_event and self._last_hart_event.get("requested_hart") != norm:
            # Clear stale fallback banner when user explicitly selects a new hart preference
            self._last_hart_event["fallback"] = False
            self._last_hart_event["failed_hart"] = None
            self._last_hart_event["requested_hart"] = norm
            self._last_hart_event["mode"] = "auto" if norm == "auto" else "pinned"
        return norm

    def _has_mpfs_override(self) -> bool:
        return bool(re.search(r"\bset\s+DEVICE\s+MPFS\b", self.extra_ocd_cmds or "", re.IGNORECASE))

    def _collect_configured_cfg_files(self) -> List[str]:
        """Collects main ocd_cfg_path plus any extra -f / --file scripts in extra_ocd_cmds."""
        files: List[str] = []
        if self.ocd_cfg_path and os.path.isfile(self.ocd_cfg_path):
            files.append(self.ocd_cfg_path)
        extra_args, err = parse_extra_ocd_args(self.extra_ocd_cmds)
        if not err and extra_args:
            base_dir = os.path.dirname(self.ocd_cfg_path) if self.ocd_cfg_path else os.getcwd()
            for i in range(len(extra_args) - 1):
                if extra_args[i] in ("-f", "--file"):
                    cand = extra_args[i + 1]
                    for p in (cand, os.path.join(base_dir, cand)):
                        if os.path.isfile(p):
                            ap = os.path.abspath(p)
                            if ap not in files:
                                files.append(ap)
                            break
        return files

    def _detect_cfg_smp_hint(self) -> bool:
        if self._has_mpfs_override():
            return True
        for fp in self._collect_configured_cfg_files():
            try:
                with open(fp, "r", encoding="utf-8", errors="ignore") as f:
                    for raw_line in f:
                        line = raw_line.split("#", 1)[0].strip()
                        if re.match(r"^target\s+smp\b", line):
                            return True
            except Exception:
                pass
        return False

    def _is_local_ocd_host(self) -> bool:
        return self.ocd_host.strip().lower() in ("127.0.0.1", "localhost", "::1")

    def _is_ocd_endpoint_listening(self, connect_timeout: float = 0.25) -> bool:
        try:
            with socket.create_connection((self.ocd_host, self.ocd_port), timeout=connect_timeout):
                return True
        except OSError:
            return False

    def _resolve_effective_openocd_exe(self) -> Tuple[str, str]:
        """
        Resolves the OpenOCD binary path. When `auto_start_openocd` is enabled, strictly uses
        the startup-configured executable (never a runtime AI tool argument).
        """
        raw_cfg = self._startup_ocd_exe_path if self.auto_start_openocd else self.ocd_exe_path
        raw = (raw_cfg or "").strip().strip('"').strip("'")

        if raw and ("/" in raw or "\\" in raw or os.path.isfile(raw)):
            norm_p = os.path.normpath(raw)
            if os.path.isfile(norm_p):
                return norm_p, "configured file"
            return norm_p, "configured path (not found)"

        exe_name = raw or ("openocd.exe" if os.name == "nt" else "openocd")
        which_hit = shutil.which(exe_name)
        if which_hit:
            return os.path.normpath(which_hit), "system PATH"

        if not raw or raw.lower() in ("openocd", "openocd.exe"):
            bin_leaf = "openocd.exe" if os.name == "nt" else "openocd"
            if self.ocd_cfg_path:
                cur = os.path.dirname(os.path.abspath(self.ocd_cfg_path))
                for _ in range(6):
                    if not cur:
                        break
                    for cand in (
                        os.path.join(cur, "bin", bin_leaf),
                        os.path.join(cur, "openocd", "bin", bin_leaf),
                    ):
                        if os.path.isfile(cand):
                            return os.path.normpath(cand), "sibling of ocd_cfg"
                    parent = os.path.dirname(cur)
                    if parent == cur:
                        break
                    cur = parent

            sc_exe, sc_src = _discover_softconsole_openocd_exe("")
            if sc_exe:
                return sc_exe, sc_src

        return raw or "openocd", "unresolved"

    def _build_effective_extra_cmds(self) -> str:
        base = (self.extra_ocd_cmds or "").strip()
        if self.ocd_port != 6666 and "tcl_port" not in base.lower():
            if base.startswith("-"):
                return f'{base} -c "tcl_port {self.ocd_port}"'
            return f"{base}; tcl_port {self.ocd_port}" if base else f"tcl_port {self.ocd_port}"
        return base

    def ensure_openocd_running(self, timeout: float = 12.0) -> Dict[str, Any]:
        """
        Opt-in headless OpenOCD starter:
          1. If `ocd_host:ocd_port` is already listening, attaches passively without taking ownership.
          2. Otherwise spawns headless OpenOCD using startup-trusted `ocd_exe` and registers clean exit shutdown.
        """
        with self.jtag_lock:
            if not self.auto_start_openocd:
                return {"ok": False, "action": "disabled", "error": "auto_start_openocd is disabled."}

            if self._managed_ocd_proc is not None and self._managed_ocd_proc.poll() is not None:
                self._managed_ocd_proc = None

            if self._managed_ocd_proc is not None:
                if not self._ocd_online:
                    probe_res = probe_openocd_targets(host=self.ocd_host, port=self.ocd_port, emit_event=True)
                    self._ocd_online = bool(probe_res.get("ok", True))
                self._ocd_lifecycle_state = "spawned_by_mcp"
                self._ocd_lifecycle_error = None
                return {"ok": True, "action": "already_managed", "pid": self._managed_ocd_proc.pid}

            if self._is_ocd_endpoint_listening(connect_timeout=0.3):
                prev_state = self._ocd_lifecycle_state
                probe_res = probe_openocd_targets(host=self.ocd_host, port=self.ocd_port, emit_event=True)
                self._ocd_online = bool(probe_res.get("ok", True))
                self._ocd_lifecycle_state = "reused_existing"
                self._ocd_lifecycle_error = None
                if prev_state != "reused_existing":
                    log_stderr(
                        f"OpenOCD already listening on {self.ocd_host}:{self.ocd_port}; "
                        "attached passively (external owner preserved; will not stop on exit)."
                    )
                return {"ok": True, "action": "reused_existing", "pid": None}

            if not self._is_local_ocd_host():
                err = f"Cannot auto-start local OpenOCD for remote host {self.ocd_host!r}."
                self._ocd_lifecycle_state = "failed"
                self._ocd_lifecycle_error = err
                return {"ok": False, "action": "failed", "error": err}

            eff_exe, exe_src = self._resolve_effective_openocd_exe()
            if exe_src == "configured path (not found)":
                err = f"Configured OpenOCD executable not found: {eff_exe!r}"
                self._ocd_lifecycle_state = "failed"
                self._ocd_lifecycle_error = err
                return {"ok": False, "action": "failed", "error": err}

            eff_extra = self._build_effective_extra_cmds()
            _, _, cmd_err, _ = build_openocd_command(
                exe_path=eff_exe,
                cfg_path=self.ocd_cfg_path or "",
                extra_cmds=eff_extra,
                jtag_speed_khz=self.jtag_speed_khz,
            )
            if cmd_err:
                self._ocd_lifecycle_state = "failed"
                self._ocd_lifecycle_error = cmd_err
                return {"ok": False, "action": "failed", "error": cmd_err}

            if not self._atexit_registered:
                atexit.register(self.shutdown_managed_openocd)
                self._atexit_registered = True

            try:
                proc = start_openocd_console(
                    exe_path=eff_exe,
                    cfg_path=self.ocd_cfg_path or "",
                    extra_cmds=eff_extra,
                    jtag_speed_khz=self.jtag_speed_khz,
                    show_console=False,
                )
            except Exception as exc:
                err = f"Failed to launch OpenOCD ({eff_exe!r}): {exc}"
                self._ocd_lifecycle_state = "failed"
                self._ocd_lifecycle_error = err
                log_stderr(err)
                return {"ok": False, "action": "failed", "error": err}

            ready, ready_info = wait_for_openocd_ready(
                proc=proc,
                timeout=timeout,
                host=self.ocd_host,
                port=self.ocd_port,
            )
            if not ready:
                stop_openocd_console(proc)
                self._managed_ocd_proc = None
                self._ocd_online = False
                self._ocd_lifecycle_state = "failed"
                self._ocd_lifecycle_error = ready_info
                log_stderr(f"Auto-start OpenOCD failed: {ready_info}")
                return {"ok": False, "action": "failed", "error": ready_info}

            self._managed_ocd_proc = proc
            self._bind_kill_on_close_job(proc)
            self._ocd_lifecycle_state = "spawned_by_mcp"
            self._ocd_lifecycle_error = None
            probe_res = probe_openocd_targets(host=self.ocd_host, port=self.ocd_port, emit_event=True)
            self._ocd_online = bool(probe_res.get("ok", True))
            log_stderr(
                f"Auto-started headless OpenOCD PID={proc.pid} ({exe_src}: {eff_exe}) "
                f"on {self.ocd_host}:{self.ocd_port} (initial target state: {ready_info})."
            )
            return {
                "ok": True,
                "action": "spawned_by_mcp",
                "pid": proc.pid,
                "exe": eff_exe,
                "exe_source": exe_src,
                "initial_state": ready_info,
            }

    @staticmethod
    def _bind_kill_on_close_job(proc: subprocess.Popen) -> None:
        """
        On Windows, attaches the MCP-spawned headless OpenOCD process to a
        JOB_OBJECT_LIMIT_KILL_ON_JOB_CLOSE job handle so the OS kernel automatically
        reaps openocd.exe and frees the USB JTAG probe even if the IDE hard-kills mcp_server.py.
        """
        if os.name != "nt" or getattr(proc, "_handle", None) is None:
            return
        try:
            k32 = ctypes.windll.kernel32

            class _JOBOBJECT_BASIC_LIMIT_INFORMATION(ctypes.Structure):
                _fields_ = [
                    ("PerProcessUserTimeLimit", ctypes.c_int64),
                    ("PerJobUserTimeLimit", ctypes.c_int64),
                    ("LimitFlags", ctypes.c_uint32),
                    ("MinimumWorkingSetSize", ctypes.c_size_t),
                    ("MaximumWorkingSetSize", ctypes.c_size_t),
                    ("ActiveProcessLimit", ctypes.c_uint32),
                    ("Affinity", ctypes.c_size_t),
                    ("PriorityClass", ctypes.c_uint32),
                    ("SchedulingClass", ctypes.c_uint32),
                ]

            class _IO_COUNTERS(ctypes.Structure):
                _fields_ = [
                    ("ReadOperationCount", ctypes.c_uint64),
                    ("WriteOperationCount", ctypes.c_uint64),
                    ("OtherOperationCount", ctypes.c_uint64),
                    ("ReadTransferCount", ctypes.c_uint64),
                    ("WriteTransferCount", ctypes.c_uint64),
                    ("OtherTransferCount", ctypes.c_uint64),
                ]

            class _JOBOBJECT_EXTENDED_LIMIT_INFORMATION(ctypes.Structure):
                _fields_ = [
                    ("BasicLimitInformation", _JOBOBJECT_BASIC_LIMIT_INFORMATION),
                    ("IoInfo", _IO_COUNTERS),
                    ("ProcessMemoryLimit", ctypes.c_size_t),
                    ("JobMemoryLimit", ctypes.c_size_t),
                    ("PeakProcessMemoryUsed", ctypes.c_size_t),
                    ("PeakJobMemoryUsed", ctypes.c_size_t),
                ]

            k32.CreateJobObjectW.restype = ctypes.c_void_p
            job = k32.CreateJobObjectW(None, None)
            if not job:
                return
            info = _JOBOBJECT_EXTENDED_LIMIT_INFORMATION()
            info.BasicLimitInformation.LimitFlags = 0x2000  # JOB_OBJECT_LIMIT_KILL_ON_JOB_CLOSE
            ok_set = k32.SetInformationJobObject(
                ctypes.c_void_p(job),
                9,  # JobObjectExtendedLimitInformation
                ctypes.byref(info),
                ctypes.sizeof(info),
            )
            ok_assign = k32.AssignProcessToJobObject(ctypes.c_void_p(job), ctypes.c_void_p(int(proc._handle)))
            if ok_set and ok_assign:
                setattr(proc, "_kill_on_close_job", job)
            else:
                k32.CloseHandle(ctypes.c_void_p(job))
        except Exception:
            pass

    def shutdown_managed_openocd(self) -> bool:
        """
        Cleanly shuts down OpenOCD ONLY if this MCP server instance spawned it.
        External/GUI-started OpenOCD processes are never touched.
        """
        proc = self._managed_ocd_proc
        if proc is None:
            return False
        self._managed_ocd_proc = None
        self._ocd_online = False

        if proc.poll() is None:
            try:
                with OpenOCDSession(
                    host=self.ocd_host,
                    port=self.ocd_port,
                    timeout=1.5,
                    connect_timeout=0.3,
                    ignore_detach=True,
                    apply_hart=False,
                ) as ocd:
                    clear_all_ocd_triggers(ocd)
                    ocd.send("shutdown")
            except Exception:
                pass
            graceful_shutdown_openocd(proc, host=self.ocd_host, port=self.ocd_port, wait_s=1.5)
            log_stderr(f"Shut down MCP-managed OpenOCD (PID={proc.pid}) and released JTAG interface.")
        else:
            stop_openocd_console(proc)

        job_handle = getattr(proc, "_kill_on_close_job", None)
        if job_handle and os.name == "nt":
            try:
                ctypes.windll.kernel32.CloseHandle(ctypes.c_void_p(job_handle))
            except Exception:
                pass
            setattr(proc, "_kill_on_close_job", None)

        if self.auto_start_openocd:
            self._ocd_lifecycle_state = "stopped"
        clear_openocd_target_cache()
        return True

    def get_openocd_launch_config(self) -> Dict[str, Any]:
        """Builds validated pre-start OpenOCD CLI args, JTAG speed override, lifecycle status, and command preview."""
        eff_exe, exe_src = self._resolve_effective_openocd_exe()
        eff_extra = self._build_effective_extra_cmds()
        extra_args, extra_err = parse_extra_ocd_args(eff_extra)
        mpfs_ovr = self._has_mpfs_override()

        cmd_list, work_dir, cmd_err, notes = build_openocd_command(
            exe_path=eff_exe or "openocd",
            cfg_path=self.ocd_cfg_path or "",
            extra_cmds=eff_extra,
            jtag_speed_khz=self.jtag_speed_khz,
        )
        cmd_preview = subprocess.list2cmdline(cmd_list) if cmd_list else None
        managed_alive = bool(self._managed_ocd_proc is not None and self._managed_ocd_proc.poll() is None)

        return {
            "ocd_exe_path": self.ocd_exe_path,
            "resolved_ocd_exe": eff_exe,
            "resolved_ocd_exe_source": exe_src,
            "ocd_cfg_path": self.ocd_cfg_path,
            "extra_ocd_cmds": self.extra_ocd_cmds or None,
            "parsed_extra_args": extra_args if extra_err is None else [],
            "mpfs_device_override": mpfs_ovr,
            "jtag_speed_override_khz": self.jtag_speed_khz,
            "jtag_speed_mode": f"{self.jtag_speed_khz} kHz" if self.jtag_speed_khz else "Default (.cfg)",
            "auto_start_openocd": self.auto_start_openocd,
            "managed_by_mcp": managed_alive,
            "managed_pid": self._managed_ocd_proc.pid if managed_alive else None,
            "lifecycle_state": self._ocd_lifecycle_state,
            "lifecycle_error": self._ocd_lifecycle_error,
            "command_argv": cmd_list,
            "command_preview": cmd_preview,
            "work_dir": work_dir,
            "notes": notes,
            "validation_note": cmd_err if (cmd_err and (self.ocd_cfg_path or self.extra_ocd_cmds)) else extra_err,
        }

    def get_hart_indicator_status(self, override_event: Optional[Dict[str, Any]] = None) -> Dict[str, Any]:
        """Returns the structured global hart indicator matching the GUI's TARGET HART bar."""
        evt = override_event if (override_event and override_event.get("ok")) else self._last_hart_event
        req = (evt.get("requested_hart") if evt and override_event else None) or get_requested_target_hart()
        targets = (evt.get("targets") if evt else None) or get_known_targets()
        states = dict(evt.get("states") or {}) if evt else {}
        active = (evt.get("active_hart") if evt else None) or get_effective_target_hart() or None

        if self._ocd_online and evt:
            mode = evt.get("mode", "auto" if req == "auto" else "pinned")
            st = (evt.get("state") or states.get(active or "", "") or "ready").strip().lower()
            is_fb = bool(evt.get("fallback", False))
            failed_h = evt.get("failed_hart")
        else:
            mode = "auto" if req == "auto" else "pinned"
            st = "offline"
            is_fb = False
            failed_h = None

        return {
            "requested_hart": req,
            "requested_label": AUTO_HART_LABEL if req == "auto" else req,
            "active_hart": active,
            "mode": mode,
            "state": st,
            "known_targets": list(targets),
            "target_states": states,
            "smp_hint": self._detect_cfg_smp_hint(),
            "mpfs_override": self._has_mpfs_override(),
            "fallback": is_fb,
            "failed_hart": failed_h,
        }

    @contextlib.contextmanager
    def _open_ocd_session(
        self,
        target_hart: Optional[str] = None,
        timeout: float = 8.0,
        connect_timeout: float = 1.5,
        force_probe: bool = False,
    ) -> Iterator[Tuple[OpenOCDSession, Dict[str, Any]]]:
        """
        Opens an OpenOCDSession synchronized with `ocd_backend.py`'s global hart engine.
        Supports optional temporary per-call `target_hart` overrides (with alias/index matching
        and graceful fallback) while restoring the global hart preference afterward.
        """
        timeout = max(8.0, float(timeout or 8.0))
        connect_timeout = max(1.5, float(connect_timeout or 1.5))
        prev_req = get_requested_target_hart()
        prev_eff = get_effective_target_hart()
        has_temp_override = target_hart is not None and normalize_hart_spec(target_hart) != prev_req

        if has_temp_override:
            set_requested_target_hart(target_hart)

        ocd: Optional[OpenOCDSession] = None
        try:
            try:
                ocd = OpenOCDSession(
                    host=self.ocd_host,
                    port=self.ocd_port,
                    timeout=timeout,
                    connect_timeout=connect_timeout,
                    apply_hart=not (force_probe or has_temp_override),
                )
                sess = ocd.__enter__()
                self._ocd_online = True
            except Exception as first_exc:
                if self.auto_start_openocd and not getattr(self, "_suppress_autostart", False):
                    start_res = self.ensure_openocd_running()
                    if start_res.get("ok"):
                        try:
                            ocd = OpenOCDSession(
                                host=self.ocd_host,
                                port=self.ocd_port,
                                timeout=timeout,
                                connect_timeout=connect_timeout,
                                apply_hart=not (force_probe or has_temp_override),
                            )
                            sess = ocd.__enter__()
                            self._ocd_online = True
                        except Exception:
                            self._ocd_online = False
                            clear_openocd_target_cache()
                            raise
                    else:
                        self._ocd_online = False
                        clear_openocd_target_cache()
                        raise RuntimeError(
                            f"{first_exc} (auto_start_openocd failed: {start_res.get('error')})"
                        ) from first_exc
                else:
                    self._ocd_online = False
                    clear_openocd_target_cache()
                    raise

            call_evt: Optional[Dict[str, Any]] = None
            if force_probe or has_temp_override:
                call_evt = probe_openocd_targets(ocd=sess, emit_event=not has_temp_override)

            hart_status = self.get_hart_indicator_status(override_event=call_evt if has_temp_override else None)
            yield sess, hart_status
        finally:
            if has_temp_override:
                set_requested_target_hart(prev_req)
                if ocd is not None and ocd.sock is not None and prev_eff:
                    try:
                        ocd.send(f"targets {{{prev_eff}}}")
                    except Exception:
                        pass
                elif not prev_eff:
                    clear_openocd_target_cache()
            if ocd is not None:
                ocd.__exit__(None, None, None)

    # ---------------------------------------------------------------------
    # INTERNAL SYMBOL, SECTION & SOURCE FILE HELPERS
    # ---------------------------------------------------------------------

    def _extract_elf_section_summary(self, elf_path: str) -> Tuple[List[Dict[str, Any]], Dict[str, str]]:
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
                    log_stderr(f"Auto-reload of '{fp}' failed: {e}")
        if changed:
            self._rebuild_merged_tables()

    def _load_single_elf(self, elf_path: str) -> None:
        abs_p = os.path.abspath(elf_path)
        info = parse_elf_file(abs_p)
        info["mtime"] = os.path.getmtime(abs_p)
        sec_summary, dwarf_files = self._extract_elf_section_summary(abs_p)
        vol_dies, const_dies, decl_locs = scan_dwarf_qualifier_tags(abs_p)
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
                for sym in sorted(set(syms1.keys()) & set(syms2.keys())):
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
            emeta = elf_src["lst_meta"]
            merged_meta["addr_to_func"].update(emeta.get("addr_to_func", {}))
            merged_meta["func_entries"].update(emeta.get("func_entries", {}))
            if elf_src.get("has_dwarf_lines"):
                lst_tbl.update(elf_src["lst_table"])
                addr_to_line.update(elf_src["addr_to_line"])
                for k, v in emeta.get("line_to_src", {}).items():
                    merged_meta["line_to_src"].setdefault(k, v)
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
            if lo <= addr_int < (lo + sec["size"]):
                return sec
        return None

    @staticmethod
    def _is_uncached_addr(addr_int: Optional[int], section_name: Optional[str]) -> bool:
        if section_name and "uncached" in section_name.lower():
            return True
        return bool(addr_int is not None and (0x60000000 <= addr_int <= 0x6FFFFFFF))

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
        walk_dirs = list(self.source_roots)
        if self.elf_info.get("filepath"):
            elf_dir = os.path.dirname(os.path.abspath(self.elf_info["filepath"]))
            walk_dirs.extend([elf_dir, os.path.abspath(os.path.join(elf_dir, ".."))])

        cwd_dir = os.getcwd()
        direct_only_dirs = [cwd_dir] if walk_dirs else []
        if not walk_dirs:
            walk_dirs.append(cwd_dir)

        for root in walk_dirs + direct_only_dirs:
            if not root or not os.path.isdir(root):
                continue
            for cand_p in (os.path.join(root, file_hint), os.path.join(root, bname)):
                if os.path.isfile(cand_p):
                    abs_f = os.path.abspath(cand_p)
                    self._source_file_cache[norm_hint] = abs_f
                    return abs_f

        for root in walk_dirs:
            if not root or not os.path.isdir(root):
                continue
            abs_root = os.path.abspath(root)
            root_depth = abs_root.rstrip("\\/").count(os.sep)
            for dirpath, dirnames, filenames in os.walk(abs_root):
                cur_depth = dirpath.rstrip("\\/").count(os.sep) - root_depth
                if cur_depth >= 4:
                    dirnames[:] = []
                else:
                    dirnames[:] = [d for d in dirnames if not d.startswith(".") and d != "__pycache__"][:30]
                if bname in filenames and norm_hint.endswith(bname):
                    cand = os.path.abspath(os.path.join(dirpath, bname))
                    self._source_file_cache[norm_hint] = cand
                    return cand

        if bname in self.dwarf_line_files and os.path.isfile(self.dwarf_line_files[bname]):
            abs_f = os.path.abspath(self.dwarf_line_files[bname])
            self._source_file_cache[norm_hint] = abs_f
            return abs_f
        return None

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
                            if not stripped or stripped.startswith(("//", "/*", "*")) or root_sym not in line:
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

    # =====================================================================
    # GROUP A — CONTEXT, CONFIG & C SOURCE CORRELATION (TOOLS #1 - #4)
    # =====================================================================

    def load_firmware_context(
        self,
        elf_path: Optional[str] = None,
        map_path: Optional[str] = None,
        lst_path: Optional[str] = None,
        ocd_cfg_path: Optional[str] = None,
        source_roots: Optional[Sequence[str]] = None,
        ocd_host: Optional[str] = None,
        ocd_port: Optional[int] = None,
        target_hart: Optional[str] = None,
        extra_ocd_cmds: Optional[str] = None,
        jtag_speed_khz: Optional[Union[int, str]] = None,
        ocd_exe_path: Optional[str] = None,
        launch_path: Optional[str] = None,
    ) -> Dict[str, Any]:
        try:
            if launch_path is not None and str(launch_path).strip():
                lp_clean = os.path.abspath(os.path.expandvars(os.path.expanduser(str(launch_path).strip())))
                if not os.path.isfile(lp_clean):
                    return {"ok": False, "error": f"launch_path not found: {lp_clean!r}"}
                parsed_launch = parse_softconsole_launch_file(lp_clean, current_ocd_exe=self.ocd_exe_path or "")
                if not parsed_launch.get("ok"):
                    return {
                        "ok": False,
                        "error": parsed_launch.get("error") or f"Failed parsing SoftConsole .launch: {lp_clean!r}",
                    }
                self.launch_path = parsed_launch["launch_filepath"]
                self.launch_profile = parsed_launch.get("profile")
                self.launch_notes = list(parsed_launch.get("notes") or [])

                if ocd_cfg_path is None and parsed_launch.get("ocd_cfg_path") and os.path.isfile(parsed_launch["ocd_cfg_path"]):
                    ocd_cfg_path = parsed_launch["ocd_cfg_path"]
                if extra_ocd_cmds is None and parsed_launch.get("extra_ocd_cmds"):
                    extra_ocd_cmds = parsed_launch["extra_ocd_cmds"]
                if jtag_speed_khz is None and parsed_launch.get("jtag_speed_khz") is not None:
                    jtag_speed_khz = parsed_launch["jtag_speed_khz"]
                if ocd_port is None and parsed_launch.get("tcl_port"):
                    ocd_port = int(parsed_launch["tcl_port"])
                if elf_path is None and parsed_launch.get("elf_exists") and parsed_launch.get("elf_path"):
                    elf_path = parsed_launch["elf_path"]
                if (
                    ocd_exe_path is None
                    and not self.auto_start_openocd
                    and not self.ocd_exe_path
                    and parsed_launch.get("ocd_exe_path")
                ):
                    ocd_exe_path = parsed_launch["ocd_exe_path"]
                launch_dir = os.path.dirname(self.launch_path)
                if source_roots is None and not self.source_roots and launch_dir and os.path.isdir(launch_dir):
                    source_roots = [launch_dir]
            endpoint_changed = False
            if ocd_host is not None and str(ocd_host).strip():
                new_h = str(ocd_host).strip()
                endpoint_changed = endpoint_changed or (new_h != self.ocd_host)
                self.ocd_host = new_h
            if ocd_port is not None and int(ocd_port) > 0:
                new_p = int(ocd_port)
                endpoint_changed = endpoint_changed or (new_p != self.ocd_port)
                self.ocd_port = new_p
            if endpoint_changed:
                if self._managed_ocd_proc is not None:
                    self.shutdown_managed_openocd()
                clear_openocd_target_cache()
                self._ocd_online = False

            if ocd_exe_path is not None:
                cand_exe = str(ocd_exe_path).strip() or None
                if self.auto_start_openocd and cand_exe != self._startup_ocd_exe_path:
                    log_stderr(
                        "Ignored runtime ocd_exe_path override while auto_start_openocd is enabled "
                        "(OpenOCD binary is locked at server startup)."
                    )
                else:
                    self.ocd_exe_path = cand_exe

            if extra_ocd_cmds is not None:
                _, extra_err = parse_extra_ocd_args(extra_ocd_cmds)
                if extra_err:
                    return {"ok": False, "error": f"Invalid extra_ocd_cmds: {extra_err}"}
                self.extra_ocd_cmds = extra_ocd_cmds.strip()

            if jtag_speed_khz is not None:
                khz, spd_err = parse_jtag_speed_khz(jtag_speed_khz)
                if spd_err:
                    return {"ok": False, "error": spd_err}
                self.jtag_speed_khz = khz

            if target_hart is not None:
                self._set_global_target_hart(target_hart)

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

            # Non-blocking live target discovery if OpenOCD is already running (or auto-start when enabled)
            with self.jtag_lock:
                probe_res = probe_openocd_targets(host=self.ocd_host, port=self.ocd_port, emit_event=True)
                self._ocd_online = bool(probe_res.get("ok"))
                if (
                    not self._ocd_online
                    and self.auto_start_openocd
                    and not getattr(self, "_suppress_autostart", False)
                    and (self.ocd_cfg_path or self.extra_ocd_cmds)
                ):
                    start_res = self.ensure_openocd_running()
                    if start_res.get("ok"):
                        probe_res = probe_openocd_targets(host=self.ocd_host, port=self.ocd_port, emit_event=True)
                        self._ocd_online = bool(probe_res.get("ok", True))

            arch_bits = (self.elf_info.get("addr_size", 4) * 8) if self.elf_info else 32
            loaded_sources = {
                "elf": self._symbol_sources["elf"]["filepath"] if "elf" in self._symbol_sources else None,
                "map": self._symbol_sources["map"]["filepath"] if "map" in self._symbol_sources else None,
                "lst": self._symbol_sources["lst"]["filepath"] if "lst" in self._symbol_sources else None,
                "ocd_cfg": self.ocd_cfg_path,
                "launch": self.launch_path,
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
                "hart_indicator": self.get_hart_indicator_status(),
                "openocd_launch_config": self.get_openocd_launch_config(),
                "source_roots": list(self.source_roots),
                "loaded_sources": loaded_sources,
                "softconsole_launch": (
                    {
                        "filepath": self.launch_path,
                        "profile": self.launch_profile,
                        "notes": list(self.launch_notes),
                    }
                    if self.launch_path
                    else None
                ),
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
        smp_enabled = self._has_mpfs_override()
        cfg_speed_khz: Optional[int] = None
        live_speed_khz: Optional[int] = None

        hints: Dict[str, Any] = {
            "ocd_host": self.ocd_host,
            "ocd_port": self.ocd_port,
            "adapter_driver": None,
            "cfg_adapter_speed_khz": None,
            "override_jtag_speed_khz": self.jtag_speed_khz,
            "live_adapter_speed_khz": None,
            "adapter_speed_khz": None,
            "mpfs_device_override": self._has_mpfs_override(),
            "transport": None,
            "prefer_sba": None,
            "mem_access_order": None,
            "non_sba_micro_halt_required": True,
            "live_ocd_queried": False,
        }

        # Check Extra OCD Cmds for inline 'adapter speed <khz>' as well
        if self.extra_ocd_cmds:
            m_ext_spd = re.search(r"\badapter\s+speed\s+(\d+)\b", self.extra_ocd_cmds)
            if m_ext_spd and self.jtag_speed_khz is None:
                cfg_speed_khz = int(m_ext_spd.group(1))

        cfg_files = self._collect_configured_cfg_files()
        for idx, fp in enumerate(cfg_files):
            try:
                with open(fp, "r", encoding="utf-8", errors="ignore") as f:
                    raw_cfg = f.read()
                if include_cfg_text and idx == 0:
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
                        cfg_speed_khz = int(m_spd.group(1))
                    m_tr = re.match(r"^transport\s+select\s+(\S+)", line)
                    if m_tr:
                        hints["transport"] = m_tr.group(1)
                    m_tc = re.match(r"^target\s+create\s+(\S+)\s+(\S+)", line)
                    if m_tc and not m_tc.group(1).startswith("$") and m_tc.group(1) not in parsed_targets:
                        parsed_targets.append(m_tc.group(1))
                    if re.match(r"^target\s+smp\b", line):
                        smp_enabled = True
                    m_sba = re.match(r"^riscv\s+set_prefer_sba\s+(\S+)", line)
                    if m_sba:
                        hints["prefer_sba"] = m_sba.group(1).lower() in ("on", "1", "true", "yes")
                    m_ma = re.match(r"^riscv\s+set_mem_access\s+(.+)$", line)
                    if m_ma:
                        order = m_ma.group(1).split()
                        hints["mem_access_order"] = order
                        hints["non_sba_micro_halt_required"] = ("sysbus" not in [x.lower() for x in order])
            except Exception as e:
                return {
                    "ok": False,
                    "cfg_path": fp,
                    "targets": [],
                    "current_target": None,
                    "smp_enabled": False,
                    "hart_indicator": self.get_hart_indicator_status(),
                    "openocd_launch_config": self.get_openocd_launch_config(),
                    "sba_or_access_hints": hints,
                    "cfg_text": None,
                    "error": f"Failed reading OpenOCD config '{fp}': {e}",
                }

        hints["cfg_adapter_speed_khz"] = cfg_speed_khz
        hart_status = self.get_hart_indicator_status()

        with self.jtag_lock:
            try:
                with self._open_ocd_session(
                    target_hart=target_hart, timeout=1.8, connect_timeout=0.3, force_probe=True
                ) as (ocd, live_hart_status):
                    hart_status = live_hart_status
                    spd_raw = (ocd.send("adapter speed") or "").strip()
                    m_live_spd = re.search(r"(\d+)", spd_raw)
                    if m_live_spd:
                        live_speed_khz = int(m_live_spd.group(1))
                    hints["live_ocd_queried"] = True
            except Exception as e:
                hints["live_ocd_note"] = f"OpenOCD port {self.ocd_port} not currently connected ({e})"

        hints["live_adapter_speed_khz"] = live_speed_khz
        hints["adapter_speed_khz"] = live_speed_khz or self.jtag_speed_khz or cfg_speed_khz

        if (
            self.jtag_speed_khz is not None
            and live_speed_khz is not None
            and live_speed_khz != self.jtag_speed_khz
        ):
            hints["jtag_speed_sync_note"] = (
                f"Configured pre-start override is {self.jtag_speed_khz} kHz, while running OpenOCD "
                f"is at {live_speed_khz} kHz (restart OpenOCD in GUI/CLI to apply pre-start overrides)."
            )

        if hints["prefer_sba"] is True and hints["mem_access_order"] is None:
            hints["non_sba_micro_halt_required"] = False

        final_targets = hart_status["known_targets"] or parsed_targets
        current_target = hart_status["active_hart"] or (
            normalize_hart_spec(target_hart) if target_hart else self.target_hart
        ) or (final_targets[0] if final_targets else None)

        return {
            "ok": True,
            "cfg_path": self.ocd_cfg_path,
            "targets": final_targets,
            "current_target": current_target,
            "smp_enabled": smp_enabled,
            "hart_indicator": hart_status,
            "openocd_launch_config": self.get_openocd_launch_config(),
            "softconsole_launch": (
                {
                    "filepath": self.launch_path,
                    "profile": self.launch_profile,
                    "notes": list(self.launch_notes),
                }
                if self.launch_path
                else None
            ),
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
                        "c_type": format_c_type(types, t_ref, self.volatile_dies, self.const_dies)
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
                matched_funcs.append(
                    {"name": fname, "addr": faddr, "file_line": self.addr_to_line.get(int(faddr, 16))}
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
                members_out = [
                    {
                        "name": m_name or "<anon>",
                        "offset": m_off,
                        "c_type": format_c_type(types, m_tref, self.volatile_dies, self.const_dies),
                        "byte_size": get_dwarf_type_size(types, m_tref) if m_tref is not None else None,
                        "bit_size": m_bits,
                    }
                    for m_name, m_off, m_tref, m_bits in t.get("members", [])
                ]
                matched_structs.append(
                    {"kind": t["kind"], "name": sname, "byte_size": t.get("byte_size", 0), "members": members_out}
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

            t_info = resolve_expression_type_info(expr, self.elf_info, self.volatile_dies, self.const_dies)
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
            "matches": {"vars": matched_vars, "funcs": matched_funcs, "structs": matched_structs},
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

        if function_name and target_pc is None and not file_line:
            fn_clean = function_name.strip()
            fn_hex = self.func_symbols.get(fn_clean)
            if fn_hex is None and fn_clean in self.lst_meta.get("func_entries", {}):
                fn_hex = f"0x{self.lst_meta['func_entries'][fn_clean]:08X}"
            if fn_hex is not None:
                target_pc = int(fn_hex, 16)
                enclosing_fn = fn_clean
            else:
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
            bkey = f"{os.path.basename(target_file_hint.replace('\\', '/'))}:{focus_line}"
            if bkey in self.lst_table and target_pc is None:
                target_pc = int(self.lst_table[bkey], 16)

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
            line_to_src = self.lst_meta["line_to_src"]
            for ln in range(max(1, focus_line - radius), focus_line + radius + 1):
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

        ref_globals: List[str] = []
        unmapped_idents: List[str] = []
        seen_g: set = set()
        seen_u: set = set()

        for row in window:
            code_clean = re.sub(r"\".*?\"", "", re.sub(r"//.*$", "", row["code"]))
            for tok in re.findall(r"\b[a-zA-Z_]\w*\b", code_clean):
                if tok in C_KEYWORDS:
                    continue
                if tok in self.var_symbols or tok in self.func_symbols or tok in self.symbol_table:
                    if tok not in seen_g:
                        seen_g.add(tok)
                        ref_globals.append(tok)
                elif tok not in seen_u:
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