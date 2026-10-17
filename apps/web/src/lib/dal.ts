/**
 * The data access layer: who is signed in, and what they are looking at.
 *
 * Every page and Server Action gets its identity from here, never from the
 * request's cookies or form fields directly. The session token lives in an
 * `HttpOnly` cookie on this site; each request asks the control API who it
 * belongs to (`GET /api/v1/me`), which also returns the CSRF token and the
 * permissions of each of the person's roles. Nothing about the person is cached
 * across requests, so a revoked session or a changed role applies at once.
 *
 * The organization and project a person is working in are a remembered
 * preference (two cookies), checked against what the API says they belong to on
 * every request. A cookie naming something they cannot see is simply ignored.
 */
import "server-only";

import { cookies } from "next/headers";
import { redirect } from "next/navigation";
import { connection } from "next/server";
import { cache } from "react";

import {
  ApiError,
  request,
  SESSION_COOKIE,
  type RequestOptions,
} from "@/lib/api-client";
import { controlApiConfig } from "@/lib/config";
import type {
  MembershipOut,
  MeOut,
  ProjectList,
  ProjectOut,
} from "@/lib/control-api.types";
import { can as granted, type Permission } from "@/lib/permissions";

export const ORG_COOKIE = "tenax_org";
export const PROJECT_COOKIE = "tenax_project";

export interface Session {
  me: MeOut;
  token: string;
}

/** The signed-in person, or null (no cookie, or the API no longer accepts it). */
export const getSession = cache(async (): Promise<Session | null> => {
  const token = (await cookies()).get(SESSION_COOKIE)?.value;
  if (!token) return null;
  try {
    const me = await request<MeOut>(controlApiConfig(), "/api/v1/me", {
      auth: { token },
    });
    return { me, token };
  } catch (error) {
    if (error instanceof ApiError && error.status === 401) return null;
    throw error;
  }
});

export async function requireSession(): Promise<Session> {
  const session = await getSession();
  if (!session) redirect("/login");
  return session;
}

/** A call to the control API as this person. Changes carry their CSRF token. */
export function call<T>(
  session: Session,
  path: string,
  options: Omit<RequestOptions, "auth"> = {},
): Promise<T> {
  return request<T>(controlApiConfig(), path, {
    ...options,
    auth: { token: session.token, csrf: session.me.csrf_token },
  });
}

/**
 * The current time, for "5 minutes ago". Waits for the request first: with Cache
 * Components a clock read before any request-time access would be frozen into
 * the prerendered shell, and showing a stale "just now" is a lie.
 */
export async function currentTime(): Promise<Date> {
  await connection();
  return new Date();
}

const PAGE_SIZE = 100;
/** A hard stop, so a runaway listing can never loop forever. */
const MAX_PAGES = 20;

/** Every item of a paginated list, fetched a page at a time. */
export async function fetchAll<T>(
  session: Session,
  path: string,
  query: RequestOptions["query"] = {},
): Promise<T[]> {
  const items: T[] = [];
  for (let page = 0; page < MAX_PAGES; page += 1) {
    const result = await call<{ data: T[]; total: number }>(session, path, {
      query: { ...query, limit: PAGE_SIZE, offset: page * PAGE_SIZE },
    });
    items.push(...result.data);
    if (result.data.length < PAGE_SIZE || items.length >= result.total) break;
  }
  return items;
}

/** The result of work that may fail with an API error, for a page to show rather than crash on. */
export type Attempt<T> =
  { ok: true; value: T } | { ok: false; error: ApiError };

export async function attempt<T>(work: () => Promise<T>): Promise<Attempt<T>> {
  try {
    return { ok: true, value: await work() };
  } catch (error) {
    if (error instanceof ApiError) {
      if (error.status === 401) redirect("/login");
      return { ok: false, error };
    }
    throw error;
  }
}

export interface ConsoleContext {
  session: Session;
  /** The organization being worked in. */
  membership: MembershipOut;
  memberships: MembershipOut[];
  /** The project being worked in, if the organization has one. */
  project: ProjectOut | null;
  /** The organization's projects. */
  projects: ProjectOut[];
  can: (permission: Permission) => boolean;
}

/** Null when the person belongs to no organization yet. */
export const getConsoleContext = cache(
  async (): Promise<ConsoleContext | null> => {
    const session = await requireSession();
    const memberships = session.me.memberships;
    const first = memberships[0];
    if (!first) return null;

    const jar = await cookies();
    const membership =
      memberships.find(
        (m) => m.organization_id === jar.get(ORG_COOKIE)?.value,
      ) ?? first;

    const list = await call<ProjectList>(session, "/api/v1/projects", {
      query: { organization_id: membership.organization_id, limit: 100 },
    });
    const project =
      list.data.find((p) => p.id === jar.get(PROJECT_COOKIE)?.value) ??
      list.data[0] ??
      null;

    return {
      session,
      membership,
      memberships,
      project,
      projects: list.data,
      can: (permission) => granted(membership.permissions, permission),
    };
  },
);

export async function requireConsoleContext(): Promise<ConsoleContext> {
  const context = await getConsoleContext();
  if (!context) redirect("/console/welcome");
  return context;
}

/** For pages about one project's things. Sends the person to create one if there is none. */
export async function requireProjectContext(): Promise<
  ConsoleContext & { project: ProjectOut }
> {
  const context = await requireConsoleContext();
  if (!context.project) redirect("/console/projects");
  return { ...context, project: context.project };
}
