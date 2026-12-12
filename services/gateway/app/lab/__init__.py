"""What the gateway does for Tenax Lab (ADR 0030), on behalf of the control plane only.

- ``capture``: a project's routing state as a stored-snapshot document, so a run can
  make every one of its decisions from the same state, again and again.
- ``execute``: one live call along the aliases a stored decision chose, through the
  same attempt machinery as an application's request (admission, circuit breakers,
  budget reservations, metering), recorded in the ledger with ``origin = 'lab'``.

Nothing here records a routing decision, a shadow evaluation or an output-length
observation: a Lab call is a measurement, and must not teach the router.
"""
