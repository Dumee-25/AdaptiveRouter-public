/**
 * Calling Tenax from TypeScript with the official OpenAI SDK (SPEC.md 5.3).
 *
 *   npm ci
 *   TENAX_BASE_URL=http://127.0.0.1:18080/v1 TENAX_API_KEY=tx_test_... npm start
 *
 * Only the base URL and the key change from a direct OpenAI call. The model names a
 * Tenax alias: `tenax/auto`, or `tenax/<task class>` such as `tenax/classify`, and the
 * project's routing policy picks the deployment. Node 24 runs this file as it is.
 */
import OpenAI, { APIError } from "openai";

const baseURL = process.env.TENAX_BASE_URL ?? "http://127.0.0.1:18080/v1";
const apiKey = process.env.TENAX_API_KEY;
if (!apiKey) {
  console.error("Set TENAX_API_KEY to a Tenax virtual key for the project.");
  process.exit(2);
}

// The SDK's retries would hide Tenax's own (it already retries and falls back before the
// first byte); keep them off and let the error's `retryable` flag decide.
const client = new OpenAI({ baseURL, apiKey, maxRetries: 0, timeout: 60_000 });

// 1. A plain request. The headers identify the request and the policy that routed it.
const completion = await client.chat.completions
  .create({
    model: "tenax/classify",
    messages: [{ role: "user", content: "My invoice is wrong. Which team handles this?" }],
  })
  .withResponse();
console.log("answer:", completion.data.choices[0]?.message.content);
const headers = completion.response.headers;
console.log("request id:", headers.get("x-tenax-request-id")); // quote it to support
console.log("policy:", headers.get("x-tenax-policy-version"));
console.log("route:", headers.get("x-tenax-route-id")); // opaque; Insights explains it

// 2. Streaming. Tenax never switches model after the first chunk; a failure after that
//    ends the stream with an error the SDK raises here.
const stream = await client.chat.completions.create({
  model: "tenax/auto",
  messages: [{ role: "user", content: "Say hello in five words." }],
  stream: true,
  stream_options: { include_usage: true },
});
let streamed = "";
for await (const chunk of stream) {
  streamed += chunk.choices[0]?.delta?.content ?? "";
  if (chunk.usage) console.log("usage:", chunk.usage);
}
console.log("streamed:", streamed);

// 3. A refusal is a structured error (SPEC.md 5.8): a stable code, a message with no
//    request content, and whether trying again may help.
try {
  await client.chat.completions.create({
    model: "tenax/no-such-task-class",
    messages: [{ role: "user", content: "hello" }],
  });
  console.error("expected an error for an unknown alias");
  process.exit(1);
} catch (error) {
  if (!(error instanceof APIError)) throw error;
  const body = error.error as { code?: string; retryable?: boolean } | undefined;
  console.log("refused:", error.status, body?.code, "retryable:", body?.retryable);
}
