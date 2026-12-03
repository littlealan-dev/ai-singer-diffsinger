// Static checks for the UI. Severity is the gate:
//   "error" = blocks a push/PR when it is NEW (old ones live in eslint-suppressions.json);
//   "warn"  = shown as an annotation, never blocks.
// See docs/specs/static-code-analysis-plan.md.
import js from "@eslint/js";
import globals from "globals";
import reactHooks from "eslint-plugin-react-hooks";
import tseslint from "typescript-eslint";

export default tseslint.config(
  { ignores: ["dist/**", "node_modules/**", "patches/**", "public/**", "e2e/**", "tests/**"] },
  {
    files: ["src/**/*.{ts,tsx}"],
    extends: [js.configs.recommended, ...tseslint.configs.recommended],
    languageOptions: {
      ecmaVersion: 2020,
      globals: globals.browser,
    },
    plugins: { "react-hooks": reactHooks },
    rules: {
      // Bugs: block when new.
      "react-hooks/rules-of-hooks": "error",
      // Likely bugs or hygiene: report only.
      "react-hooks/exhaustive-deps": "warn",
      "@typescript-eslint/no-explicit-any": "warn",
      "@typescript-eslint/no-unused-vars": "warn",
      "@typescript-eslint/no-empty-object-type": "warn",
      "prefer-const": "warn",
      "no-empty": "warn",
    },
  },
);
