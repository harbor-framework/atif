# ATIF Documentation (Mintlify)

This directory contains the Mintlify documentation site for `atif.harborframework.com`, styled to match `docs.harborframework.com`.

## Keeping `spec/` in sync

Files under `docs-mintlify/spec/`, `docs-mintlify/schema/`, `docs-mintlify/snippets/atif-explainer.jsx`, `docs-mintlify/skill.md`, and `docs-mintlify/docs.json` are generated deterministically from the canonical Markdown and schemas in [`spec/`](../spec/) and the standalone HTML explainer at `docs-mintlify/assets/atif-v2-explainer.html`. Do **not** edit generated files directly.

```bash
# Regenerate after editing spec/
node scripts/sync-mintlify.mjs

# Verify docs-mintlify/ matches spec/ (enforced in CI)
node scripts/sync-mintlify.mjs --check
```

## Local development

```bash
npm install --global mint
cd docs-mintlify
mint dev
```

The local preview is available at `http://localhost:3000`.

```bash
# Validate MDX, docs.json, and internal links
cd docs-mintlify
mint validate
mint broken-links
```
