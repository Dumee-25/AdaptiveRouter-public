"""Routing in the gateway: the policy in force, the evidence it needs, the decision.

The decision itself is made by the ``adaptive_router`` package, which is pure.
This package is the part that touches state: it reads the policy and evidence,
hands them to the engine as one snapshot, and records what was decided.
"""
