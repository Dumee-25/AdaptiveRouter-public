import Link from "next/link";
import type { ReactNode } from "react";

/** The frame around the sign-in and sign-up forms. */
export function AuthCard({
  title,
  intro,
  children,
  footer,
}: {
  title: string;
  intro?: ReactNode;
  children: ReactNode;
  footer?: ReactNode;
}) {
  return (
    <main className="auth-page">
      <div className="auth-card">
        <p className="auth-brand">
          <Link href="/">Tenax</Link>
        </p>
        <h1>{title}</h1>
        {intro ? <p className="muted">{intro}</p> : null}
        {children}
        {footer ? <p className="auth-footer muted">{footer}</p> : null}
      </div>
    </main>
  );
}
