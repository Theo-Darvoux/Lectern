import React, { act } from "react";
import { createRoot, type Root } from "react-dom/client";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";

const apiRequest = vi.hoisted(() => vi.fn());

vi.mock("@/lib/api-client", async (importOriginal) => {
    const actual = await importOriginal<typeof import("@/lib/api-client")>();
    return { ...actual, apiRequest };
});
vi.mock("next-intl", () => ({
    useTranslations: () => (key: string) => key,
}));
vi.mock("./code-viewer", () => ({
    CodeViewer: ({ toolbarAccessory }: { toolbarAccessory?: React.ReactNode }) => (
        <div data-testid="code-viewer">{toolbarAccessory}</div>
    ),
}));
vi.mock("./viewer-shell", () => ({
    ViewerShell: ({
        children,
        loading,
        error,
        onRetry,
        toolbarLeft,
        toolbarCenter,
    }: {
        children?: React.ReactNode;
        loading?: boolean;
        error?: string | null;
        onRetry?: () => void;
        toolbarLeft?: React.ReactNode;
        toolbarCenter?: React.ReactNode;
    }) => (
        <div data-testid="preview-shell">
            {toolbarLeft}
            {toolbarCenter}
            {loading ? (
                <div data-testid="preview-loading" role="status" />
            ) : error ? (
                <div data-testid="preview-error" role="alert">
                    {error}
                    <button data-testid="preview-retry" onClick={onRetry} />
                </div>
            ) : children}
        </div>
    ),
}));

import { HtmlViewer } from "./html-viewer";
import { buildHtmlPreviewDocument } from "./html-preview-document";

(globalThis as typeof globalThis & { IS_REACT_ACT_ENVIRONMENT: boolean })
    .IS_REACT_ACT_ENVIRONMENT = true;

function completeResponse(html: string): Response {
    return new Response(html, {
        status: 200,
        headers: { "x-content-truncated": "0" },
    });
}

async function flushPromises() {
    await act(async () => {
        await Promise.resolve();
        await Promise.resolve();
        await Promise.resolve();
    });
}

async function click(element: Element) {
    await act(async () => {
        element.dispatchEvent(new MouseEvent("click", { bubbles: true }));
    });
    await flushPromises();
}

describe("buildHtmlPreviewDocument", () => {
    it("places a restrictive CSP before every byte of untrusted markup", () => {
        const source = '<!DOCTYPE html PUBLIC "x><script>window.__ran = true</script>';
        const result = buildHtmlPreviewDocument(source);
        const cspStart = result.indexOf("Content-Security-Policy");
        const cspEnd = result.indexOf('\"><meta name="referrer"');
        const csp = result.slice(result.indexOf('content="', cspStart) + 9, cspEnd);

        expect(result.startsWith("<!doctype html><meta charset=\"utf-8\">")).toBe(true);
        expect(result.endsWith(source)).toBe(true);
        expect(cspStart).toBeLessThan(result.indexOf(source));
        expect(csp).toContain("default-src 'none'");
        expect(csp).toContain("script-src 'unsafe-inline'");
        expect(csp).toContain("style-src 'unsafe-inline'");
        expect(csp).toContain("connect-src 'none'");
        expect(csp).toContain("form-action 'none'");
        expect(csp).toContain("base-uri 'none'");
        expect(csp).not.toContain("https:");
        expect(csp).not.toContain("http:");
        expect(csp).not.toContain("'self'");
        expect(csp).not.toContain("unsafe-eval");
    });
});

