import Link from "next/link";

import { EmptyState, PageHeader } from "@/components/ui";

export default function ConsoleNotFound() {
  return (
    <>
      <PageHeader title="Not found" />
      <EmptyState
        title="There is nothing here"
        action={
          <Link href="/console" className="btn btn-secondary">
            Back to the overview
          </Link>
        }
      >
        It may have been removed, or it may belong to an organization you are
        not part of.
      </EmptyState>
    </>
  );
}
