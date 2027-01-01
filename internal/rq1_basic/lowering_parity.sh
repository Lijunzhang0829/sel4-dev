set -eu
# x0001 is the single changed term in the negative full replay.
printf ":= by\n  cases sz <;> rfl" >valid
echo 'by exact False.elim' >invalid
./pm probe-server &
probe=$!
./pm serve &
resident=$!
for i in $(seq 1 100); do
    if compgen -G 'state/*/probe.1.sock' && compgen -G 'state/*/resident.1.sock'; then break; fi
    sleep .2
done
for mode in probe resident cold; do
    cmd=(./pm check x0001)
    opt=()
    case "$mode" in
        probe) cmd=(./pm probe x0001);;
        resident) opt=(--resident);;
    esac
    "${cmd[@]}" valid "${opt[@]}"
    if "${cmd[@]}" invalid "${opt[@]}" 2>err; then exit 1; fi
    grep -i 'type mismatch' err
    echo "PASS $mode"
done
./pm stop probe
./pm stop resident
wait "$probe"
wait "$resident"
