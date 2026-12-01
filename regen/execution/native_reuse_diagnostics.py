"""Compatibility import for the original module location."""
import sys

from regen.checker import native_reuse_diagnostics as _implementation

sys.modules[__name__] = _implementation
