import React, { act } from "react";
import { createRoot, type Root } from "react-dom/client";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import type { UserBrief } from "@/lib/guest";

const mockApiFetch = vi.fn();
const mockRouterReplace = vi.fn();
const mockRouterPush = vi.fn();
const mockBootstrapAuth = vi.fn();
const mockLocationReplace = vi.fn();

let mockAuthState: {
    user: UserBrief | null;
    isAuthenticated: boolean;
    isLoading: boolean;
    bootstrapError: string | null;
    bootstrapAuth: typeof mockBootstrapAuth;
};

vi.mock("next/navigation", () => ({
    useRouter: () => ({ replace: mockRouterReplace, push: mockRouterPush }),
    usePathname: () => "/mcp/authorize",
}));

vi.mock("next-intl", () => ({
    useTranslations: () => (key: string) => key,
}));

vi.mock("@/lib/api-client", () => {
    class ApiError extends Error {
        status: number;
        error_code?: string;
        constructor(status: number, message: string, error_code?: string) {
            super(message);
            this.name = "ApiError";
            this.status = status;
            this.error_code = error_code;
        }
    }
    return {
        apiFetch: (...args: unknown[]) => mockApiFetch(...args),
        ApiError,
    };
});

vi.mock("@/hooks/use-auth", () => ({
    useAuth: () => mockAuthState,
}));

import Page from "./page";
import { McpAuthorizeConsent } from "./consent-view";
import { ApiError } from "@/lib/api-client";

(globalThis as unknown as { IS_REACT_ACT_ENVIRONMENT: boolean }).IS_REACT_ACT_ENVIRONMENT = true;

const onboardedUser: UserBrief = {
    id: "user-1",
    email: "user@example.com",
    display_name: "Test User",
    avatar_url: null,
    role: "student",
    onboarded: true,
    auto_approve: false,
};

const transactionInfo = {
    client_name: "Test MCP Client",
    client_uri: "https://client.example.com",
    scopes: ["mcp"],
    resource: "https://intellect.example.com/api/mcp/",
    expires_at: 1893456000,
};

const originalLocation = window.location;

let container: HTMLDivElement;
let root: Root;

function stubLocation(pathname: string, search: string) {
    Object.defineProperty(window, "location", {
        writable: true,
        configurable: true,
        value: {
            pathname,
            search,
            href: `http://localhost${pathname}${search}`,
            origin: "http://localhost",
            replace: mockLocationReplace,
        },
    });
}

async function renderConsent(transactionId: string | null) {
    container = document.createElement("div");
    document.body.appendChild(container);
    root = createRoot(container);
    await act(async () => {
        root.render(<McpAuthorizeConsent transactionId={transactionId} />);
    });
}

async function renderPage(searchParams: Promise<{ [key: string]: string | string[] | undefined }>) {
    container = document.createElement("div");
    document.body.appendChild(container);
    root = createRoot(container);
    await act(async () => {
        root.render(<Page searchParams={searchParams} />);
    });
}

async function flush() {
    await act(async () => {
        await Promise.resolve();
        await Promise.resolve();
        await Promise.resolve();
    });
}

function findButton(label: string): HTMLButtonElement {
    const button = Array.from(container.querySelectorAll("button")).find(
        (b) => b.textContent === label,
    );
    expect(button, `button with label "${label}"`).toBeDefined();
    return button as HTMLButtonElement;
}

async function click(button: HTMLButtonElement) {
    await act(async () => {
        button.dispatchEvent(new MouseEvent("click", { bubbles: true }));
    });
}

