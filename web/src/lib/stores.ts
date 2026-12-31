import { createContext, createElement, useContext, useState, type ReactNode } from "react";
import { create, createStore, useStore, type StoreApi } from "zustand";
import { isRestrictedTarget } from "@/lib/utils";
import { safeLocalStorage } from "@/lib/safe-storage";

const TREE_SIDEBAR_STORAGE_KEY = "browse-tree-sidebar-open";

function readInitialTreeSidebarOpen(): boolean {
    if (typeof window === "undefined") return false;
    const stored = safeLocalStorage.getItem(TREE_SIDEBAR_STORAGE_KEY);
    if (stored === "1") return true;
    if (stored === "0") return false;
    // Default: open on wide viewports, closed otherwise
    try {
        return window.matchMedia("(min-width: 1025px)").matches;
    } catch {
        return false;
    }
}

function persistTreeSidebarOpen(open: boolean): void {
    safeLocalStorage.setItem(TREE_SIDEBAR_STORAGE_KEY, open ? "1" : "0");
}

import type { UserBrief } from "@/lib/guest";

interface AuthState {
    user: UserBrief | null;
    isAuthenticated: boolean;
    isLoading: boolean;
    bootstrapError: string | null;
    setUser: (user: UserBrief | null) => void;
    setLoading: (loading: boolean) => void;
    setBootstrapError: (error: string | null) => void;
    logout: () => void;
}

export const useAuthStore = create<AuthState>((set) => ({
    user: null,
    isAuthenticated: false,
    isLoading: true,
    bootstrapError: null,
    setUser: (user) => set({ user, isAuthenticated: !!user, isLoading: false, bootstrapError: null }),
    setLoading: (isLoading) => set({ isLoading }),
    setBootstrapError: (bootstrapError) => set({ bootstrapError }),
    logout: () => set({ user: null, isAuthenticated: false, isLoading: false, bootstrapError: null }),
}));

export type SidebarTab = "details" | "edits" | "chat" | "annotations";

interface SidebarTarget {
    type: "directory" | "material";
    id: string;
    data: Record<string, unknown>;
}

interface UIState {
    sidebarOpen: boolean;
    sidebarTab: SidebarTab;
    sidebarTarget: SidebarTarget | null;
    searchOpen: boolean;
    hideFooter: boolean;
    materialActionsOpen: boolean;
    treeSidebarOpen: boolean;
    activeViewerType: string | null;
    navbarVisible: boolean;
    openSidebar: (tab: SidebarTab, target: SidebarTarget) => void;
    setSidebarTarget: (target: SidebarTarget) => void;
    updateSidebarData: (data: Record<string, unknown>) => void;
    closeSidebar: () => void;
    setSidebarTab: (tab: SidebarTab) => void;
    setSidebarOpen: (open: boolean) => void;
    setSearchOpen: (open: boolean) => void;
    setMaterialActionsOpen: (open: boolean) => void;
    setHideFooter: (hide: boolean) => void;
    toggleSidebar: () => void;
    setTreeSidebarOpen: (open: boolean) => void;
    toggleTreeSidebar: () => void;
    setActiveViewerType: (type: string | null) => void;
    setNavbarVisible: (visible: boolean) => void;
}

