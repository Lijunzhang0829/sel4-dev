set -eu
reject(){ if "$@"; then echo "unexpected success $*"; exit 1; fi; }
./pm list
./pm show map --statement
./pm resources
echo 'Std.DHashMap.isEmpty_empty' >m
echo 'Std.HashMap.isEmpty_empty' >s
echo 'by exact False.elim' >bad
echo 'by sorry' >sorry
./pm probe-server --lane 2 &
pid=$!
wait_ready(){
 for i in $(seq 1 120); do
   if compgen -G "state/*/$1.sock" >/dev/null; then return; fi
   kill -0 "$pid"
   sleep .25
 done
 exit 1
}
wait_ready probe.2
./pm probe map m --lane 2
./pm probe map m --lane 2 | grep '"reuse": 1'
./pm probe map m --lane 2 --no-step-cache | grep '"reuse": 0'
reject ./pm probe map bad --lane 2
reject ./pm probe map sorry --lane 2
reject ./pm check set s
reject ./pm build --full
./pm check map m >r
./pm inspect "$(cut -d' ' -f1 r)"
./pm accept "$(cut -d' ' -f1 r)"
./pm probe --dep map --lane 2 --warm-prefix
echo '#check Std.HashMap.isEmpty_empty'| ./pm probe --raw --dep map --lane 2
./pm stop probe --lane 2
wait "$pid"
./pm checkpoint map --expected-reuse 2 >cp
./pm serve --checkpoint "$(cut -d' ' -f1 cp)" &
pid=$!
wait_ready resident.1
./pm check set s --dep map --resident >r
./pm accept "$(cut -d' ' -f1 r)"
./pm stop resident
wait "$pid"
./pm status
./pm generate --full
./pm build --full
cat >files/batch <<'JSON'
{"set":{"aux":"","proof":"Std.HashMap.isEmpty_empty","imports":["map"]},"map":{"aux":"","proof":"Std.DHashMap.isEmpty_empty","imports":[]}}
JSON
./pm check-batch files/batch >r
./pm accept "$(cut -d' ' -f1 r)" --replace
./pm list
./pm export | python3 -c "import json,sys; assert len(json.load(sys.stdin)) == 2"
echo LEAN_BASIC_OK
