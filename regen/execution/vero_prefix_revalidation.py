"""Compatibility import for the original module location."""
import sys

from regen.vero import vero_prefix_revalidation as _implementation

sys.modules[__name__] = _implementation
