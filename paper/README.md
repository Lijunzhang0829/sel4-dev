# ProofMason Paper

Title: **ProofMason: Coordinating Repository-Level Proof Generation**

## Structure

- `main.tex`: Manuscript entry point
- `preamble.tex`, `usenix2019_v3.sty`, `references.bib`: Shared macros, USENIX style, and bibliography
- `sections/`:
  - `abstract.tex`
  - `introduction.tex`
  - `problem.tex`
  - `method.tex` and `method/{planning,construction,management}.tex`
  - `evaluation.tex` (skeleton for redesigned evaluation)
  - `related-work.tex`
  - `conclusion.tex`
- `figures/overview.pdf`: System overview diagram
- `texmf/`: Local TeX dependencies for USENIX fonts/packages

## Build

From the repository root:

```bash
bash paper/build.sh
```

Output PDF: `paper/build/main.pdf`.
