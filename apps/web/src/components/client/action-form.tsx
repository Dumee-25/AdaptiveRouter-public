"use client";

/**
 * A form that runs a Server Action and shows what came back.
 *
 * The action is called from `onSubmit` rather than the `action` prop for one
 * reason: React resets a form's fields after an `action` completes, success or
 * not, and a long form that loses everything the person typed because one field
 * was rejected is hostile. Here the fields stay as typed on an error and are
 * cleared only after a success. (Sign-in and sign-up are plain HTML forms that
 * need no script at all.)
 *
 * Buttons identify themselves with `name="intent"` when a form has more than
 * one, and the action reads it from the form data.
 */
import {
  createContext,
  useActionState,
  useContext,
  useEffect,
  useRef,
  useState,
  useTransition,
  type FormEvent,
  type ReactNode,
} from "react";

import { Notice } from "@/components/ui";
import { SecretReveal } from "@/components/client/secret-reveal";
import { idle, type ActionState } from "@/lib/action-state";

export type FormAction = (
  previous: ActionState,
  formData: FormData,
) => Promise<ActionState>;

interface Pending {
  pending: boolean;
  /** The `value` of the button that was pressed, if it had one. */
  intent: string | null;
}

const PendingContext = createContext<Pending>({ pending: false, intent: null });

export function ActionForm({
  action,
  children,
  className,
  resetOnSuccess = true,
}: {
  action: FormAction;
  children: ReactNode;
  className?: string;
  resetOnSuccess?: boolean;
}) {
  const [state, run, pending] = useActionState(action, idle);
  const [, startTransition] = useTransition();
  const [intent, setIntent] = useState<string | null>(null);
  const form = useRef<HTMLFormElement>(null);

  function submit(event: FormEvent<HTMLFormElement>) {
    event.preventDefault();
    const submitter = (event.nativeEvent as SubmitEvent).submitter;
    setIntent(
      submitter instanceof HTMLButtonElement ? submitter.value || null : null,
    );
    const data = new FormData(event.currentTarget, submitter);
    startTransition(() => run(data));
  }

  useEffect(() => {
    if (state.status === "done" && resetOnSuccess) form.current?.reset();
  }, [state, resetOnSuccess]);

  return (
    <PendingContext value={{ pending, intent }}>
      <form ref={form} onSubmit={submit} className={className}>
        {children}
        <ActionMessage state={state} />
      </form>
    </PendingContext>
  );
}

export function SubmitButton({
  children,
  pendingLabel = "Working…",
  variant = "primary",
  intent,
  disabled = false,
}: {
  children: ReactNode;
  pendingLabel?: string;
  variant?: "primary" | "secondary" | "danger" | "quiet";
  /** Sent as `intent` so one action can tell this button from its siblings. */
  intent?: string;
  disabled?: boolean;
}) {
  const state = useContext(PendingContext);
  const busy =
    state.pending && (intent === undefined || state.intent === intent);
  return (
    <button
      type="submit"
      className={`btn btn-${variant}`}
      name={intent === undefined ? undefined : "intent"}
      value={intent}
      disabled={state.pending || disabled}
      aria-busy={busy}
    >
      {busy ? pendingLabel : children}
    </button>
  );
}

function Findings({ items }: { items: string[] | undefined }) {
  if (!items || items.length === 0) return null;
  return (
    <ul className="findings">
      {items.map((item) => (
        <li key={item}>{item}</li>
      ))}
    </ul>
  );
}

function ActionMessage({ state }: { state: ActionState }) {
  const [dismissed, setDismissed] = useState<ActionState | null>(null);
  return (
    <div className="action-message" aria-live="polite">
      {state.status === "error" ? (
        <Notice tone="bad">
          {state.message}
          <Findings items={state.details} />
        </Notice>
      ) : null}
      {state.status === "done" ? (
        <Notice tone="ok">
          {state.message}
          <Findings items={state.details} />
        </Notice>
      ) : null}
      {state.status === "done" && state.reveal && dismissed !== state ? (
        <SecretReveal
          reveal={state.reveal}
          onDismiss={() => setDismissed(state)}
        />
      ) : null}
    </div>
  );
}
