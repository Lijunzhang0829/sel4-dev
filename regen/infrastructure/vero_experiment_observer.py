"""Compatibility import for the original module location."""
import sys

from regen.vero import vero_experiment_observer as _implementation

sys.modules[__name__] = _implementation
