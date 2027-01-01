# Executed inside the disposable container via semantic.sh.
set -euo pipefail
ls /output/*/Semantic_Base
mkdir -p /tmp/smoke/thy
cd /tmp/smoke/thy
sed '/(\* BATCH_CHECK \*)/r /basic/batch.ML' /basic/resident.ML >resident.ML
sed 's/val arch = run "context begin interpretation Arch ." base/val arch = base/' /basic/probe.ML >probe.ML
grep -q 'val arch = base' probe.ML
run_ml() {
  timeout 90 isabelle process -d /base -l Semantic_Base -o threads=2 -o parallel_proofs=0 -o quick_and_dirty=false -e "$(cat "$1")"
}
await_line() {
  for _ in $(seq 1 650); do
    grep -q "$1" "$log" && return 0
    kill -0 "$pid" 2>/dev/null || break
    sleep .1
  done
  cat "$log"
  exit 1
}
if [[ $dataset == cisc ]]; then
  good='lemma smoke: "atomic_step_invariant s = sp_subset s" by (simp add: atomic_step_invariant_def)'
else
  good='lemma smoke: "user0 = 2" by (simp add: user0_def)'
fi
bad='lemma bad: "False" by simp'
touch stop
run_ml /basic/probe.ML >raw.log 2>&1 || true
grep -i 'Arch' raw.log
rm stop
for service in probe resident; do
  log=$service.log
  run_ml "$service.ML" >"$log" 2>&1 &
  pid=$!
  await_line "${service^^}_READY"
  for i in 1 2 3; do
    printf -v id '%032d' "$i"
    text=$good
    if [[ "$i" == 2 ]]; then text=$bad; fi
    if [[ $service == probe ]]; then
      printf '%sS0%s' "$id" "$text" >tmp
      mv tmp request
      await_line "PROBE_DONE $id"
    else
      printf 'theory Smoke imports "Semantic_Base.Semantic_Root" begin\n%s\nend\n' "$text" > Smoke.thy
      printf '%s\nSmoke\nSmoke\nfull\n10' "$id" >tmp
      mv tmp ../request
      await_line "RESIDENT_END $id"
    fi
  done
  touch stop ../stop
  wait "$pid"
  cat "$log"
  rm stop ../stop
  for i in 1 2 3; do
    printf -v id '%032d' "$i"
    block=$(sed -n "/_START $id/,/_\(END\|DONE\) $id/p" "$log")
    if [[ "$i" == 2 ]]; then
      grep -Eq 'PROBE_ERROR|^\*\*\*' <<<"$block"
      if grep -Eq 'PROBE_FINISHED|HARNESS_COMPLETE' <<<"$block"; then exit 1; fi
    else
      grep -Eq 'PROBE_FINISHED|HARNESS_COMPLETE' <<<"$block"
    fi
  done
  echo "PASS $service"
done
