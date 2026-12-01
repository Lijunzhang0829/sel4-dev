"""Compatibility import for the original module location."""
import sys

from regen.checker import checker_policy as _implementation

sys.modules[__name__] = _implementation
