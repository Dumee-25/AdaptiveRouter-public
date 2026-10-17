import type { Metadata } from "next";
import Link from "next/link";
import { Suspense } from "react";

import { AuthCard } from "@/components/auth-card";
import { Field, Notice } from "@/components/ui";
import { signInMessage } from "@/lib/auth-messages";
import { DEFAULT_DESTINATION, safeNextPath } from "@/lib/safe-redirect";

export const metadata: Metadata = { title: "Sign in · Tenax" };

/**
 * A plain HTML form posting to `/auth/login`: it works before any script has
 * loaded. The reason for a failed attempt comes back in the URL as a short code
 * (never what was typed), and is turned into words here.
 */
function SignInForm({
  reason,
  next = DEFAULT_DESTINATION,
}: {
  reason?: unknown;
  next?: string;
}) {
  const message = signInMessage(reason);
  return (
    <form method="post" action="/auth/login" className="form">
      <input type="hidden" name="next" value={next} />
      {message ? <Notice tone="bad">{message}</Notice> : null}
      <Field label="E-mail" htmlFor="email">
        <input
          id="email"
          name="email"
          type="email"
          autoComplete="username"
          required
          autoFocus
          maxLength={320}
        />
      </Field>
      <Field label="Password" htmlFor="password">
        <input
          id="password"
          name="password"
          type="password"
          autoComplete="current-password"
          required
          maxLength={256}
        />
      </Field>
      <button type="submit" className="btn btn-primary btn-block">
        Sign in
      </button>
    </form>
  );
}

async function SignInFromQuery({
  searchParams,
}: {
  searchParams: PageProps<"/login">["searchParams"];
}) {
  const params = await searchParams;
  return <SignInForm reason={params.error} next={safeNextPath(params.next)} />;
}

export default function LoginPage({ searchParams }: PageProps<"/login">) {
  return (
    <AuthCard
      title="Sign in to Tenax"
      intro="Manage providers, models, routing policies and API keys."
      footer={
        <>
          New here? <Link href="/signup">Create an account</Link>.
        </>
      }
    >
      <Suspense fallback={<SignInForm />}>
        <SignInFromQuery searchParams={searchParams} />
      </Suspense>
    </AuthCard>
  );
}
