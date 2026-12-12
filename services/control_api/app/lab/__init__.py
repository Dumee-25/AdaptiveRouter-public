"""Tenax Lab: benchmarks, replays, evaluation runs and the playground (SPEC.md section 15).

Runs are rows in PostgreSQL that the ``lab-worker`` process (``app.lab.worker``) executes,
off the gateway's request path. Every number a report shows is labelled ``simulated``,
``replayed`` or ``live measured``; see ADR 0030. Evaluation items are sealed to the
worker's key and kept only for scoring; see ADR 0031.
"""
