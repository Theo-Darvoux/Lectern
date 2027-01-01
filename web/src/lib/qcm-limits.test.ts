import { describe, it, expect, vi, beforeEach } from "vitest";

// Mocked before any module under test imports it. Both "@/lib/api-client" and
// "./api-client" resolve to the same file, so this covers every importer.
vi.mock("@/lib/api-client", () => ({ apiFetch: vi.fn() }));

import { apiFetch } from "@/lib/api-client";
import { validateQCMFile } from "./qcm-utils";
import type { QcmLimits } from "./qcm-limits";
import type { QCMFile } from "./qcm-types";

/** The divergence scenario: server configured with 7/3/10/1000. */
const SERVER_DTO: QcmLimits = {
  max_questions_per_qcm: 7,
  max_answers_per_question: 3,
  max_images_per_qcm: 10,
  max_image_chars: 1000,
};

/** Must match the API defaults (QCM_MAX_QUESTIONS=100, QCM_MAX_ANSWERS_PER_QUESTION=10,
 * QCM_MAX_IMAGES=30, QCM_MAX_IMAGE_CHARS=500000). */
const API_DEFAULTS: QcmLimits = {
  max_questions_per_qcm: 100,
  max_answers_per_question: 10,
  max_images_per_qcm: 30,
  max_image_chars: 500_000,
};

function qcmWithImages(count: number, payloadChars = 64): QCMFile {
  const images: Record<string, string> = {};
  for (let i = 0; i < count; i++) {
    // Each data URL is 22 + payloadChars chars long.
    images[`img_${i}`] = "data:image/png;base64," + "A".repeat(payloadChars);
  }
  return {
    version: 1,
    chapters: [
      {
        id: "ch1",
        title: "C",
        questions: [
          {
            id: "q1",
            text: "Q?",
            answers: [{ id: "a1", text: "A", correct: true }],
          },
        ],
      },
    ],
    images,
  };
}

function qcmWithQuestions(count: number, answersPerQuestion = 1): QCMFile {
  const qcm = qcmWithImages(0);
  qcm.chapters[0].questions = Array.from({ length: count }, (_, i) => ({
    id: `q${i}`,
    text: "Q?",
    answers: Array.from({ length: answersPerQuestion }, (_, j) => ({
      id: `a${j}`,
      text: "A",
      correct: j === 0,
    })),
  }));
  return qcm;
}

beforeEach(() => {
  // Fresh module registry per test: qcm-limits caches the fetched DTO module-level.
  vi.resetModules();
  vi.mocked(apiFetch).mockReset();
});

describe("fetchQcmLimits", () => {
  it("returns the server DTO with every enforced limit", async () => {
    vi.mocked(apiFetch).mockResolvedValue(SERVER_DTO);
    const { fetchQcmLimits } = await import("./qcm-limits");
    await expect(fetchQcmLimits()).resolves.toEqual(SERVER_DTO);
    expect(vi.mocked(apiFetch)).toHaveBeenCalledWith("/qcm/limits", { skipAuth: true });
  });

  it("falls back to the API defaults when the fetch is impossible", async () => {
    vi.mocked(apiFetch).mockRejectedValue(new Error("network down"));
    const { fetchQcmLimits } = await import("./qcm-limits");
    await expect(fetchQcmLimits()).resolves.toEqual(API_DEFAULTS);
  });
});

describe("validateQCMFile with the server DTO", () => {
  it("refuses 11 images when the server DTO says 10", () => {
    expect(validateQCMFile(qcmWithImages(11), SERVER_DTO)).toBe(false);
  });

  it("accepts exactly 10 images when the server DTO says 10", () => {
    expect(validateQCMFile(qcmWithImages(10), SERVER_DTO)).toBe(true);
  });

  it("accepts 11 images when the server DTO allows 30", () => {
    expect(
      validateQCMFile(qcmWithImages(11), { ...SERVER_DTO, max_images_per_qcm: 30 }),
    ).toBe(true);
  });

  it("refuses an image over the server char limit", () => {
    expect(validateQCMFile(qcmWithImages(1, 2000), SERVER_DTO)).toBe(false);
    expect(validateQCMFile(qcmWithImages(1, 900), SERVER_DTO)).toBe(true);
  });

  it("refuses more answers or questions than the server allows", () => {
    expect(validateQCMFile(qcmWithQuestions(1, 4), SERVER_DTO)).toBe(false);
    expect(validateQCMFile(qcmWithQuestions(1, 3), SERVER_DTO)).toBe(true);
    expect(validateQCMFile(qcmWithQuestions(8), SERVER_DTO)).toBe(false);
    expect(validateQCMFile(qcmWithQuestions(7), SERVER_DTO)).toBe(true);
  });

  it("uses the API-default fallbacks when no limits are passed", () => {
    expect(validateQCMFile(qcmWithImages(31))).toBe(false);
    expect(validateQCMFile(qcmWithImages(30))).toBe(true);
  });
});

describe("fetchStagedQcm validates against the loaded limits", () => {
  function mockApiRoutes(routes: Record<string, unknown>) {
    vi.mocked(apiFetch).mockImplementation((async (path: string) => {
      if (path === "/qcm/limits") return routes["/qcm/limits"];
      if (path.startsWith("/qcm/staged")) return routes["/qcm/staged"];
      throw new Error(`unexpected path ${path}`);
    }) as unknown as typeof apiFetch);
  }

  it("rejects a staged QCM with 11 images when the server DTO says 10", async () => {
    mockApiRoutes({ "/qcm/limits": SERVER_DTO, "/qcm/staged": qcmWithImages(11) });
    const { fetchStagedQcm } = await import("./qcm-draft");
    await expect(fetchStagedQcm("cas/abc")).rejects.toThrow("Invalid QCM file format");
  });

  it("accepts the same QCM when the server DTO allows 30 images", async () => {
    mockApiRoutes({
      "/qcm/limits": { ...SERVER_DTO, max_images_per_qcm: 30 },
      "/qcm/staged": qcmWithImages(11),
    });
    const { fetchStagedQcm } = await import("./qcm-draft");
    await expect(fetchStagedQcm("cas/abc")).resolves.toMatchObject({ version: 1 });
  });
});
