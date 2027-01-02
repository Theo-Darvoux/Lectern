import React, { act } from "react";
import { createRoot, type Root } from "react-dom/client";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";

vi.mock("next-intl", () => ({ useTranslations: () => (key: string) => key }));
vi.mock("@/hooks/use-fullscreen", () => ({
    useFullscreen: () => ({ isFullscreen: false, toggleFullscreen: vi.fn() }),
}));
vi.mock("@/hooks/use-scroll-hide", () => ({ useScrollHide: vi.fn() }));
vi.mock("@/hooks/use-download", () => ({
    useDownload: () => ({ downloadMaterial: vi.fn(), isDownloading: false }),
}));

import { ViewerShell } from "./viewer-shell";

(globalThis as typeof globalThis & { IS_REACT_ACT_ENVIRONMENT: boolean })
    .IS_REACT_ACT_ENVIRONMENT = true;

describe("ViewerShell", () => {
    let host: HTMLDivElement;
    let root: Root;

    beforeEach(() => {
        host = document.createElement("div");
        document.body.appendChild(host);
        root = createRoot(host);
    });

    afterEach(async () => {
        await act(async () => root.unmount());
        host.remove();
    });

    it("announces loading and error states", async () => {
        await act(async () => root.render(<ViewerShell loading>content</ViewerShell>));
        expect(host.querySelector("[role='status']")?.textContent).toBe("loading");

        await act(async () => root.render(<ViewerShell error="failed">content</ViewerShell>));
        expect(host.querySelector("[role='alert']")?.textContent).toContain("failed");
    });
});