describe("McpAuthorizeConsent", () => {
    beforeEach(() => {
        vi.clearAllMocks();
        stubLocation("/mcp/authorize", "?transaction=tx-123");
        mockAuthState = {
            user: onboardedUser,
            isAuthenticated: true,
            isLoading: false,
            bootstrapError: null,
            bootstrapAuth: mockBootstrapAuth,
        };
    });

    afterEach(() => {
        if (root) act(() => root.unmount());
        container?.remove();
        Object.defineProperty(window, "location", {
            writable: true,
            configurable: true,
            value: originalLocation,
        });
    });

    it("renders the requesting client details and the MCP permission notice", async () => {
        mockApiFetch.mockResolvedValueOnce(transactionInfo);

        await renderConsent("tx-123");
        await flush();

        expect(mockApiFetch).toHaveBeenCalledWith("/auth/mcp/transaction/introspect", {
            method: "POST",
            body: JSON.stringify({ transaction_id: "tx-123" }),
        });
        expect(container.textContent).toContain("Test MCP Client");
        expect(container.textContent).toContain("https://client.example.com");
        expect(container.textContent).toContain("mcp");
        expect(container.textContent).toContain("https://intellect.example.com/api/mcp/");
        expect(container.textContent).toContain("permissionsNotice");
        expect(container.textContent).toContain("approve");
        expect(container.textContent).toContain("deny");
    });

    it("falls back to the unknown-client label when client_name is null", async () => {
        mockApiFetch.mockResolvedValueOnce({ ...transactionInfo, client_name: null, client_uri: null });

        await renderConsent("tx-123");
        await flush();

        expect(container.textContent).toContain("unknownClient");
    });

    it("approve POSTs {approve: true} then navigates to a validated https redirect", async () => {
        mockApiFetch.mockResolvedValueOnce(transactionInfo);
        mockApiFetch.mockResolvedValueOnce({
            redirect_url: "https://client.example.com/callback?code=xyz",
        });

        await renderConsent("tx-123");
        await flush();
        await click(findButton("approve"));
        await flush();

        expect(mockApiFetch).toHaveBeenCalledTimes(2);
        expect(mockApiFetch).toHaveBeenNthCalledWith(2, "/auth/mcp/transaction/decision", {
            method: "POST",
            body: JSON.stringify({ transaction_id: "tx-123", approve: true }),
        });
        expect(mockLocationReplace).toHaveBeenCalledWith(
            "https://client.example.com/callback?code=xyz",
        );
    });

    it("deny POSTs {approve: false} then navigates to the redirect", async () => {
        mockApiFetch.mockResolvedValueOnce(transactionInfo);
        mockApiFetch.mockResolvedValueOnce({ redirect_url: "https://client.example.com/denied" });

        await renderConsent("tx-123");
        await flush();
        await click(findButton("deny"));
        await flush();

        expect(mockApiFetch).toHaveBeenNthCalledWith(2, "/auth/mcp/transaction/decision", {
            method: "POST",
            body: JSON.stringify({ transaction_id: "tx-123", approve: false }),
        });
        expect(mockLocationReplace).toHaveBeenCalledWith("https://client.example.com/denied");
    });

    it("allows an http redirect only on loopback hosts", async () => {
        mockApiFetch.mockResolvedValueOnce(transactionInfo);
        mockApiFetch.mockResolvedValueOnce({ redirect_url: "http://127.0.0.1:8080/callback" });

        await renderConsent("tx-123");
        await flush();
        await click(findButton("approve"));
        await flush();

        expect(mockLocationReplace).toHaveBeenCalledWith("http://127.0.0.1:8080/callback");
    });

    it("rejects an unsafe redirect URL without navigating", async () => {
        mockApiFetch.mockResolvedValueOnce(transactionInfo);
        mockApiFetch.mockResolvedValueOnce({
            redirect_url: "http://evil.example.com/steal?code=secret",
        });

        await renderConsent("tx-123");
        await flush();
        await click(findButton("approve"));
        await flush();

        expect(mockLocationReplace).not.toHaveBeenCalled();
        expect(container.textContent).toContain("unsafeRedirect");
    });

    it("rejects a javascript: redirect URL without navigating", async () => {
        mockApiFetch.mockResolvedValueOnce(transactionInfo);
        mockApiFetch.mockResolvedValueOnce({ redirect_url: "javascript:alert(1)" });

        await renderConsent("tx-123");
        await flush();
        await click(findButton("approve"));
        await flush();

        expect(mockLocationReplace).not.toHaveBeenCalled();
        expect(container.textContent).toContain("unsafeRedirect");
    });

    it("rejects a redirect URL embedding credentials without navigating", async () => {
        mockApiFetch.mockResolvedValueOnce(transactionInfo);
        mockApiFetch.mockResolvedValueOnce({
            redirect_url: "https://user:pass@client.example.com/callback",
        });

        await renderConsent("tx-123");
        await flush();
        await click(findButton("approve"));
        await flush();

        expect(mockLocationReplace).not.toHaveBeenCalled();
        expect(container.textContent).toContain("unsafeRedirect");
    });

    it("disables both buttons while a submission is pending", async () => {
        let resolvePost: (value: { redirect_url: string }) => void = () => {};
        mockApiFetch.mockResolvedValueOnce(transactionInfo);
        mockApiFetch.mockImplementationOnce(
            () =>
                new Promise<{ redirect_url: string }>((resolve) => {
                    resolvePost = resolve;
                }),
        );

        await renderConsent("tx-123");
        await flush();
        await click(findButton("approve"));

        const approve = findButton("approving");
        const deny = findButton("deny");
        expect(approve.disabled).toBe(true);
        expect(deny.disabled).toBe(true);
        expect(mockLocationReplace).not.toHaveBeenCalled();

        await act(async () => {
            resolvePost({ redirect_url: "https://client.example.com/callback" });
        });
        await flush();
        expect(mockLocationReplace).toHaveBeenCalledWith("https://client.example.com/callback");
    });

    it("shows the submission error when the POST fails", async () => {
        mockApiFetch.mockResolvedValueOnce(transactionInfo);
        mockApiFetch.mockRejectedValueOnce(new ApiError(500, "server exploded"));

        await renderConsent("tx-123");
        await flush();
        await click(findButton("approve"));
        await flush();

        expect(mockLocationReplace).not.toHaveBeenCalled();
        expect(container.textContent).toContain("server exploded");
        // Buttons are usable again after the failure.
        expect(findButton("approve").disabled).toBe(false);
    });

    it("redirects anonymous visitors to /login preserving the full consent URL", async () => {
        mockAuthState = {
            user: null,
            isAuthenticated: false,
            isLoading: false,
            bootstrapError: null,
            bootstrapAuth: mockBootstrapAuth,
        };

        await renderConsent("tx-123");
        await flush();

        expect(mockRouterReplace).toHaveBeenCalledWith(
            "/login?next=%2Fmcp%2Fauthorize%3Ftransaction%3Dtx-123",
        );
        expect(mockApiFetch).not.toHaveBeenCalled();
        expect(container.textContent).toContain("redirectingToLogin");
    });

    it("does not fetch the transaction while auth is still resolving", async () => {
        mockAuthState = {
            user: null,
            isAuthenticated: false,
            isLoading: true,
            bootstrapError: null,
            bootstrapAuth: mockBootstrapAuth,
        };

        await renderConsent("tx-123");
        await flush();

        expect(mockApiFetch).not.toHaveBeenCalled();
        expect(mockRouterReplace).not.toHaveBeenCalled();
        expect(container.textContent).toContain("loading");
    });

    it("shows an invalid state when the transaction parameter is missing", async () => {
        await renderConsent(null);
        await flush();

        expect(container.textContent).toContain("invalidTitle");
        expect(container.textContent).toContain("invalidDescription");
        expect(mockApiFetch).not.toHaveBeenCalled();
        expect(mockRouterReplace).not.toHaveBeenCalled();
    });

    it("shows an onboarding-required state for authenticated non-onboarded users", async () => {
        mockAuthState = {
            user: { ...onboardedUser, onboarded: false },
            isAuthenticated: true,
            isLoading: false,
            bootstrapError: null,
            bootstrapAuth: mockBootstrapAuth,
        };

        await renderConsent("tx-123");
        await flush();

        expect(container.textContent).toContain("onboardingRequiredTitle");
        expect(container.textContent).toContain("onboardingRequiredDescription");
        expect(mockApiFetch).not.toHaveBeenCalled();
        // No redirect loop: the user stays on a clear explanatory state.
        expect(mockRouterReplace).not.toHaveBeenCalled();
        expect(mockRouterPush).not.toHaveBeenCalled();
    });

    it("shows a guest-not-allowed state instead of active approve/deny buttons", async () => {
        mockAuthState = {
            // Guests cannot onboard either; the guest state must win.
            user: { ...onboardedUser, role: "guest", onboarded: false },
            isAuthenticated: true,
            isLoading: false,
            bootstrapError: null,
            bootstrapAuth: mockBootstrapAuth,
        };

        await renderConsent("tx-123");
        await flush();

        expect(container.textContent).toContain("guestNotAllowedTitle");
        expect(container.textContent).toContain("guestNotAllowedDescription");
        expect(container.textContent).not.toContain("onboardingRequiredTitle");
        // No transaction fetch and no active consent buttons for guests.
        expect(mockApiFetch).not.toHaveBeenCalled();
        const labels = Array.from(container.querySelectorAll("button")).map((b) => b.textContent);
        expect(labels).not.toContain("approve");
        expect(labels).not.toContain("deny");
        expect(mockRouterReplace).not.toHaveBeenCalled();
        expect(mockRouterPush).not.toHaveBeenCalled();
    });

    it("shows an invalid state when the transaction is unknown or expired (404)", async () => {
        mockApiFetch.mockRejectedValueOnce(new ApiError(404, "not found"));

        await renderConsent("tx-123");
        await flush();

        expect(container.textContent).toContain("invalidTitle");
        expect(container.textContent).toContain("invalidDescription");
    });

    it("shows a retryable error state when the transaction request fails", async () => {
        mockApiFetch.mockRejectedValueOnce(new ApiError(500, "boom"));

        await renderConsent("tx-123");
        await flush();

        expect(container.textContent).toContain("errorTitle");
        expect(container.textContent).toContain("errorDescription");

        mockApiFetch.mockResolvedValueOnce(transactionInfo);
        await click(findButton("retry"));
        await flush();

        expect(mockApiFetch).toHaveBeenCalledTimes(2);
        expect(container.textContent).toContain("Test MCP Client");
    });
});

