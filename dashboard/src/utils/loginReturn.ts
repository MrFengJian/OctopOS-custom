/**
 * Remember where to return after the dashboard login flow completes.
 *
 * The OAuth authorize page is served by the backend (not the SPA); when it
 * needs a dashboard session it stores its own URL here and redirects to
 * `/login`. Keeping the return target in sessionStorage avoids putting the
 * full authorize URL (which contains a callback URL with ``://``) into a
 * query parameter and lets every login path — password, captcha, LDAP, SSO —
 * return to the consent screen.
 */
const OAUTH_RETURN_KEY = "octop_oauth_return";

/** Only the same-origin OAuth authorize page may be restored. */
export function isSafeOAuthReturn(path: string): boolean {
  if (
    path !== "/oauth/authorize" &&
    !path.startsWith("/oauth/authorize?") &&
    !path.startsWith("/oauth/authorize#")
  ) {
    return false;
  }
  if (path.includes("\\")) return false;
  for (let i = 0; i < path.length; i += 1) {
    const code = path.charCodeAt(i);
    if (code < 32 || code === 127) return false;
  }
  return true;
}

/** Read and clear the stored return path (one-shot). */
export function consumeOAuthReturn(): string | null {
  try {
    const raw = sessionStorage.getItem(OAUTH_RETURN_KEY);
    if (raw === null) return null;
    sessionStorage.removeItem(OAUTH_RETURN_KEY);
    return isSafeOAuthReturn(raw) ? raw : null;
  } catch {
    return null;
  }
}
