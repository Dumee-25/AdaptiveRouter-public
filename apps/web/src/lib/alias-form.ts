/**
 * The model alias form: a name, a status, and up to three deployments in the
 * order they should be tried.
 *
 * Priority is the position in the list (the first is the primary). The control
 * API validates the rest; this only turns the form into its request and says
 * early, in plain words, what cannot possibly work.
 */
import type { AliasSet } from "@/lib/control-api.types";
import { text } from "@/lib/form";

export const ALIAS_NAME = /^[a-z0-9][a-z0-9._-]{0,62}$/;
export const MAX_TARGETS = 3;

export type ParsedAlias =
  { ok: true; alias: string; body: AliasSet } | { ok: false; errors: string[] };

export function readAliasForm(form: FormData): ParsedAlias {
  const alias = text(form, "alias");
  const errors: string[] = [];

  if (!ALIAS_NAME.test(alias)) {
    errors.push(
      "The alias must be lower-case letters, digits, dots, underscores or hyphens, starting with a letter or digit, up to 63 characters.",
    );
  }

  const targets: string[] = [];
  for (let slot = 0; slot < MAX_TARGETS; slot += 1) {
    const id = text(form, `target_${slot}`);
    if (id !== "") targets.push(id);
  }
  if (targets.length === 0) {
    errors.push("Choose at least one deployment for the alias to point at.");
  }
  if (new Set(targets).size !== targets.length) {
    errors.push("A deployment can appear only once in an alias.");
  }

  const status = text(form, "status") === "disabled" ? "disabled" : "active";
  if (errors.length > 0) return { ok: false, errors };
  return {
    ok: true,
    alias,
    body: {
      status,
      deployments: targets.map((deployment_id, priority) => ({
        deployment_id,
        priority,
      })),
    },
  };
}
