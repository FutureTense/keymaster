---
name: lovelace-strategy
description: >-
  Workflows for developing, building, bundling, and testing the TypeScript / Lit
  Lovelace dashboard strategy in lovelace_strategy/.
---

# Keymaster Lovelace Strategy Development Guide

This skill guides development on the TypeScript/Lit custom strategy located in
`lovelace_strategy/`.

## Directory Layout & Assets

- `lovelace_strategy/`: TypeScript source files for the Lovelace strategy.
- `custom_components/keymaster/www/`: Destination directory for built
  JavaScript bundle distribution.
- `vitest.config.ts`: Vitest test runner configuration.
- `rollup.config.js`: Rollup bundling configuration.
- `scripts/compare_lovelace_output.py`: Verifies generated Lovelace dashboard
  views.

## Commands

All frontend operations should be executed via `yarn`:

```bash
# Install dependencies
yarn install

# Run build / Rollup compilation
yarn build

# Run unit tests using Vitest
yarn test

# Run tests with coverage
yarn test:coverage

# Run ESLint on TypeScript files
yarn lint

# Auto-fix ESLint formatting/lint issues
yarn lint:fix
```

## Testing Dashboard Generation

When altering card definitions or view strategies:

1. Run `yarn test` to verify Vitest unit specs.
2. Build the bundle with `yarn build`.
3. If applicable, run Python strategy comparison:

   ```bash
   python3 scripts/compare_lovelace_output.py
   ```

## Live UI Verification (Docker + Playwright)

Unit tests in Vitest/JSDOM do not run against the real Home Assistant frontend
and will not catch removed or changed HA internal web components (for example,
`<ha-textfield>` was removed in HA 2026.x in favor of `<ha-input>`).

When adding or modifying custom Lovelace cards or entity rows:

1. **Prefer HA's built-in web components** when they exist and are stable,
   verifying them against a live HA instance; when an HA internal component is
   missing, deprecated, or doesn't fit the requirement, engineer a clean
   solution with native HTML controls (`<input>`, `<button>`) styled with HA
   CSS custom properties (`--primary-text-color`, `--divider-color`, etc.).
2. **Verify in a live Home Assistant Docker container** (`ghcr.io/home-assistant/home-assistant:stable`
   or a specific target release tag):
   - Mount `./custom_components/keymaster` into `/config/custom_components/keymaster:ro`
     and use a gitignored `./dev_config` directory for `/config`.
   - Copy the rebuilt `custom_components/keymaster/www/generated/keymaster.js`
     to `dev_config/www/keymaster.js` and load it via
     `frontend: extra_module_url: [/local/keymaster.js]`.
   - Configure `demo:` or `input_text:` entities and a YAML dashboard
     (`lovelace: dashboards:`) referencing the custom card/row.
3. **Verify rendering and interactions with Playwright (or Chrome)**:
   - Confirm zero browser console errors.
   - Verify all relevant UI states (e.g., default/toggled, admin vs. non-admin,
     unavailable/disabled) and capture screenshots to visually inspect alignment
     and styling before opening a PR.
   - Include screenshots in the PR description (or provide the saved screenshot
     file paths so the author can drag-and-drop them into the PR).
   - Keep `dev_config/` and any local `docker-compose.dev.yml` out of git
     (e.g., via `.git/info/exclude`).
