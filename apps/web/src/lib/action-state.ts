/**
 * What a form's Server Action hands back to the form.
 *
 * Shared by the actions (which build it) and the client components (which show
 * it), so it holds no server-only code. A secret that must be shown once travels
 * in `reveal` and nowhere else: it is displayed by the component that received
 * it and is gone when the component is.
 */
export interface Reveal {
  /** What the secret is, in words: "API key", "Replacement key". */
  label: string;
  secret: string;
  /** One sentence on what to do with it. */
  note: string;
}

export type ActionState =
  | { status: "idle" }
  | { status: "done"; message: string; details?: string[]; reveal?: Reveal }
  | { status: "error"; message: string; details?: string[] };

export const idle: ActionState = { status: "idle" };
