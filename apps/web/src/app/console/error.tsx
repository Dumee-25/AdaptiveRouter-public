"use client";

import { Notice } from "@/components/ui";

/**
 * Anything a page did not handle itself. The message is deliberately generic:
 * what went wrong on the server stays in the server's log, and the digest ties
 * the two together.
 */
export default function ConsoleError({
  error,
  reset,
}: {
  error: Error & { digest?: string };
  reset: () => void;
}) {
  return (
    <div className="page-error">
      <Notice tone="bad" title="Something went wrong">
        <p>This page could not be shown. Nothing was changed by showing it.</p>
        {error.digest ? (
          <p className="muted">
            Reference <code className="mono">{error.digest}</code>
          </p>
        ) : null}
      </Notice>
      <p>
        <button type="button" className="btn btn-secondary" onClick={reset}>
          Try again
        </button>
      </p>
    </div>
  );
}
