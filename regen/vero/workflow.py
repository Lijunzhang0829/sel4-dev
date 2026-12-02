"""Repository self-planning instructions for the VERO-style adaptation."""

PLANNING_PREAMBLE = """Use the VERO-style workflow. You are the agent responsible for both planning and
proving the fixed targets. Before proof generation, inspect the owner-blind
inventory and use repository_plan to propose your own theories, assign every fixed
target exactly once, and specify the imports and intended proof order. Validate
and accept your plan through the declaration preflight. Build reusable, fully
checked helper lemmas for common proof obligations. Preserve working proofs and
use checker feedback to try distinct approaches before setting a difficult target
aside. You choose proof order, helpers, batch sizes, methods, retrieval and checks."""
