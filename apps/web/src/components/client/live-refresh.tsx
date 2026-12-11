"use client";

import { useRouter } from "next/navigation";
import { useEffect, useState } from "react";

/**
 * Re-reads the page from the server on an interval, with a pause button.
 *
 * Nothing is fetched by the browser: `router.refresh()` asks the web server to
 * render the page again, which reads the control API as the signed-in person.
 * The time shown is when the server read the data, not a client clock.
 */
export function LiveRefresh({
  intervalSeconds,
  readAt,
}: {
  intervalSeconds: number;
  /** When the server read what is on the page (UTC text). */
  readAt: string;
}) {
  const router = useRouter();
  const [paused, setPaused] = useState(false);

  useEffect(() => {
    if (paused) return;
    const timer = setInterval(() => router.refresh(), intervalSeconds * 1000);
    return () => clearInterval(timer);
  }, [router, intervalSeconds, paused]);

  return (
    // Not a live region: announcing every refresh would talk over the page.
    <div className="live">
      <span aria-hidden="true">{paused ? "⏸" : "●"}</span>{" "}
      {paused ? "Paused" : `Refreshing every ${intervalSeconds} s`} · read{" "}
      {readAt}
      <button
        type="button"
        className="btn btn-quiet btn-small"
        onClick={() => setPaused((value) => !value)}
      >
        {paused ? "Resume" : "Pause"}
      </button>
      <button
        type="button"
        className="btn btn-quiet btn-small"
        onClick={() => router.refresh()}
      >
        Refresh now
      </button>
    </div>
  );
}
