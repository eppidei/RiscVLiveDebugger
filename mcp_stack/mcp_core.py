# mcp_core.py
"""
Live JTAG & Waveform Engine for the RISC-V Live Debugger MCP server (Groups B, C & D):
  Group B — Live Target Status & Coherent Reads:
    5. get_target_status
    6. read_target_values
  Group C — Waveform Capture & Deterministic Post-Analysis:
    7. capture_memory_buffer
    8. capture_time_series
    9. analyze_waveform
  Group D — Policy-Gated Supervisor Write & Rollback:
    10. write_target_values
    11. rollback_target_writes
"""
from __future__ import annotations

import math
import re
import time
from collections import OrderedDict, deque
from typing import Any, Dict, List, Optional, Sequence, Tuple, Union

from core.bp_condition import (
    ConditionCompileError,
    ConditionEvalError,
    compile_bp_condition,
)
from core.elf_dwarf import execute_address_plan, plan_c_expression
from core.ocd_backend import (
    OpenOCDSession,
    format_ocd_read_cmd,
    format_ocd_write_cmd,
    inspect_halted_execution_context,
    read_riscv_reg,
)
from core.read_trigger import (
    TRIG_CONDITIONS,
    evaluate_sample_trigger,
    normalize_trigger_condition,
    parse_pre_trigger_count,
    parse_trigger_level,
)
from core.waveform_analysis import (
    analyze_capture,
    compute_basic_summary,
    downsample_preview,
    export_capture_csv,
    unwrap_ring_buffer,
)
from mcp_stack.mcp_context import DebuggerContextBase
from mcp_stack.mcp_support import (
    CONCRETE_VAR_TYPES,
    WritePolicy,
    decode_raw_word,
    encode_value_to_raw,
    extract_bitfields,
    json_safe,
    parse_ocd_md_words,
    resolve_expression_type_info,
    var_type_elem_bytes,
)