describe("McpAuthorizePage (async searchParams + Suspense)", () => {
    beforeEach(() => {
        vi.clearAllMocks();
        stubLocation("/mcp/authorize", "?transaction=tx-123");
        mockAuthState = {
            user: onboardedUser,
            isAuthenticated: true,
            isLoading: false,
            bootstrapError: null,
            bootstrapAuth: mockBootstrapAuth,
        };
    });

    afterEach(() => {
        if (root) act(() => root.unmount());
        container?.remove();
        Object.defineProperty(window, "location", {
            writable: true,
            configurable: true,
            value: originalLocation,
        });
    });

    it("unwraps the searchParams promise and renders the consent view", async () => {
        mockApiFetch.mockResolvedValueOnce(transactionInfo);

        await renderPage(Promise.resolve({ transaction: "tx-123" }));
        await flush();
        await flush();

        expect(mockApiFetch).toHaveBeenCalledWith("/auth/mcp/transaction/introspect", {
            method: "POST",
            body: JSON.stringify({ transaction_id: "tx-123" }),
        });
        expect(container.textContent).toContain("Test MCP Client");
    });

    it("renders the invalid state when the transaction param is absent", async () => {
        await renderPage(Promise.resolve({}));
        await flush();
        await flush();

        expect(container.textContent).toContain("invalidTitle");
        expect(mockApiFetch).not.toHaveBeenCalled();
    });
});
