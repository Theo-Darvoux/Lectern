import { beforeEach, describe, expect, it, vi } from "vitest";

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

import type { UserBrief } from "@/lib/guest";
import { useAuthStore } from "@/lib/stores";
import { performLogout } from "@/lib/auth-sync";
import {
    cachedMaterialImageFetch,
    clearMaterialImageCache,
    materialImageCacheSize,
} from "@/lib/material-image-cache";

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

describe("material-image-cache", () => {
    beforeEach(() => {
        apiFetch.mockReset();
        apiFetch.mockImplementation((url: string) =>
            Promise.resolve({ url: `signed:${url}` }),
        );
        clearMaterialImageCache();
        useAuthStore.getState().logout();
    });

    it("preserve le cache au sein du même owner", async () => {
        signIn("A");
        const first = cachedMaterialImageFetch<{ url: string }>("/materials/m1/inline");
        const second = cachedMaterialImageFetch<{ url: string }>("/materials/m1/inline");
        expect(apiFetch).toHaveBeenCalledTimes(1);
        await expect(first).resolves.toEqual({ url: "signed:/materials/m1/inline" });
        await expect(second).resolves.toEqual({ url: "signed:/materials/m1/inline" });
    });

    it("isole les entrées par owner, même sans logout explicite", async () => {
        signIn("A");
        await cachedMaterialImageFetch("/materials/m1/inline");
        expect(apiFetch).toHaveBeenCalledTimes(1);

        signIn("B");
        await cachedMaterialImageFetch("/materials/m1/inline");
        // B ne reçoit pas l'entrée de A : un vrai appel réseau est refait.
        expect(apiFetch).toHaveBeenCalledTimes(2);
    });

    it("A/logout/B : performLogout purge le cache et B ne reçoit aucune entrée de A", async () => {
        signIn("A");
        await cachedMaterialImageFetch("/materials/m1/inline");
        await cachedMaterialImageFetch("/directories/d1/tree");
        expect(apiFetch).toHaveBeenCalledTimes(2);
        expect(materialImageCacheSize()).toBe(2);

        performLogout();
        expect(materialImageCacheSize()).toBe(0);
        expect(useAuthStore.getState().user).toBeNull();

        // B rejoué sur les mêmes URL : plus rien de A n'est servi, chaque
        // requête part réellement au réseau (ici refusée en 403).
        signIn("B");
        apiFetch.mockImplementation(() => Promise.reject(new Error("403 Forbidden")));
        await expect(cachedMaterialImageFetch("/materials/m1/inline")).rejects.toThrow(
            "403 Forbidden",
        );
        await expect(cachedMaterialImageFetch("/directories/d1/tree")).rejects.toThrow(
            "403 Forbidden",
        );
        expect(apiFetch).toHaveBeenCalledTimes(4);
    });
});
