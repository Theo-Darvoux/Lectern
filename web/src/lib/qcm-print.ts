import "katex/dist/katex.min.css";
import renderMathInElement from "katex/contrib/auto-render";
import { escHtml } from "@/lib/print-utils";
import type { QCMFile } from "@/lib/qcm-types";
import { answerLetter } from "@/lib/qcm-utils";

const MATH_DELIMITERS = [
  { left: "$$", right: "$$", display: true },
  { left: "$", right: "$", display: false },
  { left: "\\(", right: "\\)", display: false },
  { left: "\\[", right: "\\]", display: true },
];

export const QCM_PRINT_CSS = `
  body{font-family:Georgia,'Times New Roman',serif;font-size:11pt;line-height:1.6;color:#111;max-width:720px;margin:0 auto;padding:24px}
  h1{font-size:18pt;font-weight:700;text-align:center;margin:0 0 4px}
  .meta{text-align:center;color:#666;font-size:10pt;margin:0 0 28px}
  h2.chapter-title{font-size:13pt;font-weight:700;border-bottom:1px solid #bbb;padding-bottom:4px;margin:28px 0 12px}
  .question{margin-bottom:22px;page-break-inside:avoid}
  .question-text{margin:0 0 7px;font-weight:500}
  .q-num{font-weight:700}
  .answers{list-style:none;margin:0;padding-left:18px}
  .answer{margin:3px 0}
  .answer-letter{font-weight:600;display:inline-block;width:20px}
  .answer-key-section{margin-top:48px;border-top:2px solid #333;padding-top:18px}
  .answer-key-section h2{font-size:14pt;font-weight:700;margin:0 0 14px}
  .answer-key-list{list-style:none;margin:0;padding:0;display:grid;grid-template-columns:repeat(auto-fill,minmax(120px,1fr));gap:5px 20px}
  .answer-key-list li{font-size:10pt}
  .explanation{font-size:9.5pt;color:#444;margin:2px 0 0 16px}
  @media print{.answer-key-section{page-break-before:always}}
`;

function buildSheet(qcm: QCMFile, title: string): string {
  let questionsHtml = "";
  let answerKeyHtml = "";
  let globalQ = 0;

  for (const chapter of qcm.chapters) {
    if (chapter.title) {
      questionsHtml += `<h2 class="chapter-title">${escHtml(chapter.title)}</h2>`;
    }
    for (const question of chapter.questions) {
      globalQ++;
      const correctLetters = question.answers
        .map((a, i) => (a.correct ? answerLetter(i) : null))
        .filter(Boolean)
        .join(", ");

      const explanationHtml = question.explanation
        ? `<p class="explanation"><em>Explication&nbsp;:</em> ${escHtml(question.explanation)}</p>`
        : "";

      questionsHtml += `
        <div class="question">
          <p class="question-text"><span class="q-num">Q${globalQ}.</span>&nbsp;${escHtml(question.text)}</p>
          <ul class="answers">
            ${question.answers
              .map(
                (a, i) =>
                  `<li class="answer"><span class="answer-letter">${answerLetter(i)})</span>&nbsp;${escHtml(a.text)}</li>`,
              )
              .join("")}
          </ul>
        </div>`;

      answerKeyHtml += `<li><span class="q-num">Q${globalQ}</span>: <strong>${escHtml(correctLetters)}</strong>${explanationHtml}</li>`;
    }
  }

  const totalQ = globalQ;

  return `
  <h1>${escHtml(title || "QCM")}</h1>
  <p class="meta">${totalQ} question${totalQ > 1 ? "s" : ""}</p>
  ${questionsHtml}
  <div class="answer-key-section">
    <h2>Corrigé</h2>
    <ul class="answer-key-list">${answerKeyHtml}</ul>
  </div>
  `;
}

/** The questions and the answer key as HTML, with the formulas already rendered. */
export function buildQcmPrintBody(qcm: QCMFile, title: string): string {
  const sheet = document.createElement("div");
  sheet.innerHTML = buildSheet(qcm, title);
  renderMathInElement(sheet, { delimiters: MATH_DELIMITERS, throwOnError: false });
  return sheet.innerHTML;
}
