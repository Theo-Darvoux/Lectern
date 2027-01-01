import React from "react";
import { act } from "react";
import { createRoot, type Root } from "react-dom/client";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";

const apiFetch = vi.hoisted(() => vi.fn());

vi.mock("@/lib/api-client", () => ({
    apiFetch,
    clearMaterialFileUrlCache: vi.fn(),
    apiRequest: vi.fn(),
    lockedRefresh: vi.fn(),
    registerTokenRefreshCallback: vi.fn(),
    isRetriableError: vi.fn(() => false),
}));

vi.mock("@/lib/upload-queue", () => ({
    useUploadQueue: Object.assign(vi.fn(), {
        getState: () => ({ clearAll: vi.fn() }),
        persist: { clearStorage: vi.fn() },
    }),
}));

vi.mock("@/lib/upload-client", () => ({
    uploadFile: vi.fn(),
    logicalFileSize: vi.fn(() => 0),
}));

vi.mock("next-intl", () => ({
    useTranslations: () => {
        const t = (key: string) => key;
        t.rich = (key: string) => key;
        t.has = () => true;
        return t;
    },
}));

import type { UserBrief } from "@/lib/guest";
import { useAuthStore } from "@/lib/stores";
import { performLogout } from "@/lib/auth-sync";
import { clearMaterialImageCache } from "@/lib/material-image-cache";
import { AsyncMaterialImage, safeDecodeURIComponent } from "./async-material-image";

(globalThis as typeof globalThis & { IS_REACT_ACT_ENVIRONMENT: boolean })
    .IS_REACT_ACT_ENVIRONMENT = true;

function signIn(id: string) {
    const user: UserBrief = {
        id,
        email: `${id}@example.fr`,
        display_name: id,
        avatar_url: null,
        role: "member",
        onboarded: true,
        auto_approve: false,
    };
    useAuthStore.getState().setUser(user);
}

describe("safeDecodeURIComponent", () => {
    it.each([
        ["%", "%"],
        ["%G0", "%G0"],
        ["%GG", "%GG"],
        ["%25", "%"],
        ["%20", " "],
    ])("décode %j sans jeter d'URIError -> %j", (input, expected) => {
        expect(safeDecodeURIComponent(input)).toBe(expected);
    });
});

describe("AsyncMaterialImage", () => {
    let host: HTMLDivElement;
    let root: Root;
    const material = { id: "m1", directory_id: "d1" };

    beforeEach(() => {
        host = document.createElement("div");
        document.body.appendChild(host);
        root = createRoot(host);
        apiFetch.mockReset();
        clearMaterialImageCache();
        useAuthStore.getState().logout();
    });

    afterEach(async () => {
        await act(async () => root.unmount());
        host.remove();
        vi.restoreAllMocks();
    });

    // Chaque résolution échoue : le composant tombe dans sa branche d'erreur,
    // qui décodait autrefois src hors de tout try (crash sur URI malformée).
    const renderFailing = async (src: string) => {
        apiFetch.mockImplementation(() => Promise.reject(new Error("403 Forbidden")));
        await act(async () => {
            root.render(<AsyncMaterialImage src={src} material={material} />);
        });
        await act(async () => {});
    };

    it.each(["img%.png", "img%G0.png", "img%GG.png"])(
        "affiche le fallback sans planter pour l'URI malformée %j",
        async (src) => {
            await renderFailing(src);
            const fallback = host.querySelector("span[title]");
            expect(fallback).not.toBeNull();
            // Valeur brute conservée quand le décodage est impossible.
            expect(fallback?.getAttribute("title")).toBe(src);
            expect(host.textContent).toContain("failedToLoad");
        },
    );

    it.each([
        ["img%25.png", "img%.png"],
        ["img%20.png", "img .png"],
    ])("décode %j en %j dans le fallback", async (src, decoded) => {
        await renderFailing(src);
        const fallback = host.querySelector("span[title]");
        expect(fallback?.getAttribute("title")).toBe(decoded);
        expect(host.textContent).toContain("failedToLoad");
    });

    it("A/logout/B : l'URL signée de A n'est jamais servie à B, cache préservé dans le même owner", async () => {
        signIn("A");
        apiFetch.mockImplementation((url: string) => {
            if (url.endsWith("/attachments")) {
                return Promise.resolve([{ id: "att-1", title: "img.png" }]);
            }
            if (url.endsWith("/inline")) {
                return Promise.resolve({ url: "https://signed.example/A-img.png" });
            }
            return Promise.reject(new Error(`unexpected ${url}`));
        });

        // Deux instances du même owner partagent le cache : 2 appels réseau
        // au total (attachments + inline), pas 4.
        await act(async () => {
            root.render(
                <>
                    <AsyncMaterialImage src="img.png" material={material} />
                    <AsyncMaterialImage src="img.png" material={material} />
                </>,
            );
        });
        await act(async () => {});

        const imgs = host.querySelectorAll("img");
        expect(imgs).toHaveLength(2);
        expect(imgs[0].getAttribute("src")).toBe("https://signed.example/A-img.png");
        expect(imgs[1].getAttribute("src")).toBe("https://signed.example/A-img.png");
        const callsAfterA = apiFetch.mock.calls.length;
        expect(callsAfterA).toBe(2);

        // Logout de A puis connexion de B : le cache est purgé, B repart au
        // réseau (ici refusé en 403) et ne voit aucune URL signée de A.
        await act(async () => {
            performLogout();
            signIn("B");
            apiFetch.mockImplementation(() => Promise.reject(new Error("403 Forbidden")));
            root.render(<AsyncMaterialImage src="img.png" material={material} />);
        });
        await act(async () => {});

        expect(apiFetch.mock.calls.length).toBeGreaterThan(callsAfterA);
        expect(host.querySelector("img")).toBeNull();
        expect(host.textContent).toContain("failedToLoad");
        expect(host.textContent).not.toContain("signed.example");
    });

    it("ne conserve pas l'URL de A pendant la résolution différée de B dans le même composant", async () => {
        signIn("A");
        apiFetch.mockImplementation((url: string) => {
            if (url.endsWith("/attachments")) {
                return Promise.resolve([{ id: "att-A", title: "img.png" }]);
            }
            if (url.endsWith("/inline")) {
                return Promise.resolve({ url: "https://signed.example/A-img.png" });
            }
            return Promise.reject(new Error(`unexpected ${url}`));
        });
        await act(async () => {
            root.render(<AsyncMaterialImage src="img.png" material={material} />);
        });
        expect(host.querySelector("img")?.getAttribute("src")).toBe(
            "https://signed.example/A-img.png",
        );

        let resolveBInline: ((value: { url: string }) => void) | undefined;
        const bInline = new Promise<{ url: string }>((resolve) => {
            resolveBInline = resolve;
        });
        await act(async () => {
            performLogout();
            signIn("B");
            apiFetch.mockImplementation((url: string) => {
                if (url.endsWith("/attachments")) {
                    return Promise.resolve([{ id: "att-B", title: "img.png" }]);
                }
                if (url.endsWith("/inline")) return bInline;
                return Promise.reject(new Error(`unexpected ${url}`));
            });
            // Même position dans l'arbre : React réutilise le composant et son état.
            root.render(<AsyncMaterialImage src="img.png" material={material} />);
        });

        expect(host.querySelector("img")).toBeNull();
        expect(host.textContent).not.toContain("signed.example");

        await act(async () => {
            resolveBInline?.({ url: "https://signed.example/B-img.png" });
            await bInline;
        });
        expect(host.querySelector("img")?.getAttribute("src")).toBe(
            "https://signed.example/B-img.png",
        );
    });
});
