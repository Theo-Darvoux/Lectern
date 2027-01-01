/**
 * Validate an OAuth redirect target returned by the MCP transaction endpoint
 * before navigating to it with `window.location.replace`.
 *
 * Only HTTPS URLs are allowed, plus plain HTTP on loopback hosts
 * (localhost / 127.0.0.1 / ::1) for local development. Anything else —
 * `javascript:`, `data:`, relative or protocol-relative URLs, plain HTTP on a
 * remote host, or URLs embedding username/password credentials — is rejected
 * so a tampered transaction response cannot bounce the user to an
 * attacker-controlled or script-executing URL.
 *
 * Returns the normalized URL on success, null when the target is unsafe.
 * Callers must never log the rejected value: it may embed authorization codes.
 */
export function sanitizeMcpRedirectUrl(raw: string | null | undefined): string | null {
    if (!raw || typeof raw !== "string") return null;

    let url: URL;
    try {
        // No base argument: relative and protocol-relative URLs throw and are
        // rejected instead of being resolved against the current origin.
        url = new URL(raw);
    } catch {
        return null;
    }

    if (url.protocol === "https:") {
        return url.username || url.password ? null : url.href;
    }

    if (url.protocol === "http:") {
        if (url.username || url.password) return null;
        // WHATWG serializes IPv6 hostnames with brackets ("[::1]").
        const hostname = url.hostname.replace(/^\[/, "").replace(/\]$/, "");
        if (hostname === "localhost" || hostname === "127.0.0.1" || hostname === "::1") {
            return url.href;
        }
    }

    return null;
}
