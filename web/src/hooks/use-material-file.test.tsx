import React from "react";
import { act } from "react";
import { createRoot, type Root } from "react-dom/client";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";

const apiRequest = vi.hoisted(() => vi.fn());

vi.mock("@/lib/api-client", async (importOriginal) => {
    const actual = await importOriginal<typeof import("@/lib/api-client")>();
    return {
        ...actual,
        apiRequest,
        fetchMaterialFile: vi.fn(),
        getMaterialFileUrl: vi.fn(),
    };
});

import { useMaterialFile } from "./use-material-file";

(globalThis as typeof globalThis & { IS_REACT_ACT_ENVIRONMENT: boolean })
    .IS_REACT_ACT_ENVIRONMENT = true;

function TextProbe() {
    const { content, loading, error } = useMaterialFile({
        materialId: "mat-1",
        fileKey: "cas/draft key",
        mode: "text",
    });
    return <div data-loading={loading} data-error={error}>{content}</div>;
}

describe("useMaterialFile", () => {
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
        vi.useRealTimers();
    });

    it("demande et affiche la clé draft pour un contenu texte", async () => {
        apiRequest.mockResolvedValue(new Response("draft body", { status: 200 }));

        await act(async () => {
            root.render(<TextProbe />);
        });
        await act(async () => {});

        expect(apiRequest).toHaveBeenCalledWith(
            "/materials/mat-1/text-content?file_key=cas%2Fdraft%20key",
            expect.objectContaining({ signal: expect.any(AbortSignal) }),
        );
        expect(host.textContent).toBe("draft body");
        expect(host.querySelector("div")?.getAttribute("data-error")).toBeNull();
    });

    it("retries a text body shorter than its declared length", async () => {
        vi.useFakeTimers();
        apiRequest
            .mockResolvedValueOnce(new Response("short", {
                status: 200,
                headers: { "content-length": "100" },
            }))
            .mockResolvedValueOnce(new Response("complete", {
                status: 200,
                headers: { "content-length": "8" },
            }));

        await act(async () => root.render(<TextProbe />));
        await act(async () => {});
        expect(apiRequest).toHaveBeenCalledTimes(1);

        await act(async () => vi.advanceTimersByTimeAsync(400));
        expect(apiRequest).toHaveBeenCalledTimes(2);
        expect(host.textContent).toBe("complete");
    });
});