export const useUIStore = create<UIState>((set) => ({
    sidebarOpen: false,
    sidebarTab: "details",
    sidebarTarget: null,
    searchOpen: false,
    hideFooter: false,
    materialActionsOpen: false,
    treeSidebarOpen: readInitialTreeSidebarOpen(),
    activeViewerType: null,
    navbarVisible: true,
    openSidebar: (tab, target) =>
        set({ sidebarOpen: true, sidebarTab: tab, sidebarTarget: target }),
    setSidebarTarget: (target) =>
        set((state) => {
            // Auto-fallback to "details" if the new target is restricted (drafts)
            // and the current tab is one that gets disabled for restricted targets.
            const isRestricted = isRestrictedTarget(target.id);
            const restrictedTabs: SidebarTab[] = ["chat", "annotations", "edits"];
            const nextTab =
                isRestricted && restrictedTabs.includes(state.sidebarTab)
                    ? "details"
                    : state.sidebarTab;
            return { sidebarTarget: target, sidebarTab: nextTab };
        }),
    updateSidebarData: (data) =>
        set((state) => ({
            sidebarTarget: state.sidebarTarget
                ? { ...state.sidebarTarget, data: { ...state.sidebarTarget.data, ...data } }
                : null
        })),
    closeSidebar: () => set({ sidebarOpen: false }),
    setSidebarTab: (tab) => set({ sidebarTab: tab }),
    setSidebarOpen: (open) => set({ sidebarOpen: open }),
    setSearchOpen: (open) => set({ searchOpen: open }),
    setMaterialActionsOpen: (open) => set({ materialActionsOpen: open }),
    setHideFooter: (hide) => set({ hideFooter: hide }),
    toggleSidebar: () => set((state) => ({ sidebarOpen: !state.sidebarOpen })),
    setTreeSidebarOpen: (open) => {
        persistTreeSidebarOpen(open);
        set({ treeSidebarOpen: open });
    },
    toggleTreeSidebar: () =>
        set((state) => {
            const next = !state.treeSidebarOpen;
            persistTreeSidebarOpen(next);
            return { treeSidebarOpen: next };
        }),
    setActiveViewerType: (type) => set({ activeViewerType: type }),
    setNavbarVisible: (navbarVisible) => set({ navbarVisible }),
}));

// ---------------------------------------------------------------------------
// Like overrides — client-side cache of like state toggled this session.
// Lets MaterialLineItem / DirectoryLineItem / InteractionBar stay in sync
// without waiting for a re-fetch, and prevents the sidebar from reverting
// to stale server data when reopened after a like.
// ---------------------------------------------------------------------------
interface LikeOverridesState {
    materialOverrides: Record<string, { isLiked: boolean; likeCount: number }>;
    directoryOverrides: Record<string, { isLiked: boolean; likeCount: number }>;
    setMaterialLike: (id: string, isLiked: boolean, likeCount: number) => void;
    setDirectoryLike: (id: string, isLiked: boolean, likeCount: number) => void;
}

export const useLikeOverrides = create<LikeOverridesState>((set) => ({
    materialOverrides: {},
    directoryOverrides: {},
    setMaterialLike: (id, isLiked, likeCount) =>
        set((s) => ({
            materialOverrides: { ...s.materialOverrides, [id]: { isLiked, likeCount } },
        })),
    setDirectoryLike: (id, isLiked, likeCount) =>
        set((s) => ({
            directoryOverrides: { ...s.directoryOverrides, [id]: { isLiked, likeCount } },
        })),
}));

// ---------------------------------------------------------------------------
// Browse refresh store — incremented after a direct-approved PR so the browse
// page re-fetches immediately without a manual page reload.
// ---------------------------------------------------------------------------
interface DirectoryIconOverrideState {
    overrides: Map<string, string | null>;
    setIconOverride: (directoryId: string, icon: string | null) => void;
}

export const useDirectoryIconOverrides = create<DirectoryIconOverrideState>((set) => ({
    overrides: new Map(),
    setIconOverride: (directoryId, icon) =>
        set((state) => {
            const next = new Map(state.overrides);
            next.set(directoryId, icon);
            return { overrides: next };
        }),
}));

export const selectDirectoryIconOverride = (directoryId: string) =>
    (state: DirectoryIconOverrideState) => state.overrides.get(directoryId);

interface DirectoryColorOverrideState {
    overrides: Map<string, string | null>;
    setColorOverride: (directoryId: string, color: string | null) => void;
}

export const useDirectoryColorOverrides = create<DirectoryColorOverrideState>((set) => ({
    overrides: new Map(),
    setColorOverride: (directoryId, color) =>
        set((state) => {
            const next = new Map(state.overrides);
            next.set(directoryId, color);
            return { overrides: next };
        }),
}));

export const selectDirectoryColorOverride = (directoryId: string) =>
    (state: DirectoryColorOverrideState) => state.overrides.get(directoryId);

interface NotificationState {
    unreadCount: number;
    setUnreadCount: (count: number) => void;
    increment: () => void;
    decrement: (by?: number) => void;
}

