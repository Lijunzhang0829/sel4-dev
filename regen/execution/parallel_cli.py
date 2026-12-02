"""Compatibility import for the original module location."""
import sys

from regen.proofmason import parallel_cli as _implementation

sys.modules[__name__] = _implementation
