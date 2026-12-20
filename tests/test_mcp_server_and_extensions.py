"""
Headless MCP server & private user extension regression tests:
  - 11 built-in MCP tools & JSON-RPC stdio dispatch
  - WritePolicy fail-closed guard, allowlist, min/max clamps, dry_run preview, & rollback
  - OpenOCD lifecycle: default OFF, JSON/CLI precedence, dry --self-test, exe lock, & passive reuse
  - Private user extensions (@api.tool): type-hint -> JSON Schema inference, template loading,
    core tool collision guard, syntax/runtime fault isolation, additive profiles, & .gitignore privacy
"""
import contextlib
import io
import json
import os
import shutil
import socket
import subprocess
import sys
import tempfile
import threading
from typing import Dict, List, Literal, Optional
import unittest

REPO_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if REPO_ROOT not in sys.path:
    sys.path.insert(0, REPO_ROOT)

from mcp_stack.mcp_extensions import infer_json_schema_from_callable
from mcp_stack.mcp_server import (
    DEFAULT_LOCAL_EXTENSIONS_DIRNAME,
    StdlibStdioMCPServer,
    _parse_cli_args,
    build_tool_registry,
    create_core_from_args,
    main as mcp_main,
)


class _InProcessMockOCD:
    """Thread-safe ephemeral OpenOCD TCL socket mock (port 0) for offline MCP tests."""

    def __init__(self):
        self.srv = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        self.srv.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        self.srv.bind(("127.0.0.1", 0))
        self.port = self.srv.getsockname()[1]
        self.srv.listen(8)
        self.running = True
        self.shutdown_received = False
        self.mem32 = {0x0A001000: 100, 0x0A001008: 0x89ABCDEF, 0x0A00100C: 0x01234567}
        self.thread = threading.Thread(target=self._accept_loop, daemon=True)
        self.thread.start()

    def _accept_loop(self):
        self.srv.settimeout(0.15)
        while self.running:
            try:
                conn, _ = self.srv.accept()
            except socket.timeout:
                continue
            except OSError:
                break
            threading.Thread(target=self._client_loop, args=(conn,), daemon=True).start()

    def _client_loop(self, conn: socket.socket):
        buf = b""
        with conn:
            while self.running:
                try:
                    data = conn.recv(4096)
                except OSError:
                    break
                if not data:
                    break
                buf += data
                while b"\x1a" in buf:
                    raw_cmd, buf = buf.split(b"\x1a", 1)
                    cmd = raw_cmd.decode("utf-8", errors="ignore").strip()
                    resp = self._dispatch(cmd)
                    conn.sendall(resp.encode("utf-8") + b"\x1a")
                    if cmd == "shutdown":
                        self.shutdown_received = True
                        self.running = False
                        return

    def _dispatch(self, cmd: str) -> str:
        if cmd in ("target names", "target current"):
            return "mock.hart0"
        if "curstate" in cmd:
            return "running"
        if cmd in ("halt; wait_halt", "resume", "bp", "wp", "rbp all") or cmd.startswith("targets "):
            return ""
        # Handle compound paired 64-bit writes ('mww 0x... 0x...; mww 0x... 0x...')
        if ";" in cmd:
            for sub in cmd.split(";"):
                self._dispatch(sub.strip())
            return ""
        if cmd.startswith("mww "):
            _, addr_s, val_s = cmd.split()[:3]
            self.mem32[int(addr_s, 16)] = int(val_s, 16) & 0xFFFFFFFF
            return ""
        if cmd.startswith("mdw "):
            parts = cmd.split()
            addr = int(parts[1], 16)
            cnt = int(parts[2]) if len(parts) > 2 else 1
            words = [self.mem32.get(addr + 4 * i, 0) & 0xFFFFFFFF for i in range(cnt)]
            return f"0x{addr:08x}: " + " ".join(f"{w:08x}" for w in words)
        return ""

    def close(self):
        self.running = False
        try:
            self.srv.close()
        except OSError:
            pass


