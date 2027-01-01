import { apiFetch } from "./api-client";
import { useAuthStore } from "./stores";

/**
 * Short-lived cache for the image lookups of one markdown file (same directory /
 * material). Entries expire, so an attachment added or replaced later shows up on
 * the next render, and signed URLs never go stale.
 *
 * Keys are namespaced by the signed-in owner: a signed URL fetched for account A
 * must never be served to account B — the signed payload can be readable without
 * any cookie or Authorization header. The whole cache is also purged on logout
 * (see performLogout in auth-sync.ts).
 *
 * This module deliberately reads the auth store imperatively (getState) instead
 * of through React so auth-sync can import it without a React/auth import cycle.
 */
const FETCH_CACHE_TTL_MS = 5 * 60 * 1000;

const fetchCache = new Map<string, { promise: Promise<unknown>; expiresAt: number }>();

function ownerNamespace(): string {
    const user = useAuthStore.getState().user;
    return user ? `user:${user.id}` : "anonymous";
}

export function cachedMaterialImageFetch<T>(url: string): Promise<T> {
    const key = `${ownerNamespace()}:${url}`;
    const now = Date.now();
    const hit = fetchCache.get(key);
    if (hit && hit.expiresAt > now) return hit.promise as Promise<T>;
    const promise = apiFetch<T>(url).catch((err) => {
        fetchCache.delete(key); // Don't cache errors aggressively
        throw err;
    });
    fetchCache.set(key, { promise, expiresAt: now + FETCH_CACHE_TTL_MS });
    return promise;
}

/** Drop every cached lookup so no entry survives the account that created it. */
export function clearMaterialImageCache(): void {
    fetchCache.clear();
}

/** Number of live entries — exposed for tests. */
export function materialImageCacheSize(): number {
    return fetchCache.size;
}
