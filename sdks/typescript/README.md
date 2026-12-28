# ATIF TypeScript SDK

TypeScript SDK for the [Agent Trajectory Interchange Format (ATIF)](../../spec/v2.0/SPEC.md) v2.0. It has no runtime dependencies and uses web standard APIs only, so it runs in Node.js 22 or later and in browsers.

The package is not on npm yet.

| Entry point     | Content                                                   |
| :-------------- | :-------------------------------------------------------- |
| `atif`          | The types of ATIF v2.0                                    |
| `atif/validate` | The JSON Schemas of ATIF v2.0, without their descriptions |

## Development

```bash
npm ci
npm run generate -- --check
npm run lint
npm run typecheck
npm test
npm run build
```

`npm run generate` writes `src/generated/` and `test/generated/` from `spec/v2.0/`. Do not edit these files by hand.
