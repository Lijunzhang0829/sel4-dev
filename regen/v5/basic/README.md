# Verification-only Refine Harness

This distribution prepares an isolated experiment from a trusted, proof-free
repository-planning-input.json or benchmark.json. Run from the checkout root.

```sh
python3 -B -m regen.v5.base "$INPUT" "$NEW_STAGE"
python3 -B -m unittest regen.v5.test_basic
bash regen/v5/basic/smoke.sh "$CHECKER_ASSETS"
```

The smoke test uses Docker, the local sel4-public:tuned image, two synthetic goals
and the frozen Isabelle assets. It does not need model access. Preparing a stage
does not run a campaign. Verify manifest.json before starting an experiment.

Use a fresh container with no checkout, prior runs or Git metadata mounted.
Mount task at /task and tooling at /internal/tooling read-only. Mount the private
work and log directories at /work and /log read-write. Provide a fresh writable
/agent-home, a read-only /runtime with Codex, and read-only checker assets.
Map isabelle to /workspace/verification/isabelle, l4v to /sel4-project/verification/l4v,
semantic-base to /semantic-base and heaps to /parent-heaps.

Run bash /task/launch.sh as root in the container with PM_ARM=codex, an unused
nonzero HARNESS_UID and HARNESS_GID, a unique CAMPAIGN_ID and CAMPAIGN_SECONDS.
Set PM_MAX_AGENTS including the coordinator and PM_NATIVE_SLOTS independently.
The slot count accepts auto. The agent can create tools in its private workspace,
communicate with native peers, read its own verified selections and choose its
strategy. Preserve supplied tools and verification state. Keep host-side recovery,
private credentials and experiment records outside the published checkout.
