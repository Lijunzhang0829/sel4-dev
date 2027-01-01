set -euo pipefail
reject(){ if "$@"; then echo "unexpected success $*"; exit 1; fi; }
ready(){
    for i in $(seq 1 100); do
        if compgen -G "state/*/$1.sock" >/dev/null; then return; fi
        kill -0 "$pid"
        sleep .2
    done
    exit 1
}
test "$(./pm list|wc -l)" = 654
./pm resources
./pm show x0079 --statement
./pm show x0237 --statement
echo 'rfl' >p
echo 'public theorem basicEnvRead (x : Val) (env : List Val) : envGet (x :: env) 0 = x := rfl' >a
echo 'basicEnvRead x env' >q
echo 'by exact False.elim' >bad
echo 'by sorry' >hole
cat >dependent <<'LEAN'
by
  simp only [AsmCore.Mem.canRead, Bool.and_eq_true] at hcan
  exact allMetaReadable_elem hcan.2 hi
LEAN
reject ./pm check x0007 dependent 2>err
grep -F sorryAx err
./pm probe-server --lane 2 &
pid=$!
ready probe.2
./pm probe x0079 p --lane 2
./pm probe x0079 p --lane 2 | grep '"reuse": 1'
reject ./pm probe x0079 bad --lane 2
reject ./pm probe x0079 hole --lane 2
echo '#check envGet' | ./pm probe x0079 --lane 2 --raw | grep envGet
./pm stop probe --lane 2
wait "$pid"
./pm check x0079 p --aux a >r
./pm accept "$(cut -d' ' -f1 r)"
./pm checkpoint x0079 --expected-reuse 2 >cp
./pm serve --checkpoint "$(cut -d' ' -f1 cp)" &
pid=$!
ready resident.1
./pm check x0237 q --dep x0079 --resident >r
./pm accept "$(cut -d' ' -f1 r)"
./pm stop resident
wait "$pid"
./pm list|grep ' selected$'
./pm export >batch
./pm check-batch batch >r
./pm inspect "$(cut -d' ' -f1 r)"|grep x0237
./pm generate >source
grep 'basicEnvRead x env' source
reject ./pm build --full
./pm build
echo LOWERING_SMOKE_OK
