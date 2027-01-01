"use client";

import { useCallback, useEffect, useRef, useState, type ReactNode } from "react";
import Link from "next/link";
import { useRouter } from "next/navigation";
import { useTranslations } from "next-intl";
import { AlertTriangle, ShieldCheck } from "lucide-react";

import { useAuth } from "@/hooks/use-auth";
import { apiFetch, ApiError } from "@/lib/api-client";
import { isGuest } from "@/lib/guest";
import { sanitizeNext } from "@/lib/utils";
import { Button } from "@/components/ui/button";

import { sanitizeMcpRedirectUrl } from "./safe-redirect";

/** Response of POST /api/auth/mcp/transaction/introspect (apiFetch prefixes "/api"). */
interface McpTransactionInfo {
    client_name: string | null;
    client_uri: string | null;
    scopes: string[];
    resource: string;
    /** Unix timestamp (seconds) at which the authorization request expires. */
    expires_at: number;
}

type TransactionState =
    | { status: "loading" }
    | { status: "ready"; info: McpTransactionInfo }
    | { status: "error"; invalid: boolean };

function CenteredShell({ children }: { children: ReactNode }) {
    return (
        <div className="flex min-h-screen flex-col items-center justify-center p-4 pb-36 sm:pb-4">
            {children}
        </div>
    );
}

function Spinner({ label }: { label: string }) {
    return (
        <div
            className="flex min-h-screen flex-col items-center justify-center gap-4 p-4"
            role="status"
            aria-live="polite"
        >
            <div
                className="h-10 w-10 animate-spin rounded-full border-4 border-primary border-t-transparent"
                aria-hidden="true"
            />
            <p className="text-sm font-medium text-muted-foreground">{label}</p>
        </div>
    );
}

function StateCard({
    title,
    description,
    children,
}: {
    title: string;
    description: string;
    children?: ReactNode;
}) {
    return (
        <div className="w-full max-w-md space-y-6 text-center">
            <div className="flex justify-center">
                <div className="flex h-16 w-16 items-center justify-center rounded-full bg-muted">
                    <AlertTriangle className="h-8 w-8 text-muted-foreground" aria-hidden="true" />
                </div>
            </div>
            <div className="space-y-2">
                <h1 className="text-2xl font-bold tracking-tight">{title}</h1>
                <p className="text-sm leading-relaxed text-muted-foreground">{description}</p>
            </div>
            {children}
        </div>
    );
}

/**
 * OAuth consent screen for INTellect MCP clients.
 *
 * The normal session JWT stays in the Authorization header (via apiFetch) and
 * must never appear in a URL or be logged. Transaction ids stay out of API URLs
 * and require the HttpOnly browser cookie issued by the authorization endpoint.
 * Redirect URLs returned by the API are validated before navigation and are
 * never logged.
 */
