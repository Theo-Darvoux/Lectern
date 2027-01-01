import { apiFetch } from "./api-client";
import { processQcmImageFile } from "./qcm-image-utils";
import { QCM_IMAGE_MAX_CHARS } from "./qcm-types";
import type { QCMFile } from "./qcm-types";

interface MoodleImport {
  qcm: QCMFile;
  /** Questions and images of the file that the QCM could not take. */
  skippedQuestions: number;
  skippedImages: number;
}

function dataUrlToFile(dataUrl: string): File {
  const [header, data] = dataUrl.split(",", 2);
  const bytes = Uint8Array.from(atob(data), (char) => char.charCodeAt(0));
  return new File([bytes], "image", { type: header.slice("data:".length).split(";")[0] });
}

/**
 * Convert a Moodle XML file into a QCM. The images come back from the API as they are in
 * the file, so they are re-encoded here like any image the user adds.
 *
 * `maxImageChars` is the server's per-image data-URL limit (from GET /api/qcm/limits);
 * it defaults to the documented fallback matching the API default.
 */
export async function importMoodleQcm(
  file: File,
  maxImageChars: number = QCM_IMAGE_MAX_CHARS,
): Promise<MoodleImport> {
  const body = new FormData();
  body.append("file", file);
  const {
    skipped_questions: skippedQuestions,
    skipped_images: unreadableImages,
    images: rawImages,
    ...qcm
  } = await apiFetch<QCMFile & { skipped_questions: number; skipped_images: number }>(
    "/qcm/parse-moodle",
    { method: "POST", body },
  );

  let skippedImages = unreadableImages;
  const images: Record<string, string> = {};
  for (const [id, dataUrl] of Object.entries(rawImages ?? {})) {
    try {
      images[id] = await processQcmImageFile(dataUrlToFile(dataUrl), maxImageChars);
    } catch {
      skippedImages += 1;
    }
  }
  return { qcm: { ...qcm, images }, skippedQuestions, skippedImages };
}
