"""Compatibility import for the original module location."""
import sys

from regen.checker import isabelle_node_checker as _implementation

sys.modules[__name__] = _implementation
