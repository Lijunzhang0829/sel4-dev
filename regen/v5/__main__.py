"""Prepare an isolated v5 workspace. Use regen.v5.base for verification only."""
import argparse
from pathlib import Path

from .base import _stage, benchmark, prepare as prepare_base


METHODS = {f"work/{name}": f"work/{name}" for name in (
    "pm board.py head_order.py theory_graph.py assistance.py statements.py usage_examples.py foundation.py export_facts.ML "
    "prepare_facts.py proof_library.py live_facts.py retirement.py knowledge_events.py reuse_extension.py"
).split()}
METHODS.update({f"task/{name}": f"task/{name}" for name in ("PROMPT.md", "CONTINUE.txt")})


def prepare(source, output, *, theory_plan=None, agent_plan=None, harness="proofmason"):
    if harness == "basic":
        if theory_plan is not None or agent_plan is not None:
            raise ValueError("Verification-only workspace cannot preload plans")
        return prepare_base(source, output)
    if harness != "proofmason":
        raise ValueError("Unknown harness")
    if theory_plan is not None and agent_plan is not None:
        raise ValueError("Select one Theory plan")

    def configure(task):
        if theory_plan is not None:
            from .theory_plan import stage_plan
            stage_plan(task, theory_plan)
        if agent_plan is not None:
            from .theory_plan import stage_agent_plan
            stage_agent_plan(task, agent_plan)

    return _stage(source, output, METHODS, configure)


if __name__ == "__main__":
    cli = argparse.ArgumentParser(description=__doc__)
    cli.add_argument("source", type=Path, help="frozen repository-planning-input.json or benchmark.json")
    cli.add_argument("output", type=Path, help="new staging directory")
    cli.add_argument("--harness", choices=("basic", "proofmason"), default="proofmason")
    plans = cli.add_mutually_exclusive_group()
    plans.add_argument("--agent-plan", type=Path, help="Frozen regen plan directory with an Agent bundle")
    plans.add_argument("--theory-plan", type=Path, help="Frozen v5 Theory plan directory for initial ownership")
    args = cli.parse_args()
    print("Prepared", prepare(args.source, args.output, theory_plan=args.theory_plan,
                              agent_plan=args.agent_plan, harness=args.harness), "fixed targets in", args.output)
