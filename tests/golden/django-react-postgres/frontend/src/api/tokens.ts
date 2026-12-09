// Tokens live in sessionStorage: they survive a reload but not closing the tab, and are not sent
// automatically with requests (no CSRF). Any script on the page can read them, so the strict
// Content-Security-Policy in nginx.conf matters.
export interface Tokens {
  accessToken: string;
  refreshToken: string;
}

const KEY = "app.tokens";

export function getTokens(): Tokens | null {
  try {
    const raw = sessionStorage.getItem(KEY);
    return raw ? (JSON.parse(raw) as Tokens) : null;
  } catch {
    return null;
  }
}

export function setTokens(tokens: Tokens | null): void {
  try {
    if (tokens) sessionStorage.setItem(KEY, JSON.stringify(tokens));
    else sessionStorage.removeItem(KEY);
  } catch {
    // storage unavailable (private mode): the session lasts until reload
  }
}
