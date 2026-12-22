"""
Core unit tests:
  - Bytecode compilation of every .py module in the repository
  - Markdown relative link integrity across README.md and docs/*.md
  - 8/16/32/64-bit OpenOCD codecs & >2^53 integer exactness
  - DWARF C expression planner & RV64 high-DDR pointer dereferencing
  - RV32IMC / RV64IMC instruction control-flow decoder
  - SoftConsole (.launch) XML parser & multi-hart matcher
  - Pure-Python waveform DSP & step-response analyzer
"""
import math
import os
import py_compile
import re
import struct
import sys
import tempfile
import unittest

REPO_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if REPO_ROOT not in sys.path:
    sys.path.insert(0, REPO_ROOT)

from core.elf_dwarf import execute_address_plan, plan_c_expression
from core.ocd_backend import (
    build_openocd_command,
    decode_riscv_insn_details,
    format_ocd_read_cmd,
    format_ocd_write_cmd,
    match_requested_hart,
    parse_extra_ocd_args,
    parse_ocd_dump_words,
    parse_ocd_scalar_word,
)
from core.softconsole_launch import parse_softconsole_launch_file
from core.symbol_safety import (
    COLOR_ADVISORY,
    COLOR_SAFE,
    get_safety_legend_items,
    infer_widget_access_role,
    validate_symbol_input,
)
from core.waveform_analysis import analyze_waveform_series, unwrap_ring_buffer
from mcp_stack.mcp_support import encode_value_to_raw
from widgets.widgets_base import decode_ocd_word, format_monitor_word


class _FakeMemOCD:
    def __init__(self, mem32: dict):
        self.mem32 = mem32

    def send(self, cmd: str) -> str:
        parts = cmd.strip().split()
        addr = int(parts[1], 16)
        cnt = int(parts[2]) if len(parts) > 2 else 1
        words = [self.mem32.get(addr + 4 * i, 0) & 0xFFFFFFFF for i in range(cnt)]
        return f"0x{addr:08x}: " + " ".join(f"{w:08x}" for w in words)


