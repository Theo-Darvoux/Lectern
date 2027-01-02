import { QueryClient, isServer } from "@tanstack/react-query";
import { isRetriableError } from "@/lib/api-client";

const MAX_RETRIES = 2;

function createQueryClient(): QueryClient {
    return new QueryClient({
        defaultOptions: {
            queries: {
                // apiFetch already refreshes expired tokens, so only transient
                // network and server failures are worth another attempt.
                retry: (failureCount, error) => failureCount < MAX_RETRIES && isRetriableError(error),
                // A 30 s freshness window: revisiting a page within it renders
                // the cached copy with no refetch at all; past it, the cached
                // copy still shows at once and refreshes in the background.
                // Live updates (SSE) invalidate the concerned queries whenever
                // their content changes, so freshness does not depend on this.
                staleTime: 30_000,
                refetchOnWindowFocus: false,
            },
        },
    });
}

let browserQueryClient: QueryClient | undefined;

/**
 * The browser's single query cache, also reachable outside React (hover
 * prefetches, live-update invalidation). The server gets a fresh one per call
 * so cached data never crosses requests.
 */
export function getQueryClient(): QueryClient {
    if (isServer) return createQueryClient();
    browserQueryClient ??= createQueryClient();
    return browserQueryClient;
}
