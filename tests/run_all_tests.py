#!/usr/bin/env python3
"""
Offline Regression Test Runner for RISC-V Live Tuner & Telemetry Dashboard.

Runs all unit and mocked GUI/MCP integration tests using only the Python standard library
`unittest` runner (zero physical hardware or live OpenOCD required).

Usage:
    python tests/run_all_tests.py
"""
import os
import sys
import time
import unittest

TESTS_DIR = os.path.dirname(os.path.abspath(__file__))
REPO_ROOT = os.path.dirname(TESTS_DIR)
if REPO_ROOT not in sys.path:
    sys.path.insert(0, REPO_ROOT)


def main() -> int:
    t0 = time.perf_counter()
    loader = unittest.defaultTestLoader
    suite = loader.discover(start_dir=TESTS_DIR, pattern="test_*.py", top_level_dir=REPO_ROOT)
    runner = unittest.TextTestRunner(verbosity=2)
    result = runner.run(suite)
    dt = time.perf_counter() - t0
    status = "PASSED" if result.wasSuccessful() else "FAILED"
    print(f"\n[{status}] Ran {result.testsRun} test(s) in {dt:.2f}s.")
    return 0 if result.wasSuccessful() else 1


if __name__ == "__main__":
    sys.exit(main())
