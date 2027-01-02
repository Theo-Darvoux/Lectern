"use client";

import { useCallback, useEffect, useRef, useState } from "react";
import { Code2, Play, ShieldAlert } from "lucide-react";
import { useTranslations } from "next-intl";
import { apiRequest, getMaterialTextContentPath } from "@/lib/api-client";
import { assertComplete, IncompleteDownloadError } from "@/lib/download-utils";
import { Button } from "@/components/ui/button";
import { CodeViewer } from "./code-viewer";
import { ViewerShell } from "./viewer-shell";
import { buildHtmlPreviewDocument } from "./html-preview-document";

const PREVIEW_TIMEOUT_MS = 60_000;

interface HtmlViewerProps {
    fileKey: string;
    materialId: string;
    fileName: string;
    allowExecution?: boolean;
}

export function HtmlViewer({
    materialId,
    fileKey,
    fileName,
    allowExecution = false,
}: HtmlViewerProps) {
    const t = useTranslations("Viewers.html");
    const [mode, setMode] = useState<"source" | "preview">("source");
    const [loading, setLoading] = useState(false);
    const [error, setError] = useState<string | null>(null);
    const [previewDocument, setPreviewDocument] = useState<string | null>(null);
    const abortRef = useRef<AbortController | null>(null);
    const runButtonRef = useRef<HTMLButtonElement>(null);
    const sourceButtonRef = useRef<HTMLButtonElement>(null);
    const focusTargetRef = useRef<"run" | "source" | null>(null);

    useEffect(() => () => abortRef.current?.abort(), []);

    useEffect(() => {
        abortRef.current?.abort();
        abortRef.current = null;
        setMode("source");
        setLoading(false);
        setError(null);
        setPreviewDocument(null);
    }, [materialId, fileKey, allowExecution]);

    useEffect(() => {
        const target = focusTargetRef.current;
        if (!target) return;
        focusTargetRef.current = null;
        if (target === "source") sourceButtonRef.current?.focus();
        else runButtonRef.current?.focus();
    }, [mode, loading]);

    const showSource = useCallback(() => {
        focusTargetRef.current = "run";
        abortRef.current?.abort();
        abortRef.current = null;
        setMode("source");
        setLoading(false);
        setError(null);
        setPreviewDocument(null);
    }, []);

    const startPreview = useCallback(async () => {
        if (!allowExecution) return;
        abortRef.current?.abort();
        const controller = new AbortController();
        abortRef.current = controller;
        focusTargetRef.current = "source";
        setMode("preview");
        setLoading(true);
        setError(null);
        setPreviewDocument(null);

        try {
            const response = await apiRequest(getMaterialTextContentPath(materialId, fileKey), {
                signal: controller.signal,
                timeoutMs: PREVIEW_TIMEOUT_MS,
            });
            const html = await response.text();
            if (controller.signal.aborted || abortRef.current !== controller) return;
            assertComplete(new TextEncoder().encode(html).byteLength, response);

            const truncation = response.headers.get("x-content-truncated");
            if (truncation !== "0") {
                if (truncation === "1") setError(t("truncated"));
                else setError(t("completenessUnknown"));
                setLoading(false);
                return;
            }

            setPreviewDocument(buildHtmlPreviewDocument(html));
            setLoading(false);
        } catch (cause) {
            if (controller.signal.aborted || abortRef.current !== controller) return;
            if (cause instanceof IncompleteDownloadError) {
                setError(t("completenessUnknown"));
            } else {
                console.error("HTML preview failed:", cause);
                setError(t("loadFailed"));
            }
            setLoading(false);
        }
    }, [allowExecution, fileKey, materialId, t]);

    if (!allowExecution || mode === "source") {
        return (
            <CodeViewer
                fileKey={fileKey}
                materialId={materialId}
                fileName={fileName}
                toolbarAccessory={allowExecution ? (
                    <Button
                        ref={runButtonRef}
                        type="button"
                        variant="outline"
                        size="sm"
                        className="h-7 px-2 text-xs"
                        onClick={() => void startPreview()}
                        title={t("runTitle")}
                    >
                        <Play className="h-3.5 w-3.5" />
                        {t("run")}
                    </Button>
                ) : undefined}
            />
        );
    }

    return (
        <div className="h-full" aria-busy={loading}>
            <ViewerShell
                loading={loading}
                error={error}
                onRetry={() => void startPreview()}
                toolbarLeft={
                    <Button
                        ref={sourceButtonRef}
                        type="button"
                        variant="ghost"
                        size="sm"
                        className="h-7 px-2 text-xs"
                        onClick={showSource}
                    >
                        <Code2 className="h-3.5 w-3.5" />
                        {t("source")}
                    </Button>
                }
                toolbarCenter={
                    <div
                        className="flex min-w-0 items-center gap-1.5 text-xs text-amber-700 dark:text-amber-300"
                        title={t("limitations")}
                    >
                        <ShieldAlert className="h-3.5 w-3.5 shrink-0" />
                        <span className="truncate">{t("isolated")}</span>
                    </div>
                }
            >
                {previewDocument !== null && !loading && !error && (
                    <iframe
                        className="block h-full w-full border-0 bg-white"
                        sandbox="allow-scripts"
                        referrerPolicy="no-referrer"
                        title={t("iframeTitle")}
                        srcDoc={previewDocument}
                    />
                )}
            </ViewerShell>
        </div>
    );
}
