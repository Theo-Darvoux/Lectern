"use client";

import { useCallback, useEffect, useState } from "react";
import { useSearchParams } from "next/navigation";
import { useDebouncedValue } from "@/hooks/use-debounced-value";
import { usePRStore } from "@/lib/stores";

const STATUSES = ["open", "approved", "rejected", "cancelled"] as const;
const OP_TYPES = [
    "all",
    "create_material",
    "edit_material",
    "delete_material",
    "directory",
    "move_item",
    "revert",
] as const;
const SORTS = ["newest", "oldest", "changes"] as const;

export type StatusFilter = (typeof STATUSES)[number] | null;
export type OpFilter = (typeof OP_TYPES)[number];
export type SortOption = (typeof SORTS)[number];

interface PRListFilters {
    page: number;
    status: StatusFilter;
    scope: "all" | "mine";
    opType: OpFilter;
    sort: SortOption;
    view: "graph" | "list";
    search: string;
}

function oneOf<T extends string>(allowed: readonly T[], value: string | null): T | undefined {
    return allowed.find((item) => item === value);
}

function parseFilters(query: string): PRListFilters {
    const params = new URLSearchParams(query);
    const page = Number(params.get("page"));
    return {
        page: Number.isSafeInteger(page) && page > 0 ? page : 1,
        status: oneOf(STATUSES, params.get("status")) ?? null,
        scope: params.get("scope") === "mine" ? "mine" : "all",
        opType: oneOf(OP_TYPES, params.get("type")) ?? "all",
        sort: oneOf(SORTS, params.get("sort")) ?? "newest",
        view: params.get("view") === "list" ? "list" : "graph",
        search: params.get("search") ?? "",
    };
}

/** Only what differs from the default view, so the plain list keeps a plain address. */
function serializeFilters(filters: PRListFilters): string {
    const params = new URLSearchParams();
    if (filters.status) params.set("status", filters.status);
    if (filters.scope !== "all") params.set("scope", filters.scope);
    if (filters.opType !== "all") params.set("type", filters.opType);
    if (filters.search) params.set("search", filters.search);
    if (filters.sort !== "newest") params.set("sort", filters.sort);
    if (filters.view !== "graph") params.set("view", filters.view);
    if (filters.page > 1) params.set("page", String(filters.page));
    return params.toString();
}

/** The contribution list's page and filters, kept in the URL so that Back restores them. */
export function usePRListFilters() {
    const urlQuery = useSearchParams().toString();
    const [filters, setState] = useState(() => parseFilters(urlQuery));
    const debouncedSearch = useDebouncedValue(filters.search.trim(), 300);
    const query = serializeFilters({ ...filters, search: debouncedSearch });

    useEffect(() => {
        const search = query ? `?${query}` : "";
        usePRStore.getState().setListSearch(search);
        if (window.location.search !== search) {
            window.history.replaceState(null, "", `${window.location.pathname}${search}`);
        }
    }, [query]);

    // A link to this same page, such as the navigation bar's, changes the URL under us.
    // An address that is already out of date is one of our own updates arriving late.
    const [seenUrlQuery, setSeenUrlQuery] = useState(urlQuery);
    useEffect(() => {
        if (urlQuery === seenUrlQuery) return;
        setSeenUrlQuery(urlQuery);
        const isCurrent = new URLSearchParams(window.location.search).toString() === urlQuery;
        if (isCurrent && urlQuery !== query) setState(parseFilters(urlQuery));
    }, [urlQuery, seenUrlQuery, query]);

    /** Every filter change starts again from the first page. */
    const setFilters = useCallback(
        (change: Partial<Omit<PRListFilters, "page" | "view">>) =>
            setState((current) => ({ ...current, ...change, page: 1 })),
        [],
    );
    const setPage = useCallback((page: number) => setState((current) => ({ ...current, page })), []);
    const setViewMode = useCallback(
        (view: PRListFilters["view"]) => setState((current) => ({ ...current, view })),
        [],
    );

    return { filters, debouncedSearch, setFilters, setPage, setViewMode };
}
