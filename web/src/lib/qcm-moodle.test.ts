import { beforeEach, expect, it, vi } from "vitest";
import { apiFetch } from "./api-client";
import { processQcmImageFile } from "./qcm-image-utils";
import { importMoodleQcm } from "./qcm-moodle";

vi.mock("./api-client", () => ({ apiFetch: vi.fn() }));
vi.mock("./qcm-image-utils", () => ({ processQcmImageFile: vi.fn() }));

beforeEach(() => vi.clearAllMocks());

it("routes each image through processQcmImageFile and aggregates the skipped counters", async () => {
  vi.mocked(apiFetch).mockResolvedValue({
    version: 1,
    chapters: [],
    skipped_questions: 2,
    skipped_images: 1,
    images: { good: "data:image/png;base64,AAAA", bad: "data:image/gif;base64,BBBB" },
  });
  // The mock stands in for the re-encoding itself: this test checks the
  // orchestration around it (one call per image, failures counted as skipped),
  // not the re-encoding.
  vi.mocked(processQcmImageFile).mockImplementation(async (file) => {
    if (file.type === "image/gif") throw new Error("decode");
    return "data:image/png;base64,NEW";
  });

  const file = new File(["<quiz/>"], "q.xml");
  expect(await importMoodleQcm(file)).toEqual({
    qcm: { version: 1, chapters: [], images: { good: "data:image/png;base64,NEW" } },
    skippedQuestions: 2,
    skippedImages: 2,
  });

  expect(apiFetch).toHaveBeenCalledTimes(1);
  const [url, init] = vi.mocked(apiFetch).mock.calls[0];
  expect(url).toBe("/qcm/parse-moodle");
  expect(init?.method).toBe("POST");
  expect((init?.body as FormData).get("file")).toBe(file);

  expect(processQcmImageFile).toHaveBeenCalledTimes(2);
  const processedTypes = vi.mocked(processQcmImageFile).mock.calls.map(([image]) => image.type);
  expect(processedTypes.sort()).toEqual(["image/gif", "image/png"]);
});
