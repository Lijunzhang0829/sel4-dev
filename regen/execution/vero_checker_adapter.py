"""Compatibility import for the original module location."""
import sys

from regen.vero import vero_checker_adapter as _implementation

sys.modules[__name__] = _implementation