class HeadlessDebuggerCore(DebuggerContextBase):
    """
    Stateful headless RISC-V debug & analysis coordinator.
    Inherits Group A context, Extra OCD Args, JTAG Clock overrides, and Global Hart
    discovery/fallback from `DebuggerContextBase` (`mcp_context.py`).
    """

    MAX_READS_PER_HALT = 16
    MAX_WORDS_PER_SLICE = 128
    MAX_HALT_SLICE_MS = 450.0
    HALT_BREATHER_S = 0.003
    MAX_JTAG_DUTY_FRAC = 0.65
    MAX_STORED_CAPTURES = 64
    DEFAULT_TRIGGER_TIMEOUT_S = 5.0
    MAX_TRIGGER_TIMEOUT_S = 25.0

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
        self._captures: "OrderedDict[str, Dict[str, Any]]" = OrderedDict()
        self._capture_seq = 0
        self._tx_seq = 0
        self._transactions: List[Dict[str, Any]] = []
        self._initial_baseline: Dict[str, Dict[str, Any]] = {}

        super().__init__(
            write_policy=write_policy,
            ocd_host=ocd_host,
            ocd_port=ocd_port,
            target_hart=target_hart,
            extra_ocd_cmds=extra_ocd_cmds,
            jtag_speed_khz=jtag_speed_khz,
            ocd_exe_path=ocd_exe_path,
            context_snapshot_path=context_snapshot_path,
            auto_start_openocd=auto_start_openocd,
        )

    def _sync_hart_indicator_state(
        self, hart_status: Dict[str, Any], raw_state: str
    ) -> Dict[str, Any]:
        """Refreshes the hart indicator's live state from an in-flight `curstate` query."""
        st_clean = (raw_state or "").strip().lower() or hart_status.get("state") or "unknown"
        updated = dict(hart_status)
        updated["state"] = st_clean
        active = updated.get("active_hart")
        if active:
            t_states = dict(updated.get("target_states") or {})
            t_states[active] = st_clean
            updated["target_states"] = t_states
        if self._last_hart_event and self._last_hart_event.get("active_hart") == active:
            self._last_hart_event["state"] = st_clean
            if active and isinstance(self._last_hart_event.get("states"), dict):
                self._last_hart_event["states"][active] = st_clean
        return updated

    @staticmethod
    def _query_active_triggers(ocd: OpenOCDSession) -> List[Dict[str, Any]]:
        triggers: List[Dict[str, Any]] = []
        bp_out = ocd.send("bp") or ""
        for line in bp_out.splitlines():
            m = re.search(r"0x([0-9a-fA-F]+)\s*,\s*(0x[0-9a-fA-F]+|\d+)", line)
            if m:
                addr_int = int(m.group(1), 16)
                triggers.append({"kind": "breakpoint", "addr": f"0x{addr_int:08X}", "raw": line.strip()})
            else:
                m2 = re.match(r"^\s*0x([0-9a-fA-F]+)\b", line)
                if m2:
                    addr_int = int(m2.group(1), 16)
                    triggers.append({"kind": "breakpoint", "addr": f"0x{addr_int:08X}", "raw": line.strip()})

        wp_out = ocd.send("wp") or ""
        for line in wp_out.splitlines():
            m_wp = re.search(
                r"address:\s*0x([0-9a-fA-F]+).*?(?:len|length):\s*(0x[0-9a-fA-F]+|\d+).*?(?:r/w|type|access)\s*[:=]?\s*([rwa0-9]+)",
                line,
                re.IGNORECASE,
            )
            if m_wp:
                addr_int = int(m_wp.group(1), 16)
                triggers.append(
                    {
                        "kind": "watchpoint",
                        "addr": f"0x{addr_int:08X}",
                        "access": m_wp.group(3).lower(),
                        "raw": line.strip(),
                    }
                )
            else:
                m2 = re.search(r"0x([0-9a-fA-F]+)", line)
                if m2 and any(k in line.lower() for k in ("watch", "r/w", "len")):
                    addr_int = int(m2.group(1), 16)
                    triggers.append({"kind": "watchpoint", "addr": f"0x{addr_int:08X}", "raw": line.strip()})
        return triggers

    # =====================================================================
    # GROUP B — LIVE TARGET STATUS & READS (TOOLS #5 - #6)
    # =====================================================================

    def _compile_and_eval_conditions_on_ocd(
        self,
        ocd: OpenOCDSession,
        conditions: Sequence[str],
        was_running: bool,
    ) -> List[Dict[str, Any]]:
        """Evaluates 1..16 zero-eval() C/register condition expressions on an open OpenOCD session."""
        cleaned = [str(c).strip() for c in conditions if str(c).strip()][:16]
        if not cleaned:
            return []

        compiled_items: List[Tuple[str, Any, Optional[str]]] = []
        for expr_s in cleaned:
            try:
                comp = compile_bp_condition(expr_s, self)
                compiled_items.append((expr_s, comp, None))
            except ConditionCompileError as ce:
                compiled_items.append((expr_s, None, str(ce)))

        need_jtag = any(comp is not None for _, comp, _ in compiled_items)
        results: List[Dict[str, Any]] = []
        halted_temporarily = False
        try:
            if need_jtag and was_running:
                ocd.send("halt; wait_halt")
                halted_temporarily = True

            for expr_s, comp, comp_err in compiled_items:
                if comp is None:
                    results.append(
                        {
                            "expr": expr_s,
                            "ok": False,
                            "matched": None,
                            "observed": {},
                            "targets": None,
                            "error": comp_err or "Empty condition.",
                        }
                    )
                    continue
                try:
                    matched, obs = comp.evaluate(ocd, hit_count=1)
                    results.append(
                        {
                            "expr": expr_s,
                            "ok": True,
                            "matched": bool(matched),
                            "observed": obs,
                            "targets": comp.describe_targets(),
                            "error": None,
                        }
                    )
                except ConditionEvalError as ee:
                    results.append(
                        {
                            "expr": expr_s,
                            "ok": False,
                            "matched": None,
                            "observed": {},
                            "targets": comp.describe_targets(),
                            "error": str(ee),
                        }
                    )
        finally:
            if halted_temporarily:
                ocd.send("resume")
        return results

    def evaluate_conditions(
        self,
        conditions: Sequence[str],
        target_hart: Optional[str] = None,
    ) -> Dict[str, Any]:
        """
        Read-only evaluator for 1..16 C/Python boolean expressions over DWARF globals,
        struct/pointer chains, raw memory (*0xAddr / mem32()), and RISC-V registers ($pc, $ra, $sp, $a0..$a7).
        Preserves halted state if target is already halted; briefly micro-halts if target is running.
        """
        self._refresh_if_recompiled()
        if not conditions:
            return {"ok": False, "evaluations": [], "error": "conditions list cannot be empty."}
        with self.jtag_lock:
            try:
                with self._open_ocd_session(target_hart=target_hart, timeout=3.0) as (ocd, hart_status):
                    raw_state = (ocd.send("[target current] curstate") or "").strip().lower()
                    hart_ind = self._sync_hart_indicator_state(hart_status, raw_state)
                    was_running = "halted" not in raw_state
                    evals = self._compile_and_eval_conditions_on_ocd(ocd, conditions, was_running=was_running)
                    return json_safe(
                        {
                            "ok": True,
                            "target_hart": hart_ind.get("active_hart"),
                            "hart_indicator": hart_ind,
                            "target_was_running": was_running,
                            "evaluations": evals,
                            "error": None,
                        }
                    )
            except Exception as e:
                return {
                    "ok": False,
                    "target_hart": target_hart or self.target_hart,
                    "hart_indicator": self.get_hart_indicator_status(),
                    "evaluations": [],
                    "error": f"Condition evaluation failed: {e}",
                }

    def get_target_status(
        self,
        include_halt_source_window: bool = True,
        target_hart: Optional[str] = None,
        evaluate_conditions: Optional[Sequence[str]] = None,
    ) -> Dict[str, Any]:
        self._refresh_if_recompiled()
        with self.jtag_lock:
            try:
                with self._open_ocd_session(
                    target_hart=target_hart, timeout=2.5, connect_timeout=0.35, force_probe=True
                ) as (ocd, hart_status):
                    raw_state = (ocd.send("[target current] curstate") or "").strip().lower()
                    hart_ind = self._sync_hart_indicator_state(hart_status, raw_state)
                    cur_hart = hart_ind.get("active_hart") or "default"
                    triggers = self._query_active_triggers(ocd)
                    trigger_addrs = [t["addr"] for t in triggers]
                    was_running = "halted" not in raw_state
                    cond_evals = (
                        self._compile_and_eval_conditions_on_ocd(ocd, evaluate_conditions, was_running=was_running)
                        if evaluate_conditions
                        else None
                    )

                    if was_running:
                        out_running: Dict[str, Any] = {
                            "ok": True,
                            "connected": True,
                            "target_hart": cur_hart,
                            "hart_indicator": hart_ind,
                            "state": raw_state or "unknown",
                            "active_hw_triggers": trigger_addrs,
                            "active_hw_triggers_detail": triggers,
                            "halt_context": None,
                            "error": None,
                        }
                        if cond_evals is not None:
                            out_running["condition_evaluations"] = cond_evals
                        return out_running

                    exec_ctx = inspect_halted_execution_context(
                        ocd,
                        func_symbols=self.func_symbols,
                        addr_to_line=self.addr_to_line,
                        lst_meta=self.lst_meta,
                    )
                    sp_int = read_riscv_reg(ocd, "sp")
                    pc_hex = exec_ctx["pc_hex"]
                    ra_hex = f"0x{exec_ctx['ra']:08X}" if exec_ctx.get("ra") is not None else None
                    sp_hex = f"0x{sp_int:08X}" if sp_int is not None else None

                    src_win: List[Dict[str, Any]] = []
                    ref_var_snapshot: Dict[str, Any] = {}
                    if include_halt_source_window and (exec_ctx.get("line_key") or exec_ctx.get("pc")):
                        src_res = self.inspect_source_context(
                            file_line=exec_ctx.get("line_key"),
                            pc_addr=pc_hex,
                            context_lines=6,
                        )
                        if src_res.get("ok"):
                            src_win = src_res["source_window"]
                            for gsym in src_res.get("referenced_global_symbols", []):
                                if gsym not in self.var_symbols or len(ref_var_snapshot) >= 8:
                                    continue
                                t_info = resolve_expression_type_info(
                                    gsym, self.elf_info, self.volatile_dies, self.const_dies
                                )
                                vt = t_info.get("scalar_var_type")
                                if not vt and t_info.get("resolved_kind") in ("array", "struct", "union"):
                                    continue
                                vt = vt or "uint32"
                                eb = var_type_elem_bytes(vt)
                                vaddr = self.var_symbols[gsym]
                                if min(eb, 4) > 1 and (int(vaddr, 16) % min(eb, 4)) != 0:
                                    continue
                                words = parse_ocd_md_words(ocd.send(format_ocd_read_cmd(vaddr, bits=eb * 8)), bits=eb * 8)
                                if words:
                                    ref_var_snapshot[gsym] = decode_raw_word(words[0], vt)

                    advisory = self._build_advisory_break_correlation(
                        exec_ctx=exec_ctx,
                        triggers=triggers,
                        ref_var_snapshot=ref_var_snapshot,
                        active_hart=cur_hart,
                    )

                    halt_context = {
                        "hart": cur_hart,
                        "pc": pc_hex,
                        "ra": ra_hex,
                        "sp": sp_hex,
                        "function": exec_ctx.get("func_label") or None,
                        "file_line": exec_ctx.get("line_key"),
                        "src_line": exec_ctx.get("src_text"),
                        "asm": exec_ctx.get("asm_text"),
                        "insn_kind": exec_ctx.get("insn_kind"),
                        "next_preview": exec_ctx.get("next_preview_text"),
                        "source_window": src_win,
                        "advisory_break_correlation": advisory,
                    }

                    out_halted: Dict[str, Any] = {
                        "ok": True,
                        "connected": True,
                        "target_hart": cur_hart,
                        "hart_indicator": hart_ind,
                        "state": raw_state,
                        "active_hw_triggers": trigger_addrs,
                        "active_hw_triggers_detail": triggers,
                        "halt_context": halt_context,
                        "error": None,
                    }
                    if cond_evals is not None:
                        out_halted["condition_evaluations"] = cond_evals
                    return out_halted
            except Exception as e:
                return {
                    "ok": False,
                    "connected": False,
                    "target_hart": target_hart or self.target_hart,
                    "hart_indicator": self.get_hart_indicator_status(),
                    "state": "disconnected",
                    "active_hw_triggers": [],
                    "halt_context": None,
                    "error": f"OpenOCD connection failed ({self.ocd_host}:{self.ocd_port}): {e}",
                }

    def _build_advisory_break_correlation(
        self,
        exec_ctx: Dict[str, Any],
        triggers: List[Dict[str, Any]],
        ref_var_snapshot: Dict[str, Any],
        active_hart: str,
    ) -> Dict[str, Any]:
        pc_hex = exec_ctx["pc_hex"]
        matched_trig = next(
            (t for t in triggers if t.get("kind") == "breakpoint" and t.get("addr", "").upper() == pc_hex.upper()),
            None,
        )
        watch_trigs = [t for t in triggers if t.get("kind") == "watchpoint"]

        next_over = exec_ctx.get("next_over_pc")
        next_over_hex = f"0x{next_over:08X}" if isinstance(next_over, int) else None
        next_line = self.addr_to_line.get(next_over) if isinstance(next_over, int) else None

        if next_line:
            rec_trigger = {
                "type": "line",
                "target": next_line,
                "access": None,
                "resolved_addr": next_over_hex,
            }
            rationale = (
                f"Hart '{active_hart}' is halted at {exec_ctx.get('line_key') or pc_hex}; human can step in GUI or arm "
                f"a hardware line breakpoint at {next_line} ({next_over_hex}) to verify post-line state."
            )
        elif exec_ctx.get("func_base"):
            fn = exec_ctx["func_base"]
            rec_trigger = {
                "type": "func",
                "target": fn,
                "access": None,
                "resolved_addr": self.func_symbols.get(fn),
            }
            rationale = f"Hart '{active_hart}' is halted inside '{exec_ctx.get('func_label')}'; human retains step/resume control."
        else:
            rec_trigger = {"type": None, "target": pc_hex, "access": None, "resolved_addr": pc_hex}
            rationale = f"Hart '{active_hart}' is halted at raw unmapped PC; load .elf/.lst for C line correlation."

        if matched_trig:
            stop_reason = f"PC matches active hardware breakpoint at {pc_hex}."
        elif watch_trigs:
            wp_addrs = ", ".join(w["addr"] for w in watch_trigs)
            stop_reason = f"Halted with active data watchpoint(s) armed at [{wp_addrs}] (or manual halt/step)."
        else:
            stop_reason = "Manual halt, SMP group halt, or single-step pause (no active trigger at current PC)."

        return {
            "mode": "advisory_only",
            "recommended_trigger": rec_trigger,
            "rationale": rationale,
            "halt_snapshot": {
                "hart": active_hart,
                "stop_correlation": stop_reason,
                "matched_hw_breakpoint": matched_trig["addr"] if matched_trig else None,
                "active_watchpoints": [w["addr"] for w in watch_trigs],
                "pc": pc_hex,
                "function": exec_ctx.get("func_label") or None,
                "file_line": exec_ctx.get("line_key"),
                "referenced_global_values": json_safe(ref_var_snapshot),
            },
        }

    def _prepare_read_item(self, raw_item: Union[str, Dict[str, Any]]) -> Dict[str, Any]:
        if isinstance(raw_item, str):
            item = {"expr": raw_item, "var_type": "auto", "frac_bits": 0, "bitfields": None}
        elif isinstance(raw_item, dict):
            item = {
                "expr": str(raw_item.get("expr", "")).strip(),
                "var_type": str(raw_item.get("var_type", "auto") or "auto").strip().lower(),
                "frac_bits": int(raw_item.get("frac_bits", 0) or 0),
                "bitfields": raw_item.get("bitfields"),
            }
        else:
            raise ValueError(f"Invalid ReadItem: {raw_item!r}")

        expr = item["expr"]
        if not expr:
            return {**item, "ok": False, "status": "ERR", "error": "Empty expression."}

        req_vt = item["var_type"]
        if req_vt != "auto" and req_vt not in CONCRETE_VAR_TYPES:
            return {
                **item,
                "ok": False,
                "status": "ERR",
                "error": f"Unsupported var_type '{req_vt}'. Allowed: auto, {', '.join(CONCRETE_VAR_TYPES)}",
            }

        t_info = resolve_expression_type_info(expr, self.elf_info, self.volatile_dies, self.const_dies)
        eff_vt = req_vt if req_vt != "auto" else (t_info.get("scalar_var_type") or "uint32")
        eb = var_type_elem_bytes(eff_vt)

        plan, err = plan_c_expression(
            expr,
            symbol_table=self.symbol_table,
            var_symbols=self.var_symbols,
            func_symbols=self.func_symbols,
            elem_bytes=eb,
            lst_table=self.lst_table,
            elf_info=self.elf_info,
        )
        if not plan:
            return {**item, "var_type": eff_vt, "ok": False, "status": "ERR", "error": err}

        if req_vt == "auto" and t_info.get("scalar_var_type") is None and plan.get("suggested_type"):
            eff_vt = plan["suggested_type"]
            eb = var_type_elem_bytes(eff_vt)

        access_align = min(eb, 4)
        if plan["is_static"] and access_align > 1 and (int(plan["static_addr"], 16) % access_align) != 0:
            return {
                **item,
                "var_type": eff_vt,
                "ok": False,
                "status": "UNALIGNED",
                "resolved_addr": plan["static_addr"],
                "error": f"Address {plan['static_addr']} is not {access_align}-byte aligned for {eff_vt}.",
            }

        cmd = "mdb" if eb == 1 else ("mdh" if eb == 2 else ("mdw2" if eb == 8 else "mdw"))
        return {**item, "ok": True, "var_type": eff_vt, "elem_bytes": eb, "mem_cmd": cmd, "plan": plan}

    def read_target_values(
        self,
        items: Sequence[Union[str, Dict[str, Any]]],
        target_hart: Optional[str] = None,
    ) -> Dict[str, Any]:
        self._refresh_if_recompiled()
        if not items or len(items) > 32:
            return {
                "ok": False,
                "target_was_running": None,
                "halt_slices": 0,
                "jtag_elapsed_ms": 0.0,
                "results": [],
                "error": "items must contain between 1 and 32 ReadItems.",
            }

        prepared = [self._prepare_read_item(it) for it in items]
        if not any(p.get("ok") for p in prepared):
            results_err = [
                {
                    "expr": p["expr"],
                    "status": p.get("status", "ERR"),
                    "resolved_addr": p.get("resolved_addr"),
                    "var_type": p.get("var_type"),
                    "raw_hex": None,
                    "value": None,
                    "bitfields": None,
                    "error": p.get("error"),
                }
                for p in prepared
            ]
            return {
                "ok": False,
                "target_was_running": None,
                "halt_slices": 0,
                "jtag_elapsed_ms": 0.0,
                "results": results_err,
                "error": prepared[0].get("error") if prepared else "No valid expressions.",
            }

        unique_static: List[Tuple[str, str]] = []
        seen_static: set = set()
        dyn_indices: List[int] = []
        for idx, p in enumerate(prepared):
            if not p.get("ok"):
                continue
            if p["plan"]["is_static"]:
                key = (p["plan"]["static_addr"], p["mem_cmd"])
                if key not in seen_static:
                    seen_static.add(key)
                    unique_static.append(key)
            else:
                dyn_indices.append(idx)

        static_raw_out: Dict[Tuple[str, str], str] = {}
        dyn_raw_out: Dict[int, Tuple[Optional[str], Optional[str], str]] = {}
        halt_slices = 0
        was_running = False
        hart_ind = self.get_hart_indicator_status()

        with self.jtag_lock:
            t_jtag0 = time.perf_counter()
            try:
                total_ops = len(unique_static) + 2 * len(dyn_indices)
                with self._open_ocd_session(
                    target_hart=target_hart, timeout=max(2.5, 1.5 + total_ops * 0.05)
                ) as (ocd, hart_status):
                    state = (ocd.send("[target current] curstate") or "").strip().lower()
                    hart_ind = self._sync_hart_indicator_state(hart_status, state)
                    was_running = "halted" not in state

                    def _send_scalar_read(cmd_tok: str, addr_s: str) -> str:
                        return ocd.send(f"mdw {addr_s} 2" if cmd_tok == "mdw2" else f"{cmd_tok} {addr_s}")

                    if not was_running:
                        for addr, cmd in unique_static:
                            static_raw_out[(addr, cmd)] = _send_scalar_read(cmd, addr)
                        for d_idx in dyn_indices:
                            p = prepared[d_idx]
                            a_hex, p_err = execute_address_plan(p["plan"], ocd, final_align=min(p["elem_bytes"], 4))
                            resp = _send_scalar_read(p["mem_cmd"], a_hex) if a_hex else ""
                            dyn_raw_out[d_idx] = (a_hex, p_err, resp)
                    else:
                        currently_halted = False
                        slice_ops = 0
                        slice_t0 = 0.0

                        def _close_slice() -> None:
                            nonlocal currently_halted
                            if currently_halted:
                                ocd.send("resume")
                                currently_halted = False

                        def _open_slice(ops_needed: int = 1) -> None:
                            nonlocal currently_halted, halt_slices, slice_ops, slice_t0
                            if currently_halted:
                                held_ms = (time.perf_counter() - slice_t0) * 1000.0
                                if (slice_ops + ops_needed) > self.MAX_READS_PER_HALT or held_ms >= self.MAX_HALT_SLICE_MS:
                                    _close_slice()
                            if not currently_halted:
                                if halt_slices > 0:
                                    time.sleep(self.HALT_BREATHER_S)
                                ocd.send("halt; wait_halt")
                                currently_halted = True
                                halt_slices += 1
                                slice_ops = 0
                                slice_t0 = time.perf_counter()

                        try:
                            for addr, cmd in unique_static:
                                _open_slice(1)
                                static_raw_out[(addr, cmd)] = _send_scalar_read(cmd, addr)
                                slice_ops += 1
                            for d_idx in dyn_indices:
                                p = prepared[d_idx]
                                ops_est = 1 + sum(1 for s in p["plan"]["steps"] if s[0] == "deref")
                                _open_slice(min(ops_est, self.MAX_READS_PER_HALT))
                                a_hex, p_err = execute_address_plan(p["plan"], ocd, final_align=min(p["elem_bytes"], 4))
                                resp = _send_scalar_read(p["mem_cmd"], a_hex) if a_hex else ""
                                dyn_raw_out[d_idx] = (a_hex, p_err, resp)
                                slice_ops += ops_est
                        finally:
                            _close_slice()
            except Exception as e:
                return {
                    "ok": False,
                    "target_hart": target_hart or self.target_hart,
                    "hart_indicator": self.get_hart_indicator_status(),
                    "target_was_running": was_running,
                    "halt_slices": halt_slices,
                    "jtag_elapsed_ms": round((time.perf_counter() - t_jtag0) * 1000.0, 2),
                    "results": [],
                    "error": f"JTAG read failed: {e}",
                }
            jtag_ms = round((time.perf_counter() - t_jtag0) * 1000.0, 2)

        results: List[Dict[str, Any]] = []
        for idx, p in enumerate(prepared):
            if not p.get("ok"):
                results.append(
                    {
                        "expr": p["expr"],
                        "status": p.get("status", "ERR"),
                        "resolved_addr": p.get("resolved_addr"),
                        "var_type": p.get("var_type"),
                        "raw_hex": None,
                        "value": None,
                        "bitfields": None,
                        "error": p.get("error"),
                    }
                )
                continue

            vt = p["var_type"]
            bits = var_type_elem_bytes(vt) * 8
            nibbles = bits // 4
            if p["plan"]["is_static"]:
                res_addr = p["plan"]["static_addr"]
                raw_resp = static_raw_out.get((res_addr, p["mem_cmd"]), "")
                p_err = None
            else:
                res_addr, p_err, raw_resp = dyn_raw_out.get(idx, (None, "ERR", ""))

            if p_err in ("NULL", "UNALIGNED", "ERR") or not res_addr:
                results.append(
                    {
                        "expr": p["expr"],
                        "status": p_err or "ERR",
                        "resolved_addr": res_addr,
                        "var_type": vt,
                        "raw_hex": None,
                        "value": None,
                        "bitfields": None,
                    }
                )
                continue

            words = parse_ocd_md_words(raw_resp, bits=bits)
            if not words:
                results.append(
                    {
                        "expr": p["expr"],
                        "status": "PARSE_ERR",
                        "resolved_addr": res_addr,
                        "var_type": vt,
                        "raw_hex": None,
                        "value": None,
                        "bitfields": None,
                    }
                )
                continue

            raw_word = words[0] & ((1 << bits) - 1)
            val = decode_raw_word(raw_word, vt, frac_bits=p["frac_bits"])
            bf_map = extract_bitfields(raw_word, bits, p.get("bitfields"))
            rec_out: Dict[str, Any] = {
                "expr": p["expr"],
                "status": "OK",
                "resolved_addr": res_addr,
                "var_type": vt,
                "raw_hex": f"0x{raw_word:0{nibbles}X}",
                "value": val,
                "bitfields": bf_map,
            }
            if bits == 64 and isinstance(val, int):
                rec_out["value_str"] = str(val)
            results.append(rec_out)

        return json_safe(
            {
                "ok": True,
                "target_hart": hart_ind.get("active_hart"),
                "hart_indicator": hart_ind,
                "target_was_running": was_running,
                "halt_slices": halt_slices,
                "jtag_elapsed_ms": jtag_ms,
                "results": results,
                "error": None,
            }
        )

    # =====================================================================
    # GROUP C — WAVEFORM CAPTURE & POST-ANALYSIS (TOOLS #7 - #9)
    # =====================================================================

    def _register_capture(self, record: Dict[str, Any]) -> str:
        self._capture_seq += 1
        cap_id = f"cap_{self._capture_seq:03d}"
        record["capture_id"] = cap_id
        self._captures[cap_id] = record
        while len(self._captures) > self.MAX_STORED_CAPTURES:
            self._captures.popitem(last=False)
        return cap_id

    def capture_memory_buffer(
        self,
        base_expr: str,
        count: Optional[int] = None,
        var_type: str = "auto",
        frac_bits: int = 0,
        sample_rate_hz: Optional[float] = None,
        ring_head_expr: Optional[str] = None,
        save_csv_path: Optional[str] = None,
        target_hart: Optional[str] = None,
    ) -> Dict[str, Any]:
        self._refresh_if_recompiled()
        expr_clean = (base_expr or "").strip()
        if not expr_clean:
            return {"ok": False, "capture_id": None, "error": "base_expr cannot be empty."}

        req_vt = (var_type or "auto").strip().lower()
        if req_vt != "auto" and req_vt not in CONCRETE_VAR_TYPES:
            return {"ok": False, "capture_id": None, "error": f"Unsupported var_type '{var_type}'."}

        t_info = resolve_expression_type_info(expr_clean, self.elf_info, self.volatile_dies, self.const_dies)
        eff_vt = req_vt if req_vt != "auto" else (t_info.get("elem_var_type") or t_info.get("scalar_var_type") or "uint32")

        eff_count = count if count is not None else t_info.get("array_count")
        if eff_count is None:
            return {
                "ok": False,
                "capture_id": None,
                "error": (
                    f"Could not infer array element count for '{expr_clean}' from DWARF — "
                    "pass an explicit `count` (1..16384)."
                ),
            }
        eff_count = int(eff_count)
        if eff_count < 1 or eff_count > 16384:
            return {"ok": False, "capture_id": None, "error": f"count must be in 1..16384 (got {eff_count})."}

        eb = var_type_elem_bytes(eff_vt)
        plan, err = plan_c_expression(
            expr_clean,
            symbol_table=self.symbol_table,
            var_symbols=self.var_symbols,
            func_symbols=self.func_symbols,
            elem_bytes=eb,
            lst_table=self.lst_table,
            elf_info=self.elf_info,
        )
        if not plan:
            return {"ok": False, "capture_id": None, "error": err}

        is_top_ptr_buffer = (
            t_info.get("resolved_kind") == "pointer" and plan["is_static"] and not expr_clean.startswith("&")
        )

        head_prep = self._prepare_read_item(ring_head_expr) if ring_head_expr else None
        if head_prep is not None and not head_prep.get("ok"):
            return {"ok": False, "capture_id": None, "error": f"ring_head_expr error: {head_prep.get('error')}"}

        cmd = "mdb" if eb == 1 else ("mdh" if eb == 2 else "mdw")
        halt_slices = 0
        was_running = False
        ring_head_val: Optional[int] = None
        raw_chunks: List[str] = []
        resolved_base_hex: Optional[str] = None
        hart_ind = self.get_hart_indicator_status()

        with self.jtag_lock:
            dyn_timeout = min(30.0, max(3.0, 1.5 + eff_count * 0.015))
            try:
                with self._open_ocd_session(target_hart=target_hart, timeout=dyn_timeout) as (ocd, hart_status):
                    state = (ocd.send("[target current] curstate") or "").strip().lower()
                    hart_ind = self._sync_hart_indicator_state(hart_status, state)
                    was_running = "halted" not in state

                    def _resolve_base_and_head() -> Optional[str]:
                        nonlocal resolved_base_hex, ring_head_val
                        ptr_sz = int(t_info.get("byte_size") or self.elf_info.get("addr_size", 4) or 4)
                        ptr_align = min(4, ptr_sz) if is_top_ptr_buffer else min(4, eb)
                        a_hex, p_err = execute_address_plan(plan, ocd, final_align=ptr_align)
                        if not a_hex:
                            return f"Base address resolution failed ({p_err})"
                        if is_top_ptr_buffer:
                            n_ptr_words = 2 if ptr_sz == 8 else 1
                            ptr_words = parse_ocd_md_words(ocd.send(f"mdw {a_hex} {n_ptr_words}"))
                            if len(ptr_words) < n_ptr_words:
                                return "Failed reading pointer buffer base address"
                            ptr_addr = ptr_words[0] | ((ptr_words[1] << 32) if n_ptr_words == 2 else 0)
                            if ptr_addr == 0:
                                return "NULL pointer buffer"
                            if min(eb, 4) > 1 and (ptr_addr % min(eb, 4)) != 0:
                                return f"Dereferenced buffer pointer 0x{ptr_addr:08X} is unaligned for {eff_vt}"
                            resolved_base_hex = f"0x{ptr_addr:08X}"
                        else:
                            resolved_base_hex = a_hex

                        if head_prep is not None:
                            h_bits = head_prep["elem_bytes"] * 8
                            ha_hex, hp_err = execute_address_plan(
                                head_prep["plan"], ocd, final_align=min(head_prep["elem_bytes"], 4)
                            )
                            if not ha_hex:
                                return f"ring_head_expr resolution failed ({hp_err})"
                            h_cmd_s = f"mdw {ha_hex} 2" if head_prep["mem_cmd"] == "mdw2" else f"{head_prep['mem_cmd']} {ha_hex}"
                            hw = parse_ocd_md_words(ocd.send(h_cmd_s), bits=h_bits)
                            if not hw:
                                return "Failed reading ring_head_expr value"
                            ring_head_val = int(decode_raw_word(hw[0], head_prep["var_type"]) or 0)
                        return None

                    ocd_total_words = eff_count * 2 if eb == 8 else eff_count
                    ocd_step_bytes = 4 if eb == 8 else eb
                    if not was_running:
                        err_rh = _resolve_base_and_head()
                        if err_rh:
                            return {"ok": False, "capture_id": None, "hart_indicator": hart_ind, "error": err_rh}
                        raw_chunks.append(ocd.send(f"{cmd} {resolved_base_hex} {ocd_total_words}"))
                    else:
                        ocd.send("halt; wait_halt")
                        halt_slices = 1
                        currently_halted = True
                        try:
                            err_rh = _resolve_base_and_head()
                            if err_rh:
                                return {"ok": False, "capture_id": None, "hart_indicator": hart_ind, "error": err_rh}
                            base_int = int(resolved_base_hex, 16)
                            offset = 0
                            slice_cap = (self.MAX_WORDS_PER_SLICE & ~1) if eb == 8 else self.MAX_WORDS_PER_SLICE
                            while offset < ocd_total_words:
                                if not currently_halted:
                                    time.sleep(self.HALT_BREATHER_S)
                                    ocd.send("halt; wait_halt")
                                    currently_halted = True
                                    halt_slices += 1
                                sub_cnt = min(slice_cap, ocd_total_words - offset)
                                sub_addr = f"0x{(base_int + offset * ocd_step_bytes):08X}"
                                raw_chunks.append(ocd.send(f"{cmd} {sub_addr} {sub_cnt}"))
                                offset += sub_cnt
                                if offset < ocd_total_words:
                                    ocd.send("resume")
                                    currently_halted = False
                        finally:
                            if currently_halted:
                                ocd.send("resume")
            except Exception as e:
                return {
                    "ok": False,
                    "capture_id": None,
                    "hart_indicator": self.get_hart_indicator_status(),
                    "error": f"Memory buffer capture failed: {e}",
                }

        all_raw_words = parse_ocd_md_words("\n".join(raw_chunks), bits=eb * 8)
        if not all_raw_words:
            return {
                "ok": False,
                "capture_id": None,
                "hart_indicator": hart_ind,
                "error": "No valid hex words returned from OpenOCD dump.",
            }
        if len(all_raw_words) < eff_count:
            return {
                "ok": False,
                "capture_id": None,
                "hart_indicator": hart_ind,
                "error": f"Truncated OpenOCD memory dump: received {len(all_raw_words)} of {eff_count} requested words.",
            }
        raw_words = all_raw_words[:eff_count]

        decoded_vals: List[Optional[Union[int, float]]] = [
            decode_raw_word(w, eff_vt, frac_bits=int(frac_bits or 0)) for w in raw_words
        ]
        if ring_head_val is not None:
            decoded_vals = unwrap_ring_buffer(decoded_vals, ring_head_val)

        fs = float(sample_rate_hz) if (sample_rate_hz is not None and float(sample_rate_hz) > 0) else None
        duration_s = round(len(decoded_vals) / fs, 6) if fs else None

        ch_dict = {expr_clean: decoded_vals}
        csv_out = None
        if save_csv_path:
            try:
                csv_out = export_capture_csv(save_csv_path, ch_dict, sample_rate_hz=fs)
            except OSError as csv_err:
                csv_out = None
                log_note = f"CSV export failed ({csv_err}); capture stored in memory."
                del log_note

        cap_id = self._register_capture(
            {
                "kind": "memory_buffer",
                "target_hart": hart_ind.get("active_hart"),
                "base_addr": resolved_base_hex,
                "var_type": eff_vt,
                "sample_rate_hz": fs,
                "timestamps_s": None,
                "data": ch_dict,
                "csv_path": csv_out,
            }
        )

        return json_safe(
            {
                "ok": True,
                "capture_id": cap_id,
                "kind": "memory_buffer",
                "target_hart": hart_ind.get("active_hart"),
                "hart_indicator": hart_ind,
                "resolved_base_addr": resolved_base_hex,
                "var_type": eff_vt,
                "channels": [expr_clean],
                "sample_count": len(decoded_vals),
                "sample_rate_hz": fs,
                "duration_s": duration_s,
                "ring_head_index": ring_head_val,
                "is_single_cycle_coherent": (not was_running) or (halt_slices <= 1),
                "halt_slices": halt_slices,
                "summary": compute_basic_summary(decoded_vals),
                "preview_downsampled_32": downsample_preview(decoded_vals, max_points=32),
                "csv_path": csv_out,
                "error": None,
            }
        )

    def capture_time_series(
        self,
        channels: Sequence[Union[str, Dict[str, Any]]],
        num_samples: int = 100,
        interval_ms: int = 100,
        save_csv_path: Optional[str] = None,
        target_hart: Optional[str] = None,
        trigger: Optional[Dict[str, Any]] = None,
    ) -> Dict[str, Any]:
        self._refresh_if_recompiled()
        if not channels or len(channels) > 8:
            return {"ok": False, "capture_id": None, "error": "channels must contain 1..8 ReadItems."}

        n_samp = max(2, min(1000, int(num_samples or 100)))
        eff_interval_ms = max(50, int(interval_ms or 100))

        prepared = [self._prepare_read_item(ch) for ch in channels]
        bad = [p for p in prepared if not p.get("ok")]
        if bad:
            return {"ok": False, "capture_id": None, "error": f"Channel '{bad[0]['expr']}' invalid: {bad[0].get('error')}"}

        ch_names = [p["expr"] for p in prepared]

        # Optional Phase-1 Software Oscilloscope Trigger validation & setup
        trig_enabled = trigger is not None
        canon_cond: Optional[str] = None
        lvl_float: Optional[float] = None
        lvl_mask: Optional[int] = None
        n_pre = 0
        n_post = 0
        eff_timeout_s = self.DEFAULT_TRIGGER_TIMEOUT_S
        timeout_clamped = False
        on_timeout_mode = "abort"
        trig_src_prep: Optional[Dict[str, Any]] = None
        trig_src_expr: Optional[str] = None
        pre_pct_label = "25%"

        if trig_enabled:
            if not isinstance(trigger, dict):
                return {"ok": False, "capture_id": None, "error": "trigger must be a configuration object (or null)."}
            raw_cond = trigger.get("condition", "rising")
            canon_cond = normalize_trigger_condition(raw_cond)
            if not canon_cond:
                return {
                    "ok": False,
                    "capture_id": None,
                    "error": (
                        f"Unsupported trigger condition {raw_cond!r}. "
                        "Use: rising, falling, either, above, below, equal, change, bit_set, bit_rise."
                    ),
                }
            raw_lvl = "" if trigger.get("level") is None else str(trigger.get("level"))
            lvl_ok, lvl_float, lvl_mask, lvl_err = parse_trigger_level(raw_lvl, canon_cond)
            if not lvl_ok:
                return {"ok": False, "capture_id": None, "error": f"Invalid trigger level: {lvl_err}"}

            raw_pre = trigger.get("pre_trigger_pct", 25)
            pre_pct_label = f"{raw_pre}%" if not str(raw_pre).strip().endswith("%") else str(raw_pre).strip()
            n_pre = parse_pre_trigger_count(pre_pct_label, n_samp)
            n_post = max(0, n_samp - n_pre - 1)

            try:
                req_to = float(
                    self.DEFAULT_TRIGGER_TIMEOUT_S if trigger.get("timeout_s") is None else trigger.get("timeout_s")
                )
            except (TypeError, ValueError):
                return {"ok": False, "capture_id": None, "error": f"Invalid trigger timeout_s: {trigger.get('timeout_s')!r}"}
            if req_to <= 0:
                return {"ok": False, "capture_id": None, "error": "trigger timeout_s must be > 0."}
            if req_to > self.MAX_TRIGGER_TIMEOUT_S:
                eff_timeout_s = self.MAX_TRIGGER_TIMEOUT_S
                timeout_clamped = True
            else:
                eff_timeout_s = max(0.1, req_to)

            on_timeout_mode = str(trigger.get("on_timeout") or "abort").strip().lower()
            if on_timeout_mode not in ("abort", "force"):
                return {
                    "ok": False,
                    "capture_id": None,
                    "error": f"Invalid trigger on_timeout {on_timeout_mode!r}. Allowed: 'abort', 'force'.",
                }

            raw_src = str(trigger.get("source_expr") or trigger.get("expr") or "").strip()
            if not raw_src or raw_src.lower() == "self":
                trig_src_prep = prepared[0]
                trig_src_expr = prepared[0]["expr"]
            else:
                trig_src_expr = raw_src
                match_ch = next((p for p in prepared if p["expr"] == raw_src), None)
                if match_ch is not None:
                    trig_src_prep = match_ch
                else:
                    trig_src_prep = self._prepare_read_item(raw_src)
                    if not trig_src_prep.get("ok"):
                        return {
                            "ok": False,
                            "capture_id": None,
                            "error": f"Trigger source_expr '{raw_src}' invalid: {trig_src_prep.get('error')}",
                        }

        series_map: Dict[str, List[Optional[Union[int, float]]]] = {nm: [] for nm in ch_names}
        raw_timestamps: List[float] = []
        total_jtag_s = 0.0
        overrun_streak = 0
        hart_ind = self.get_hart_indicator_status()

        def _poll_single_tick(poll_idx: int) -> Tuple[Optional[str], float, Dict[str, Any], Optional[Tuple[Optional[float], Optional[int]]], float]:
            """Reads all channels (plus optional external trigger source) inside a single coherent JTAG halt."""
            nonlocal hart_ind, total_jtag_s
            ch_vals: Dict[str, Any] = {}
            trig_sample_pair: Optional[Tuple[Optional[float], Optional[int]]] = None
            with self.jtag_lock:
                jtag_t0 = time.perf_counter()
                try:
                    with self._open_ocd_session(target_hart=target_hart, timeout=2.5) as (ocd, hart_status):
                        state = (ocd.send("[target current] curstate") or "").strip().lower()
                        hart_ind = self._sync_hart_indicator_state(hart_status, state)
                        was_running = "halted" not in state
                        if was_running:
                            ocd.send("halt; wait_halt")
                        try:
                            sample_ts = time.perf_counter()
                            static_cache: Dict[Tuple[str, str], List[int]] = {}

                            def _read_prep(p_item: Dict[str, Any]) -> Tuple[Optional[Union[int, float]], Optional[int]]:
                                vt = p_item["var_type"]
                                eb = p_item["elem_bytes"]
                                bits = eb * 8
                                cmd = p_item["mem_cmd"]
                                if p_item["plan"]["is_static"]:
                                    a_hex = p_item["plan"]["static_addr"]
                                    key = (a_hex, cmd)
                                    if key not in static_cache:
                                        rd_s = f"mdw {a_hex} 2" if cmd == "mdw2" else f"{cmd} {a_hex}"
                                        static_cache[key] = parse_ocd_md_words(ocd.send(rd_s), bits=bits)
                                    words = static_cache[key]
                                else:
                                    a_hex, _ = execute_address_plan(p_item["plan"], ocd, final_align=min(eb, 4))
                                    rd_s = (f"mdw {a_hex} 2" if cmd == "mdw2" else f"{cmd} {a_hex}") if a_hex else ""
                                    words = parse_ocd_md_words(ocd.send(rd_s), bits=bits) if a_hex else []
                                if not words:
                                    return None, None
                                raw_u = int(words[0]) & ((1 << bits) - 1)
                                dec_v = decode_raw_word(raw_u, vt, frac_bits=p_item["frac_bits"])
                                return dec_v, raw_u

                            for p in prepared:
                                dec_v, raw_u = _read_prep(p)
                                ch_vals[p["expr"]] = dec_v
                                if trig_enabled and trig_src_prep is p:
                                    f_v = float(dec_v) if (dec_v is not None and math.isfinite(float(dec_v))) else float("nan")
                                    trig_sample_pair = (f_v, raw_u)

                            if trig_enabled and trig_sample_pair is None and trig_src_prep is not None:
                                dec_v, raw_u = _read_prep(trig_src_prep)
                                f_v = float(dec_v) if (dec_v is not None and math.isfinite(float(dec_v))) else float("nan")
                                trig_sample_pair = (f_v, raw_u)
                        finally:
                            if was_running:
                                ocd.send("resume")
                except Exception as e:
                    return f"Time-series JTAG read failed at sample {poll_idx}: {e}", 0.0, {}, None, 0.0
                jtag_dt = time.perf_counter() - jtag_t0
                total_jtag_s += jtag_dt
            return None, sample_ts, ch_vals, trig_sample_pair, jtag_dt

        def _throttle_and_sleep(tick_t0: float, jtag_dt: float, do_sleep: bool) -> None:
            nonlocal eff_interval_ms, overrun_streak
            period_s = eff_interval_ms / 1000.0
            if jtag_dt > self.MAX_JTAG_DUTY_FRAC * period_s:
                overrun_streak += 1
                if overrun_streak >= 2:
                    overrun_streak = 0
                    eff_interval_ms = min(
                        5000,
                        max(eff_interval_ms + 25, int(math.ceil((jtag_dt * 1000.0 / 0.45) / 25.0) * 25)),
                    )
                    period_s = eff_interval_ms / 1000.0
            else:
                overrun_streak = 0
            if do_sleep:
                rem_sleep = period_s - (time.perf_counter() - tick_t0)
                if rem_sleep > 0.0:
                    time.sleep(rem_sleep)

        t_wall_start = time.perf_counter()
        trigger_summary: Optional[Dict[str, Any]] = None

        if not trig_enabled:
            for s_idx in range(n_samp):
                tick_t0 = time.perf_counter()
                err_s, sample_ts, ch_vals, _, jtag_dt = _poll_single_tick(s_idx)
                if err_s:
                    return {
                        "ok": False,
                        "capture_id": None,
                        "hart_indicator": self.get_hart_indicator_status(),
                        "error": err_s,
                    }
                for nm in ch_names:
                    series_map[nm].append(ch_vals.get(nm))
                raw_timestamps.append(sample_ts)
                _throttle_and_sleep(tick_t0, jtag_dt, do_sleep=(s_idx < n_samp - 1))
        else:
            pre_rings: Dict[str, deque] = {nm: deque(maxlen=max(1, n_pre)) for nm in ch_names}
            pre_ts_ring: deque = deque(maxlen=max(1, n_pre))
            prev_trig_val: Optional[float] = None
            prev_trig_raw: Optional[int] = None
            armed_polls = 0
            fired = False
            forced_on_timeout = False
            trig_sample_idx = 0

            while True:
                tick_t0 = time.perf_counter()
                err_s, sample_ts, ch_vals, trig_pair, jtag_dt = _poll_single_tick(armed_polls)
                if err_s:
                    return {
                        "ok": False,
                        "capture_id": None,
                        "hart_indicator": self.get_hart_indicator_status(),
                        "error": err_s,
                    }
                armed_polls += 1
                curr_v, curr_r = trig_pair if trig_pair is not None else (float("nan"), None)
                fired = evaluate_sample_trigger(
                    cond=canon_cond or "Rising ↗",
                    curr_val=curr_v,
                    curr_raw=curr_r,
                    prev_val=prev_trig_val,
                    prev_raw=prev_trig_raw,
                    level_float=lvl_float,
                    level_mask=lvl_mask,
                )
                if curr_v is not None and not math.isnan(curr_v):
                    prev_trig_val = curr_v
                    prev_trig_raw = curr_r

                wait_elapsed_s = time.perf_counter() - t_wall_start
                if not fired and wait_elapsed_s >= eff_timeout_s:
                    if on_timeout_mode == "abort":
                        clamp_note = f" (clamped to {self.MAX_TRIGGER_TIMEOUT_S}s max)" if timeout_clamped else ""
                        return json_safe(
                            {
                                "ok": False,
                                "capture_id": None,
                                "triggered": False,
                                "timed_out": True,
                                "target_hart": hart_ind.get("active_hart"),
                                "hart_indicator": hart_ind,
                                "trigger": {
                                    "triggered": False,
                                    "timed_out": True,
                                    "forced_on_timeout": False,
                                    "condition": canon_cond,
                                    "level": trigger.get("level") if trigger else None,
                                    "source_expr": trig_src_expr,
                                    "pre_trigger_pct": pre_pct_label,
                                    "timeout_s": eff_timeout_s,
                                    "armed_polls": armed_polls,
                                    "wait_elapsed_s": round(wait_elapsed_s, 4),
                                },
                                "error": (
                                    f"Trigger timed out after {wait_elapsed_s:.2f}s{clamp_note} waiting for "
                                    f"'{trig_src_expr}' ({canon_cond} {raw_lvl or ''}). "
                                    "Pass on_timeout='force' to capture a baseline frame on timeout."
                                ),
                            }
                        )
                    forced_on_timeout = True
                    fired = True

                if fired:
                    if n_pre > 0:
                        for nm in ch_names:
                            series_map[nm].extend(pre_rings[nm])
                        raw_timestamps.extend(pre_ts_ring)
                    trig_sample_idx = len(raw_timestamps)
                    for nm in ch_names:
                        series_map[nm].append(ch_vals.get(nm))
                    raw_timestamps.append(sample_ts)
                    _throttle_and_sleep(tick_t0, jtag_dt, do_sleep=(n_post > 0))
                    break

                if n_pre > 0:
                    for nm in ch_names:
                        pre_rings[nm].append(ch_vals.get(nm))
                    pre_ts_ring.append(sample_ts)
                _throttle_and_sleep(tick_t0, jtag_dt, do_sleep=True)

            # Collect post-trigger window (n_post samples after T=0)
            for p_idx in range(n_post):
                tick_t0 = time.perf_counter()
                err_s, sample_ts, ch_vals, _, jtag_dt = _poll_single_tick(armed_polls + p_idx)
                if err_s:
                    return {
                        "ok": False,
                        "capture_id": None,
                        "hart_indicator": self.get_hart_indicator_status(),
                        "error": err_s,
                    }
                for nm in ch_names:
                    series_map[nm].append(ch_vals.get(nm))
                raw_timestamps.append(sample_ts)
                _throttle_and_sleep(tick_t0, jtag_dt, do_sleep=(p_idx < n_post - 1))

            t0_rel_s = (
                round(raw_timestamps[trig_sample_idx] - raw_timestamps[0], 6)
                if raw_timestamps and 0 <= trig_sample_idx < len(raw_timestamps)
                else 0.0
            )
            trigger_summary = {
                "triggered": not forced_on_timeout,
                "timed_out": forced_on_timeout,
                "forced_on_timeout": forced_on_timeout,
                "condition": canon_cond,
                "level": trigger.get("level") if trigger else None,
                "source_expr": trig_src_expr,
                "pre_trigger_pct": pre_pct_label,
                "pre_samples_captured": trig_sample_idx,
                "post_samples_captured": max(0, len(raw_timestamps) - trig_sample_idx - 1),
                "trigger_sample_index": trig_sample_idx,
                "trigger_time_s": t0_rel_s,
                "timeout_s": eff_timeout_s,
                "timeout_clamped_to_max": timeout_clamped,
                "armed_polls": armed_polls,
                "wait_elapsed_s": round(wait_elapsed_s, 4),
            }

        t_base = raw_timestamps[0] if raw_timestamps else t_wall_start
        timestamps_s: List[float] = [ts - t_base for ts in raw_timestamps]

        duration_s = timestamps_s[-1] - timestamps_s[0] if len(timestamps_s) >= 2 else 0.0
        eff_fs = ((len(timestamps_s) - 1) / duration_s) if duration_s > 0.0 else None
        wall_total_s = max(1e-6, time.perf_counter() - t_wall_start)
        duty_pct = min(100.0, (total_jtag_s / wall_total_s) * 100.0)

        csv_out = (
            export_capture_csv(save_csv_path, series_map, sample_rate_hz=eff_fs, timestamps_s=timestamps_s)
            if save_csv_path
            else None
        )

        cap_id = self._register_capture(
            {
                "kind": "time_series",
                "target_hart": hart_ind.get("active_hart"),
                "sample_rate_hz": eff_fs,
                "effective_sample_rate_hz": eff_fs,
                "timestamps_s": timestamps_s,
                "trigger": trigger_summary,
                "data": series_map,
                "csv_path": csv_out,
            }
        )

        return json_safe(
            {
                "ok": True,
                "capture_id": cap_id,
                "kind": "time_series",
                "target_hart": hart_ind.get("active_hart"),
                "hart_indicator": hart_ind,
                "channels": ch_names,
                "sample_count": len(timestamps_s),
                "requested_interval_ms": int(interval_ms or 100),
                "effective_interval_ms": eff_interval_ms,
                "effective_sample_rate_hz": round(eff_fs, 4) if eff_fs else None,
                "duration_s": round(duration_s, 5),
                "jtag_duty_pct": round(duty_pct, 2),
                "trigger": trigger_summary,
                "summary_by_channel": {nm: compute_basic_summary(vals) for nm, vals in series_map.items()},
                "preview_downsampled_32": {
                    nm: downsample_preview(vals, max_points=32) for nm, vals in series_map.items()
                },
                "csv_path": csv_out,
                "error": None,
            }
        )

    def analyze_waveform(
        self,
        capture_id: str,
        signal_channel: Optional[str] = None,
        sample_rate_hz: Optional[float] = None,
        setpoint: Optional[Union[float, int, str]] = None,
        expected_spec: Optional[Dict[str, Any]] = None,
    ) -> Dict[str, Any]:
        cid = (capture_id or "").strip()
        cap = self._captures.get(cid)
        if not cap:
            return {
                "ok": False,
                "capture_id": cid,
                "channel": signal_channel,
                "stats": None,
                "signal_health": None,
                "step_response": None,
                "spectral": None,
                "spec_verdict": None,
                "error": f"Unknown capture_id '{cid}'. Active captures: {list(self._captures.keys())}",
            }
        return json_safe(
            analyze_capture(
                capture=cap,
                signal_channel=signal_channel,
                sample_rate_hz=sample_rate_hz,
                setpoint=setpoint,
                expected_spec=expected_spec,
            )
        )

    # =====================================================================
    # GROUP D — POLICY-GATED SUPERVISOR WRITE & ROLLBACK (TOOLS #10 - #11)
    # =====================================================================

    def _dwarf_var_byte_size(self, types: dict, t_ref: Any) -> int:
        from core.elf_dwarf import get_dwarf_type_size
        return int(get_dwarf_type_size(types, t_ref) or 0)

    def write_target_values(
        self,
        writes: Sequence[Dict[str, Any]],
        verify_readback: bool = True,
        dry_run: bool = False,
        reason: str = "",
        target_hart: Optional[str] = None,
    ) -> Dict[str, Any]:
        self._refresh_if_recompiled()
        if not writes or len(writes) > 16:
            return {
                "ok": False,
                "dry_run": bool(dry_run),
                "transaction_id": None,
                "applied": [],
                "warnings": [],
                "error": "writes must contain between 1 and 16 WriteItems.",
            }

        if not dry_run and not self.write_policy.writes_enabled:
            return {
                "ok": False,
                "dry_run": False,
                "transaction_id": None,
                "applied": [],
                "warnings": [],
                "error": (
                    "Target writes are disabled by server startup policy. "
                    "Relaunch mcp_server.py with --allow-writes (or a policy JSON with writes_enabled=true), "
                    "or call write_target_values(..., dry_run=True) to validate & preview TCL commands."
                ),
            }

        warnings: List[str] = []
        staged: List[Dict[str, Any]] = []

        for w_item in writes:
            if not isinstance(w_item, dict) or "expr" not in w_item or "value" not in w_item:
                return {
                    "ok": False,
                    "dry_run": bool(dry_run),
                    "transaction_id": None,
                    "applied": [],
                    "warnings": warnings,
                    "error": f"Each WriteItem must be a dict with 'expr' and 'value' (got {w_item!r}).",
                }

            expr = str(w_item["expr"]).strip()
            raw_val = w_item["value"]
            req_vt = str(w_item.get("var_type", "auto") or "auto").strip().lower()
            fb = int(w_item.get("frac_bits", 0) or 0)

            if req_vt != "auto" and req_vt not in CONCRETE_VAR_TYPES:
                return {
                    "ok": False,
                    "dry_run": bool(dry_run),
                    "transaction_id": None,
                    "applied": [],
                    "warnings": warnings,
                    "error": f"Unsupported var_type '{req_vt}' for '{expr}'.",
                }

            t_info = resolve_expression_type_info(expr, self.elf_info, self.volatile_dies, self.const_dies)
            if req_vt == "auto" and t_info.get("resolved_kind") in ("struct", "union", "array"):
                return {
                    "ok": False,
                    "dry_run": bool(dry_run),
                    "transaction_id": None,
                    "applied": [],
                    "warnings": warnings,
                    "error": (
                        f"'{expr}' resolves to composite {t_info['resolved_kind']} ({t_info.get('c_type')}); "
                        "specify a scalar field/element (e.g. '.field' or '[idx]')."
                    ),
                }

            eff_vt = req_vt if req_vt != "auto" else (t_info.get("scalar_var_type") or "uint32")
            eb = var_type_elem_bytes(eff_vt)

            plan, err = plan_c_expression(
                expr,
                symbol_table=self.symbol_table,
                var_symbols=self.var_symbols,
                func_symbols=self.func_symbols,
                elem_bytes=eb,
                lst_table=self.lst_table,
                elf_info=self.elf_info,
            )
            if not plan:
                return {"ok": False, "dry_run": bool(dry_run), "transaction_id": None, "applied": [], "warnings": warnings, "error": err}

            if req_vt == "auto" and t_info.get("scalar_var_type") is None and plan.get("suggested_type"):
                eff_vt = plan["suggested_type"]
                eb = var_type_elem_bytes(eff_vt)

            static_addr_int = int(plan["static_addr"], 16) if plan["is_static"] and plan["static_addr"] else None
            access_align = min(eb, 4)
            if static_addr_int is not None and access_align > 1 and (static_addr_int % access_align) != 0:
                return {
                    "ok": False,
                    "dry_run": bool(dry_run),
                    "transaction_id": None,
                    "applied": [],
                    "warnings": warnings,
                    "error": f"Address {plan['static_addr']} for '{expr}' is not {access_align}-byte aligned for {eff_vt}.",
                }

            if static_addr_int is not None:
                sec = self._section_for_addr(static_addr_int)
                if sec and (sec["kind"] in ("exec", "rodata") or not sec["writable"]):
                    explicitly_ranged = any(
                        lo <= static_addr_int and (static_addr_int + eb - 1) <= hi
                        for lo, hi in self.write_policy.allowed_address_ranges
                    )
                    if not explicitly_ranged:
                        return {
                            "ok": False,
                            "dry_run": bool(dry_run),
                            "transaction_id": None,
                            "applied": [],
                            "warnings": warnings,
                            "error": f"Refusing write to non-writable/code section '{sec['name']}' ({plan['static_addr']}) for '{expr}'.",
                        }

            if t_info.get("is_const_dwarf"):
                warnings.append(f"'{expr}' is qualified `const` in DWARF debug info.")

            root_sym = t_info.get("root_symbol")
            root_bounds: Optional[Tuple[int, int]] = None
            if root_sym and root_sym in self.var_symbols:
                try:
                    r_base = int(self.var_symbols[root_sym], 16)
                    r_tref = (self.elf_info.get("var_types") or {}).get(root_sym)
                    r_types = self.elf_info.get("types") or {}
                    r_sz = int(self._dwarf_var_byte_size(r_types, r_tref)) if (r_types and r_tref is not None) else 0
                    if r_sz > 0:
                        root_bounds = (r_base, r_sz)
                except Exception:
                    root_bounds = None

            allowed, deny_msg = self.write_policy.check_target_allowed(
                expr, root_sym, static_addr_int, eb, root_symbol_bounds=root_bounds
            )
            if not allowed and not dry_run:
                return {"ok": False, "dry_run": False, "transaction_id": None, "applied": [], "warnings": warnings, "error": deny_msg}
            if not allowed and dry_run:
                warnings.append(f"[Policy Check] {deny_msg}")

            adj_val, clamp_warn, reject_err = self.write_policy.apply_clamp(expr, t_info.get("root_symbol"), raw_val)
            if reject_err:
                return {"ok": False, "dry_run": bool(dry_run), "transaction_id": None, "applied": [], "warnings": warnings, "error": reject_err}
            if clamp_warn:
                warnings.append(clamp_warn)

            try:
                w_cmd, raw_u, hex_str, eff_val, type_clamp_note = encode_value_to_raw(adj_val, eff_vt, frac_bits=fb)
            except Exception as e:
                return {
                    "ok": False,
                    "dry_run": bool(dry_run),
                    "transaction_id": None,
                    "applied": [],
                    "warnings": warnings,
                    "error": f"Value encoding error for '{expr}': {e}",
                }
            if type_clamp_note:
                warnings.append(f"'{expr}': {type_clamp_note}")

            if eb == 8:
                warnings.append(
                    f"'{expr}' ({eff_vt}): 64-bit write uses two 32-bit 'mww' beats inside a single CPU halt "
                    "(atomic to halted CPU RAM, not single-beat atomic for live 64-bit MMIO/DMA registers)."
                )

            r_cmd = "mdb" if eb == 1 else ("mdh" if eb == 2 else ("mdw2" if eb == 8 else "mdw"))
            staged.append(
                {
                    "expr": expr,
                    "root_symbol": t_info.get("root_symbol"),
                    "plan": plan,
                    "var_type": eff_vt,
                    "frac_bits": fb,
                    "elem_bytes": eb,
                    "read_cmd": r_cmd,
                    "write_cmd": w_cmd,
                    "raw_u": raw_u,
                    "raw_hex": hex_str,
                    "written_value": eff_val,
                    "policy_allowed": allowed,
                }
            )

        if dry_run:
            if not self.write_policy.writes_enabled:
                warnings.append("Note: Server writes_enabled=False; live writes require --allow-writes or policy unlock.")
            preview_applied = [
                {
                    "expr": st["expr"],
                    "resolved_addr": st["plan"]["static_addr"],
                    "var_type": st["var_type"],
                    "policy_allowed": st["policy_allowed"],
                    "before_value": None,
                    "written_value": st["written_value"],
                    "readback_value": None,
                    "verified": None,
                    "tcl_cmd": (
                        format_ocd_write_cmd(st["plan"]["static_addr"], st["raw_u"], bits=st["elem_bytes"] * 8)
                        if st["plan"]["is_static"]
                        else f"{st['write_cmd']} <dynamic_ptr> {st['raw_hex']}"
                    ),
                }
                for st in staged
            ]
            return json_safe(
                {
                    "ok": True,
                    "dry_run": True,
                    "transaction_id": None,
                    "hart_indicator": self.get_hart_indicator_status(),
                    "applied": preview_applied,
                    "warnings": warnings,
                    "error": None,
                }
            )

        applied_records: List[Dict[str, Any]] = []
        tx_rollback_entries: List[Dict[str, Any]] = []
        hart_ind = self.get_hart_indicator_status()

        with self.jtag_lock:
            try:
                with self._open_ocd_session(target_hart=target_hart, timeout=3.5) as (ocd, hart_status):
                    state = (ocd.send("[target current] curstate") or "").strip().lower()
                    hart_ind = self._sync_hart_indicator_state(hart_status, state)
                    was_running = "halted" not in state
                    if was_running:
                        ocd.send("halt; wait_halt")
                    try:
                        resolved_addrs: List[str] = []
                        for st in staged:
                            a_hex, p_err = execute_address_plan(st["plan"], ocd, final_align=min(st["elem_bytes"], 4))
                            if not a_hex:
                                raise RuntimeError(f"Address resolution failed for '{st['expr']}': {p_err}")
                            a_int = int(a_hex, 16)
                            if not st["plan"]["is_static"]:
                                sec = self._section_for_addr(a_int)
                                if sec and (sec["kind"] in ("exec", "rodata") or not sec["writable"]):
                                    raise RuntimeError(
                                        f"Dynamic pointer '{st['expr']}' resolved into non-writable section '{sec['name']}' ({a_hex})."
                                    )
                                ok_dyn, dyn_msg = self.write_policy.check_target_allowed(
                                    st["expr"], st["root_symbol"], a_int, st["elem_bytes"]
                                )
                                if not ok_dyn:
                                    raise RuntimeError(dyn_msg)
                            resolved_addrs.append(a_hex)

                        for st, a_hex in zip(staged, resolved_addrs):
                            bits = st["elem_bytes"] * 8
                            nibbles = bits // 4
                            rd_before_cmd = format_ocd_read_cmd(a_hex, bits=bits)
                            before_words = parse_ocd_md_words(ocd.send(rd_before_cmd), bits=bits)
                            before_raw = (before_words[0] & ((1 << bits) - 1)) if before_words else None
                            before_hex = f"0x{before_raw:0{nibbles}X}" if before_raw is not None else None
                            before_val = (
                                decode_raw_word(before_raw, st["var_type"], frac_bits=st["frac_bits"])
                                if before_raw is not None
                                else None
                            )

                            if before_hex is not None and a_hex not in self._initial_baseline:
                                self._initial_baseline[a_hex] = {
                                    "expr": st["expr"],
                                    "addr": a_hex,
                                    "var_type": st["var_type"],
                                    "frac_bits": st["frac_bits"],
                                    "read_cmd": st["read_cmd"],
                                    "write_cmd": st["write_cmd"],
                                    "elem_bytes": st["elem_bytes"],
                                    "before_raw": before_raw,
                                    "before_raw_hex": before_hex,
                                    "before_value": before_val,
                                }

                            tcl_cmd = format_ocd_write_cmd(a_hex, st["raw_u"], bits=bits)
                            w_resp = (ocd.send(tcl_cmd) or "").strip()
                            if any(err in w_resp.lower() for err in ("error:", "error ", "failed", "invalid command")):
                                raise RuntimeError(f"OpenOCD rejected '{tcl_cmd}': {w_resp}")

                            rb_val = None
                            verified: Optional[bool] = None
                            if verify_readback:
                                rb_words = parse_ocd_md_words(ocd.send(rd_before_cmd), bits=bits)
                                if rb_words:
                                    rb_raw = rb_words[0] & ((1 << bits) - 1)
                                    rb_val = decode_raw_word(rb_raw, st["var_type"], frac_bits=st["frac_bits"])
                                    verified = (rb_raw == st["raw_u"])
                                    if not verified:
                                        warnings.append(
                                            f"Readback mismatch on '{st['expr']}' @ {a_hex}: "
                                            f"wrote {st['raw_hex']}, read back 0x{rb_raw:0{nibbles}X}."
                                        )
                                else:
                                    verified = False

                            tx_rollback_entries.append(
                                {
                                    "expr": st["expr"],
                                    "addr": a_hex,
                                    "var_type": st["var_type"],
                                    "frac_bits": st["frac_bits"],
                                    "read_cmd": st["read_cmd"],
                                    "write_cmd": st["write_cmd"],
                                    "elem_bytes": st["elem_bytes"],
                                    "before_raw": before_raw,
                                    "before_raw_hex": before_hex,
                                    "before_value": before_val,
                                }
                            )
                            applied_records.append(
                                {
                                    "expr": st["expr"],
                                    "resolved_addr": a_hex,
                                    "var_type": st["var_type"],
                                    "before_value": before_val,
                                    "written_value": st["written_value"],
                                    "readback_value": rb_val,
                                    "verified": verified,
                                    "tcl_cmd": tcl_cmd,
                                }
                            )
                    finally:
                        if was_running:
                            ocd.send("resume")
            except Exception as e:
                partial_tx_id = None
                if tx_rollback_entries:
                    self._tx_seq += 1
                    partial_tx_id = f"tx_{self._tx_seq:03d}"
                    self._transactions.append(
                        {
                            "transaction_id": partial_tx_id,
                            "timestamp": time.time(),
                            "target_hart": self.get_hart_indicator_status().get("active_hart"),
                            "reason": f"{reason} [partial_failed]".strip(),
                            "entries": tx_rollback_entries,
                        }
                    )
                return json_safe(
                    {
                        "ok": False,
                        "dry_run": False,
                        "transaction_id": partial_tx_id,
                        "hart_indicator": self.get_hart_indicator_status(),
                        "applied": applied_records,
                        "warnings": warnings,
                        "error": f"JTAG write transaction failed: {e}",
                    }
                )

        self._tx_seq += 1
        tx_id = f"tx_{self._tx_seq:03d}"
        self._transactions.append(
            {
                "transaction_id": tx_id,
                "timestamp": time.time(),
                "target_hart": hart_ind.get("active_hart"),
                "reason": reason,
                "entries": tx_rollback_entries,
            }
        )

        return json_safe(
            {
                "ok": True,
                "dry_run": False,
                "transaction_id": tx_id,
                "target_hart": hart_ind.get("active_hart"),
                "hart_indicator": hart_ind,
                "reason": reason,
                "applied": applied_records,
                "warnings": warnings,
                "error": None,
            }
        )

    def rollback_target_writes(
        self,
        mode: str = "all_to_initial",
        symbols: Optional[Sequence[str]] = None,
        target_hart: Optional[str] = None,
    ) -> Dict[str, Any]:
        if not self.write_policy.writes_enabled:
            return {
                "ok": False,
                "restored_count": 0,
                "restored": [],
                "error": "Target writes are disabled; cannot execute hardware rollback.",
            }

        mode_norm = (mode or "all_to_initial").strip().lower()
        if mode_norm not in ("all_to_initial", "last_transaction"):
            return {
                "ok": False,
                "restored_count": 0,
                "restored": [],
                "error": f"Invalid rollback mode '{mode}'. Use 'all_to_initial' or 'last_transaction'.",
            }

        sym_filter = {s.strip() for s in symbols if s and s.strip()} if symbols else None

        def _matches_filter(entry: Dict[str, Any]) -> bool:
            return True if not sym_filter else ((entry["expr"] in sym_filter) or (entry["addr"] in sym_filter))

        targets_to_restore: List[Dict[str, Any]] = []
        popped_last_tx = False

        if mode_norm == "all_to_initial":
            for entry in self._initial_baseline.values():
                if entry.get("before_raw_hex") is not None and _matches_filter(entry):
                    targets_to_restore.append(entry)
        else:
            if not self._transactions:
                return {"ok": True, "restored_count": 0, "restored": [], "error": None}
            last_tx = self._transactions[-1]
            seen_addrs: set = set()
            for entry in reversed(last_tx["entries"]):
                if entry["addr"] not in seen_addrs and entry.get("before_raw_hex") is not None and _matches_filter(entry):
                    seen_addrs.add(entry["addr"])
                    targets_to_restore.append(entry)
            targets_to_restore.reverse()
            popped_last_tx = (sym_filter is None)

        if not targets_to_restore:
            return {"ok": True, "restored_count": 0, "restored": [], "error": None}

        restored_out: List[Dict[str, Any]] = []
        hart_ind = self.get_hart_indicator_status()

        with self.jtag_lock:
            try:
                with self._open_ocd_session(target_hart=target_hart, timeout=3.0) as (ocd, hart_status):
                    state = (ocd.send("[target current] curstate") or "").strip().lower()
                    hart_ind = self._sync_hart_indicator_state(hart_status, state)
                    was_running = "halted" not in state
                    if was_running:
                        ocd.send("halt; wait_halt")
                    try:
                        for entry in targets_to_restore:
                            a_hex = entry["addr"]
                            raw_hex = entry["before_raw_hex"]
                            bits = entry["elem_bytes"] * 8
                            ocd.send(format_ocd_write_cmd(a_hex, entry["before_raw"], bits=bits))
                            rb_words = parse_ocd_md_words(ocd.send(format_ocd_read_cmd(a_hex, bits=bits)), bits=bits)
                            verified = bool(rb_words and ((rb_words[0] & ((1 << bits) - 1)) == entry["before_raw"]))
                            restored_out.append(
                                {
                                    "expr": entry["expr"],
                                    "addr": a_hex,
                                    "var_type": entry["var_type"],
                                    "restored_raw_hex": raw_hex,
                                    "restored_value": entry["before_value"],
                                    "verified": verified,
                                }
                            )
                    finally:
                        if was_running:
                            ocd.send("resume")
            except Exception as e:
                return {
                    "ok": False,
                    "hart_indicator": self.get_hart_indicator_status(),
                    "restored_count": len(restored_out),
                    "restored": restored_out,
                    "error": f"JTAG rollback failed: {e}",
                }

        if mode_norm == "all_to_initial" and sym_filter is None:
            self._transactions.clear()
            self._initial_baseline.clear()
        elif mode_norm == "all_to_initial" and sym_filter is not None:
            for entry in targets_to_restore:
                self._initial_baseline.pop(entry["addr"], None)
        elif popped_last_tx and self._transactions:
            self._transactions.pop()
            if not self._transactions:
                self._initial_baseline.clear()

        return json_safe(
            {
                "ok": True,
                "mode": mode_norm,
                "target_hart": hart_ind.get("active_hart"),
                "hart_indicator": hart_ind,
                "restored_count": len(restored_out),
                "restored": restored_out,
                "error": None,
            }
        )