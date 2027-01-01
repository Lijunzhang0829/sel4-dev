set -euo pipefail
reject(){ if "$@"; then echo "unexpected success $*"; exit 1; fi; }
./pm generate >original
test "$(grep -c 'by sorry /- x' original)" = 654
echo '{"x0001":"by cases sz <;> rfl","x0237":"by sorry"}' >mixed
reject ./pm check-batch mixed
./pm check-batch mixed --partial >receipt
key=$(cut -d' ' -f1 receipt)
reject ./pm accept "$key"
./pm accept "$key" --partial
./pm list|grep 'x0001 .*selected'
./pm list|grep 'x0237 .*open'
echo rfl | ./pm check x0237 >candidate
echo 'by cases sz <;> rfl'| ./pm check x0001 >replace
./pm accept "$(cut -d' ' -f1 replace)" --replace
reject ./pm accept "$(cut -d' ' -f1 candidate)"
echo LOWERING_PARTIAL_OK
