"use client";

import { useState, useCallback } from "react";
import { apiRequest, fetchMaterialBlob, fetchMaterialFile, getMaterialTextContentPath } from "@/lib/api-client";
import { escHtml, isPrintable, printInIframe } from "@/lib/print-utils";
import { getViewerPrint } from "@/lib/viewer-print-registry";
import { getMarkdownPdfTitle, MARKDOWN_PDF_CSS } from "@/lib/markdown-print";
import { toast } from "sonner";
import type { QCMFile } from "@/lib/qcm-types";
import { useTranslations } from "next-intl";

interface UsePrintOptions {
  viewerType: string;
  materialId: string;
  fileKey?: string;
  fileName: string;
  mimeType: string;
}

export function usePrint({ viewerType, materialId, fileKey, fileName }: UsePrintOptions) {
  const [isPrinting, setIsPrinting] = useState(false);
  const t = useTranslations("Feedback");
  const canPrint = isPrintable(viewerType);

  const print = useCallback(async (intent: "print" | "pdf" = "print") => {
    if (!canPrint) return;
    setIsPrinting(true);

    try {
      switch (viewerType) {
        case "pdf": {
          const blob = await fetchMaterialBlob(materialId, fileKey);
          const blobUrl = URL.createObjectURL(blob);
          const win = window.open(blobUrl, "_blank");
          if (!win) {
            toast.error(t("popupBlocked"));
            URL.revokeObjectURL(blobUrl);
            return;
          }
          win.addEventListener("load", () => {
            setTimeout(() => {
              win.print();
              URL.revokeObjectURL(blobUrl);
            }, 500);
          });
          break;
        }

        case "image": {
          const blob = await fetchMaterialBlob(materialId, fileKey);
          const blobUrl = URL.createObjectURL(blob);
          const html = `
            <div style="display:flex;align-items:center;justify-content:center;min-height:100vh;">
              <img src="${blobUrl}" alt="${escHtml(fileName)}" style="max-width:100%;max-height:100vh;object-fit:contain;" />
            </div>
          `;
          printInIframe(html, { title: fileName });
          setTimeout(() => URL.revokeObjectURL(blobUrl), 10_000);
          break;
        }

        case "svg": {
          const response = await apiRequest(getMaterialTextContentPath(materialId, fileKey));
          const text = await response.text();
          const blob = new Blob([text], { type: "image/svg+xml" });
          const blobUrl = URL.createObjectURL(blob);
          const html = `
            <div style="display:flex;align-items:center;justify-content:center;min-height:100vh;">
              <img src="${blobUrl}" alt="${escHtml(fileName)}" style="max-width:100%;max-height:100vh;object-fit:contain;" />
            </div>
          `;
          printInIframe(html, { title: fileName });
          setTimeout(() => URL.revokeObjectURL(blobUrl), 10_000);
          break;
        }

        case "code":
        case "html": {
          const response = await apiRequest(getMaterialTextContentPath(materialId, fileKey));
          const text = await response.text();
          // Escape HTML in the source code
          const escaped = text
            .replace(/&/g, "&amp;")
            .replace(/</g, "&lt;")
            .replace(/>/g, "&gt;");
          const html = `<pre><code>${escaped}</code></pre>`;
          const css = `
            pre { font-size: 11px; line-height: 1.5; }
            code { font-family: "SF Mono", "Fira Code", "Consolas", monospace; }
          `;
          printInIframe(html, { title: fileName, css });
          break;
        }

        case "markdown": {
          const entry = getViewerPrint(materialId);
          const renderedHtml = await entry?.getContent?.();
          if (renderedHtml) {
            printInIframe(renderedHtml, {
              title: getMarkdownPdfTitle(fileName),
              css: MARKDOWN_PDF_CSS,
              copyStyles: true,
            });
          } else {
            toast.info(t("openMarkdownFirst"));
            return;
          }
          break;
        }

        case "office": {
          const entry = getViewerPrint(materialId);
          if (entry?.print) {
            await entry.print();
          } else {
            toast.info(t("documentLoading"));
            return;
          }
          break;
        }

        case "qcm": {
          const response = await fetchMaterialFile(materialId, undefined, fileKey);
          const json = (await response.json()) as QCMFile;
          const { buildQcmPrintBody, QCM_PRINT_CSS } = await import("@/lib/qcm-print");
          printInIframe(buildQcmPrintBody(json, fileName), {
            title: fileName || "QCM",
            css: QCM_PRINT_CSS,
            copyStyles: true,
          });
          break;
        }

        default:
          toast.info(t("printUnsupported"));
          return;
      }

      toast.success(t(intent === "pdf" ? "printSaveAsPdf" : "printOpened"));
    } catch (error) {
      console.error("Print failed:", error);
      toast.error(t("printFailed"));
    } finally {
      setIsPrinting(false);
    }
  }, [viewerType, materialId, fileKey, fileName, canPrint, t]);

  const downloadPdf = useCallback(() => print("pdf"), [print]);

  return { print, downloadPdf, isPrinting, canPrint };
}
