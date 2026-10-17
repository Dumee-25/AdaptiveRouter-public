/**
 * TypeScript declarations for an OpenAPI document's component schemas.
 *
 * The control API's contract is its checked-in OpenAPI baseline
 * (packages/schemas/openapi). The web app's types are generated from it, so a
 * change to the API shows up as a compile error where the UI uses it rather
 * than as a runtime surprise. `npm run generate:api` writes the file; a test
 * fails if the checked-in file is not what this produces.
 *
 * It handles the subset FastAPI and Pydantic emit: objects, arrays, enums,
 * constants, `$ref`, `anyOf`/`oneOf`, nullable unions and maps. Anything else
 * becomes `unknown` rather than a guess.
 */

export type JsonSchema = {
  $ref?: string;
  type?: string | string[];
  enum?: unknown[];
  const?: unknown;
  format?: string;
  properties?: Record<string, JsonSchema>;
  required?: string[];
  items?: JsonSchema;
  additionalProperties?: boolean | JsonSchema;
  anyOf?: JsonSchema[];
  oneOf?: JsonSchema[];
  allOf?: JsonSchema[];
  default?: unknown;
  description?: string;
};

export interface OpenApiDocument {
  info?: { title?: string; version?: string };
  components?: { schemas?: Record<string, JsonSchema> };
}

const IDENTIFIER = /^[A-Za-z_$][A-Za-z0-9_$]*$/;

function literal(value: unknown): string {
  return typeof value === "string" ? JSON.stringify(value) : String(value);
}

function propertyName(name: string): string {
  return IDENTIFIER.test(name) ? name : JSON.stringify(name);
}

function refName(ref: string): string {
  const prefix = "#/components/schemas/";
  if (!ref.startsWith(prefix)) return "unknown";
  return ref.slice(prefix.length);
}

function union(parts: string[]): string {
  const unique = [...new Set(parts)];
  return unique.length === 0 ? "never" : unique.join(" | ");
}

/** The TypeScript type for one schema (not a declaration). */
export function typeOf(schema: JsonSchema, indent = ""): string {
  if (schema.$ref !== undefined) return refName(schema.$ref);
  if (schema.const !== undefined) return literal(schema.const);
  if (schema.enum !== undefined) return union(schema.enum.map(literal));

  const alternatives = schema.anyOf ?? schema.oneOf;
  if (alternatives !== undefined) {
    return union(alternatives.map((s) => typeOf(s, indent)));
  }
  if (schema.allOf !== undefined) {
    return schema.allOf.map((s) => typeOf(s, indent)).join(" & ");
  }

  const types = Array.isArray(schema.type)
    ? schema.type
    : schema.type !== undefined
      ? [schema.type]
      : [];
  if (types.length > 1) {
    return union(types.map((t) => typeOf({ ...schema, type: t }, indent)));
  }

  switch (types[0]) {
    case "string":
      return "string";
    case "integer":
    case "number":
      return "number";
    case "boolean":
      return "boolean";
    case "null":
      return "null";
    case "array":
      return schema.items === undefined
        ? "unknown[]"
        : `Array<${typeOf(schema.items, indent)}>`;
    case "object":
      return objectType(schema, indent);
    default:
      return schema.properties !== undefined
        ? objectType(schema, indent)
        : "unknown";
  }
}

function objectType(schema: JsonSchema, indent: string): string {
  const properties = schema.properties;
  if (properties === undefined) {
    const extra = schema.additionalProperties;
    if (extra === undefined || extra === false) return "Record<string, never>";
    if (extra === true) return "Record<string, unknown>";
    return `Record<string, ${typeOf(extra, indent)}>`;
  }
  const required = new Set(schema.required ?? []);
  const inner = `${indent}  `;
  const lines = Object.entries(properties).map(([name, property]) => {
    const optional = required.has(name) ? "" : "?";
    return `${inner}${propertyName(name)}${optional}: ${typeOf(property, inner)};`;
  });
  return `{\n${lines.join("\n")}\n${indent}}`;
}

/** The whole file: one exported declaration per component schema, in name order. */
export function generateTypes(document: OpenApiDocument): string {
  const schemas = document.components?.schemas ?? {};
  const title = document.info?.title ?? "API";
  const version = document.info?.version ?? "";
  const out: string[] = [
    "/**",
    ` * Generated from the ${title} OpenAPI baseline${version ? ` (version ${version})` : ""}.`,
    " * Do not edit: run `npm run generate:api` (or `uv run scripts/tasks.py openapi`).",
    " */",
    "",
  ];
  for (const name of Object.keys(schemas).sort()) {
    const schema = schemas[name]!;
    if (!IDENTIFIER.test(name)) continue;
    if (schema.description) {
      out.push(
        `/** ${schema.description.replace(/\*\//g, "* /").replace(/\s+/g, " ")} */`,
      );
    }
    const body = typeOf(schema);
    if (body.startsWith("{")) {
      out.push(`export interface ${name} ${body}`);
    } else {
      out.push(`export type ${name} = ${body};`);
    }
    out.push("");
  }
  return out.join("\n");
}
