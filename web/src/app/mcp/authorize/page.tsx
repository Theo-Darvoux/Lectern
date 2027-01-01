"use client";

import { Suspense, use } from "react";
import { useTranslations } from "next-intl";

import { McpAuthorizeConsent } from "./consent-view";

type SearchParamsPromise = Promise<{ [key: string]: string | string[] | undefined }>;

function SpinnerFallback({ label }: { label: string }) {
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

/** Unwrap the Next 16 asynchronous searchParams prop (React `use` suspends). */
function SearchParamsGate({ searchParams }: { searchParams: SearchParamsPromise }) {
    const params = use(searchParams);
    const raw = params.transaction;
    const first = Array.isArray(raw) ? raw[0] : raw;
    const transactionId =
        typeof first === "string" && first.trim().length > 0 ? first.trim() : null;
    return <McpAuthorizeConsent transactionId={transactionId} />;
}

export default function McpAuthorizePage({
    searchParams,
}: {
    searchParams: SearchParamsPromise;
}) {
    const t = useTranslations("McpAuthorize");
    return (
        <Suspense fallback={<SpinnerFallback label={t("loading")} />}>
            <SearchParamsGate searchParams={searchParams} />
        </Suspense>
    );
}
