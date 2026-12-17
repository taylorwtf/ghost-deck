"""Isolated ARM64 CPU inference lab for Ghost Deck (TB-X704V).

All experimental offline STT, RF anomaly scoring, and benchmark tooling lives
under ``deck/lab/`` and must remain isolated from production daemons supervised
by ``deck/deck_watchdog.sh`` until hardware graduation gates pass.
"""

DEFAULT_MAX_RSS_MB = 150.0
PIPELINE_RSS_BUDGET_MB = 350.0
MIN_THREADS = 2
MAX_THREADS = 4
DEFAULT_THREADS = 2
DEFAULT_NICE = 10
DEFAULT_TIMEOUT_S = 60.0
DEFAULT_MAX_TEMP_C = 75.0
