import { describe, expect, it } from "vitest";
import { buildQcmPrintBody } from "./qcm-print";
import type { QCMFile } from "./qcm-types";

describe("buildQcmPrintBody", () => {
  it("renders formulas without any remote resource and keeps text inert", () => {
    const html = buildQcmPrintBody(
      {
        chapters: [
          {
            title: "<img src=x onerror=alert(1)>",
            questions: [
              {
                text: "Value of $x^2$ and \\(y\\)?",
                answers: [
                  { text: "$$\\frac{1}{2}$$", correct: true },
                  { text: "$\\badcommand$", correct: false },
                ],
              },
            ],
          },
        ],
      } as unknown as QCMFile,
      "Quiz",
    );
    const sheet = document.createElement("div");
    sheet.innerHTML = html;

    expect(sheet.querySelectorAll(".katex").length).toBeGreaterThanOrEqual(3);
    expect(sheet.querySelector(".katex-display")).not.toBeNull();
    expect(sheet.querySelector("img, script, link")).toBeNull();
    expect(html).not.toMatch(/https?:\/\/(?!www\.w3\.org)/);
  });
});
