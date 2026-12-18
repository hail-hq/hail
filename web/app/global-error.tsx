"use client";

import { useEffect } from "react";
import posthog from "posthog-js";
import { reloadAfterDomError } from "../../shared/dom-error-reload";

export default function GlobalError({
  error,
}: {
  error: Error & { digest?: string };
}) {
  useEffect(() => {
    // Next sends server errors to the browser with a digest and a generic message.
    if (!error.digest) posthog.captureException(error);
    reloadAfterDomError(error);
  }, [error]);

  return (
    <html lang="en" style={{ colorScheme: "light dark" }}>
      <head>
        <title>This page could not load</title>
        <meta name="viewport" content="width=device-width, initial-scale=1" />
      </head>
      <body style={{ fontFamily: "system-ui", padding: "2rem" }}>
        <main>
          <h1>This page could not load</h1>
          {/* An empty href reloads the document with its query string, even without JavaScript. */}
          <a href="" style={{ color: "inherit", display: "inline-flex", alignItems: "center", minHeight: 44 }}>
            Reload
          </a>
          {error.digest && <p>Error reference {error.digest}</p>}
        </main>
      </body>
    </html>
  );
}