describe("HtmlViewer", () => {
    let host: HTMLDivElement;
    let root: Root;

    beforeEach(() => {
        host = document.createElement("div");
        document.body.appendChild(host);
        root = createRoot(host);
        apiRequest.mockReset();
    });

    afterEach(async () => {
        await act(async () => root.unmount());
        host.remove();
        vi.restoreAllMocks();
    });

    async function renderViewer(props: Partial<React.ComponentProps<typeof HtmlViewer>> = {}) {
        await act(async () => {
            root.render(
                <HtmlViewer
                    materialId="mat-1"
                    fileKey="cas/draft key"
                    fileName="cheatsheet.html"
                    allowExecution
                    {...props}
                />,
            );
        });
        await flushPromises();
    }

    it("does not create an executable frame before the explicit click", async () => {
        const source = "<!doctype html><script>window.__ran = true</script>";
        apiRequest.mockResolvedValue(completeResponse(source));
        await renderViewer();

        expect(host.querySelector("iframe")).toBeNull();
        const runButton = host.querySelector("button[title='runTitle']");
        expect(runButton).not.toBeNull();
        await click(runButton!);

        const iframe = host.querySelector("iframe");
        expect(iframe).not.toBeNull();
        expect(iframe?.getAttribute("sandbox")).toBe("allow-scripts");
        expect(iframe?.getAttribute("sandbox")).not.toContain("allow-same-origin");
        expect(iframe?.getAttribute("referrerpolicy")).toBe("no-referrer");
        expect(iframe?.getAttribute("srcdoc")).toContain(source);
        expect(apiRequest).toHaveBeenCalledWith(
            "/materials/mat-1/text-content?file_key=cas%2Fdraft%20key",
            expect.objectContaining({
                signal: expect.any(AbortSignal),
                timeoutMs: 60_000,
            }),
        );
        expect(document.activeElement?.textContent).toBe("source");

        await click(host.querySelector("button")!);
        expect(document.activeElement?.textContent).toBe("run");
    });

    it("keeps execution disabled by default", async () => {
        await act(async () => {
            root.render(
                <HtmlViewer
                    materialId="mat-1"
                    fileKey="key"
                    fileName="cheatsheet.html"
                />,
            );
        });

        expect(host.querySelector("button[title='runTitle']")).toBeNull();
        expect(host.querySelector("iframe")).toBeNull();
        expect(apiRequest).not.toHaveBeenCalled();
    });

    it("refuses to execute a truncated document", async () => {
        apiRequest.mockResolvedValue(new Response("<p>partial", {
            status: 200,
            headers: { "x-content-truncated": "1" },
        }));
        await renderViewer();
        await click(host.querySelector("button[title='runTitle']")!);

        expect(host.querySelector("iframe")).toBeNull();
        expect(host.querySelector("[data-testid='preview-error']")?.textContent).toBe("truncated");
    });

    it("fails closed when the server does not expose the truncation header", async () => {
        apiRequest.mockResolvedValue(new Response("<script>window.__ran = true</script>"));
        await renderViewer();
        await click(host.querySelector("button[title='runTitle']")!);

        expect(host.querySelector("iframe")).toBeNull();
        expect(host.querySelector("[data-testid='preview-error']")?.textContent).toBe("completenessUnknown");
    });

    it("refuses a body shorter than its declared content length", async () => {
        apiRequest.mockResolvedValue(new Response("<p>short", {
            status: 200,
            headers: {
                "x-content-truncated": "0",
                "content-length": "100",
            },
        }));
        await renderViewer();
        await click(host.querySelector("button[title='runTitle']")!);

        expect(host.querySelector("iframe")).toBeNull();
        expect(host.querySelector("[data-testid='preview-error']")?.textContent).toBe("completenessUnknown");
    });

    it("shows an error and retries a failed preview", async () => {
        vi.spyOn(console, "error").mockImplementation(() => {});
        apiRequest
            .mockRejectedValueOnce(new Error("offline"))
            .mockResolvedValueOnce(completeResponse("<p>ready</p>"));
        await renderViewer();
        await click(host.querySelector("button[title='runTitle']")!);

        expect(host.querySelector("[data-testid='preview-error']")?.textContent).toContain("loadFailed");
        await click(host.querySelector("[data-testid='preview-retry']")!);
        expect(host.querySelector("iframe")).not.toBeNull();
    });

    it("aborts a pending execution when returning to the source", async () => {
        let requestSignal: AbortSignal | undefined;
        let resolveRequest!: (response: Response) => void;
        apiRequest.mockImplementation((_path: string, options: { signal: AbortSignal }) => {
            requestSignal = options.signal;
            return new Promise<Response>((resolve) => {
                resolveRequest = resolve;
            });
        });
        await renderViewer();
        await click(host.querySelector("button[title='runTitle']")!);

        const sourceButton = Array.from(host.querySelectorAll("button"))
            .find((button) => button.textContent === "source");
        await click(sourceButton!);

        expect(requestSignal?.aborted).toBe(true);
        await act(async () => {
            resolveRequest(completeResponse("<script>window.__ran = true</script>"));
            await Promise.resolve();
        });
        expect(host.querySelector("[data-testid='code-viewer']")).not.toBeNull();
        expect(host.querySelector("iframe")).toBeNull();
    });

    it("aborts and resets when the material changes with the same file key", async () => {
        let requestSignal: AbortSignal | undefined;
        let resolveRequest!: (response: Response) => void;
        apiRequest.mockImplementation((_path: string, options: { signal: AbortSignal }) => {
            requestSignal = options.signal;
            return new Promise<Response>((resolve) => {
                resolveRequest = resolve;
            });
        });
        await renderViewer();
        await click(host.querySelector("button[title='runTitle']")!);
        await renderViewer({ materialId: "mat-2" });

        expect(requestSignal?.aborted).toBe(true);
        expect(host.querySelector("[data-testid='code-viewer']")).not.toBeNull();
        expect(host.querySelector("iframe")).toBeNull();

        await act(async () => {
            resolveRequest(completeResponse("<script>window.__ran = true</script>"));
            await Promise.resolve();
        });
        expect(host.querySelector("iframe")).toBeNull();
    });

    it("returns to source immediately when execution becomes restricted", async () => {
        apiRequest.mockResolvedValue(completeResponse("<p>ready</p>"));
        await renderViewer();
        await click(host.querySelector("button[title='runTitle']")!);
        expect(host.querySelector("iframe")).not.toBeNull();

        await renderViewer({ allowExecution: false });
        expect(host.querySelector("iframe")).toBeNull();
        expect(host.querySelector("button[title='runTitle']")).toBeNull();
    });
});
