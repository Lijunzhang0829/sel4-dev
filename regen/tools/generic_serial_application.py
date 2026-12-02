"""Compatibility import for the original module location."""
import sys

from regen.infrastructure import generic_serial_application as _implementation

if __name__ == "__main__":
    _implementation.main()
else:
    sys.modules[__name__] = _implementation
