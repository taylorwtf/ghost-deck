#!/usr/bin/env python3
# -*- encoding: Utf-8 -*-
from unittest import main, TestLoader, TestSuite, TextTestRunner

"""
    Doc.: https://docs.python.org/3/library/unittest.html
"""

loader = TestLoader()
runner = TextTestRunner(verbosity=2)

try:
    import tests_diag_debug_logging
    import tests_usbmodem_argparser
except ImportError:
    from qcsuper.tests import (
        tests_diag_debug_logging,
        tests_usbmodem_argparser,
    )

suite = TestSuite(
    [
        loader.loadTestsFromModule(tests_usbmodem_argparser),
        loader.loadTestsFromModule(tests_diag_debug_logging),
    ]
)
runner.run(suite)
