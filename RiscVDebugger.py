#!/usr/bin/env python3
"""Root launcher for the RISC-V Live Tuner, Telemetry & Hardware Breakpoint Dashboard.

Usage:
    python RiscVDebugger.py
"""
import os
import sys

PROJECT_ROOT = os.path.dirname(os.path.abspath(__file__))
if PROJECT_ROOT not in sys.path:
    sys.path.insert(0, PROJECT_ROOT)

from gui.app import ModernOpenOCD_GUI, ToolTip, main  # noqa: E402

__all__ = ["ModernOpenOCD_GUI", "ToolTip", "main"]

if __name__ == "__main__":
    main()
