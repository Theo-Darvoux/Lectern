"use client";

import { getMaterialFileUrl } from "@/lib/api-client";
import { getViewerType } from "@/lib/file-utils";
import { prefetchViewerChunk } from "@/components/viewers/viewer-chunks";
import { loadMaterialViewer } from "@/components/browse/browse-chunks";

/** The listing fields a material prefetch reads. */
interface PrefetchableMaterial {
  id?: unknown;
  type?: unknown;
  metadata?: unknown;
  current_version_info?: unknown;
}

/**
 * Warm everything opening a material needs, so the click that follows a hover
 * renders without waiting on any sequential step: the MaterialViewer chunk,
 * the viewer chunk for the file's type, and the signed file URL (cached for
 * 12 min in api-client). Best-effort and deduplicated by the underlying
 * caches; drafts, links and file-less materials have nothing to warm.
 */
export function prefetchMaterialView(material: PrefetchableMaterial): void {
  // The viewer shell itself, needed whatever the file type. Same loader the
  // next/dynamic wrapper uses, so the chunk is genuinely pre-warmed.
  void loadMaterialViewer().catch(() => {});

  const id = String(material.id ?? "");
  // Draft ids ("$…") exist only client-side; links load no file.
  if (!id || id.startsWith("$")) return;
  const metadata = material.metadata as Record<string, unknown> | undefined;
  if (material.type === "link" || metadata?.url) return;

  const version = material.current_version_info as Record<string, unknown> | null | undefined;
  const fileKey = version?.file_key ? String(version.file_key) : "";
  if (!fileKey) return;
  const fileName = version?.file_name ? String(version.file_name) : "";
  const mimeType = version?.file_mime_type ? String(version.file_mime_type) : "";

  prefetchViewerChunk(getViewerType(mimeType, fileName));
  void getMaterialFileUrl(id, undefined, fileKey).catch(() => {});
}
