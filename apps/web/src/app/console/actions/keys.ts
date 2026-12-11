"use server";

/**
 * Virtual API keys: what an application uses to call the gateway.
 *
 * A key's secret is made by the control API and comes back in exactly one
 * response. It goes from here straight to the form that asked for it, in the
 * action's result, and nowhere else: it is not logged, cached, stored or put in
 * a URL, and neither this server nor the API can show it again. That is why
 * losing one means rotating it.
 */
import { refresh } from "next/cache";

import { done, failure } from "@/lib/action-helpers";
import type { ActionState } from "@/lib/action-state";
import type { KeyCreated, KeyOut } from "@/lib/control-api.types";
import { call, requireProjectContext } from "@/lib/dal";
import { text } from "@/lib/form";
import { PERMISSIONS } from "@/lib/permissions";
import { readKeyLimits } from "@/lib/spend-form";

const DAY_MS = 24 * 60 * 60 * 1000;
/** The lifetimes offered, in days. Anything else is refused, not guessed at. */
const LIFETIMES = new Set(["30", "90", "365"]);

const STORE_IT =
  "Put it in your application's secret store now. Tenax keeps only a fingerprint of it, so if it is lost the remedy is to rotate the key.";

export async function createKey(
  _previous: ActionState,
  formData: FormData,
): Promise<ActionState> {
  const context = await requireProjectContext();
  if (!context.can(PERMISSIONS.keysCreate)) {
    return {
      status: "error",
      message: "Your role does not permit creating API keys.",
    };
  }

  const lifetime = text(formData, "lifetime");
  if (lifetime !== "" && lifetime !== "never" && !LIFETIMES.has(lifetime)) {
    return { status: "error", message: "Choose one of the lifetimes offered." };
  }
  const expires =
    lifetime === "" || lifetime === "never"
      ? null
      : new Date(Date.now() + Number(lifetime) * DAY_MS).toISOString();

  let created: KeyCreated;
  try {
    created = await call<KeyCreated>(
      context.session,
      `/api/v1/projects/${context.project.id}/keys`,
      {
        method: "POST",
        body: {
          name: text(formData, "name"),
          scopes: ["inference"],
          expires_at: expires,
        },
      },
    );
  } catch (error) {
    return failure(error);
  }
  refresh();
  return done(`Created the key “${created.name}”.`, {
    label: "API key",
    secret: created.secret,
    note: STORE_IT,
  });
}

const GRACE_SECONDS: Record<string, number> = {
  now: 0,
  hour: 3600,
  day: 86_400,
  week: 604_800,
};

export async function rotateKey(
  keyId: string,
  _previous: ActionState,
  formData: FormData,
): Promise<ActionState> {
  const context = await requireProjectContext();
  if (!context.can(PERMISSIONS.keysRevoke)) {
    return {
      status: "error",
      message: "Your role does not permit rotating API keys.",
    };
  }
  const grace = GRACE_SECONDS[text(formData, "grace")];
  if (grace === undefined) {
    return {
      status: "error",
      message: "Choose how long the old key keeps working.",
    };
  }

  let created: KeyCreated;
  try {
    created = await call<KeyCreated>(
      context.session,
      `/api/v1/projects/${context.project.id}/keys/${keyId}/rotate`,
      { method: "POST", body: { grace_seconds: grace } },
    );
  } catch (error) {
    return failure(error);
  }
  refresh();
  return done(
    grace === 0
      ? `Replaced the key “${created.name}”. The old one stopped working immediately.`
      : `Replaced the key “${created.name}”. The old one keeps working for the period you chose.`,
    { label: "replacement key", secret: created.secret, note: STORE_IT },
  );
}

export async function revokeKey(
  keyId: string,
  _previous: ActionState,
  _formData: FormData,
): Promise<ActionState> {
  const context = await requireProjectContext();
  if (!context.can(PERMISSIONS.keysRevoke)) {
    return {
      status: "error",
      message: "Your role does not permit revoking API keys.",
    };
  }
  try {
    await call<void>(
      context.session,
      `/api/v1/projects/${context.project.id}/keys/${keyId}`,
      { method: "DELETE" },
    );
  } catch (error) {
    return failure(error);
  }
  refresh();
  return done("Revoked. The gateway stops accepting it on the next request.");
}

export async function setKeyLimits(
  keyId: string,
  _previous: ActionState,
  formData: FormData,
): Promise<ActionState> {
  const context = await requireProjectContext();
  if (!context.can(PERMISSIONS.limitsManage)) {
    return {
      status: "error",
      message: "Your role does not permit changing a key's limits.",
    };
  }
  const read = readKeyLimits(formData);
  if (!read.ok) {
    return {
      status: "error",
      message: "Some fields need attention.",
      details: read.errors,
    };
  }
  try {
    await call<KeyOut>(
      context.session,
      `/api/v1/projects/${context.project.id}/keys/${keyId}/limits`,
      { method: "PUT", body: read.value },
    );
  } catch (error) {
    return failure(error);
  }
  refresh();
  return done(
    "Saved. The gateway applies the limits from the key's next request.",
  );
}
