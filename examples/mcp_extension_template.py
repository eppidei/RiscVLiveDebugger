# examples/mcp_extension_template.py
"""
Starter template for private / project-specific MCP tools in RISC-V Live Debugger.

HOW TO USE PRIVATELY (stays out of public git history):
  Option A — Local git-ignored drop-in folder:
      Copy this file to `<repo>/mcp_extensions/my_project_tools.py`.
      `mcp_server.py` auto-discovers `<repo>/mcp_extensions/*.py` on startup
      (and `mcp_extensions/` is ignored by `.gitignore`).

  Option B — Keep inside your firmware repository:
      Save this file inside your firmware project (e.g. `mcp_tools/board_tools.py`)
      and reference it in `mcp_server_config.json` (globally or inside a board profile)
      or pass `--extension path/to/board_tools.py`.

Verify registration anytime with:
    python mcp_server.py --self-test --extension examples/mcp_extension_template.py
"""
from typing import Any, Dict, Literal


def register_tools(api) -> None:
    """
    Entry point called once at `mcp_server.py` startup.
    Use `api.read(...)`, `api.read_one(...)`, `api.write(...)`, `api.capture_buffer(...)`,
    `api.capture_series(...)`, and `api.analyze(...)` so your custom tools automatically
    inherit `jtag_lock` thread safety, DWARF typing, micro-halt slicing, `WritePolicy`
    allowlists/clamps, readback verification, and `rollback_target_writes`.
    """

    @api.tool(read_only=True)
    def read_video_pipeline_snapshot() -> Dict[str, Any]:
        """Read a domain-specific snapshot of PolarFire SoC AN4723 video gain & clock variables."""
        res = api.read(
            [
                "in_gain",
                "r_gain",
                "g_gain",
                "b_gain",
                "contrast",
                "brightness",
                {"expr": "0x20002084", "var_type": "uint32"},  # SYSREG->SUBBLK_CLOCK_CR
            ]
        )
        if not res.get("ok"):
            return res
        by_expr = {
            it["expr"]: {"status": it["status"], "value": it.get("value"), "raw_hex": it.get("raw_hex")}
            for it in res.get("results", [])
        }
        return {
            "ok": True,
            "target_hart": res.get("target_hart"),
            "snapshot": by_expr,
        }

    @api.tool(read_only=False)
    def set_mpfs_gpio2_led(
        led: Literal["LED3", "LED4"],
        state: Literal["on", "off"],
        dry_run: bool = False,
    ) -> Dict[str, Any]:
        """
        Switch PolarFire SoC LED3 (MSS_GPIO_2) or LED4 (MSS_GPIO_3) on/off via GPIO2_LO MMIO.
        Requires `--allow-writes` and `0x20122000..0x201220FF` in `write_policy.allowed_address_ranges`
        (unless `dry_run=True`).
        """
        bit_mask = "0x00000004" if led == "LED3" else "0x00000008"
        # GPIO2_LO->GPIO_SET_BITS = 0x201220A4, GPIO2_LO->GPIO_CLR_BITS = 0x201220A0
        reg_addr = "0x201220A4" if state == "on" else "0x201220A0"

        # Note: Write-only SET/CLR strobes read back 0, so verify_readback=False on the strobe
        # followed by an explicit read of GPIO2_LO->GPIO_OUT (0x20122088).
        wr = api.write(
            writes=[{"expr": reg_addr, "var_type": "uint32", "value": bit_mask}],
            verify_readback=False,
            dry_run=dry_run,
            reason=f"Custom tool set_mpfs_gpio2_led({led}, {state})",
        )
        if not wr.get("ok") or dry_run:
            return wr

        gout = api.read_one("0x20122088", var_type="uint32")
        bit_idx = 2 if led == "LED3" else 3
        raw_word = int(gout["value"]) if gout.get("ok") and gout.get("value") is not None else None
        actual_bit = ((raw_word >> bit_idx) & 1) if raw_word is not None else None
        return {
            "ok": True,
            "led": led,
            "requested_state": state,
            "gpio2_out_hex": gout.get("raw_hex"),
            "led_bit_readback": actual_bit,
            "transaction_id": wr.get("transaction_id"),
        }
