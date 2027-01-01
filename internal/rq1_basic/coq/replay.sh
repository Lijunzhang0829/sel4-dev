set -eu
export COQPATH=/ref
cd /ref/LayerSem
coq_makefile -f _CoqProject -o Makefile
make -j4
cd /ref/SeKVMProof/Proof
coq_makefile -f _CoqProject -o Makefile
make -j4 $(grep -E '\.v$' _CoqProject | grep -v 'Proof.v$' |sed 's/\.v$/.vo/')
echo BASE_OK
make -j4 -k
echo REFERENCE_OK
