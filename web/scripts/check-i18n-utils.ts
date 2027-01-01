export function getFlatKeys(obj: Record<string, unknown>, prefix = ""): Map<string, string> {
  const keys = new Map<string, string>();
  for (const key in obj) {
    const fullKey = prefix ? `${prefix}.${key}` : key;
    if (typeof obj[key] === "object" && obj[key] !== null && !Array.isArray(obj[key])) {
      const subKeys = getFlatKeys(obj[key] as Record<string, unknown>, fullKey);
      subKeys.forEach((v, k) => keys.set(k, v));
    } else if (typeof obj[key] === "string") {
      keys.set(fullKey, obj[key] as string);
    }
  }
  return keys;
}

export interface DuplicateKey {
  key: string;
  line: number;
}

/** Find keys defined twice in the same JSON object, including escaped equivalents. */
export function findDuplicateKeys(content: string): DuplicateKey[] {
  const duplicates: DuplicateKey[] = [];
  const stack: { kind: "object" | "array"; keys: Set<string> }[] = [];
  let i = 0;
  let line = 1;
  const n = content.length;

  while (i < n) {
    const c = content[i];
    if (c === "\n") {
      line++;
      i++;
      continue;
    }
    if (c === '"') {
      const startLine = line;
      let j = i + 1;
      while (j < n) {
        const sc = content[j];
        if (sc === "\\") {
          j += 2;
          continue;
        }
        if (sc === '"') break;
        if (sc === "\n") line++;
        j++;
      }

      let value: string;
      try {
        value = JSON.parse(content.slice(i, j + 1)) as string;
      } catch {
        i = j + 1;
        continue;
      }

      // A string immediately followed by ':' inside an object is a key.
      let k = j + 1;
      while (
        k < n &&
        (content[k] === " " || content[k] === "\t" || content[k] === "\r" || content[k] === "\n")
      ) {
        if (content[k] === "\n") line++;
        k++;
      }
      const top = stack[stack.length - 1];
      if (content[k] === ":" && top && top.kind === "object") {
        if (top.keys.has(value)) duplicates.push({ key: value, line: startLine });
        else top.keys.add(value);
      }
      i = k;
      continue;
    }
    if (c === "{") {
      stack.push({ kind: "object", keys: new Set() });
      i++;
      continue;
    }
    if (c === "[") {
      stack.push({ kind: "array", keys: new Set() });
      i++;
      continue;
    }
    if (c === "}" || c === "]") {
      stack.pop();
      i++;
      continue;
    }
    i++;
  }
  return duplicates;
}

export function extractPlaceholders(text: string): string[] {
  const placeholders = new Set<string>();
  let depth = 0;
  for (let i = 0; i < text.length; i++) {
    const char = text[i];
    if (char === "{") {
      depth++;
      if (depth === 1) {
        let j = i + 1;
        let varName = "";
        while (j < text.length && text[j] !== "}" && text[j] !== "," && text[j] !== " ") {
          varName += text[j];
          j++;
        }
        if (varName && varName !== "#") placeholders.add(varName);
      }
    } else if (char === "}") {
      depth--;
    }
  }
  return Array.from(placeholders).sort();
}

export interface PlaceholderMismatch {
  key: string;
  en: string;
  fr: string;
  enPlaceholders: string[];
  frPlaceholders: string[];
}

export function findPlaceholderMismatches(
  enMap: Map<string, string>,
  frMap: Map<string, string>,
): PlaceholderMismatch[] {
  const mismatches: PlaceholderMismatch[] = [];
  enMap.forEach((enVal, key) => {
    const frVal = frMap.get(key);
    if (frVal === undefined) return;
    const enPlaceholders = extractPlaceholders(enVal);
    const frPlaceholders = extractPlaceholders(frVal);
    if (enPlaceholders.join(",") !== frPlaceholders.join(",")) {
      mismatches.push({ key, en: enVal, fr: frVal, enPlaceholders, frPlaceholders });
    }
  });
  return mismatches;
}

export function findKeyDifferences(
  enMap: Map<string, string>,
  frMap: Map<string, string>,
): { missingInFr: string[]; extraInFr: string[] } {
  const missingInFr = Array.from(enMap.keys()).filter((k) => !frMap.has(k));
  const extraInFr = Array.from(frMap.keys()).filter((k) => !enMap.has(k));
  return { missingInFr, extraInFr };
}

export interface BlockingCounts {
  duplicates: number;
  missingInFr: number;
  placeholderMismatches: number;
  missingKeys: number;
}

/** Unused/extra keys and dynamic usages are warnings; these consistency errors block. */
export function hasBlockingIssues(c: BlockingCounts): boolean {
  return (
    c.duplicates > 0 ||
    c.missingInFr > 0 ||
    c.placeholderMismatches > 0 ||
    c.missingKeys > 0
  );
}
