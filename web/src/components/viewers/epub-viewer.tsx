"use client";

import { useCallback, useEffect, useRef, useState } from "react";
import ePub, { type Location, type Rendition } from "epubjs";
import { ChevronLeft, ChevronRight } from "lucide-react";
import { useTranslations } from "next-intl";
import { Button } from "@/components/ui/button";
import { useMaterialFile } from "@/hooks/use-material-file";
import { ViewerShell } from "./viewer-shell";

interface EpubViewerProps {
    fileKey: string;
    materialId: string;
}

export function EpubViewer({ materialId, fileKey }: EpubViewerProps) {
    const t = useTranslations("Viewers.epub");
    const [viewer, setViewer] = useState<HTMLDivElement | null>(null);
    const renditionRef = useRef<Rendition | null>(null);
    const [position, setPosition] = useState({ atStart: true, atEnd: true });
    const [renderFailed, setRenderFailed] = useState(false);

    const { arrayBuffer, loading, error, reload } = useMaterialFile({
        materialId,
        fileKey,
        mode: "arrayBuffer",
    });

    useEffect(() => {
        if (!arrayBuffer || !viewer) return;
        let active = true;
        const fail = (err: unknown) => {
            if (!active) return;
            console.error("EPUB render failed:", err);
            setRenderFailed(true);
        };

        const book = ePub();
        // A damaged file is only reported by this event: display() then never settles.
        book.on("openFailed", fail);
        // Scripts of the book stay blocked: epub.js sandboxes its frames by default.
        const rendition = book.renderTo(viewer, {
            width: "100%",
            height: "100%",
            flow: "scrolled-doc",
        });
        renditionRef.current = rendition;
        rendition.on("relocated", ({ start }: Location) => {
            if (!active) return;
            setPosition({
                atStart: start.index === book.spine.first().index,
                atEnd: start.index === book.spine.last().index,
            });
        });
        book.open(arrayBuffer).catch(fail);
        rendition.display().catch(fail);

        return () => {
            active = false;
            renditionRef.current = null;
            book.destroy();
        };
    }, [arrayBuffer, viewer]);

    const retry = useCallback(() => {
        setRenderFailed(false);
        reload();
    }, [reload]);

    return (
        <ViewerShell
            loading={loading}
            error={error || (renderFailed ? t("renderFailed") : null)}
            onRetry={retry}
            downloadMaterialId={materialId}
            toolbarCenter={
                <>
                    <Button
                        variant="ghost"
                        size="icon"
                        className="h-8 w-8"
                        title={t("previousChapter")}
                        aria-label={t("previousChapter")}
                        disabled={position.atStart}
                        onClick={() => void renditionRef.current?.prev()}
                    >
                        <ChevronLeft className="h-4 w-4" />
                    </Button>
                    <Button
                        variant="ghost"
                        size="icon"
                        className="h-8 w-8"
                        title={t("nextChapter")}
                        aria-label={t("nextChapter")}
                        disabled={position.atEnd}
                        onClick={() => void renditionRef.current?.next()}
                    >
                        <ChevronRight className="h-4 w-4" />
                    </Button>
                </>
            }
        >
            {/* Books style their text for a light page. */}
            <div ref={setViewer} className="mx-auto h-full w-full max-w-3xl bg-white" />
        </ViewerShell>
    );
}
