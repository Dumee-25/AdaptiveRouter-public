# TypeScript example

Calls the Tenax gateway with the official OpenAI SDK for Node: one request, one stream,
and one structured refusal. Only the base URL and the key differ from calling OpenAI.

```bash
cd examples/typescript
npm ci
TENAX_BASE_URL=http://127.0.0.1:18080/v1 \
TENAX_API_KEY=tx_test_dev_only_key_for_local_use_0000000000000000000 \
npm start
```

In PowerShell set the variables with `$env:TENAX_API_KEY = "..."` first. The key above is
the development stack's published placeholder; against any other Tenax use a key created
for your project in the console (shown once). Node 24 runs `index.ts` directly;
`npm run typecheck` checks it against the SDK's types.

Notes for a real application:

- Keep the SDK's own retries off (`maxRetries: 0`) or low: Tenax already retries and falls
  back across deployments before the first byte, and every error says whether trying again
  may help (`error.error.retryable`).
- Log `x-tenax-request-id` with your own request; it finds the trace in Insights.
- Pin the SDK version and run this example after upgrading it. The tested version is in
  `package-lock.json`.
