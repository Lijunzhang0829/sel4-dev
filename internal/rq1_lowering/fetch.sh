#!/bin/bash
# Reproduce from a fresh directory. The original proof sources stay under private/.
set -euo pipefail
umask 077
mkdir private
rev=3bd1195cb62b95de93641c5645f164cab5f6e74f
curl -fsSL --retry 2 "https://codeload.github.com/google-deepmind/code-verification/tar.gz/$rev" |
tar -xz -C private --strip-components=1 --wildcards \
 '*/asm-verify/AsmCore/*' '*/asm-verify/X86/*' '*/asm-verify/ProofLib/Core/*' \
 '*/asm-verify/ProofLib/X86/*' '*/third_party/iris-lean-077ececc/*' \
 '*/asm-verify/lean-toolchain' '*/asm-verify/LICENSE' '*/asm-verify/ProofLib/X86.lean' \
 '*/asm-verify/X86.lean' '*/asm-verify/AsmCore.lean'
mv private/asm-verify private/src
cd private
curl -fsSL --retry 2 'https://github.com/leanprover/lean4/releases/download/v4.37.0/lean-4.37.0-linux.tar.zst' -o lean.tar.zst
echo '7b808df6098591a7f3ce1d473e7a6d55043683fc9fb35242db744ce871f25a43  lean.tar.zst' |sha256sum -c -
tar --zstd -xf lean.tar.zst
