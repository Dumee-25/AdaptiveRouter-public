/**
 * Writes src/lib/control-api.types.ts from the control API's OpenAPI baseline.
 *
 *   npm run generate:api
 *
 * Run by `uv run scripts/tasks.py openapi` whenever the API contract changes.
 * Node runs this file directly (type stripping), so it imports with the `.ts`
 * extension and uses nothing but the standard library.
 */
import { readFileSync, writeFileSync } from "node:fs";
import { fileURLToPath } from "node:url";

import {
  generateTypes,
  type OpenApiDocument,
} from "../src/lib/openapi-types.ts";

const baseline = fileURLToPath(
  new URL(
    "../../../packages/schemas/openapi/control-api.openapi.json",
    import.meta.url,
  ),
);
const target = fileURLToPath(
  new URL("../src/lib/control-api.types.ts", import.meta.url),
);

const document = JSON.parse(readFileSync(baseline, "utf8")) as OpenApiDocument;
writeFileSync(target, generateTypes(document), "utf8");
console.log(`  wrote ${target}`);
