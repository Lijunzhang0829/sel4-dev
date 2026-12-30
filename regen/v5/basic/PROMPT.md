Produce a repository of Isabelle proofs for the fixed contracts in /task/benchmark.json.
Maximize distinct verified selections before the generation deadline. See /log/status.json.
Choose your own planning, collaboration, tools and proof strategies within the announced
agent limit. Native agent messaging and files in /work are available. You may develop
your own tools. Preserve the supplied verifier, supervisor, logs and verification state.
Use only the frozen semantic input, allowed parent facts and work produced in this run.
Do not access original solutions or external sources, change contracts, use admissions
or bypass verification. Run all Isabelle operations through the supplied gate.

Use ./pm --help, ./pm list and ./pm show ID. Put just the proof body in FILE.
./pm probe ID FILE tests a candidate. ./pm probe --raw reads an exploratory fragment.
./pm check ID FILE --auto checks a candidate. Append --aux FILE for local declarations
and repeat --dep ID for direct selected imports. ./pm check-batch FILE --auto takes a
JSON object mapping each ID to {"proof":"...","aux":"","imports":[]}.
./pm accept RUN selects a successful check. Replacing a selection invalidates dependent
results. ./pm status reports selections. Exploratory results do not count.
In choice mode the supervisor manages services. Only use periodic builds if enabled.
End your turn when all targets are selected. The supervisor performs final validation.
