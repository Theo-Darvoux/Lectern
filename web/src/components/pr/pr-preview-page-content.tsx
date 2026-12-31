"use client";

import { useQuery } from "@tanstack/react-query";
import { usePathname, useRouter } from "next/navigation";
import dynamic from "next/dynamic";
import Link from "next/link";
import { ArrowLeft, Loader2, AlertCircle, FileText, Image as ImageIcon, Video as VideoIcon, Music, Code2, Eye, Download, ExternalLink, ListChecks } from "lucide-react";
import { Button } from "@/components/ui/button";
import { Badge } from "@/components/ui/badge";
import { apiFetch } from "@/lib/api-client";
import { getFileBadgeColor, getFileBadgeLabel } from "@/lib/file-utils";
import { MarkdownRenderer } from "@/components/viewers/markdown-renderer";
import { NotebookRenderer } from "@/components/viewers/notebook-renderer";
import { displayedOperations, operationPreviewPath } from "./pr-displayed-operations";
import { getContributionPreviewViewerType } from "./preview-viewer";
import { useTranslations } from "next-intl";

const PdfPreview = dynamic(
    () => import("@/components/pr/pdf-preview").then((m) => m.PdfPreview),
    {
        ssr: false,
        loading: () => (
            <div className="flex h-full items-center justify-center">
                <Loader2 className="h-8 w-8 animate-spin text-muted-foreground" />
            </div>
        ),
    },
);

const QCMViewerPreview = dynamic(
    () => import("@/components/viewers/qcm-viewer").then((m) => m.QCMViewer),
    {
        ssr: false,
        loading: () => (
            <div className="flex h-full items-center justify-center">
                <Loader2 className="h-8 w-8 animate-spin text-muted-foreground" />
            </div>
        ),
    },
);

const LinkViewerPreview = dynamic(
    () => import("@/components/viewers/link-viewer").then((m) => m.LinkViewer),
    {
        ssr: false,
        loading: () => (
            <div className="flex h-full items-center justify-center">
                <Loader2 className="h-8 w-8 animate-spin text-muted-foreground" />
            </div>
        ),
    },
);

function TextPreview({ url, type }: { url: string; type: "markdown" | "code" | "csv" | "notebook" }) {
    const t = useTranslations("Preview");
    const query = useQuery({
        queryKey: ["file-text", url],
        queryFn: async ({ signal }) => {
            const response = await fetch(url, { signal });
            if (!response.ok) throw new Error(`HTTP ${response.status}`);
            return response.text();
        },
    });
    const content = query.data ?? "";
    const loading = query.isPending;
    const error = query.isError;

    if (loading) return <div className="flex h-full items-center justify-center"><Loader2 className="h-6 w-6 animate-spin text-muted-foreground" /></div>;
    if (error) return <div className="flex h-full items-center justify-center text-sm text-destructive">{t("failedToLoad")}</div>;

    if (type === "markdown") {
        return (
            <div className="flex-1 overflow-auto prose prose-sm max-w-none p-8 dark:prose-invert
                prose-img:rounded-lg prose-img:shadow-sm
                prose-a:text-primary prose-a:no-underline hover:prose-a:underline
                prose-pre:bg-muted prose-pre:border prose-pre:border-border prose-pre:text-foreground
                prose-code:before:content-none prose-code:after:content-none prose-code:text-foreground
                prose-table:border-collapse
                prose-th:border prose-th:border-border prose-th:px-3 prose-th:py-2
                prose-td:border prose-td:border-border prose-td:px-3 prose-td:py-2
                [&_mark]:bg-yellow-200 [&_mark]:text-yellow-900 dark:[&_mark]:bg-yellow-500/20 dark:[&_mark]:text-yellow-200">
                <MarkdownRenderer content={content} />
            </div>
        );
    }
    if (type === "notebook") {
        return (
            <div className="h-full overflow-y-auto bg-zinc-200 dark:bg-zinc-800/50">
                <NotebookRenderer content={content} />
            </div>
        );
    }
    return (
        <pre className="h-full overflow-auto bg-muted/10 p-6 text-xs font-mono whitespace-pre-wrap break-words leading-relaxed">
            {content}
        </pre>
    );
}

function GenericFallback({ url, fileName, mimeType }: { url: string; fileName: string; mimeType: string }) {
    const t = useTranslations("Preview");
    return (
        <div className="flex h-full flex-col items-center justify-center gap-4 text-center">
            <FileText className="h-16 w-16 text-muted-foreground/30" />
            <div>
                <p className="font-medium">{fileName}</p>
                <p className="text-sm text-muted-foreground mt-0.5">{mimeType || t("unknownType")} {t("previewUnavailable")}</p>
            </div>
            <div className="flex gap-2">
                <Button asChild variant="outline">
                    <a href={url} download={fileName}>
                        <Download className="mr-1.5 h-4 w-4" />
                        {t("download")}
                    </a>
                </Button>
                <Button asChild variant="outline">
                    <a href={url} target="_blank" rel="noreferrer">
                        <ExternalLink className="mr-1.5 h-4 w-4" />
                        {t("openInNewTab")}
                    </a>
                </Button>
            </div>
        </div>
    );
}

