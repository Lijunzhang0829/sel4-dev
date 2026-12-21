#!/usr/bin/env bash
set -euo pipefail

# Prefer an existing system installation; otherwise use the user installation.
paper_root="$(cd -- "$(dirname -- "${BASH_SOURCE[0]}")" && pwd)"
# Optional workspace-local dependencies for the official USENIX template.
if [[ -d "${paper_root}/texmf" ]]; then
  export TEXMFHOME="${paper_root}/texmf"
fi
if ! command -v latexmk >/dev/null 2>&1; then
  paper_tex_bin="${HOME}/.local/share/texlive/2026/bin/x86_64-linux"
  export PATH="${paper_tex_bin}:${PATH}"
fi
if ! command -v latexmk >/dev/null 2>&1; then
  echo "latexmk not found. Install TeX Live and latexmk first." >&2
  exit 127
fi

if (( $# == 0 )); then
  paper_dir="$(cd -- "$(dirname -- "${BASH_SOURCE[0]}")" && pwd)"
  set -- -pdf -synctex=1 -interaction=nonstopmode -halt-on-error \
    -file-line-error "-outdir=${paper_dir}/build" "${paper_dir}/main.tex"
fi
exec latexmk -cd "$@"
