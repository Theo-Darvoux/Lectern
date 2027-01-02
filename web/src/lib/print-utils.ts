export function escHtml(str: string): string {
  return str
    .replace(/&/g, "&amp;")
    .replace(/</g, "&lt;")
    .replace(/>/g, "&gt;")
    .replace(/"/g, "&quot;");
}

/** Viewer types that support printing. */
const PRINTABLE_VIEWERS = new Set([
  "pdf",
  "image",
  "svg",
  "code",
  "html",
  "markdown",
  "office",
  "qcm",
]);

export function isPrintable(viewerType: string): boolean {
  return PRINTABLE_VIEWERS.has(viewerType);
}

interface PrintIframeOptions {
  /** Optional CSS to inject into the iframe document. */
  css?: string;
  /** Title for the printed page. */
  title?: string;
  /** Reuse the application's stylesheets for rendered HTML such as Markdown. */
  copyStyles?: boolean;
}

function waitForPrintImages(doc: Document, timeoutMs = 3_000): Promise<void> {
  const pending = Array.from(doc.images).filter((image) => !image.complete);
  if (pending.length === 0) return Promise.resolve();

  return new Promise((resolve) => {
    let remaining = pending.length;
    let settled = false;
    const finish = () => {
      if (settled) return;
      settled = true;
      clearTimeout(timeout);
      resolve();
    };
    const markLoaded = () => {
      remaining -= 1;
      if (remaining === 0) finish();
    };
    const timeout = setTimeout(finish, timeoutMs);

    pending.forEach((image) => {
      image.addEventListener("load", markLoaded, { once: true });
      image.addEventListener("error", markLoaded, { once: true });
    });
  });
}

function waitForPrintStyles(doc: Document, timeoutMs = 3_000): Promise<void> {
  const pending = Array.from(doc.querySelectorAll<HTMLLinkElement>('link[rel="stylesheet"]'))
    .filter((link) => !link.sheet);
  if (pending.length === 0) return Promise.resolve();

  return new Promise((resolve) => {
    let remaining = pending.length;
    let settled = false;
    const finish = () => {
      if (settled) return;
      settled = true;
      clearTimeout(timeout);
      resolve();
    };
    const markLoaded = () => {
      remaining -= 1;
      if (remaining === 0) finish();
    };
    const timeout = setTimeout(finish, timeoutMs);

    pending.forEach((link) => {
      link.addEventListener("load", markLoaded, { once: true });
      link.addEventListener("error", markLoaded, { once: true });
    });
  });
}

/** Fonts are requested by the first layout, so it is forced before waiting for them. */
async function waitForPrintFonts(doc: Document, timeoutMs = 3_000): Promise<void> {
  if (!doc.fonts) return;
  doc.body.getBoundingClientRect();
  await Promise.race([
    doc.fonts.ready,
    new Promise((resolve) => setTimeout(resolve, timeoutMs)),
  ]);
}

/**
 * Opens a hidden iframe, writes trusted HTML content, triggers window.print(), then cleans up.
 * The title is assigned through the DOM after parsing so untrusted display
 * strings can never become markup in the print document.
 */
export function printInIframe(content: string, options: PrintIframeOptions = {}): void {
  const iframe = document.createElement("iframe");
  iframe.style.position = "fixed";
  iframe.style.left = "-9999px";
  iframe.style.top = "-9999px";
  iframe.style.width = "0";
  iframe.style.height = "0";
  iframe.style.border = "none";
  document.body.appendChild(iframe);

  const cleanup = () => {
    setTimeout(() => {
      if (document.body.contains(iframe)) {
        document.body.removeChild(iframe);
      }
    }, 1000);
  };

  const doc = iframe.contentDocument || iframe.contentWindow?.document;
  if (!doc) { cleanup(); return; }

  doc.open();
  doc.write(`
    <!DOCTYPE html>
    <html>
      <head>
        <title></title>
        <style data-print-overrides>
          *, *::before, *::after { box-sizing: border-box; }
          body {
            margin: 0;
            padding: 20px;
            font-family: -apple-system, BlinkMacSystemFont, "Segoe UI",
                         Roboto, Helvetica, Arial, sans-serif;
            color: #111;
            background: #fff;
          }
          img { max-width: 100%; height: auto; }
          pre { white-space: pre-wrap; word-break: break-word; }
          table { border-collapse: collapse; width: 100%; }
          th, td { border: 1px solid #ddd; padding: 6px 10px; text-align: left; }
          ${options.css ?? ""}
          @media print {
            body { padding: 0; }
          }
        </style>
      </head>
      <body>${content}</body>
    </html>
  `);
  doc.close();
  doc.title = options.title ?? "Print";

  if (options.copyStyles) {
    const printOverrides = doc.querySelector("style[data-print-overrides]");
    document.head
      .querySelectorAll<HTMLStyleElement | HTMLLinkElement>('style, link[rel="stylesheet"]')
      .forEach((style) => printOverrides?.before(style.cloneNode(true)));
  }

  iframe.contentWindow?.addEventListener("afterprint", cleanup);
  void Promise.all([waitForPrintImages(doc), waitForPrintStyles(doc)])
    .then(() => waitForPrintFonts(doc))
    .then(() => {
    setTimeout(() => {
      iframe.contentWindow?.focus();
      iframe.contentWindow?.print();
    }, 100);
  });
}

/**
 * Prints a PDF through a hidden same-origin iframe (blob URL), so no popup or
 * user-activation window is needed after an async conversion. Browsers that
 * refuse to print an embedded PDF get it opened in a new tab instead.
 */
export function printPdfBlob(blob: Blob): void {
  const pdf = blob.type === "application/pdf" ? blob : new Blob([blob], { type: "application/pdf" });
  const blobUrl = URL.createObjectURL(pdf);
  const iframe = document.createElement("iframe");
  iframe.style.position = "fixed";
  iframe.style.left = "-9999px";
  iframe.style.top = "-9999px";
  iframe.style.width = "0";
  iframe.style.height = "0";
  iframe.style.border = "none";

  // The print dialog blocks the page, so a generous delay keeps the blob alive
  // until the browser has spooled the document.
  const cleanup = () =>
    setTimeout(() => {
      iframe.remove();
      URL.revokeObjectURL(blobUrl);
    }, 60_000);

  iframe.addEventListener(
    "load",
    () => {
      try {
        iframe.contentWindow?.focus();
        iframe.contentWindow?.print();
      } catch {
        window.open(blobUrl, "_blank");
      }
      cleanup();
    },
    { once: true },
  );
  iframe.src = blobUrl;
  document.body.appendChild(iframe);
}
