import js from "@eslint/js";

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
