"""Compatibility import for the original module location."""
import sys

from regen.proofmason import parallel_file_planner as _implementation

sys.modules[__name__] = _implementation
