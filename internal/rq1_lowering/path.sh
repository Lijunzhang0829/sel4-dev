# Lean resolves the first ProofLib package on LEAN_PATH. Combine the two roots.
overlay=$(mktemp -d)
mkdir "$overlay/ProofLib"
for pkg in Core X86; do
    ln -s "/repo/src/ProofLib/$pkg/.lake/build/lib/lean/ProofLib/$pkg" "$overlay/ProofLib/$pkg"
done
export LEAN_PATH="$overlay:$LEAN_PATH"
