"""Compatibility import for the original module location."""
import sys

from regen.checker import native_check_receipt as _implementation

sys.modules[__name__] = _implementation
