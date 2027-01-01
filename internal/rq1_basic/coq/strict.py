"""Replace only two upstream base admissions; leave all benchmark targets untouched."""
from pathlib import Path

path=Path("reference/LayerSem/Libs/CommonLib.v")
s=path.read_text()
assert s.count("Admitted.")==2 and "Lemma shiftl_ge0_if':" in s and "Lemma of_N_shiftr:" in s
s=s.replace("Admitted.","Proof. intros. now apply Z.shiftl_nonneg. Qed.",1)
s=s.replace("Admitted.", """Proof.
  intros. rewrite N.shiftr_div_pow2, N2Z.inj_div, N2Z.inj_pow.
  rewrite Z.shiftr_div_pow2 by assumption. reflexivity.
Qed.""",1)
path.write_text(s)
