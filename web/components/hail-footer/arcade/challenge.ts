import { ARCADE_CHALLENGE_ACTION } from "./catalog";

// Cloudflare Turnstile. The page loads it only once a ranked round starts.
const SCRIPT = "https://challenges.cloudflare.com/turnstile/v0/api.js?render=explicit";
// Long enough to tick the box when Cloudflare asks for it.
const WAIT_MS = 120_000;

type Turnstile = {
  render(container: HTMLElement, options: Record<string, unknown>): string;
  remove(widget: string): void;
};
declare global { interface Window { turnstile?: Turnstile } }

let loading: Promise<Turnstile> | null = null;

export function loadChallenge() {
  if (window.turnstile) return Promise.resolve(window.turnstile);
  loading ??= new Promise<Turnstile>((resolve, reject) => {
    const script = document.createElement("script");
    script.src = SCRIPT;
    script.async = true;
    script.onload = () => (window.turnstile ? resolve(window.turnstile) : reject(new Error("challenge")));
    script.onerror = () => {
      loading = null;
      script.remove();
      reject(new Error("challenge"));
    };
    document.head.append(script);
  });
  return loading;
}

/** A fresh single-use token. The check shows a box only when Cloudflare needs a click. */
export async function challengeToken(sitekey: string, container: HTMLElement): Promise<string | null> {
  let turnstile: Turnstile;
  try {
    turnstile = await loadChallenge();
  } catch {
    return null;
  }
  return new Promise((resolve) => {
    let widget = "";
    // Quick restarts can post two rounds at once. Each check gets its own box, because Turnstile
    // renders one widget per container.
    const slot = document.createElement("div");
    container.append(slot);
    const done = (token: string | null) => {
      clearTimeout(timer);
      try { turnstile.remove(widget); } catch { /* already gone */ }
      slot.remove();
      resolve(token);
    };
    const timer = setTimeout(() => done(null), WAIT_MS);
    try {
      widget = turnstile.render(slot, {
        sitekey, action: ARCADE_CHALLENGE_ACTION, appearance: "interaction-only", retry: "never",
        callback: (token: string) => done(token),
        "error-callback": () => { done(null); return true; },
        "expired-callback": () => done(null),
        "timeout-callback": () => done(null),
      });
    } catch {
      done(null);
    }
  });
}
