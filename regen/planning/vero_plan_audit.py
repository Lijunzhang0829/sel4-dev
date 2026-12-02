"""Compatibility import for the original module location."""
import sys

from regen.vero import vero_plan_audit as _implementation

if __name__ == "__main__":
    raise SystemExit(_implementation.main())
else:
    sys.modules[__name__] = _implementation
