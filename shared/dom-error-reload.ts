// A copy of lib/dom-error-reload.ts in hail-website. Change both together.
//
// A page whose text was changed by something other than React (a browser
// translator, an extension) can fail with a DOM "NotFoundError". Rendering it
// again fails again: only a fresh page helps.
const KEY = "hail:dom-error-reload";
const ONCE_MS = 60_000;

/** The failed call names Node in Chrome and Firefox; Safari has one text for
 * every missing object. A missing microphone has the same error name and
 * other words. */
export function isDomError(error: Error): boolean {
  return error.name === "NotFoundError" && /\bNode\b|object can not be found here/.test(error.message);
}

/** Loads the page again after a DOM error, at most once a minute, so a page
 * that keeps failing shows its error screen. True when it reloads. */
export function reloadAfterDomError(error: Error, reload = () => window.location.reload()): boolean {
  if (!isDomError(error)) return false;
  try {
    if (Date.now() - Number(sessionStorage.getItem(KEY) ?? 0) < ONCE_MS) return false;
    sessionStorage.setItem(KEY, String(Date.now()));
  } catch {
    return false; // No storage: nothing would stop a reload loop.
  }
  reload();
  return true;
}
