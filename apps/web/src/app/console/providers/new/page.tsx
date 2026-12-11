import type { Metadata } from "next";
import Link from "next/link";
import { Suspense } from "react";

import { createProvider } from "@/app/console/actions/providers";
import { ActionForm, SubmitButton } from "@/components/client/action-form";
import {
  Denied,
  Field,
  PageHeader,
  Panel,
  TableSkeleton,
} from "@/components/ui";
import { requireConsoleContext } from "@/lib/dal";
import { PERMISSIONS } from "@/lib/permissions";
import { PROVIDER_TYPES } from "@/lib/provider-types";

export const metadata: Metadata = { title: "Add a provider" };

async function NewProvider() {
  const context = await requireConsoleContext();
  if (!context.can(PERMISSIONS.providersManage)) {
    return <Denied what="add providers" />;
  }
  return (
    <Panel>
      <ActionForm action={createProvider} className="form">
        <Field
          label="Name"
          htmlFor="name"
          hint="Shown in lists. Unique within the organization, for example openai-production."
        >
          <input id="name" name="name" required maxLength={100} autoFocus />
        </Field>
        <div className="form-grid">
          <Field
            label="Vendor"
            htmlFor="vendor"
            hint={
              <>
                A short label such as <code className="mono">openai</code> or{" "}
                <code className="mono">ollama</code>. Routing policies can allow
                or deny providers by this label.
              </>
            }
          >
            <input
              id="vendor"
              name="vendor"
              required
              maxLength={50}
              placeholder="openai"
              autoComplete="off"
              spellCheck={false}
            />
          </Field>
          <Field
            label="API style"
            htmlFor="provider_type"
            hint="How Tenax talks to it. The OpenAI Chat Completions format covers OpenAI and most compatible servers, local ones included; Anthropic's own Messages API has its own adapter."
          >
            <select
              id="provider_type"
              name="provider_type"
              defaultValue="openai_compatible"
            >
              {PROVIDER_TYPES.map(([value, label]) => (
                <option key={value} value={value}>
                  {label}
                </option>
              ))}
            </select>
          </Field>
        </div>
        <Field
          label="Base URL"
          htmlFor="base_url"
          hint="Where the API lives, without the /v1 path. Tenax calls only hosts its operator has approved, so a host that is not on that list is refused."
        >
          <input
            id="base_url"
            name="base_url"
            type="url"
            required
            maxLength={500}
            placeholder="https://api.example.com"
            autoComplete="off"
            spellCheck={false}
          />
        </Field>
        <Field
          label="API key"
          htmlFor="secret"
          hint="Sealed to the gateway's public key as soon as you save, and never shown again. Leave empty for a server that needs no key, such as a local model."
        >
          <input
            id="secret"
            name="secret"
            type="password"
            autoComplete="off"
            maxLength={4096}
            spellCheck={false}
          />
        </Field>
        <div className="btn-row">
          <SubmitButton pendingLabel="Saving and verifying…">
            Save and verify
          </SubmitButton>
          <Link href="/console/providers" className="btn btn-quiet">
            Cancel
          </Link>
        </div>
        <p className="hint">
          Saving also checks the account: the gateway opens the credential and
          lists the provider&apos;s models, which costs nothing. The result is
          shown on the next page.
        </p>
      </ActionForm>
    </Panel>
  );
}

export default function NewProviderPage() {
  return (
    <>
      <PageHeader title="Add a provider" />
      <Suspense fallback={<TableSkeleton rows={4} />}>
        <NewProvider />
      </Suspense>
    </>
  );
}