class TestCoreCodecsAndDwarf(unittest.TestCase):
    def test_bytecode_compile_all_repo_modules(self):
        compiled = 0
        for root, dirs, files in os.walk(REPO_ROOT):
            dirs[:] = [d for d in dirs if d not in (".git", "__pycache__", ".venv", "venv")]
            for fn in files:
                if fn.endswith(".py"):
                    py_compile.compile(os.path.join(root, fn), doraise=True)
                    compiled += 1
        self.assertGreaterEqual(compiled, 35)

    def test_markdown_doc_links_exist(self):
        md_files = [os.path.join(REPO_ROOT, "README.md")]
        docs_dir = os.path.join(REPO_ROOT, "docs")
        if os.path.isdir(docs_dir):
            for fn in sorted(os.listdir(docs_dir)):
                if fn.endswith(".md"):
                    md_files.append(os.path.join(docs_dir, fn))

        link_re = re.compile(r"\[[^\]]+\]\((?!https?://|mailto:|#)([^)#]+)(?:#[^)]*)?\)")
        checked = 0
        for md_path in md_files:
            if not os.path.isfile(md_path):
                continue
            with open(md_path, "r", encoding="utf-8") as f:
                text = f.read()
            base_dir = os.path.dirname(md_path)
            for rel_target in link_re.findall(text):
                target_path = os.path.normpath(os.path.join(base_dir, rel_target.strip()))
                self.assertTrue(
                    os.path.exists(target_path),
                    f"Broken link {rel_target!r} in {os.path.relpath(md_path, REPO_ROOT)}",
                )
                checked += 1
        self.assertGreater(checked, 10)

    def test_64bit_and_scalar_ocd_codecs(self):
        # Paired little-endian mdw 64-bit reassembly (> 2^53 integer exactness)
        resp64 = "0x0a001000: 89abcdef 01234567"
        self.assertEqual(parse_ocd_scalar_word(resp64, bits=64), 0x0123456789ABCDEF)
        self.assertEqual(parse_ocd_scalar_word("Error: Failed to read memory", bits=32), None)

        dump64 = "0x0a001000: 11111111 22222222 33333333 44444444"
        self.assertEqual(
            parse_ocd_dump_words(dump64, bits=64),
            [0x2222222211111111, 0x4444444433333333],
        )

        self.assertEqual(format_ocd_read_cmd("0x0A001000", bits=64, count=3), "mdw 0x0A001000 6")
        self.assertEqual(
            format_ocd_write_cmd("0x0A001000", 0x0123456789ABCDEF, bits=64),
            "mww 0x0A001000 0x89ABCDEF; mww 0x0A001004 0x01234567",
        )

        # Exact 64-bit integer parsing & formatting above IEEE-754 float53 limit
        big_u64 = (1 << 63) + 12345
        ocd_op, raw_parsed, _hex_s, _eng_v, enc_err = encode_value_to_raw(str(big_u64), "uint64")
        self.assertIsNone(enc_err)
        self.assertEqual(ocd_op, "mww2")
        self.assertEqual(raw_parsed, big_u64)
        self.assertEqual(decode_ocd_word(big_u64, "uint64"), big_u64)
        self.assertEqual(
            format_monitor_word(big_u64, bits=64, is_signed=False, fmt="Dec"),
            str(big_u64),
        )

        dbl_bits = struct.unpack("<Q", struct.pack("<d", -42.125))[0]
        self.assertEqual(encode_value_to_raw("-42.125", "double")[1], dbl_bits)

    def test_dwarf_expression_planner_and_rv64_pointers(self):
        types = {
            1: {"kind": "base", "name": "uint64_t", "byte_size": 8, "signed": False, "is_float": False},
            2: {"kind": "base", "name": "int32_t", "byte_size": 4, "signed": True, "is_float": False},
            3: {
                "kind": "struct",
                "name": "telemetry_t",
                "byte_size": 16,
                "members": [("ticks", 0, 1, None), ("error", 8, 2, None)],
            },
            4: {"kind": "pointer", "byte_size": 8, "target": 3},
        }
        elf_info = {
            "addr_size": 8,
            "types": types,
            "var_types": {"g_telem": 3, "p_telem": 4},
        }
        syms = {"g_telem": "0x0A002000", "p_telem": "0x0A002020"}

        plan_static, err = plan_c_expression("g_telem.error", symbol_table=syms, var_symbols=syms, elf_info=elf_info)
        self.assertIsNone(err)
        self.assertTrue(plan_static["is_static"])
        self.assertEqual(plan_static["static_addr"], "0x0A002008")
        self.assertEqual(plan_static["suggested_type"], "int32")

        # RV64 8-byte pointer dereference into >4 GB High-DDR (0x10_0000_1000)
        plan_ptr, err2 = plan_c_expression("p_telem->ticks", symbol_table=syms, var_symbols=syms, elf_info=elf_info)
        self.assertIsNone(err2)
        self.assertFalse(plan_ptr["is_static"])
        ocd = _FakeMemOCD({0x0A002020: 0x00001000, 0x0A002024: 0x00000010})
        resolved_hex, p_err = execute_address_plan(plan_ptr, ocd, final_align=4)
        self.assertIsNone(p_err)
        self.assertEqual(int(resolved_hex, 16), 0x1000001000)

    def test_riscv_rv32_vs_rv64_instruction_decoder(self):
        # Compressed encoding 0x2005 (op=01, funct3=001): C.JAL on RV32, but C.ADDIW on RV64!
        d_rv32 = decode_riscv_insn_details(0x2005, 2, 0x80000100, xlen=32)
        d_rv64 = decode_riscv_insn_details(0x2005, 2, 0x80000100, xlen=64)
        self.assertEqual(d_rv32["kind"], "call")
        self.assertEqual(d_rv64["kind"], "other")

        # Compressed C.JR ra (0x8082) -> return
        d_ret = decode_riscv_insn_details(0x8082, 2, 0x80000104, xlen=64)
        self.assertEqual(d_ret["kind"], "return")

        # 32-bit JAL ra, +16 (0x010000EF) -> call to PC + 16
        d_jal = decode_riscv_insn_details(0x010000EF, 4, 0x80000200, xlen=64)
        self.assertEqual(d_jal["kind"], "call")
        self.assertEqual(d_jal["target_pc"], 0x80000210)

    def test_softconsole_launch_parser_and_hart_matching(self):
        xml_content = """<?xml version="1.0" encoding="UTF-8" standalone="no"?>
<launchConfiguration type="ilg.gnumcueclipse.debug.gdbjtag.openocd.launchConfigurationType">
    <booleanAttribute key="ilg.gnumcueclipse.debug.gdbjtag.openocd.doFirstReset" value="true"/>
    <stringAttribute key="ilg.gnumcueclipse.debug.gdbjtag.openocd.firstResetType" value="init"/>
    <booleanAttribute key="org.eclipse.cdt.debug.gdbjtag.core.loadImage" value="true"/>
    <booleanAttribute key="org.eclipse.cdt.debug.gdbjtag.core.loadSymbols" value="true"/>
    <stringAttribute key="ilg.gnumcueclipse.debug.gdbjtag.openocd.otherRunCommands" value="thread apply all set $pc=_start"/>
    <booleanAttribute key="org.eclipse.cdt.debug.gdbjtag.core.setStopAt" value="true"/>
    <stringAttribute key="org.eclipse.cdt.debug.gdbjtag.core.stopAt" value="e51"/>
    <booleanAttribute key="ilg.gnumcueclipse.debug.gdbjtag.openocd.doContinue" value="false"/>
    <stringAttribute key="ilg.gnumcueclipse.debug.gdbjtag.openocd.gdbServerOther" value="--command &quot;set DEVICE MPFS&quot; --file board/microchip_riscv.cfg"/>
</launchConfiguration>"""
        with tempfile.NamedTemporaryFile("w", suffix=".launch", delete=False, encoding="utf-8") as tf:
            tf.write(xml_content)
            launch_path = tf.name
        try:
            parsed = parse_softconsole_launch_file(launch_path)
            self.assertTrue(parsed["ok"], parsed)
            prof = parsed["profile"]
            self.assertTrue(prof["do_first_reset"])
            self.assertEqual(prof["first_reset_type"], "init")
            self.assertTrue(prof["load_executable"])
            self.assertEqual(prof["pc_mode"], "all_harts_start")
            self.assertEqual(prof["pc_symbol"], "_start")
            self.assertTrue(prof["set_stop_at"])
            self.assertEqual(prof["stop_at"], "e51")
        finally:
            os.remove(launch_path)

        args, err = parse_extra_ocd_args('--command "set DEVICE MPFS" -f board/microchip_riscv.cfg')
        self.assertIsNone(err)
        self.assertEqual(args, ["--command", "set DEVICE MPFS", "-f", "board/microchip_riscv.cfg"])

        cmd, _, cmd_err, _ = build_openocd_command("openocd", cfg_path="", extra_cmds="--file board/test.cfg", jtag_speed_khz=6000)
        self.assertIsNone(cmd_err)
        self.assertIn("adapter_khz 6000", cmd)

        mpfs_targets = ["MPFS.hart0_e51", "MPFS.hart1_u54_1", "MPFS.hart2_u54_2"]
        self.assertEqual(match_requested_hart("e51", mpfs_targets), "MPFS.hart0_e51")
        self.assertEqual(match_requested_hart("1", mpfs_targets), "MPFS.hart1_u54_1")

    def test_waveform_dsp_analysis(self):
        ring = [30, 40, 10, 20]
        self.assertEqual(unwrap_ring_buffer(ring, head_index=2), [10, 20, 30, 40])

        fs = 1000.0
        sine = [math.sin(2.0 * math.pi * 50.0 * (i / fs)) for i in range(256)]
        report = analyze_waveform_series(
            sine,
            sample_rate_hz=fs,
            expected_spec={"freq_min_hz": 45.0, "freq_max_hz": 55.0},
        )
        self.assertAlmostEqual(report["spectral"]["dominant_freq_hz"], 50.0, delta=4.5)
        self.assertTrue(report["spec_verdict"]["passed"], report["spec_verdict"])

    def test_role_aware_symbol_safety_advisories(self):
        class _DummyOwner:
            def __init__(self, cls_name: str):
                self.__class__ = type(cls_name, (), {})

        self.assertEqual(infer_widget_access_role(_DummyOwner("BreakOnVarWidget")), "watchpoint")
        self.assertEqual(infer_widget_access_role(_DummyOwner("VarSlider")), "write")
        self.assertEqual(infer_widget_access_role(_DummyOwner("MemBlockPlotter")), "block_read")
        self.assertEqual(infer_widget_access_role(_DummyOwner("MemFileLoader")), "block_write")
        self.assertEqual(infer_widget_access_role(_DummyOwner("ReadMonitor")), "read")
        self.assertEqual(infer_widget_access_role(None, "halted_watch"), "halted_watch")

        # Halted watchlist legend should not include an Amber volatile warning swatch
        halted_swatches = [col for _txt, col in get_safety_legend_items("halted_watch")]
        self.assertIn(COLOR_SAFE, halted_swatches)
        self.assertNotIn(COLOR_ADVISORY, halted_swatches)
        self.assertIn(COLOR_ADVISORY, [col for _txt, col in get_safety_legend_items("watchpoint")])

        class _FakeApp:
            func_symbols = {}
            var_symbols = {
                "normal_rpm": "0x80001000",
                "vol_target": "0x80001004",
                "dma_hist": "0x60000000",
            }
            symbol_table = dict(var_symbols)
            lst_table = {}
            elf_info = {
                "addr_size": 8,
                "types": {
                    1: {"kind": "base", "name": "uint32_t", "byte_size": 4, "signed": False, "is_float": False},
                    2: {"kind": "qualifier", "qual": "volatile", "target": 1},
                    3: {"kind": "array", "byte_size": 64, "target": 1, "dims": [16]},
                },
                "var_types": {
                    "normal_rpm": 1,
                    "vol_target": 2,
                    "dma_hist": 3,
                },
                "var_sections": {
                    "normal_rpm": ".bss",
                    "vol_target": ".data",
                    "dma_hist": ".uncached_lsram",
                },
                "data_sections": [
                    {"name": ".data", "addr": 0x80001000, "size": 0x100, "flags": 0x3},
                    {"name": ".uncached_lsram", "addr": 0x60000000, "size": 0x1000, "flags": 0x3},
                ],
            }

        fapp = _FakeApp()

        # 1. Halted breakpoint watchlist: non-volatile DWARF RAM variable is Green/safe as-is!
        ok_hw, _r, info_hw = validate_symbol_input("normal_rpm", fapp, access_role="halted_watch")
        self.assertTrue(ok_hw)
        self.assertEqual(info_hw["safety"]["tier"], "safe")
        self.assertEqual(info_hw["safety"]["color"], COLOR_SAFE)
        self.assertIn("no 'volatile'", info_hw["safety"]["advisory"])

        # 2. BreakOnVarWidget hardware watchpoint: distinguishes volatile LSU guarantee vs -O2 register caching
        ok_wp_nv, _, info_wp_nv = validate_symbol_input("normal_rpm", fapp, access_role="watchpoint")
        self.assertTrue(ok_wp_nv)
        self.assertEqual(info_wp_nv["safety"]["tier"], "advisory")
        self.assertIn("lw/sw", info_wp_nv["safety"]["advisory"])

        ok_wp_v, _, info_wp_v = validate_symbol_input("vol_target", fapp, access_role="watchpoint")
        self.assertTrue(ok_wp_v)
        self.assertEqual(info_wp_v["safety"]["tier"], "safe")
        self.assertEqual(info_wp_v["safety"]["short_tag"], "volatile (LSU hw-wp)")

        # 3. Passive ReadMonitor vs Active VarSlider tuner advisories on non-volatile variable
        _, _, info_rd = validate_symbol_input("normal_rpm", fapp, access_role="read")
        self.assertIn("Works as-is when updated across normal functions or ISRs", info_rd["safety"]["advisory"])

        _, _, info_wr = validate_symbol_input("normal_rpm", fapp, access_role="write")
        self.assertIn("ignore live JTAG writes", info_wr["safety"]["advisory"])

        # 4. Block DMA buffer in uncached LSRAM is Green/safe even without volatile
        ok_blk, _, info_blk = validate_symbol_input(
            "dma_hist", fapp, allow_aggregate_base=True, access_role="block_read"
        )
        self.assertTrue(ok_blk)
        self.assertEqual(info_blk["safety"]["tier"], "safe")
        self.assertEqual(info_blk["safety"]["short_tag"], "uncached")


if __name__ == "__main__":
    unittest.main()