export const useNotificationStore = create<NotificationState>((set) => ({
    unreadCount: 0,
    setUnreadCount: (count) => set({ unreadCount: Math.max(0, count) }),
    increment: () => set((state) => ({ unreadCount: state.unreadCount + 1 })),
    decrement: (by = 1) =>
        set((state) => ({ unreadCount: Math.max(0, state.unreadCount - by) })),
}));

interface PRState {
    openPRCount: number;
    setOpenPRCount: (count: number) => void;
    /** Query string of the last contribution list shown, for links back to it. */
    listSearch: string;
    setListSearch: (listSearch: string) => void;
}

export const usePRStore = create<PRState>((set) => ({
    openPRCount: 0,
    setOpenPRCount: (count) => set({ openPRCount: Math.max(0, count) }),
    listSearch: "",
    setListSearch: (listSearch) => set({ listSearch }),
}));

export interface PublicConfig {
    site_name: string;
    site_name_style: string | null;
    site_description: string;
    site_logo_url: string | null;
    site_favicon_url: string | null;
    primary_color: string;
    footer_text: string;
    footer_logo_url: string | null;
    organization_url: string | null;
    repo_url: string | null;
    eurooffice_public_url: string | null;
    og_image_url: string | null;
    bg_watermark_url: string | null;
    bg_watermark_opacity_light: number | null;
    bg_watermark_opacity_dark: number | null;
    legal_name: string | null;
    legal_address: string | null;
    legal_siret: string | null;
    contact_email: string | null;
    dpo_email: string | null;
    dpo_address: string | null;
    data_transfers: string | null;
    legal_version: string | null;
    totp_enabled: boolean;
    google_enabled: boolean;
    google_client_id: string | null;
    classic_enabled: boolean;
    allow_all_domains: boolean;
    email_placeholder: string | null;
    guest_access_enabled: boolean;
    /** Disable the in-app guided tours platform-wide (TUTORIALS_ENABLED). */
    tutorials_enabled: boolean;
    /** Permit safe external links in document viewers (ALLOW_EXTERNAL_DOCUMENT_LINKS). */
    allow_external_document_links: boolean;
    max_contribution_note_length: number;
    max_contribution_ops_student: number;
    max_contribution_ops_staff: number;
    /** True only until the durable one-way installation bootstrap marker is committed. */
    needs_setup: boolean;
    /** Whether the setup form must collect the out-of-band operator capability. */
    bootstrap_token_required: boolean;
}

interface ConfigState {
    config: PublicConfig | null;
    setConfig: (config: PublicConfig) => void;
    updateConfig: (patch: Partial<PublicConfig>) => void;
}

function createConfigStore(config: PublicConfig | null): StoreApi<ConfigState> {
    return createStore<ConfigState>((set) => ({
        config,
        setConfig: (config) => set({ config }),
        updateConfig: (patch) => set((state) => ({
            config: state.config ? { ...state.config, ...patch } : null
        })),
    }));
}

// The browser keeps one store for the page's lifetime. It is created from the
// config the server rendered with, so the first client render (hydration)
// reads the same values as the server HTML. Unit tests use it without a
// provider.
let browserStore: StoreApi<ConfigState> | undefined;

function getBrowserStore(config: PublicConfig | null = null): StoreApi<ConfigState> {
    browserStore ??= createConfigStore(config);
    return browserStore;
}

const ConfigStoreContext = createContext<StoreApi<ConfigState> | null>(null);

/**
 * Provides the public config fetched by the root layout. The server builds a
 * new store per request, so one request's config never leaks into another.
 */
export function ConfigStoreProvider({
    initialConfig,
    children,
}: {
    initialConfig: PublicConfig | null;
    children: ReactNode;
}) {
    const [store] = useState(() =>
        typeof window === "undefined" ? createConfigStore(initialConfig) : getBrowserStore(initialConfig),
    );
    return createElement(ConfigStoreContext.Provider, { value: store }, children);
}

export function useConfigStore<T>(selector: (state: ConfigState) => T): T {
    const store = useContext(ConfigStoreContext) ?? getBrowserStore();
    return useStore(store, selector);
}

/** For code outside React (event handlers, plain modules). Browser only. */
useConfigStore.getState = (): ConfigState => getBrowserStore().getState();
useConfigStore.setState = (partial: Partial<ConfigState>): void => getBrowserStore().setState(partial);
