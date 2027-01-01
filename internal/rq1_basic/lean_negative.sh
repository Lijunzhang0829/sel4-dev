set -eu
# Deliberately bypass the submission filter to exercise the independent audit.
audit_reject(){
  lean -o Goal_x.olean Goal_x.lean
  if echo '[{"id":"x","name":"x","statement":"theorem x : True"}]' | lean --run /basic/Audit.lean Init >out 2>&1; then
    echo 'invalid artifact accepted'
    exit 1
  fi
  grep -F "$1" out
}
echo 'theorem x : 1 = 1 := rfl' >Goal_x.lean
audit_reject 'type mismatch: x'
printf 'theorem helper : True := by sorry\ntheorem x : True := helper\n' >Goal_x.lean
audit_reject 'invalid axiom: sorryAx'
cat >mixed <<'JSON'
{"set":{"aux":"","proof":"by exact False.elim","imports":["map"]},"map":{"aux":"","proof":"Std.DHashMap.isEmpty_empty","imports":[]}}
JSON
./pm check-batch mixed --partial >r
key=$(cut -d' ' -f1 r)
if ./pm accept "$key"; then exit 1; fi
./pm accept "$key" --partial
./pm list | grep 'map .* selected'
./pm list | grep 'set .* open'
echo LEAN_NEGATIVE_OK
