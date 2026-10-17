import type { Metadata } from "next";
import Link from "next/link";
import { Suspense, type ReactNode } from "react";

import { ConsoleNav } from "@/components/console-nav";
import { ContextBar } from "@/components/context-bar";
import { TableSkeleton } from "@/components/ui";

export const metadata: Metadata = {
  title: { default: "Console · Tenax", template: "%s · Tenax" },
  // The console is for signed-in people only; nothing in it belongs in a search index.
  robots: { index: false, follow: false },
};

/**
 * The frame is static; who is signed in, what they may see and which
 * organization they are in all stream in behind the two boundaries, so the
 * shell paints at once and nothing person-specific is ever part of it.
 */
export default function ConsoleLayout({ children }: { children: ReactNode }) {
  return (
    <div className="shell">
      <a className="skip-link" href="#content">
        Skip to content
      </a>
      <aside className="sidebar">
        <p className="brand">
          <Link href="/console">Tenax</Link>
        </p>
        <Suspense fallback={<TableSkeleton rows={7} />}>
          <ConsoleNav />
        </Suspense>
      </aside>
      <div className="main-column">
        <Suspense fallback={<div className="context-bar" aria-hidden="true" />}>
          <ContextBar />
        </Suspense>
        <main id="content" className="content" tabIndex={-1}>
          {children}
        </main>
      </div>
    </div>
  );
}
