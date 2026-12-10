import { existsSync, readFileSync } from "node:fs";
import { fileURLToPath } from "node:url";

import { describe, expect, it } from "vitest";

import {
  generateTypes,
  typeOf,
  type OpenApiDocument,
} from "@/lib/openapi-types";

describe("typeOf", () => {
  it("maps scalars, with formats still strings", () => {
    expect(typeOf({ type: "string" })).toBe("string");
    expect(typeOf({ type: "string", format: "date-time" })).toBe("string");
    expect(typeOf({ type: "integer" })).toBe("number");
    expect(typeOf({ type: "number" })).toBe("number");
    expect(typeOf({ type: "boolean" })).toBe("boolean");
  });

  it("maps a nullable union", () => {
    expect(typeOf({ anyOf: [{ type: "string" }, { type: "null" }] })).toBe(
      "string | null",
    );
  });

  it("maps enums and constants to literals", () => {
    expect(typeOf({ type: "string", enum: ["a", "b"] })).toBe('"a" | "b"');
    expect(typeOf({ const: "only" })).toBe('"only"');
  });

  it("maps references to the named declaration", () => {
    expect(typeOf({ $ref: "#/components/schemas/Role" })).toBe("Role");
    expect(typeOf({ $ref: "https://elsewhere/x" })).toBe("unknown");
  });

  it("maps arrays and maps", () => {
    expect(typeOf({ type: "array", items: { type: "string" } })).toBe(
      "Array<string>",
    );
    expect(
      typeOf({ type: "object", additionalProperties: { type: "boolean" } }),
    ).toBe("Record<string, boolean>");
    expect(typeOf({ type: "object", additionalProperties: true })).toBe(
      "Record<string, unknown>",
    );
  });

  it("makes properties optional unless required", () => {
    const text = typeOf({
      type: "object",
      properties: { id: { type: "string" }, note: { type: "string" } },
      required: ["id"],
    });
    expect(text).toContain("id: string;");
    expect(text).toContain("note?: string;");
  });

  it("quotes property names that are not identifiers", () => {
    const text = typeOf({
      type: "object",
      properties: { "x-trace": { type: "string" } },
      required: ["x-trace"],
    });
    expect(text).toContain('"x-trace": string;');
  });

  it("says unknown rather than guessing", () => {
    expect(typeOf({})).toBe("unknown");
  });
});

describe("generateTypes", () => {
  const document: OpenApiDocument = {
    info: { title: "Test API", version: "9.9.9" },
    components: {
      schemas: {
        Zeta: { type: "string", enum: ["x"] },
        Alpha: {
          type: "object",
          description: "An example. */ with a closer",
          properties: { z: { $ref: "#/components/schemas/Zeta" } },
          required: ["z"],
        },
      },
    },
  };

  it("emits declarations in name order, interfaces for objects", () => {
    const text = generateTypes(document);

    expect(text.indexOf("interface Alpha")).toBeLessThan(
      text.indexOf("type Zeta"),
    );
    expect(text).toContain("export interface Alpha {");
    expect(text).toContain('export type Zeta = "x";');
    expect(text).toContain("Test API OpenAPI baseline (version 9.9.9)");
  });

  it("cannot be broken out of its comment by a description", () => {
    const text = generateTypes(document);

    expect(text).not.toMatch(/\/\*\*[^\n]*\*\/[^\n]*with a closer/);
    expect(text).toContain("* / with a closer");
  });

  it("is deterministic", () => {
    expect(generateTypes(document)).toBe(generateTypes(document));
  });
});

describe("the checked-in control API types", () => {
  const baseline = fileURLToPath(
    new URL(
      "../../../../packages/schemas/openapi/control-api.openapi.json",
      import.meta.url,
    ),
  );
  const generated = fileURLToPath(
    new URL("./control-api.types.ts", import.meta.url),
  );

  // The baseline lives outside this package, so inside a Docker build context
  // (where only apps/web exists) there is nothing to compare against.
  it.skipIf(!existsSync(baseline))(
    "match the OpenAPI baseline (run `npm run generate:api` after an API change)",
    () => {
      const document = JSON.parse(
        readFileSync(baseline, "utf8"),
      ) as OpenApiDocument;

      expect(readFileSync(generated, "utf8")).toBe(generateTypes(document));
    },
  );
});
