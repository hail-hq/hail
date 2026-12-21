// PostHog in the browser for the apps hail.so serves under its own paths (/costs, /docs).
// hail.so rewrites those paths to separate deployments, so hail-website's PostHog script
// never runs there. Each app starts PostHog itself, in the same project as hail-website,
// so their pageviews, recordings and errors join the same funnel.

// Each app passes its own posthog-js: this folder has no node_modules of its own.
type PostHogClient = {
  init(token: string, config: object): unknown;
};

/**
 * Start PostHog with pageviews, recordings and uncaught browser errors. Call it once, from
 * the app's `instrumentation-client.ts`. It fails open: without a key, or when PostHog
 * cannot start, it logs a warning and the page keeps working.
 */
export function startPostHog(posthog: PostHogClient): void {
  const key = process.env.NEXT_PUBLIC_POSTHOG_KEY;
  if (!key) {
    if (process.env.NODE_ENV === "development") {
      console.warn("NEXT_PUBLIC_POSTHOG_KEY is not set: this app sends nothing to PostHog.");
    }
    return;
  }
  try {
    posthog.init(key, {
      // t.hail.so is a PostHog custom domain, so events go straight there: no
      // reverse-proxy rewrite needed.
      api_host: process.env.NEXT_PUBLIC_POSTHOG_HOST,
      ui_host: "https://eu.posthog.com",
      defaults: "2026-01-30",
      capture_exceptions: true,
      debug: process.env.NODE_ENV === "development",
    });
  } catch (error) {
    console.warn("PostHog did not start; the page works without it.", error);
  }
}
