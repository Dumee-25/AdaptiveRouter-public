"use server";

/**
 * Provider accounts: registering one, verifying it, replacing its credential.
 *
 * The secret passes through here once, on its way from the form to the control
 * API, which seals it to the gateway's public key. This code never logs it,
 * keeps it, returns it or puts it in a URL, and the API never returns it.
 */
import { refresh } from "next/cache";
import { redirect } from "next/navigation";

import { done, failure } from "@/lib/action-helpers";
import type { ActionState } from "@/lib/action-state";
import type { ProviderOut, VerificationOut } from "@/lib/control-api.types";
import { call, requireConsoleContext } from "@/lib/dal";
import { optionalText, raw, text } from "@/lib/form";
import { PERMISSIONS } from "@/lib/permissions";
import { isProviderType } from "@/lib/provider-types";
import { describeFailure } from "@/lib/status";

const NOT_PERMITTED: ActionState = {
  status: "error",
  message: "Your role does not permit managing providers.",
};

export async function createProvider(
  _previous: ActionState,
  formData: FormData,
): Promise<ActionState> {
  const context = await requireConsoleContext();
  if (!context.can(PERMISSIONS.providersManage)) return NOT_PERMITTED;

  const providerType = text(formData, "provider_type") || "openai_compatible";
  if (!isProviderType(providerType)) {
    return {
      status: "error",
      message: "Choose one of the API styles offered.",
    };
  }
  const secret = raw(formData, "secret");
  let created: ProviderOut;
  try {
    created = await call<ProviderOut>(context.session, "/api/v1/providers", {
      method: "POST",
      body: {
        organization_id: context.membership.organization_id,
        name: text(formData, "name"),
        vendor: text(formData, "vendor"),
        provider_type: providerType,
        base_url: text(formData, "base_url"),
        secret: secret === "" ? null : secret,
      },
    });
  } catch (error) {
    return failure(error);
  }

  // Verify straight away; whatever happens is recorded on the account and shown there.
  try {
    await call<VerificationOut>(
      context.session,
      `/api/v1/providers/${created.id}/test`,
      { method: "POST" },
    );
  } catch (error) {
    failure(error); // an API failure is fine here (the account page will say "not verified")
  }
  redirect(`/console/providers/${created.id}`);
}

export async function verifyProvider(
  providerId: string,
  _previous: ActionState,
  _formData: FormData,
): Promise<ActionState> {
  const context = await requireConsoleContext();
  if (!context.can(PERMISSIONS.providersManage)) return NOT_PERMITTED;
  try {
    const result = await call<VerificationOut>(
      context.session,
      `/api/v1/providers/${providerId}/test`,
      { method: "POST" },
    );
    refresh();
    return result.ok
      ? done(
          result.latency_ms === null
            ? "Verified: the provider accepted the credential."
            : `Verified in ${result.latency_ms} ms: the provider accepted the credential.`,
        )
      : { status: "error", message: describeFailure(result.error_code) };
  } catch (error) {
    return failure(error);
  }
}

export async function rotateCredential(
  providerId: string,
  _previous: ActionState,
  formData: FormData,
): Promise<ActionState> {
  const context = await requireConsoleContext();
  if (!context.can(PERMISSIONS.providersManage)) return NOT_PERMITTED;
  const secret = raw(formData, "secret");
  if (secret === "") {
    return { status: "error", message: "Enter the new credential." };
  }
  try {
    await call<ProviderOut>(
      context.session,
      `/api/v1/providers/${providerId}/rotate-credential`,
      { method: "POST", body: { secret } },
    );
  } catch (error) {
    return failure(error);
  }
  refresh();
  return done(
    "Credential replaced. The gateway uses it from the next request; verify it to be sure it works.",
  );
}

export async function renameProvider(
  providerId: string,
  _previous: ActionState,
  formData: FormData,
): Promise<ActionState> {
  const context = await requireConsoleContext();
  if (!context.can(PERMISSIONS.providersManage)) return NOT_PERMITTED;
  const name = optionalText(formData, "name");
  if (name === null) return { status: "error", message: "Enter a name." };
  try {
    await call<ProviderOut>(
      context.session,
      `/api/v1/providers/${providerId}`,
      {
        method: "PATCH",
        body: { name },
      },
    );
  } catch (error) {
    return failure(error);
  }
  refresh();
  return done("Renamed.");
}

/** `disabled` stops every deployment on the account from being routed to; `pending` re-enables it for verification. */
export async function setProviderStatus(
  providerId: string,
  status: "disabled" | "pending",
  _previous: ActionState,
  _formData: FormData,
): Promise<ActionState> {
  const context = await requireConsoleContext();
  if (!context.can(PERMISSIONS.providersManage)) return NOT_PERMITTED;
  try {
    await call<ProviderOut>(
      context.session,
      `/api/v1/providers/${providerId}`,
      {
        method: "PATCH",
        body: { status },
      },
    );
  } catch (error) {
    return failure(error);
  }
  refresh();
  return done(
    status === "disabled"
      ? "Disabled. Nothing is routed to this provider until you enable and verify it again."
      : "Enabled. Verify it to start routing to it again.",
  );
}

export async function deleteProvider(
  providerId: string,
  _previous: ActionState,
  _formData: FormData,
): Promise<ActionState> {
  const context = await requireConsoleContext();
  if (!context.can(PERMISSIONS.providersManage)) return NOT_PERMITTED;
  try {
    await call<void>(context.session, `/api/v1/providers/${providerId}`, {
      method: "DELETE",
    });
  } catch (error) {
    return failure(error);
  }
  redirect("/console/providers");
}
