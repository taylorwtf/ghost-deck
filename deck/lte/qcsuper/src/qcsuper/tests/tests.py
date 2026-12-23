#!/usr/bin/env python3
# -*- encoding: Utf-8 -*-
from unittest import TestLoader, TestSuite, TextTestRunner

"""
    Doc.: https://docs.python.org/3/library/unittest.html
"""

loader = TestLoader()
runner = TextTestRunner(verbosity=2)

try:
    import test_diag_utilities
    import tests_usbmodem_argparser
except ImportError:
    from qcsuper.tests import test_diag_utilities, tests_usbmodem_argparser

suite = TestSuite(
    [
        loader.loadTestsFromModule(tests_usbmodem_argparser),
        loader.loadTestsFromModule(test_diag_utilities),
    ]
)
runner.run(suite)
