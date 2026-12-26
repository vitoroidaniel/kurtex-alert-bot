export default [{
  files: ["**/*.js", "**/*.cjs", "**/*.mjs"],
  ignores: ["**/vendor/**", "**/dist/**"],
  languageOptions: { ecmaVersion: "latest", sourceType: "script" },
  rules: { "no-unreachable": "warn", "no-dupe-keys": "error", "no-dupe-args": "error", "no-constant-condition": "warn", complexity: ["warn", 10] }
}];
