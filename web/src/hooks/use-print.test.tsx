import React, { act } from "react";
import { createRoot, type Root } from "react-dom/client";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";

const apiRequest = vi.hoisted(() => vi.fn());
const printInIframe = vi.hoisted(() => vi.fn());

vi.mock("@/lib/api-client", async (importOriginal) => {
    const actual = await importOriginal<typeof import("@/lib/api-client")>();
    return { ...actual, apiRequest };
});
vi.mock("@/lib/print-utils", async (importOriginal) => {
    const actual = await importOriginal<typeof import("@/lib/print-utils")>();
    return { ...actual, printInIframe };
});
vi.mock("@/lib/markdown-print", () => ({
    getMarkdownPdfTitle: (title: string) => title,
    MARKDOWN_PDF_CSS: "",
}));
vi.mock("@/lib/viewer-print-registry", () => ({ getViewerPrint: () => null }));
vi.mock("next-intl", () => ({ useTranslations: () => (key: string) => key }));
vi.mock("sonner", () => ({
    toast: { success: vi.fn(), error: vi.fn(), info: vi.fn() },
}));

import { usePrint } from "./use-print";

(globalThis as typeof globalThis & { IS_REACT_ACT_ENVIRONMENT: boolean })
    .IS_REACT_ACT_ENVIRONMENT = true;

describe("usePrint", () => {
    let host: HTMLDivElement;
    let root: Root;
    let printMaterial!: () => Promise<void>;

    function Probe() {
        const { print } = usePrint({
            viewerType: "html",
            materialId: "mat-1",
            fileKey: "cas/draft key",
            fileName: "cheatsheet.html",
            mimeType: "text/html",
        });
        printMaterial = () => print();
        return null;
    }

    beforeEach(() => {
        host = document.createElement("div");
        document.body.appendChild(host);
        root = createRoot(host);
        apiRequest.mockReset();
        printInIframe.mockReset();
    });

    afterEach(async () => {
        await act(async () => root.unmount());
        host.remove();
    });

    it("prints the requested draft as escaped source", async () => {
        apiRequest.mockResolvedValue(new Response("<script>alert(1)</script>", {
            status: 200,
            headers: { "x-content-truncated": "0" },
        }));
        await act(async () => root.render(<Probe />));
        await act(async () => printMaterial());

        expect(apiRequest).toHaveBeenCalledWith(
            "/materials/mat-1/text-content?file_key=cas%2Fdraft%20key",
        );
        expect(printInIframe).toHaveBeenCalledWith(
            "<pre><code>&lt;script&gt;alert(1)&lt;/script&gt;</code></pre>",
            expect.objectContaining({ title: "cheatsheet.html" }),
        );
    });
});
