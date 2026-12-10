"use client";

import { useState, type ReactNode } from "react";

import {
  ActionForm,
  SubmitButton,
  type FormAction,
} from "@/components/client/action-form";

/**
 * A change that is hard to undo, behind a second click that says what it will
 * do. The first button only reveals the question; nothing is sent until the
 * second one is pressed.
 */
export function ConfirmAction({
  label,
  confirmLabel,
  prompt,
  action,
  variant = "danger",
}: {
  label: string;
  confirmLabel: string;
  prompt: ReactNode;
  action: FormAction;
  variant?: "danger" | "primary" | "secondary";
}) {
  const [armed, setArmed] = useState(false);

  if (!armed) {
    return (
      <button
        type="button"
        className="btn btn-quiet"
        onClick={() => setArmed(true)}
      >
        {label}
      </button>
    );
  }
  return (
    <ActionForm action={action} className="confirm" resetOnSuccess={false}>
      <p className="confirm-prompt">{prompt}</p>
      <div className="btn-row">
        <SubmitButton variant={variant}>{confirmLabel}</SubmitButton>
        <button
          type="button"
          className="btn btn-quiet"
          onClick={() => setArmed(false)}
        >
          Cancel
        </button>
      </div>
    </ActionForm>
  );
}
