"use client";

import Link from "next/link";
import { useCallback } from "react";
import { Eye, ThumbsUp, FolderOpen } from "lucide-react";
import { cn } from "@/lib/utils";
import {
  formatFileSize,
  getFileBadgeLabel,
  getFileBadgeColor,
} from "@/lib/file-utils";
import { getMaterialBrowsePath } from "./file-type-display";
import { MaterialPreview } from "./material-preview";
import type { MaterialDetail } from "./types";
import { useExternalLinkStore } from "@/lib/external-link-store";
import { isExternalUrl } from "@/lib/url-utils";
import { useRouter } from "next/navigation";
import { useTranslations } from "next-intl";
import { useHoverPrefetch } from "@/hooks/use-hover-prefetch";
import { prefetchMaterialView } from "@/components/browse/material-prefetch";

interface MaterialCardProps {
  material: MaterialDetail;
  className?: string;
}

export function MaterialCard({ material, className }: MaterialCardProps) {
  const t = useTranslations("Home");
  const tTypes = useTranslations("MaterialTypes");
  const router = useRouter();
  const openLink = useExternalLinkStore((s) => s.openLink);
  const targetUrl = String((material.metadata as Record<string, unknown> | undefined)?.url ?? "").trim();
  const isLink = material.type === "link" || !!targetUrl;
  const isInternal = isLink && !isExternalUrl(targetUrl);

  const versionInfo = material.current_version_info;
  const fileName = versionInfo?.file_name ?? null;
  const mimeType = versionInfo?.file_mime_type ?? null;
  const fileSize = versionInfo?.file_size ?? null;

  let badgeColor = getFileBadgeColor(fileName ?? "", mimeType ?? undefined);
  let badgeLabel = getFileBadgeLabel(fileName ?? "", mimeType ?? undefined);
  if (isLink) {
    badgeLabel = isInternal
      ? tTypes("internal_link")
      : tTypes("link");
    badgeColor = isInternal
      ? "bg-indigo-100 text-indigo-800 dark:bg-indigo-950/60 dark:text-indigo-300"
      : "bg-sky-100 text-sky-800 dark:bg-sky-950/60 dark:text-sky-300";
  }
  const browsePath = getMaterialBrowsePath(material);

  // Hovering warms the browse data, the viewer chunks and the signed file URL
  // so the click opens the material without a skeleton cascade. External links
  // open a dialog instead of navigating: nothing to prefetch.
  const prefetchPath =
    isLink && !isInternal ? null : browsePath.replace(/^\/browse\/?/, "").replace(/\/$/, "");
  const prefetchView = useCallback(() => prefetchMaterialView(material), [material]);
  const { onPointerEnter, onPointerLeave } = useHoverPrefetch(prefetchPath, prefetchView);

  const handleClick = (e: React.MouseEvent) => {
    if (isLink && targetUrl) {
      e.preventDefault();
      openLink(targetUrl, (path) => router.push(path));
    }
  };

  return (
    <Link
      href={browsePath}
      onClick={handleClick}
      onPointerEnter={onPointerEnter}
      onPointerLeave={onPointerLeave}
      className={cn(
        "block w-full group focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-ring focus-visible:ring-offset-2 rounded-xl",
        className,
      )}
    >
      <div className="flex h-full flex-col overflow-hidden rounded-xl border bg-card shadow-sm transition-[border-color,box-shadow] duration-200 group-hover:border-primary/20 group-hover:shadow-md">
        {/* Preview area — 4:3 aspect ratio */}
        <div className="aspect-4/3 relative overflow-hidden shrink-0">
          <MaterialPreview material={material} lazy />

          {/* File-type badge overlay — Premium Glassmorphism style */}
          <span
            className={cn(
              "absolute top-2 right-2 rounded px-1.5 py-0.5 text-[10px] font-bold leading-none shadow-xs backdrop-blur-md ring-1 ring-white/20",
              badgeColor,
            )}
          >
            {badgeLabel}
          </span>
        </div>

        {/* Card body */}
        <div className="p-2.5 sm:p-3 flex flex-col gap-1 sm:gap-1.5 flex-1 min-w-0">
          {/* Title */}
          <p className="font-medium text-[13px] sm:text-sm leading-snug line-clamp-2 text-foreground">
            {material.title}
          </p>

          {/* Filename — hidden on mobile to keep cards compact */}
          {fileName && (
            <p
              className="hidden sm:block text-[11px] text-muted-foreground truncate"
              title={fileName}
            >
              {fileName}
            </p>
          )}

          {/* File size — hidden on mobile to keep cards compact */}
          {fileSize !== null && (
            <p className="hidden sm:block text-[11px] text-muted-foreground/80">
              {formatFileSize(fileSize)}
            </p>
          )}

          {/* Directory path */}
          {material.directory_path && (
            <p
              className="text-[11px] text-muted-foreground/70 truncate flex items-center gap-1"
              title={material.directory_path}
            >
              <FolderOpen className="h-3 w-3 shrink-0" />
              {material.directory_path}
            </p>
          )}

          {/* Stats row — pushed to the bottom */}
          <div className="flex items-center gap-3 text-[11px] text-muted-foreground pt-1 mt-auto">
            <span className="flex items-center gap-1" title={t("totalViews")}>
              <Eye className="h-3 w-3" />
              {material.total_views.toLocaleString()}
            </span>
            <span
              className={cn(
                "flex items-center gap-1",
                material.is_liked && "text-primary",
              )}
              title={t("likes")}
            >
              <ThumbsUp
                className={cn(
                  "h-3 w-3",
                  material.is_liked && "fill-primary text-primary",
                )}
              />
              {material.like_count.toLocaleString()}
            </span>
          </div>
        </div>
      </div>
    </Link>
  );
}
