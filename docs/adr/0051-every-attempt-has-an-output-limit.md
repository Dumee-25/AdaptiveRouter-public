# ADR 0051: Every attempt sends the provider the output limit it was reserved with

- Status: Accepted
- Date: 2026-12-25

## Context

SPEC.md 7.4 and 14.2 reserve budget for an attempt at an upper bound on its output: the
request's `max_tokens`, else the smaller of the policy's `max_output_tokens_bound` and the
deployment's own limit. The Anthropic adapter sends that bound to the provider, because its
API requires a limit (ADR 0026). The OpenAI-style adapter sent a limit only when the client
gave one. Without it a provider may write as much as the model allows, so the "upper bound"
was not one: a single long answer could cost many times what was held for it, and several at
once could take a project past a hard budget. The mock always answers in a few tokens, so no
test showed it.

## Decision

An adapter sends the attempt's output bound as the limit when the client gives none, on every
provider, whether or not the project has a budget. The client's own `max_tokens` is sent
unchanged. A test through the whole gateway checks, during the upstream call, that the amount
held covers the limit that was sent.

It does not depend on there being a budget, because an answer's length should not change when
someone adds one, and the per-request cost cap is judged against the same bound.

## Consequences

- An answer to a request without `max_tokens` now stops at the bound, with
  `finish_reason: "length"`. That was already so on Anthropic. A policy whose clients expect
  long answers needs a higher `max_output_tokens_bound`, which also holds more budget per
  request.
- OpenAI counts hidden reasoning in the limit, so a reasoning model with a low bound can spend
  it all and return little or no text.
- The bound covers the output only. Input tokens are estimated from characters
  (`chars_div_4_heuristic`), so text that tokenises densely can still cost somewhat more than
  was reserved. The attempt is settled at what the provider reports.
