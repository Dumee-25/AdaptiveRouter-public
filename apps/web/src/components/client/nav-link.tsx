"use client";

import Link from "next/link";
import { usePathname } from "next/navigation";
import type { ReactNode } from "react";

/** A sidebar link that says, to everyone and not only by colour, where you are. */
export function NavLink({
  href,
  children,
  exact = false,
}: {
  href: string;
  children: ReactNode;
  /** Only the page itself counts as "here", not what is under it (for the overview). */
  exact?: boolean;
}) {
  const pathname = usePathname();
  const active =
    pathname === href || (!exact && pathname.startsWith(`${href}/`));
  return (
    <Link
      href={href}
      className="nav-link"
      aria-current={active ? "page" : undefined}
    >
      {children}
    </Link>
  );
}
