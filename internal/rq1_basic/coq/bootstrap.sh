#!/bin/bash
# Invoke from the source directory. Destination must be new and on the Docker host.
set -euo pipefail
d=${1:?pass a fresh destination}
mkdir "$d"
mkdir "$d"/{basic,build,logs,reference}
cp basic_cli.py contracts.py partial.py coq_backend.py query.py pm "$d/basic/"
cp *.sh verify_targets.py assumptions.py pilot.prompt prepare.py strict.py census.py "$d/"
cp Dockerfile /etc/ssl/certs/ca-certificates.crt "$d/build/"
cd "$d"
curl -fLSs --retry 3 https://codeload.github.com/columbia/osdi23-paper114-ae/tar.gz/refs/heads/artifact -o ae.tgz
echo '7868d0ff2b6e6526a737b957b6973e938226654d92a8d32e6159b443d5b2bc3b  ae.tgz' | sha256sum -c -
tar -xzf ae.tgz -C reference --strip-components=2 \
    osdi23-paper114-ae-artifact/verification/LayerSem \
    osdi23-paper114-ae-artifact/verification/SeKVMProof/Proof
python3 strict.py
docker build --iidfile image.id --network host build >logs/image 2>&1
docker run --rm --network none --user "$(id -u):$(id -g)" --cpus 4 --cpu-shares 512 \
    --memory 12g -v "$PWD/reference:/ref" -v "$PWD/base.sh:/base.sh:ro" \
    "$(cat image.id)" bash /base.sh >logs/base 2>&1
python3 prepare.py dataset --complete
bash freeze.sh
python3 verify_targets.py
export PM_WORK="$PWD/check"
source run.sh
docker run --rm "${opts[@]}" -v "$PWD/census.py:/census.py:ro" "$image" \
    python3 -I -B /census.py >logs/census 2>&1
bash run.sh <smoke.sh >logs/smoke 2>&1
