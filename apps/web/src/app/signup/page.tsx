import type { Metadata } from "next";
import Link from "next/link";
import { Suspense } from "react";

import { AuthCard } from "@/components/auth-card";
import { Field, Notice } from "@/components/ui";
import { signUpMessage } from "@/lib/auth-messages";

export const metadata: Metadata = { title: "Create an account · Tenax" };

function SignUpForm({ reason }: { reason?: unknown }) {
  const message = signUpMessage(reason);
  return (
    <form method="post" action="/auth/signup" className="form">
      {message ? <Notice tone="bad">{message}</Notice> : null}
      <Field label="Your name (optional)" htmlFor="display_name">
        <input
          id="display_name"
          name="display_name"
          type="text"
          autoComplete="name"
          maxLength={200}
        />
      </Field>
      <Field label="E-mail" htmlFor="email">
        <input
          id="email"
          name="email"
          type="email"
          autoComplete="username"
          required
          maxLength={320}
        />
      </Field>
      <Field
        label="Password"
        htmlFor="password"
        hint="At least 12 characters. A passphrase of several words is easy to remember and hard to guess."
      >
        <input
          id="password"
          name="password"
          type="password"
          autoComplete="new-password"
          required
          minLength={8}
          maxLength={256}
        />
      </Field>
      <button type="submit" className="btn btn-primary btn-block">
        Create account
      </button>
    </form>
  );
}

async function SignUpFromQuery({
  searchParams,
}: {
  searchParams: PageProps<"/signup">["searchParams"];
}) {
  const params = await searchParams;
  return <SignUpForm reason={params.error} />;
}

export default function SignupPage({ searchParams }: PageProps<"/signup">) {
  return (
    <AuthCard
      title="Create your account"
      intro="You will create or join an organization next. Where sign-up is turned off, an administrator adds you instead."
      footer={
        <>
          Already have an account? <Link href="/login">Sign in</Link>.
        </>
      }
    >
      <Suspense fallback={<SignUpForm />}>
        <SignUpFromQuery searchParams={searchParams} />
      </Suspense>
    </AuthCard>
  );
}
