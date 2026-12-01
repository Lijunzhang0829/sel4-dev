"""Compatibility import for the original module location."""
import sys

from regen.proofmason import publication_manager as _implementation

sys.modules[__name__] = _implementation
