"""Compatibility import for the original module location."""
import sys

from regen.vero import vero_import_graph as _implementation

sys.modules[__name__] = _implementation
