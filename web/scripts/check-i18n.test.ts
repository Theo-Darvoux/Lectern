import { describe, expect, it } from "vitest";

import {
  extractPlaceholders,
  findDuplicateKeys,
  findKeyDifferences,
  findPlaceholderMismatches,
  getFlatKeys,
  hasBlockingIssues,
} from "./check-i18n-utils";

describe("findDuplicateKeys", () => {
  it("détecte un vrai doublon dans le même objet, avec sa ligne", () => {
    const content = `{
  "a": {
    "title": "One",
    "title": "Two"
  }
}`;
    expect(findDuplicateKeys(content)).toEqual([{ key: "title", line: 4 }]);
  });

  it("détecte les clés équivalentes par échappement Unicode", () => {
    const content = '{"a": 1, "\\u0061": 2}';
    expect(JSON.parse(content)).toEqual({ a: 2 });
    expect(findDuplicateKeys(content)).toEqual([{ key: "a", line: 1 }]);
  });

  it("ne signale PAS un faux positif parent/enfant (cas « content » du repo)", () => {
    // Reproduit la structure réelle de messages/en.json : une clé « content »
    // qui est un objet, contenant elle-même une clé « content » texte.
    const content = `{
  "admin": {
    "content": {
      "title": "Lifecycle & Status",
      "selected": "{count} selected",
      "content": "Content",
      "type": "Type"
    },
    "other": "x"
  }
}`;
    expect(findDuplicateKeys(content)).toEqual([]);
  });

  it("ignore les accolades dans les valeurs (placeholders ICU) sans corrompre les scopes", () => {
    const content = `{
  "a": {
    "selected": "{count, plural, one {# sélectionné} other {# sélectionnés}}",
    "content": "Contenu"
  },
  "content": {
    "content": "Content"
  }
}`;
    expect(findDuplicateKeys(content)).toEqual([]);
  });

  it("détecte un doublon même après des valeurs contenant des accolades", () => {
    const content = `{
  "a": {
    "selected": "{count, plural, one {#} other {#}}",
    "dup": "1",
    "dup": "2"
  }
}`;
    expect(findDuplicateKeys(content)).toEqual([{ key: "dup", line: 5 }]);
  });

  it("ne signale pas la même clé dans des objets différents (tableaux inclus)", () => {
    const content = `{
  "list": [
    { "name": "a" },
    { "name": "b" }
  ],
  "name": "root"
}`;
    expect(findDuplicateKeys(content)).toEqual([]);
  });

  it("gère les guillemets échappés dans les valeurs", () => {
    const content = `{
  "a": "il dit \\"bonjour\\" {name}",
  "b": "x"
}`;
    expect(findDuplicateKeys(content)).toEqual([]);
  });
});

describe("findKeyDifferences", () => {
  it("détecte une clé manquante dans fr.json", () => {
    const en = getFlatKeys({ Login: { title: "Login", password: "Password" } });
    const fr = getFlatKeys({ Login: { password: "Mot de passe" } });
    const { missingInFr, extraInFr } = findKeyDifferences(en, fr);
    expect(missingInFr).toEqual(["Login.title"]);
    expect(extraInFr).toEqual([]);
  });

  it("détecte une clé en trop dans fr.json (avertissement, non bloquant)", () => {
    const en = getFlatKeys({ Login: { title: "Login" } });
    const fr = getFlatKeys({ Login: { title: "Connexion", extra: "E" } });
    const { missingInFr, extraInFr } = findKeyDifferences(en, fr);
    expect(missingInFr).toEqual([]);
    expect(extraInFr).toEqual(["Login.extra"]);
  });
});

describe("findPlaceholderMismatches", () => {
  it("détecte des placeholders incohérents entre en et fr", () => {
    const en = getFlatKeys({ Csv: { stats: "{rows} rows · {cols} columns" } });
    const fr = getFlatKeys({ Csv: { stats: "{rows} lignes · {colonnes} colonnes" } });
    const mismatches = findPlaceholderMismatches(en, fr);
    expect(mismatches).toHaveLength(1);
    expect(mismatches[0].key).toBe("Csv.stats");
    expect(mismatches[0].enPlaceholders).toEqual(["cols", "rows"]);
    expect(mismatches[0].frPlaceholders).toEqual(["colonnes", "rows"]);
  });

  it("accepte des placeholders identiques et ignore les clés absentes de fr", () => {
    const en = getFlatKeys({
      A: { ok: "{rows} rows", onlyEn: "{missing} here" },
    });
    const fr = getFlatKeys({ A: { ok: "{rows} lignes" } });
    expect(findPlaceholderMismatches(en, fr)).toEqual([]);
  });

  it("extractPlaceholders gère les pluriels ICU", () => {
    expect(
      extractPlaceholders("{count, plural, one {# sélectionné} other {# sélectionnés}}"),
    ).toEqual(["count"]);
  });
});

describe("hasBlockingIssues", () => {
  it("ne bloque pas sur un rapport propre", () => {
    expect(
      hasBlockingIssues({
        duplicates: 0,
        missingInFr: 0,
        placeholderMismatches: 0,
        missingKeys: 0,
      }),
    ).toBe(false);
  });

  it.each([
    ["doublons", { duplicates: 1, missingInFr: 0, placeholderMismatches: 0, missingKeys: 0 }],
    ["clés manquantes fr", { duplicates: 0, missingInFr: 1, placeholderMismatches: 0, missingKeys: 0 }],
    ["placeholders", { duplicates: 0, missingInFr: 0, placeholderMismatches: 1, missingKeys: 0 }],
    ["traductions manquantes", { duplicates: 0, missingInFr: 0, placeholderMismatches: 0, missingKeys: 1 }],
  ])("bloque sur : %s", (_label, counts) => {
    expect(hasBlockingIssues(counts)).toBe(true);
  });
});