const VIEWER_ICONS: Record<string, React.ElementType> = {
    pdf: FileText, image: ImageIcon, video: VideoIcon, audio: Music,
    markdown: Code2, code: Code2, csv: Code2, notebook: Code2, qcm: ListChecks, link: ExternalLink, generic: Eye,
};
const VIEWER_ICON_COLORS: Record<string, string> = {
    pdf: "text-red-500", image: "text-blue-500", video: "text-purple-500",
    audio: "text-pink-500", markdown: "text-green-600", code: "text-amber-500",
    csv: "text-teal-500", notebook: "text-orange-500", qcm: "text-violet-500", link: "text-sky-600 dark:text-sky-400", generic: "text-muted-foreground",
};

const STATUS_CONFIG: Record<
    string,
    { className: string; labelKey: `status.${"open" | "approved" | "rejected" | "cancelled"}` }
> = {
    open: {
        className: "text-amber-600 border-amber-300 bg-amber-50 dark:border-amber-800 dark:bg-amber-950/30 dark:text-amber-400",
        labelKey: "status.open",
    },
    approved: {
        className: "text-emerald-600 border-emerald-300 bg-emerald-50 dark:border-emerald-800 dark:bg-emerald-950/30 dark:text-emerald-400",
        labelKey: "status.approved",
    },
    rejected: {
        className: "text-rose-600 border-rose-300 bg-rose-50 dark:border-rose-800 dark:bg-rose-950/30 dark:text-rose-400",
        labelKey: "status.rejected",
    },
    cancelled: {
        className: "text-muted-foreground border-border bg-muted",
        labelKey: "status.cancelled",
    },
};

interface PreviewFile {
    fileName: string;
    mimeType: string;
    url: string | null;
}

/** Find what a PR operation previews: its link target or a presigned file URL. */
async function resolvePreviewFile(
    prId: string,
    opIndex: number,
    applied: boolean,
    op: Record<string, unknown>,
    signal: AbortSignal,
): Promise<PreviewFile> {
    const targetUrl = String((op.metadata as Record<string, unknown> | undefined)?.url || op.url || "").trim();
    const isLink = op.type === "link" || op.material_type === "link" || Boolean(targetUrl);
    let fileName = String(op.title || op.name || "");
    let mimeType = "";

    // Edits of an existing material may carry no name of their own.
    if (!fileName && op.material_id && !String(op.material_id).startsWith("$")) {
        const material = await apiFetch<{
            title: string;
            current_version_info?: { file_name?: string; file_mime_type?: string };
        }>(`/materials/${op.material_id}`, { signal }).catch(() => null);
        fileName = material?.title || material?.current_version_info?.file_name || "";
        mimeType = material?.current_version_info?.file_mime_type ?? "";
    }

    if (isLink && targetUrl) {
        return { fileName, mimeType: "application/x-external-link", url: targetUrl };
    }
    const preview = await apiFetch<{ url: string; file_name?: string; file_mime_type?: string }>(
        operationPreviewPath(prId, opIndex, applied),
        { signal },
    );
    return {
        fileName: fileName || preview.file_name || String(op.file_name ?? ""),
        mimeType: mimeType || preview.file_mime_type || String(op.file_mime_type ?? ""),
        url: preview.url,
    };
}

