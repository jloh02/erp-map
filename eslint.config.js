import js from "@eslint/js";

// The repository's only JavaScript is the My Maps editor snippet. Lint it
// with ESLint's recommended rules and no plugins; ignore the config file
// itself so `eslint .` stays a focused check. Browser globals are declared
// inline (no `globals` package) to keep the dependency list to ESLint alone.
export default [
  { ignores: ["eslint.config.js"] },
  js.configs.recommended,
  {
    files: ["src/erpmap/web/**/*.js"],
    languageOptions: {
      ecmaVersion: 2022,
      sourceType: "script",
      globals: {
        AbortSignal: "readonly",
        URL: "readonly",
        URLSearchParams: "readonly",
        fetch: "readonly",
        location: "readonly",
      },
    },
  },
];
