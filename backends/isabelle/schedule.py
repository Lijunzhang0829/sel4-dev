"""Experiment clock for verification receipts."""
import os
import time


def elapsed():
    origin = float(os.getenv('PM_ACTIVE_ORIGIN', '0'))
    return max(0, time.monotonic() - origin) if origin else time.time()


def remaining():
    return float(os.getenv('PM_ACTIVE_UNTIL', 'inf')) - time.monotonic()
