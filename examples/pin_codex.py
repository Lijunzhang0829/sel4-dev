"""Generate a local, credential-free ProofMason config for the installed Codex."""
import hashlib
import json
from pathlib import Path
import shutil
import subprocess
import sys


def sha(path):
    with path.open('rb') as f:
        return hashlib.file_digest(f, 'sha256').hexdigest()


def main():
    if len(sys.argv) != 2:
        raise SystemExit('Usage: python3 examples/pin_codex.py OUTPUT.json')
    binary = Path(shutil.which('codex') or 'codex').resolve(strict=True)
    host = binary.with_name('codex-code-mode-host')
    image = subprocess.check_output(['docker', 'image', 'inspect', 'python:3.11-slim',
                                     '--format', '{{.Id}}'], text=True).strip()
    settings = dict(codex_bin=str(binary), codex_sha256=sha(binary),
                    codex_code_mode_host_sha256=sha(host),
                    model_isolation=dict(required=True, image=image))
    with Path(sys.argv[1]).open('x') as out:
        json.dump(settings, out, indent=2)


if __name__ == '__main__':
    main()