export function PRPreviewPageContent() {
    const t = useTranslations("Preview");
    const tPR = useTranslations("PRDetails");
    const pathname = usePathname();
    // pathname: /pull-requests/{id}/preview/{opIndex}/
    const previewMatch = pathname.match(/^\/pull-requests\/([^/]+)\/preview\/([^/]+)/);
    const prId = previewMatch ? previewMatch[1] : "";
    const opIndex = previewMatch ? Number(previewMatch[2]) : 0;
    const router = useRouter();

    const prQuery = useQuery({
        queryKey: ["pull-requests", prId],
        queryFn: ({ signal }) =>
            apiFetch<{
                title: string;
                payload: Record<string, unknown>[];
                applied_result?: Record<string, unknown>[] | null;
                status?: string;
            }>(`/pull-requests/${prId}`, { signal }),
    });
    const { operations, applied } = prQuery.data
        ? displayedOperations(prQuery.data)
        : { operations: [], applied: false };
    const fileQuery = useQuery({
        queryKey: ["pull-requests", prId, "preview", applied, opIndex],
        // An out-of-range index still asks the server, which explains the refusal.
        queryFn: ({ signal }) =>
            resolvePreviewFile(prId, opIndex, applied, operations[opIndex] ?? {}, signal),
        enabled: prQuery.isSuccess,
    });
    const prTitle = prQuery.data?.title ?? "";
    const prStatus = prQuery.data?.status ?? "open";
    const { fileName = "", mimeType = "", url: presignedUrl = null } = fileQuery.data ?? {};
    const loading = prQuery.isPending || (prQuery.isSuccess && fileQuery.isPending);
    const failure = prQuery.error ?? fileQuery.error;
    const error = failure ? failure.message || t("failedToLoadPreview") : null;

    const isLinkViewer = mimeType === "application/x-external-link";
    const viewerType = isLinkViewer ? "link" : presignedUrl ? getContributionPreviewViewerType(mimeType, fileName) : "generic";
    const Icon = VIEWER_ICONS[viewerType] ?? Eye;
    const iconColor = VIEWER_ICON_COLORS[viewerType] ?? "";
    const statusInfo = STATUS_CONFIG[prStatus] ?? STATUS_CONFIG.open;

    return (
        <div className="flex h-[calc(100vh-3.5rem)] flex-col">
            <div className="flex shrink-0 items-center gap-3 border-b bg-background px-4 py-2.5">
                <Button
                    variant="ghost"
                    size="icon"
                    className="shrink-0"
                    onClick={() => router.back()}
                    title={t("backToContribution")}
                >
                    <ArrowLeft className="h-4 w-4" />
                </Button>

                <div className="flex min-w-0 flex-1 items-center gap-2.5">
                    <Icon className={`h-4 w-4 shrink-0 ${iconColor}`} />
                    <span className="truncate text-sm font-medium">{fileName || t("titleDefault")}</span>
                    {fileName && !isLinkViewer && (
                        <span className={`shrink-0 rounded px-1.5 py-0.5 text-xs font-medium ${getFileBadgeColor(fileName)}`}>
                            {getFileBadgeLabel(fileName, mimeType)}
                        </span>
                    )}
                    {isLinkViewer && (
                        <span className="shrink-0 rounded px-1.5 py-0.5 text-xs font-medium bg-sky-100 text-sky-800 dark:bg-sky-950 dark:text-sky-300">
                            {t("linkBadge")}
                        </span>
                    )}
                </div>

                <div className="flex shrink-0 items-center gap-2">
                    {prTitle && (
                        <Badge variant="secondary" className="hidden sm:flex gap-1 text-xs font-normal">
                            {t("contribution")} ·
                            <Link href={`/pull-requests/${prId}`} className="hover:underline truncate max-w-[160px]">
                                {prTitle}
                            </Link>
                        </Badge>
                    )}
                    <Badge variant="outline" className={`text-xs ${statusInfo.className}`}>
                        {tPR(statusInfo.labelKey)}
                    </Badge>
                </div>
            </div>

            <div className="relative flex-1 min-h-0 overflow-hidden max-sm:pb-36">
                {loading && (
                    <div className="flex h-full items-center justify-center">
                        <Loader2 className="h-8 w-8 animate-spin text-muted-foreground" />
                    </div>
                )}

                {!loading && error && (
                    <div className="flex h-full flex-col items-center justify-center gap-3 text-center p-8">
                        <AlertCircle className="h-10 w-10 text-destructive/50" />
                        <div>
                            <p className="font-medium text-destructive">{t("previewUnavailableTitle")}</p>
                            <p className="text-sm text-muted-foreground mt-1">{error}</p>
                        </div>
                        <Button variant="outline" onClick={() => router.back()}>
                            {t("backToContribution")}
                        </Button>
                    </div>
                )}

                {!loading && !error && presignedUrl && (
                    <>
                        {viewerType === "link" && (
                            <LinkViewerPreview material={{ id: prId, title: fileName, type: "link", metadata: { url: presignedUrl } }} />
                        )}
                        {viewerType === "pdf" && (
                            <PdfPreview key={presignedUrl} url={presignedUrl} />
                        )}
                        {(viewerType === "image" || viewerType === "svg") && (
                            <div className="flex h-full items-center justify-center bg-muted/10 p-4">
                                {/* eslint-disable-next-line @next/next/no-img-element */}
                                <img
                                    src={presignedUrl}
                                    alt={fileName}
                                    className="max-h-full max-w-full rounded-lg object-contain"
                                />
                            </div>
                        )}
                        {viewerType === "video" && (
                            <div className="flex h-full items-center justify-center bg-black">
                                <video src={presignedUrl} controls className="max-h-full max-w-full" />
                            </div>
                        )}
                        {viewerType === "audio" && (
                            <div className="flex h-full items-center justify-center p-8">
                                <audio src={presignedUrl} controls className="w-full max-w-xl" />
                            </div>
                        )}
                        {(viewerType === "markdown" || viewerType === "code" || viewerType === "csv" || viewerType === "notebook") && (
                            <TextPreview key={presignedUrl} url={presignedUrl} type={viewerType} />
                        )}
                        {viewerType === "qcm" && (
                            <QCMViewerPreview directUrl={presignedUrl} />
                        )}
                        {viewerType === "generic" && (
                            <GenericFallback url={presignedUrl} fileName={fileName} mimeType={mimeType} />
                        )}
                    </>
                )}
            </div>
        </div>
    );
}
