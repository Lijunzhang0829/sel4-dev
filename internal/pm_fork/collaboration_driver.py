"""Read-only paired exercise of the two staged CLI implementations."""
from contextlib import nullcontext, redirect_stdout
import hashlib
import io
import json
import os
from pathlib import Path
import sys
from unittest.mock import patch


def run():
    sys.path.insert(0, "/work")
    import native
    import board
    import usage_examples
    # Only intercept the output sink and write lock. No workers are running and
    # the exact same checkpoint is mounted read-only in both containers.
    root = Path("/work/state/refine")
    if (root/"selection.pending").exists():
        raise ValueError("Pending selection")
    selected = json.loads((root/"selected.json").read_bytes())
    first, second = sorted(selected)[:2]
    observed = []

    def capture(kind, **kwargs):
        observed.append((kind, kwargs))
        return "offline"

    def call(module, *args):
        out = io.StringIO()
        with patch.object(sys, "argv", ["pm", *args]), redirect_stdout(out):
            module.main()
        return hashlib.sha256(out.getvalue().encode()).hexdigest()

    with patch.object(native.Inventory, "lock", lambda self:nullcontext()), \
            patch.object(native.tr, "emit", capture), patch.dict(os.environ, PM_ATTEMPT="offline"):
        digest = call(native, "show", first)
        call(board, "decision", second, first, "template", "--source", "direct_message",
             "--ref", "first", "--ref", "second")
    decision, = [e for kind, e in observed if kind == "helper_decision"]
    refs = decision.get("reference_hashes") or [decision.get("reference_hash")]
    hash_blocks = getattr(usage_examples, "declaration_hashes", lambda _:[])
    return dict(selected=len(selected), rendered=digest,
                provider_receipts=sum(k == "provider_read" for k, _ in observed),
                distinct_refs=len(set(filter(bool, refs))),
                hashed_blocks=sum(len(hash_blocks(item["aux"])) for item in selected.values()))


if __name__ == "__main__":
    print(json.dumps(run()))
