#!/usr/bin/env python3
# -*- encoding: Utf-8 -*-
import sys
from unittest import TestLoader, TestSuite, TextTestRunner

"""
    Doc.: https://docs.python.org/3/library/unittest.html
"""

loader = TestLoader()
runner = TextTestRunner(verbosity=2)

try:
    import test_diag_utilities
    import tests_usbmodem_argparser
    import tests_usbmodem_discovery_and_transport
except ImportError:
    from qcsuper.tests import (
        test_diag_utilities,
        tests_usbmodem_argparser,
        tests_usbmodem_discovery_and_transport,
    )

suite = TestSuite(
    [
        loader.loadTestsFromModule(tests_usbmodem_argparser),
        loader.loadTestsFromModule(tests_usbmodem_discovery_and_transport),
        loader.loadTestsFromModule(test_diag_utilities),
    ]
)
result = runner.run(suite)
sys.exit(0 if result.wasSuccessful() else 1)
