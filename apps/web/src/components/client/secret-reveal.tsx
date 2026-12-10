"use client";

import { useState } from "react";

import type { Reveal } from "@/lib/action-state";

/**
 * A secret shown once, with the one thing to do about it.
 *
 * It exists only in this component's memory: it is not put in the URL, in
 * storage or in a cookie, and it is gone when the person dismisses it or leaves
 * the page. The server cannot show it again because it never kept it.
 */
export function SecretReveal({
  reveal,
  onDismiss,
}: {
  reveal: Reveal;
  onDismiss: () => void;
}) {
  const [copied, setCopied] = useState<"idle" | "yes" | "no">("idle");

  async function copy() {
    try {
      await navigator.clipboard.writeText(reveal.secret);
      setCopied("yes");
    } catch {
      setCopied("no");
    }
  }

  return (
    <div className="secret" role="group" aria-label={`New ${reveal.label}`}>
      <p className="secret-title">
        <strong>Copy this {reveal.label} now.</strong> It is shown once and
        cannot be retrieved again.
      </p>
      <div className="secret-row">
        <code
          className="mono secret-value"
          tabIndex={0}
          data-testid="revealed-secret"
        >
          {reveal.secret}
        </code>
        <button type="button" className="btn btn-secondary" onClick={copy}>
          {copied === "yes" ? "Copied ✓" : "Copy"}
        </button>
      </div>
      {copied === "no" ? (
        <p className="hint">
          Your browser blocked copying. Select the value above and copy it by
          hand.
        </p>
      ) : null}
      <p className="hint">{reveal.note}</p>
      <button type="button" className="btn btn-quiet" onClick={onDismiss}>
        I&apos;ve stored it
      </button>
    </div>
  );
}
