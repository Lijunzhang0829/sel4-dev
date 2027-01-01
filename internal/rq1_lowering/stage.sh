#!/bin/bash
# Run from the dataset root after prepare.py. Only copy non-target dependencies.
set -euo pipefail
test ! -e stage
mkdir stage
rsync -a --exclude='/src/ProofLib/X86/Lowering/' --exclude='*Lowering*' \
    --exclude='Lowering/' --exclude='/src/ProofLib/X86/Testing/' \
    --exclude='/src/ProofLib/X86/.lake/build/ir/ProofLib/X86/Testing/' \
    --exclude='/src/ProofLib/X86/.lake/build/lib/lean/ProofLib/X86/Testing/' \
    --exclude='*.setup.json' --exclude='*.log' \
    --include='/src/' --include='/third_party/' --exclude='/*' private/ stage/
if find stage -iname '*lowering*' | grep .; then echo 'unexpected residue'; exit 1; fi
cp -r task/ProofLib/X86/Lowering stage/src/ProofLib/X86/
# Only the scaffold may contain sorry. Never use this configuration for grading.
sed -i 's/^warningAsError = true$/warningAsError = false/' stage/src/ProofLib/X86/lakefile.toml
