"""Compatibility import for the original module location."""
import sys

from regen.checker import native_fact_audit as _implementation

sys.modules[__name__] = _implementation
