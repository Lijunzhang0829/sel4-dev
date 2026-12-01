"""Compatibility import for the original module location."""
import sys

from regen.proofmason import reviewed_planning as _implementation

if __name__ == "__main__":
    _implementation.main()
else:
    sys.modules[__name__] = _implementation
