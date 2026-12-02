"""Compatibility import for the original module location."""
import sys

from regen.checker import check_protocol as _implementation

sys.modules[__name__] = _implementation
