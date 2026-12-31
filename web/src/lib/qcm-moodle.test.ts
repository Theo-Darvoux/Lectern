import { beforeEach, expect, it, vi } from "vitest";
import { apiFetch } from "./api-client";
import { processQcmImageFile } from "./qcm-image-utils";
import { importMoodleQcm } from "./qcm-moodle";

vi.mock("./api-client", () => ({ apiFetch: vi.fn() }));
vi.mock("./qcm-image-utils", () => ({ processQcmImageFile: vi.fn() }));

beforeEach(() => vi.clearAllMocks());

it("re-encodes the images and keeps the counters out of the QCM", async () => {
  vi.mocked(apiFetch).mockResolvedValue({
    version: 1,
    chapters: [],
    skipped_questions: 2,
    skipped_images: 1,
    images: { good: "data:image/png;base64,AAAA", bad: "data:image/gif;base64,BBBB" },
  });
  vi.mocked(processQcmImageFile).mockImplementation(async (file) => {
    if (file.type === "image/gif") throw new Error("decode");
    return "data:image/png;base64,NEW";
  });

  expect(await importMoodleQcm(new File(["<quiz/>"], "q.xml"))).toEqual({
    qcm: { version: 1, chapters: [], images: { good: "data:image/png;base64,NEW" } },
    skippedQuestions: 2,
    skippedImages: 2,
  });
});
