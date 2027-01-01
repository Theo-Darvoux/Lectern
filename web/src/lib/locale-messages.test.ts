import { describe, expect, it } from "vitest";
import {
    isSupportedLocale,
    loadLocaleMessages,
} from "./locale-messages";

describe("locale message loading", () => {
    it("recognizes only shipped locales", () => {
        expect(isSupportedLocale("fr")).toBe(true);
        expect(isSupportedLocale("en")).toBe(true);
        expect(isSupportedLocale("de")).toBe(false);
    });

    it("rejects loading a locale that is not shipped", async () => {
        await expect(loadLocaleMessages("de")).rejects.toThrow("Unsupported locale: de");
    });

    it("deduplicates lazy catalog loads", async () => {
        const first = loadLocaleMessages("en");
        const second = loadLocaleMessages("en");

        expect(second).toBe(first);
        await expect(first).resolves.toHaveProperty("Login");
    });
});
