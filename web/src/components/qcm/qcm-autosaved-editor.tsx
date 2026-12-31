"use client";

import { useCallback, useEffect, useRef, useState } from "react";
import { History, Loader2 } from "lucide-react";
import { useLocale, useTranslations } from "next-intl";
import { useConfirmDialog } from "@/components/confirm-dialog";
import { QCMEditor, type QCMEditorProps } from "@/components/qcm/qcm-editor";
import { Button } from "@/components/ui/button";
import {
  deleteQcmAutosave,
  readQcmAutosave,
  writeQcmAutosave,
  type QcmAutosave,
} from "@/lib/qcm-autosave";
import { pruneQcmImages } from "@/lib/qcm-image-utils";
import type { QCMFile, QCMMeta } from "@/lib/qcm-types";
import { useAuthStore } from "@/lib/stores";

const SAVE_DELAY_MS = 1000;

/** Resolves to true once the QCM is stored elsewhere, which ends the local copy. */
type SaveHandler = (qcm: QCMFile, meta: QCMMeta, baseVersion?: number) => Promise<boolean>;

interface QCMAutosavedEditorProps
  extends Omit<QCMEditorProps, "onSubmit" | "onSaveDraft" | "onChange"> {
  /** What is being edited, unique for one account. */
  slot: string;
  /** `version_lock` of the version given as `initialData`. */
  baseVersion?: number;
  onSubmit: SaveHandler;
  onSaveDraft: SaveHandler;
}

/** QCM editor that keeps unsaved edits in the browser and brings them back. */
export function QCMAutosavedEditor(props: QCMAutosavedEditorProps) {
  const userId = useAuthStore((state) => state.user?.id);
  const autosaveKey = `${userId}|${props.slot}`;
  return <AutosavedEditor key={autosaveKey} autosaveKey={autosaveKey} {...props} />;
}

function AutosavedEditor({
  autosaveKey,
  baseVersion,
  initialData,
  initialMeta,
  onSubmit,
  onSaveDraft,
  ...editorProps
}: QCMAutosavedEditorProps & { autosaveKey: string }) {
  const t = useTranslations("QCM.autosave");
  const locale = useLocale();
  const confirm = useConfirmDialog((state) => state.show);

  /** undefined while it is being read. */
  const [restored, setRestored] = useState<QcmAutosave | null | undefined>(undefined);
  const unsaved = useRef<QcmAutosave | null>(null);
  const timer = useRef<ReturnType<typeof setTimeout> | null>(null);

  const flush = useCallback(async () => {
    if (timer.current !== null) clearTimeout(timer.current);
    timer.current = null;
    const edits = unsaved.current;
    if (edits && (await writeQcmAutosave(edits)) && unsaved.current === edits) {
      unsaved.current = null;
    }
  }, []);

  useEffect(() => {
    let cancelled = false;
    void readQcmAutosave(autosaveKey).then((edits) => {
      if (!cancelled) setRestored(edits);
    });
    return () => {
      cancelled = true;
    };
  }, [autosaveKey]);

  useEffect(() => {
    const onHidden = () => {
      if (document.visibilityState === "hidden") void flush();
    };
    const onBeforeUnload = (event: BeforeUnloadEvent) => {
      if (!unsaved.current) return;
      void flush();
      event.preventDefault();
    };
    document.addEventListener("visibilitychange", onHidden);
    window.addEventListener("beforeunload", onBeforeUnload);
    return () => {
      document.removeEventListener("visibilitychange", onHidden);
      window.removeEventListener("beforeunload", onBeforeUnload);
      void flush();
    };
  }, [flush]);

  const base = restored ? restored.baseVersion : baseVersion;

  const handleChange = useCallback(
    (qcm: QCMFile, meta: QCMMeta) => {
      unsaved.current = {
        key: autosaveKey,
        savedAt: Date.now(),
        qcm: pruneQcmImages(qcm),
        meta,
        baseVersion: base,
      };
      timer.current ??= setTimeout(() => void flush(), SAVE_DELAY_MS);
    },
    [autosaveKey, base, flush],
  );

  const forget = () => {
    if (timer.current !== null) clearTimeout(timer.current);
    timer.current = null;
    unsaved.current = null;
    return deleteQcmAutosave(autosaveKey);
  };

  if (restored === undefined) {
    return (
      <div className="flex justify-center p-12">
        <Loader2 className="animate-spin h-6 w-6 text-muted-foreground" />
      </div>
    );
  }

  return (
    <>
      {restored && (
        <div
          role="status"
          className="mb-6 flex flex-wrap items-center gap-3 rounded-xl border bg-muted/40 p-4 text-sm"
        >
          <History className="h-4 w-4 shrink-0 text-muted-foreground" />
          <div className="min-w-0 flex-1">
            <p>{t("restored", { date: new Date(restored.savedAt).toLocaleString(locale) })}</p>
            {restored.baseVersion !== baseVersion && (
              <p className="text-destructive">{t("outdated")}</p>
            )}
          </div>
          <Button
            type="button"
            size="sm"
            variant="outline"
            onClick={() =>
              confirm(t("discardTitle"), t("discardDescription"), () => {
                void forget();
                setRestored(null);
              })
            }
          >
            {t("discard")}
          </Button>
        </div>
      )}
      <QCMEditor
        // Discarding the restored edits starts again from the saved version.
        key={restored ? "restored" : "saved"}
        {...editorProps}
        initialData={restored?.qcm ?? initialData}
        initialMeta={restored?.meta ?? initialMeta}
        onChange={handleChange}
        onSubmit={async (qcm, meta) => {
          if (await onSubmit(qcm, meta, base)) await forget();
        }}
        onSaveDraft={async (qcm, meta) => {
          if (await onSaveDraft(qcm, meta, base)) await forget();
        }}
      />
    </>
  );
}
