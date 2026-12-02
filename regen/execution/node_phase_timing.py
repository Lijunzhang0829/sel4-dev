"""Compatibility import for the original module location."""
import sys

from regen.checker import node_phase_timing as _implementation

sys.modules[__name__] = _implementation
