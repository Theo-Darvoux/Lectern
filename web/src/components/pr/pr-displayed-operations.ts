/**
 * The operations a contribution page lists. Approval stores its own list, in another
 * order and without redundant deletes, so an index means nothing without `applied`.
 */
export function displayedOperations<T>(pr: {
    status?: string;
    payload: T[] | T;
    applied_result?: T[] | null;
}): { operations: T[]; applied: boolean } {
    if (pr.status === "approved" && pr.applied_result?.length) {
        return { operations: pr.applied_result, applied: true };
    }
    return { operations: Array.isArray(pr.payload) ? pr.payload : [pr.payload], applied: false };
}

export function operationPreviewPath(prId: string, index: number, applied: boolean): string {
    return `/pull-requests/${prId}/preview?opIndex=${index}${applied ? "&applied=true" : ""}`;
}
