export const COOKIE_CONSENT_KEY = "hail.cookie-consent";

export type CookieConsent = "accepted" | "declined";

function consentValue(value: string | null): CookieConsent | null {
  return value === "accepted" || value === "declined" ? value : null;
}

function cookieConsent(cookie: string): CookieConsent | null {
  for (const part of cookie.split(";")) {
    const [name, value] = part.trim().split("=");
    if (name === COOKIE_CONSENT_KEY) return consentValue(value ?? null);
  }
  return null;
}

/** Default-on browser policy. Without a browser request, do not assume consent. */
export function requestAllowsAnalytics(headers?: Headers): boolean {
  return headers !== undefined && cookieConsent(headers.get("cookie") ?? "") !== "declined";
}

export function getStoredCookieConsent(): CookieConsent | null {
  if (typeof window === "undefined") return null;
  try {
    const stored = consentValue(window.localStorage.getItem(COOKIE_CONSENT_KEY));
    if (stored) return stored;
  } catch {
    // The cookie also preserves the choice when local storage is blocked.
  }
  return cookieConsent(document.cookie);
}

function writeConsentCookie(consent: CookieConsent): void {
  const secure = window.location.protocol === "https:" ? "; Secure" : "";
  document.cookie = `${COOKIE_CONSENT_KEY}=${consent}; Path=/; Max-Age=31536000; SameSite=Lax${secure}`;
}

export function setStoredCookieConsent(consent: CookieConsent): void {
  writeConsentCookie(consent);
  try {
    window.localStorage.setItem(COOKIE_CONSENT_KEY, consent);
  } catch {
    // A blocked storage API must not prevent the visitor from choosing.
  }
}

/** Migrate existing local choices before the browser sends auth or billing requests. */
export function syncCookieConsent(): CookieConsent | null {
  const consent = getStoredCookieConsent();
  if (consent) writeConsentCookie(consent);
  return consent;
}
