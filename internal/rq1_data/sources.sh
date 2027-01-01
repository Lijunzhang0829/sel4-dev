#!/bin/bash
# Run from the worktree root into a fresh internal data directory.
set -euo pipefail
ROOT="$PWD"
mkdir -p reports/pm-internal/rq1-data/{private,public,evidence}
cd reports/pm-internal/rq1-data/private
fetch() {
  if ! test -f "$2"; then
    curl -fsSL --retry 3 "$1" -o "$2.part"
    echo "$3  $2.part" | sha256sum -c -
    mv "$2.part" "$2"
  fi
  echo "$3  $2" | sha256sum -c -
}
fetch https://raw.githubusercontent.com/mgwiki/alg_top/d1b798606a3bd840e48ea6d48ca4a9b85da06dc1/mglib/Math_Background.mg initial.mg f4a60c3e17c4bb31c1126b3d8f29325b59e7220330d763a8f44935114603bb4b
fetch https://raw.githubusercontent.com/mgwiki/alg_top/fd2ca30efb07fdd643e495ba54ee6672482757a8/bin/megalodon megalodon 0600778828a3fd071cb59fdd5c7763a6813ee6128b4817fcafb4a8cfe8893210
chmod +x megalodon
fetch https://isabelle.in.tum.de/website-Isabelle2016-1/dist/Isabelle2016-1_linux.tar.gz isabelle16.tgz b9ac02fc086c7242a2424839d4daf9d4d24e9360fe3368fe20598758ab7b2cf0
test -d Isabelle2016-1 || tar xzf isabelle16.tgz
fetch https://www.isa-afp.org/release/afp-CISC-Kernel-current.tar.gz cisc.tgz 6233aa1b1ac6336a23be37041f5b2be12014446d0acdf67c1e377b6faf0425ef
test -d CISC-Kernel || tar xzf cisc.tgz
if ! test -d echronos-proofs; then
  git clone --no-checkout https://github.com/echronos/echronos-proofs echronos-git
  git -C echronos-git archive --prefix=echronos-proofs/ 5983821e591c6878f1fe96aa831e11c5c97ce385 | tar xf -
fi
test -e crefine.json || scp serverb:regen-runs/proofmason-crefine-a8-auto-8h-20261228-001/task/benchmark.json crefine.json
test -e crefine-source.json || scp serverb:regen-runs/codex-crefine-astra63-medium-s10-c4-12h-20261227-001/task/benchmark.json crefine-source.json
isabelle scala "$ROOT/internal/rq1_data/spans.scala" CISC-Kernel/{step,trace/*}/*.thy echronos-proofs/verif/*.thy > spans64.tsv.new
mv spans64.tsv.new spans64.tsv
