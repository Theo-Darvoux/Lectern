import { isGuest } from "@/lib/guest";
import { useStagingStore, type StagedOperation } from "@/lib/staging-store";
import { useAuthStore } from "@/lib/stores";

const NO_OPERATIONS: StagedOperation[] = [];

/**
 * The signed-in user's draft, for display. The browser keeps the last account's draft
 * during a guest session, and a guest must not see it.
 */
export function useDraftOperations(): StagedOperation[] {
    const operations = useStagingStore((s) => s.operations);
    const guest = useAuthStore((s) => isGuest(s.user));
    return guest ? NO_OPERATIONS : operations;
}
