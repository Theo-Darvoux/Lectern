// Each viewer is its own chunk, so large libraries (pdf.js, mermaid,
// highlight.js…) load only for the file type being opened. This module is the
// single source of truth for those chunk loaders: material-viewer.tsx wraps
// them in next/dynamic, and hover prefetches call them directly — the webpack
// module cache deduplicates both paths.

export const viewerChunkLoaders = {
  pdf: () => import("@/components/viewers/pdf-viewer"),
  markdown: () => import("@/components/viewers/markdown-viewer"),
  image: () => import("@/components/viewers/image-viewer"),
  svg: () => import("@/components/viewers/svg-viewer"),
  video: () => import("@/components/viewers/video-player"),
  audio: () => import("@/components/viewers/audio-player"),
  code: () => import("@/components/viewers/code-viewer"),
  html: () => import("@/components/viewers/html-viewer"),
  notebook: () => import("@/components/viewers/notebook-viewer"),
  csv: () => import("@/components/viewers/csv-viewer"),
  office: () => import("@/components/viewers/office-viewer"),
  epub: () => import("@/components/viewers/epub-viewer"),
  djvu: () => import("@/components/viewers/djvu-viewer"),
  generic: () => import("@/components/viewers/generic-viewer"),
  qcm: () => import("@/components/viewers/qcm-viewer"),
  link: () => import("@/components/viewers/link-viewer"),
} as const;

export type ViewerChunkType = keyof typeof viewerChunkLoaders;

/**
 * Warm a viewer's chunk so opening a material of that type never waits on the
 * download. Best-effort: a failed prefetch leaves the dynamic import to retry
 * when the viewer actually renders.
 */
export function prefetchViewerChunk(viewerType: string): void {
  const load = viewerChunkLoaders[viewerType as ViewerChunkType];
  if (load) void load().catch(() => {});
}
