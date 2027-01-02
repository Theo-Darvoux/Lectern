// Chunk loaders for the two browse branches, shared between the next/dynamic
// wrappers in browse-page-content.tsx and the hover/mount prefetches. Both
// sides must call the exact same loader function: a bare import() elsewhere
// does not pre-warm the chunk next/dynamic ends up loading.

export const loadMaterialViewer = () =>
  import("@/components/browse/material-viewer").then((mod) => mod.MaterialViewer);

export const loadDirectoryListing = () =>
  import("@/components/browse/directory-listing").then((mod) => mod.DirectoryListing);