export function McpAuthorizeConsent({ transactionId }: { transactionId: string | null }) {
    const t = useTranslations("McpAuthorize");
    const router = useRouter();
    const { user, isAuthenticated, isLoading, bootstrapError, bootstrapAuth } = useAuth();

    const [transactionState, setTransactionState] = useState<TransactionState>({ status: "loading" });
    const [retryNonce, setRetryNonce] = useState(0);
    const [pendingAction, setPendingAction] = useState<"approve" | "deny" | null>(null);
    const [actionError, setActionError] = useState<string | null>(null);
    const bootstrapRequested = useRef(false);

    const hasTransaction = transactionId !== null;

    // Resolve the session the same way AuthGuard does when the app-level
    // bootstrap has not produced an answer yet.
    useEffect(() => {
        if (bootstrapRequested.current || isAuthenticated || !isLoading) return;
        bootstrapRequested.current = true;
        void bootstrapAuth();
    }, [isAuthenticated, isLoading, bootstrapAuth]);

    const isAnonymous = !isLoading && !bootstrapError && !isAuthenticated;
    // Guests get read-only sessions: the API rejects their POST decisions, so
    // show a clear state instead of active approve/deny buttons. Checked
    // before onboarding because guests cannot onboard either.
    const isGuestUser = !isLoading && isAuthenticated && isGuest(user);
    const needsOnboarding =
        !isLoading && isAuthenticated && !!user && !isGuest(user) && !user.onboarded;

    // Anonymous visitors are sent to /login with a `next` that preserves the
    // exact consent URL, including the full transaction query. `replace` (not
    // `push`) keeps the consent URL out of the history stack so the Back
    // button cannot loop between /login and /mcp/authorize.
    useEffect(() => {
        if (!isAnonymous || !hasTransaction) return;
        const consentUrl = window.location.pathname + window.location.search;
        const next = sanitizeNext(consentUrl);
        router.replace(next ? `/login?next=${encodeURIComponent(next)}` : "/login");
    }, [isAnonymous, hasTransaction, router]);

    const canLoadTransaction =
        hasTransaction &&
        !isLoading &&
        !bootstrapError &&
        isAuthenticated &&
        !isGuestUser &&
        !needsOnboarding;

    useEffect(() => {
        if (!canLoadTransaction || transactionId === null) return;
        let cancelled = false;
        setTransactionState({ status: "loading" });
        setActionError(null);
        apiFetch<McpTransactionInfo>("/auth/mcp/transaction/introspect", {
            method: "POST",
            body: JSON.stringify({ transaction_id: transactionId }),
        })
            .then((info) => {
                if (!cancelled) setTransactionState({ status: "ready", info });
            })
            .catch((err: unknown) => {
                if (cancelled) return;
                const invalid = err instanceof ApiError && (err.status === 404 || err.status === 410);
                setTransactionState({ status: "error", invalid });
            });
        return () => {
            cancelled = true;
        };
    }, [canLoadTransaction, transactionId, retryNonce]);

    const submit = useCallback(
        async (approve: boolean) => {
            if (transactionId === null || pendingAction !== null) return;
            setPendingAction(approve ? "approve" : "deny");
            setActionError(null);
            try {
                const data = await apiFetch<{ redirect_url: string }>(
                    "/auth/mcp/transaction/decision",
                    {
                        method: "POST",
                        body: JSON.stringify({ transaction_id: transactionId, approve }),
                    },
                );
                // Validate before navigating: HTTPS only, or HTTP solely on
                // loopback hosts. The URL is never logged.
                const target = sanitizeMcpRedirectUrl(data?.redirect_url);
                if (target === null) {
                    setActionError(t("unsafeRedirect"));
                    setPendingAction(null);
                    return;
                }
                window.location.replace(target);
            } catch (err) {
                setActionError(err instanceof Error && err.message ? err.message : t("submitFailed"));
                setPendingAction(null);
            }
        },
        [transactionId, pendingAction, t],
    );

    if (!hasTransaction) {
        return (
            <CenteredShell>
                <StateCard title={t("invalidTitle")} description={t("invalidDescription")} />
            </CenteredShell>
        );
    }

    if (isLoading) {
        return <Spinner label={t("loading")} />;
    }

    if (bootstrapError) {
        return (
            <CenteredShell>
                <StateCard title={t("errorTitle")} description={t("errorDescription")}>
                    <Button variant="outline" onClick={() => void bootstrapAuth()}>
                        {t("retry")}
                    </Button>
                </StateCard>
            </CenteredShell>
        );
    }

    if (isAnonymous) {
        // The effect above is navigating to /login.
        return <Spinner label={t("redirectingToLogin")} />;
    }

    if (isGuestUser) {
        return (
            <CenteredShell>
                <StateCard
                    title={t("guestNotAllowedTitle")}
                    description={t("guestNotAllowedDescription")}
                >
                    <Button asChild variant="outline">
                        <Link href="/browse">{t("guestNotAllowedAction")}</Link>
                    </Button>
                </StateCard>
            </CenteredShell>
        );
    }

    if (needsOnboarding) {
        return (
            <CenteredShell>
                <StateCard
                    title={t("onboardingRequiredTitle")}
                    description={t("onboardingRequiredDescription")}
                >
                    <Button asChild>
                        <Link href="/onboarding">{t("onboardingRequiredAction")}</Link>
                    </Button>
                </StateCard>
            </CenteredShell>
        );
    }

    if (transactionState.status === "loading") {
        return <Spinner label={t("loading")} />;
    }

    if (transactionState.status === "error") {
        return (
            <CenteredShell>
                <StateCard
                    title={transactionState.invalid ? t("invalidTitle") : t("errorTitle")}
                    description={
                        transactionState.invalid ? t("invalidDescription") : t("errorDescription")
                    }
                >
                    {!transactionState.invalid && (
                        <Button variant="outline" onClick={() => setRetryNonce((n) => n + 1)}>
                            {t("retry")}
                        </Button>
                    )}
                </StateCard>
            </CenteredShell>
        );
    }

    const info = transactionState.info;
    const clientName = info.client_name?.trim() ? info.client_name : t("unknownClient");
    const expiresAt = Number.isFinite(info.expires_at) ? new Date(info.expires_at * 1000) : null;

    return (
        <CenteredShell>
            <div className="w-full max-w-md space-y-6">
                <div className="space-y-2 text-center">
                    <div className="flex justify-center">
                        <div className="flex h-16 w-16 items-center justify-center rounded-full bg-primary/10">
                            <ShieldCheck className="h-8 w-8 text-primary" aria-hidden="true" />
                        </div>
                    </div>
                    <h1 className="text-2xl font-bold tracking-tight">{t("title")}</h1>
                    <p className="text-sm leading-relaxed text-muted-foreground">{t("description")}</p>
                </div>

                <div className="space-y-4 rounded-xl border bg-card p-6 text-left shadow-sm">
                    <div>
                        <p className="text-xs font-medium uppercase tracking-wide text-muted-foreground">
                            {t("clientLabel")}
                        </p>
                        <p className="text-base font-semibold">{clientName}</p>
                        {info.client_uri && (
                            <p className="break-all text-xs text-muted-foreground">{info.client_uri}</p>
                        )}
                    </div>

                    <div className="border-t pt-4">
                        <p className="text-sm leading-relaxed text-muted-foreground">
                            {t("permissionsNotice")}
                        </p>
                    </div>

                    {info.scopes.length > 0 && (
                        <div className="border-t pt-4">
                            <p className="text-xs font-medium uppercase tracking-wide text-muted-foreground">
                                {t("scopesLabel")}
                            </p>
                            <ul className="mt-2 flex flex-wrap gap-2">
                                {info.scopes.map((scope) => (
                                    <li
                                        key={scope}
                                        className="rounded-md bg-muted px-2 py-1 font-mono text-xs"
                                    >
                                        {scope}
                                    </li>
                                ))}
                            </ul>
                        </div>
                    )}

                    <div className="space-y-2 border-t pt-4 text-xs text-muted-foreground">
                        <p className="break-all">
                            <span className="font-medium">{t("resourceLabel")}: </span>
                            {info.resource}
                        </p>
                        <p>
                            <span className="font-medium">{t("expiresLabel")}: </span>
                            {expiresAt ? expiresAt.toLocaleString() : "—"}
                        </p>
                    </div>
                </div>

                {actionError && (
                    <div
                        className="rounded-md border border-destructive/40 bg-destructive/10 p-3 text-center text-xs text-destructive"
                        role="alert"
                    >
                        {actionError}
                    </div>
                )}

                <div className="flex flex-col gap-3">
                    <Button
                        className="w-full"
                        onClick={() => void submit(true)}
                        disabled={pendingAction !== null}
                    >
                        {pendingAction === "approve" ? t("approving") : t("approve")}
                    </Button>
                    <Button
                        variant="outline"
                        className="w-full"
                        onClick={() => void submit(false)}
                        disabled={pendingAction !== null}
                    >
                        {pendingAction === "deny" ? t("denying") : t("deny")}
                    </Button>
                </div>
            </div>
        </CenteredShell>
    );
}