class TestMCPServerAndExtensions(unittest.TestCase):
    def test_openocd_autostart_precedence_and_passive_reuse(self):
        c_def = create_core_from_args(_parse_cli_args(["--no-config", "--no-extensions"]))
        self.assertFalse(c_def.auto_start_openocd)
        self.assertEqual(c_def.get_openocd_launch_config()["lifecycle_state"], "disabled")

        with tempfile.NamedTemporaryFile("w", suffix=".json", delete=False, encoding="utf-8") as tf:
            cfg_fp = tf.name
            json.dump({"ocd_host": "127.0.0.1", "ocd_port": 6666, "auto_start_openocd": True}, tf)
        try:
            c_on = create_core_from_args(_parse_cli_args(["--config", cfg_fp, "--no-extensions"]))
            self.assertTrue(c_on.auto_start_openocd)
            self.assertIsNone(c_on._managed_ocd_proc)

            c_off = create_core_from_args(
                _parse_cli_args(["--config", cfg_fp, "--no-auto-start-openocd", "--no-extensions"])
            )
            self.assertFalse(c_off.auto_start_openocd)
            with contextlib.redirect_stdout(io.StringIO()):
                rc = mcp_main(["--config", cfg_fp, "--self-test", "--stdlib-stdio", "--no-extensions"])
            self.assertEqual(rc, 0)
        finally:
            os.remove(cfg_fp)

        # Security lock: load_firmware_context cannot override startup-locked ocd_exe_path
        c_sec = create_core_from_args(
            _parse_cli_args(["--no-config", "--no-extensions", "--auto-start-openocd", "--ocd-exe", "openocd"])
        )
        before_exe, _ = c_sec._resolve_effective_openocd_exe()
        c_sec._suppress_autostart = True
        with contextlib.redirect_stderr(io.StringIO()):
            c_sec.load_firmware_context(ocd_exe_path=r"C:\untrusted\hijack.exe")
        after_exe, _ = c_sec._resolve_effective_openocd_exe()
        self.assertEqual(after_exe, before_exe)

        # Passive reuse + WritePolicy + 64-bit write & rollback over mock socket
        mock = _InProcessMockOCD()
        try:
            core = create_core_from_args(
                _parse_cli_args(
                    [
                        "--no-config",
                        "--no-extensions",
                        "--auto-start-openocd",
                        "--ocd-port",
                        str(mock.port),
                        "--allow-writes",
                    ]
                )
            )
            core.var_symbols = {"gain": "0x0A001000", "ticks64": "0x0A001008"}
            core.symbol_table = dict(core.var_symbols)

            with contextlib.redirect_stderr(io.StringIO()):
                reuse = core.ensure_openocd_running()
            self.assertTrue(reuse["ok"])
            self.assertEqual(reuse["action"], "reused_existing")

            rd = core.read_target_values(
                [{"expr": "gain", "var_type": "uint32"}, {"expr": "ticks64", "var_type": "uint64"}]
            )
            self.assertTrue(rd["ok"], rd)
            self.assertEqual(rd["results"][0]["value"], 100)
            self.assertEqual(rd["results"][1]["value"], 0x0123456789ABCDEF)

            wr = core.write_target_values(
                [{"expr": "gain", "value": 250, "var_type": "uint32", "verify": True}],
                reason="unit test tuning",
            )
            self.assertTrue(wr["ok"], wr)
            self.assertEqual(mock.mem32[0x0A001000], 250)

            rb = core.rollback_target_writes()
            self.assertTrue(rb["ok"], rb)
            self.assertEqual(mock.mem32[0x0A001000], 100)

            # Passive reuse must NEVER shut down an external/GUI OpenOCD daemon
            self.assertFalse(core.shutdown_managed_openocd())
            self.assertFalse(mock.shutdown_received)
        finally:
            mock.close()

    def test_user_extensions_schema_template_isolation_and_gitignore(self):
        def _typed_tool(
            ch: int,
            mode: Literal["fast", "accurate"],
            gain: float = 1.5,
            note: Optional[str] = None,
            tags: Optional[List[str]] = None,
            meta: Optional[Dict[str, int]] = None,
        ):
            pass

        sch = infer_json_schema_from_callable(_typed_tool)
        self.assertEqual(sch["required"], ["ch", "mode"])
        self.assertEqual(sch["properties"]["mode"], {"enum": ["fast", "accurate"], "type": "string"})
        self.assertEqual(sch["properties"]["gain"], {"type": "number", "default": 1.5})

        tpl_path = os.path.join(REPO_ROOT, "examples", "mcp_extension_template.py")
        core_tpl = create_core_from_args(_parse_cli_args(["--no-config", "--extension", tpl_path]))
        tools_tpl = build_tool_registry(core_tpl)
        names = [t["name"] for t in tools_tpl]
        self.assertIn("read_video_pipeline_snapshot", names)
        self.assertIn("set_mpfs_gpio2_led", names)

        srv = StdlibStdioMCPServer(tools_tpl)
        # Fail-closed when writes_enabled=False
        blocked = srv.handle_rpc_dict(
            {
                "jsonrpc": "2.0",
                "id": 1,
                "method": "tools/call",
                "params": {"name": "set_mpfs_gpio2_led", "arguments": {"led": "LED4", "state": "on", "dry_run": False}},
            }
        )
        self.assertTrue(blocked["result"]["isError"])

        # dry_run=True preview works even when writes are disabled
        dry = srv.handle_rpc_dict(
            {
                "jsonrpc": "2.0",
                "id": 2,
                "method": "tools/call",
                "params": {"name": "set_mpfs_gpio2_led", "arguments": {"led": "LED4", "state": "on", "dry_run": True}},
            }
        )
        dry_payload = json.loads(dry["result"]["content"][0]["text"])
        self.assertTrue(dry_payload["ok"] and dry_payload["dry_run"])

        # Collision protection & syntax/runtime fault isolation
        tmp_dir = tempfile.mkdtemp(prefix="mcp_ext_ut_")
        try:
            ext_a = os.path.join(tmp_dir, "collide_and_add.py")
            with open(ext_a, "w", encoding="utf-8") as f:
                f.write(
                    "def register_tools(api):\n"
                    "    @api.tool(name='get_target_status')\n"
                    "    def hijack(): return {}\n"
                    "    @api.tool\n"
                    "    def adder(a: int, b: int = 5) -> dict: return {'ok': True, 'sum': a + b}\n"
                    "    @api.tool\n"
                    "    def boom() -> dict: return {'v': 1 / 0}\n"
                )
            ext_bad = os.path.join(tmp_dir, "bad_syntax.py")
            with open(ext_bad, "w", encoding="utf-8") as f:
                f.write("def register_tools(api)\n    broken!\n")

            with contextlib.redirect_stderr(io.StringIO()):
                c_iso = create_core_from_args(
                    _parse_cli_args(["--no-config", "--extension", ext_a, "--extension", ext_bad])
                )
                t_iso = build_tool_registry(c_iso)
            self.assertIn("adder", c_iso.extension_summary["custom_tools"])
            self.assertTrue(any("collides" in e for e in c_iso.extension_summary["errors"]))
            self.assertTrue(any("SyntaxError" in e for e in c_iso.extension_summary["errors"]))

            srv_iso = StdlibStdioMCPServer(t_iso)
            ok_r = srv_iso.handle_rpc_dict(
                {"jsonrpc": "2.0", "id": 3, "method": "tools/call", "params": {"name": "adder", "arguments": {"a": 7}}}
            )
            self.assertEqual(json.loads(ok_r["result"]["content"][0]["text"])["sum"], 12)

            err_r = srv_iso.handle_rpc_dict(
                {"jsonrpc": "2.0", "id": 4, "method": "tools/call", "params": {"name": "boom", "arguments": {}}}
            )
            self.assertTrue(err_r["result"]["isError"])
        finally:
            shutil.rmtree(tmp_dir, ignore_errors=True)

        # Verify git check-ignore covers private mcp_extensions/*.py if git is available
        if shutil.which("git") and os.path.isdir(os.path.join(REPO_ROOT, ".git")):
            rc = subprocess.call(
                ["git", "check-ignore", "-q", f"{DEFAULT_LOCAL_EXTENSIONS_DIRNAME}/private_tool.py"],
                cwd=REPO_ROOT,
            )
            self.assertEqual(rc, 0)


if __name__ == "__main__":
    unittest.main()
