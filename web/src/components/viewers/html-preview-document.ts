const HTML_PREVIEW_CSP = [
    "default-src 'none'",
    "script-src 'unsafe-inline'",
    "style-src 'unsafe-inline'",
    "img-src data: blob:",
    "font-src data:",
    "media-src data: blob:",
    "connect-src 'none'",
    "object-src 'none'",
    "frame-src 'none'",
    "worker-src 'none'",
    "manifest-src 'none'",
    "base-uri 'none'",
    "form-action 'none'",
].join("; ");

const DOCUMENT_PREFIX = `<!doctype html><meta charset="utf-8"><meta http-equiv="Content-Security-Policy" content="${HTML_PREVIEW_CSP}"><meta name="referrer" content="no-referrer">`;

/** A meta CSP only restricts markup that follows it, so this prefix must stay
 * before every byte of the untrusted document. Our doctype also keeps the
 * preview in standards mode when the original doctype is parsed later. */
export function buildHtmlPreviewDocument(html: string): string {
    return DOCUMENT_PREFIX + html;
}
