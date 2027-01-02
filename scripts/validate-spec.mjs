#!/usr/bin/env node
/**
 * ATIF Specification, Schema, Example, and Conformance Suite Validator.
 *
 * Checks:
 * 1. YAML frontmatter contract on every spec/**\/*.md file:
 *    - Enforces Plan Section 4.1 contract (status strictly in {"draft", "final"},
 *      forbids superseded_by, forbids unknown keys, checks release_date & order).
 * 2. Relative Markdown links inside spec/v2.0/**\/*.md resolve to existing files.
 * 3. JSON Schema Draft 2020-12 meta-validation & compilation of spec/v2.0/schema/*.schema.json.
 * 4. All spec/v2.0/examples/*.jsonl (and spec/v1.8/examples/*.json if present).
 * 5. Conformance suite under conformance/: rules.json registry, strict tree hygiene,
 *    optional case.json metadata, and every discovered folder-per-case fixture
 *    (v1/valid, v1/invalid, v2/events/{valid,invalid}, v2/trajectories/{valid,invalid},
 *    v2/consolidation input + expected pairs, v2/hydration input + expected pairs,
 *    v2/migration input + expected (+ optional refs/) fixtures, and v2/reader expected fixtures).
 */

import fs from 'node:fs';
import path from 'node:path';
import { fileURLToPath } from 'node:url';
import Ajv2020 from 'ajv/dist/2020.js';
import addFormats from 'ajv-formats';
import YAML from 'yaml';

const __dirname = path.dirname(fileURLToPath(import.meta.url));
const REPO_ROOT = path.resolve(__dirname, '..');

let totalChecks = 0;
const failures = [];

function recordPass() {
  totalChecks += 1;
}

function recordFail(context, message) {
  totalChecks += 1;
  failures.push(`${context}: ${message}`);
}

function walkFiles(dir, predicate) {
  const results = [];
  if (!fs.existsSync(dir)) return results;
  for (const entry of fs.readdirSync(dir, { withFileTypes: true })) {
    const full = path.join(dir, entry.name);
    if (entry.isDirectory()) {
      results.push(...walkFiles(full, predicate));
    } else if (predicate(full)) {
      results.push(full);
    }
  }
  return results.sort();
}

// ---------------------------------------------------------------------------
// 1. YAML Frontmatter Validation (spec/**/*.md)
// ---------------------------------------------------------------------------

const ALLOWED_FM_KEYS = new Set([
  'title',
  'description',
  'atif_version',
  'schema_version',
  'status',
  'release_date',
  'doc_type',
  'order',
  'source_ref',
  'supersedes',
]);

function extractFrontmatter(content) {
  const match = content.match(/^---\r?\n([\s\S]*?)\r?\n---(?:\r?\n|$)/);
  if (!match) return null;
  return YAML.parse(match[1]);
}

function validateSpecFrontmatter() {
  const specDir = path.join(REPO_ROOT, 'spec');
  const mdFiles = walkFiles(specDir, (f) => f.endsWith('.md'));
  if (mdFiles.length === 0) {
    recordFail('spec/', 'No Markdown files found under spec/');
    return;
  }

  for (const file of mdFiles) {
    const rel = path.relative(REPO_ROOT, file);
    const content = fs.readFileSync(file, 'utf8');
    let fm;
    try {
      fm = extractFrontmatter(content);
    } catch (err) {
      recordFail(rel, `Invalid YAML frontmatter: ${err.message}`);
      continue;
    }
    if (!fm || typeof fm !== 'object' || Array.isArray(fm)) {
      recordFail(rel, 'Missing YAML frontmatter block');
      continue;
    }

    const errs = [];
    if ('superseded_by' in fm) {
      errs.push('Forbidden field "superseded_by" found (spec immutability violation)');
    }
    for (const key of Object.keys(fm)) {
      if (!ALLOWED_FM_KEYS.has(key)) {
        errs.push(`Unexpected frontmatter field "${key}"`);
      }
    }

    if (typeof fm.title !== 'string' || fm.title.trim().length === 0) {
      errs.push('Missing or invalid "title"');
    }
    if (typeof fm.description !== 'string' || fm.description.trim().length === 0) {
      errs.push('Missing or invalid "description"');
    }
    const atifVersion = fm.atif_version != null ? String(fm.atif_version) : '';
    if (!atifVersion) {
      errs.push('Missing "atif_version"');
    } else if (rel === path.join('spec', 'CHANGELOG.md')) {
      if (atifVersion !== 'all') {
        errs.push(`spec/CHANGELOG.md must set atif_version: "all" (got "${atifVersion}")`);
      }
      if ('schema_version' in fm && fm.schema_version !== undefined) {
        errs.push('spec/CHANGELOG.md should omit "schema_version"');
      }
      if ('supersedes' in fm && fm.supersedes !== undefined) {
        errs.push('spec/CHANGELOG.md should omit "supersedes"');
      }
    } else {
      const dirMatch = rel.match(/^spec\/v(\d+\.\d+)\//);
      if (!dirMatch) {
        errs.push(`Unexpected spec path outside spec/vX.Y/: ${rel}`);
      } else if (atifVersion !== dirMatch[1]) {
        errs.push(`atif_version "${atifVersion}" does not match directory v${dirMatch[1]}`);
      }
      if (typeof fm.schema_version !== 'string' || fm.schema_version !== `ATIF-v${atifVersion}`) {
        errs.push(`schema_version must be "ATIF-v${atifVersion}" (got ${JSON.stringify(fm.schema_version)})`);
      }
      if (atifVersion === '1.0' && 'supersedes' in fm && fm.supersedes !== undefined) {
        errs.push('v1.0 must omit "supersedes"');
      }
    }

    if (fm.status !== 'draft' && fm.status !== 'final') {
      errs.push(`status must be strictly "draft" or "final" (got ${JSON.stringify(fm.status)})`);
    }

    const rawDate =
      fm.release_date instanceof Date
        ? fm.release_date.toISOString().slice(0, 10)
        : String(fm.release_date ?? '');
    if (!/^\d{4}-\d{2}-\d{2}$/.test(rawDate)) {
      errs.push(`release_date must be ISO 8601 YYYY-MM-DD (got ${JSON.stringify(fm.release_date)})`);
    }

    if (!['spec', 'changelog', 'reference'].includes(fm.doc_type)) {
      errs.push(`doc_type must be "spec", "changelog", or "reference" (got ${JSON.stringify(fm.doc_type)})`);
    }

    if (typeof fm.order !== 'number' || !Number.isFinite(fm.order)) {
      errs.push(`order must be a finite number (got ${JSON.stringify(fm.order)})`);
    }

    if ('supersedes' in fm && fm.supersedes !== undefined) {
      if (!/^\d+\.\d+$/.test(String(fm.supersedes))) {
        errs.push(`supersedes must be major.minor string (got ${JSON.stringify(fm.supersedes)})`);
      }
    }

    if (errs.length > 0) {
      recordFail(rel, errs.join('; '));
    } else {
      recordPass();
    }
  }
}

// ---------------------------------------------------------------------------
// 2. Relative Markdown Link Check in spec/v2.0/**/*.md and spec/CHANGELOG.md
// ---------------------------------------------------------------------------

function slugifyHeading(text) {
  return text
    .replace(/\[([^\]]+)\]\([^)]+\)/g, '$1')
    .replace(/`([^`]+)`/g, '$1')
    .replace(/\*\*|__|\*|~/g, '')
    .trim()
    .toLowerCase()
    .replace(/[^\p{L}\p{N}\s_-]/gu, '')
    .replace(/\s+/g, '-');
}

function collectHeadingSlugs(filePath, cache) {
  if (cache.has(filePath)) return cache.get(filePath);
  const slugs = new Set();
  const counts = new Map();
  const raw = fs.readFileSync(filePath, 'utf8').replace(/```[\s\S]*?```/g, '');
  for (const line of raw.split(/\r?\n/)) {
    const m = line.match(/^#{1,6}\s+(.+?)\s*#*\s*$/);
    if (!m) continue;
    const base = slugifyHeading(m[1]);
    if (!base) continue;
    const seen = counts.get(base) ?? 0;
    counts.set(base, seen + 1);
    slugs.add(seen === 0 ? base : `${base}-${seen}`);
  }
  cache.set(filePath, slugs);
  return slugs;
}

function validateV2RelativeLinks() {
  const targets = [
    path.join(REPO_ROOT, 'spec', 'CHANGELOG.md'),
    ...walkFiles(path.join(REPO_ROOT, 'spec', 'v2.0'), (f) => f.endsWith('.md')),
  ];
  const linkRe = /(?<!!)\[[^\]]+\]\(([^)]+)\)/g;
  const headingCache = new Map();

  for (const file of targets) {
    if (!fs.existsSync(file)) continue;
    const rel = path.relative(REPO_ROOT, file);
    // Strip fenced code blocks before scanning markdown links.
    const raw = fs.readFileSync(file, 'utf8').replace(/```[\s\S]*?```/g, '');
    const errs = [];
    for (const m of raw.matchAll(linkRe)) {
      const href = m[1].trim();
      if (
        href.startsWith('http://') ||
        href.startsWith('https://') ||
        href.startsWith('mailto:')
      ) {
        continue;
      }
      if (href.startsWith('file://')) {
        errs.push(`Forbidden local file:// link: ${href}`);
        continue;
      }
      const [targetPath, fragment] = href.split('#');
      const resolved = targetPath ? path.resolve(path.dirname(file), targetPath) : file;
      if (!fs.existsSync(resolved)) {
        errs.push(`Broken relative link "${href}" (resolved: ${path.relative(REPO_ROOT, resolved)})`);
        continue;
      }
      if (fragment && resolved.endsWith('.md')) {
        const slugs = collectHeadingSlugs(resolved, headingCache);
        if (!slugs.has(fragment)) {
          errs.push(
            `Broken anchor "#${fragment}" in link "${href}" (target: ${path.relative(REPO_ROOT, resolved)})`
          );
        }
      }
    }
    if (errs.length > 0) {
      recordFail(rel, errs.join('; '));
    } else {
      recordPass();
    }
  }
}

// ---------------------------------------------------------------------------
// 3. Load & Meta-Validate JSON Schema Draft 2020-12
// ---------------------------------------------------------------------------

function relaxAdditionalProperties(node) {
  if (Array.isArray(node)) {
    for (const item of node) relaxAdditionalProperties(item);
    return;
  }
  if (!isPlainObject(node)) return;
  for (const [k, v] of Object.entries(node)) {
    if (k === 'additionalProperties' && v === false) {
      node.additionalProperties = true;
    } else {
      relaxAdditionalProperties(v);
    }
  }
}

function buildRelaxedV2MinorSchemas(loaded) {
  const commonDefs = structuredClone(loaded['common-defs.schema.json']);
  const canonicalActions = structuredClone(loaded['canonical-actions.schema.json']);
  const atifRecord = structuredClone(loaded['atif-record.schema.json']);

  relaxAdditionalProperties(commonDefs);
  relaxAdditionalProperties(canonicalActions);
  relaxAdditionalProperties(atifRecord);

  // Allow any ATIF-v2.<n> minor version while keeping DocumentType strictly closed.
  atifRecord.$defs.DocumentMeta.properties.schema_version = {
    type: 'string',
    pattern: '^ATIF-v2\\.(0|[1-9][0-9]*)$',
  };

  // Relax extensible string enums to non-empty strings (wrong JSON types still fail).
  const extensibleCommonDefs = [
    'AtifRecordType',
    'StepSource',
    'ActionExecutor',
    'ContentPartType',
    'OutputContentPartType',
    'TruncationStrategy',
    'FileScope',
  ];
  for (const defName of extensibleCommonDefs) {
    commonDefs.$defs[defName] = { type: 'string', minLength: 1 };
  }
  commonDefs.$defs.ApprovalInfo.properties.decision = { type: 'string', minLength: 1 };
  commonDefs.$defs.ApprovalInfo.properties.authority = { type: 'string', minLength: 1 };

  canonicalActions.$defs.CanonicalActionType = { type: 'string', minLength: 1 };
  canonicalActions.$defs.CanonicalSyntheticContextProps.properties.source = {
    type: 'string',
    minLength: 1,
  };
  canonicalActions.$defs.CanonicalFileWriteProps.properties.operation = {
    type: 'string',
    minLength: 1,
  };

  // TrajectoryEvent: allow zero known payloads ONLY when at least one unknown key is present.
  const trajEvent = atifRecord.$defs.TrajectoryEvent;
  const knownEventProps = Object.fromEntries(
    Object.keys(trajEvent.properties).map((k) => [k, {}])
  );
  trajEvent.oneOf.push({
    description: 'Forward-compatible unknown event payload in ATIF-v2.<n> (n > 0).',
    not: {
      anyOf: [
        { required: ['session'] },
        { required: ['trajectory'] },
        { required: ['step'] },
        { required: ['action'] },
        { required: ['branch'] },
        { type: 'object', properties: knownEventProps, additionalProperties: false },
      ],
    },
  });

  // ContentPartBase: keep single-payload exclusivity strict across known payload keys, allow
  // future media types using `source`, and allow zero known payloads ONLY with an unknown key.
  const cpBase = commonDefs.$defs.ContentPartBase;
  const cpPayloadKeys = ['text', 'reasoning', 'data', 'source', 'action_id'];
  cpBase.oneOf = cpBase.oneOf.map((branch) => {
    const reqKey = branch.required?.[0];
    const others = cpPayloadKeys.filter((k) => k !== reqKey).map((k) => ({ required: [k] }));
    const updated = { ...branch, not: { anyOf: others } };
    if (reqKey === 'source') {
      updated.properties = {
        type: { not: { enum: ['text', 'reasoning', 'data', 'action'] } },
      };
    }
    return updated;
  });
  const knownCpProps = Object.fromEntries(Object.keys(cpBase.properties).map((k) => [k, {}]));
  cpBase.oneOf.push({
    description: 'Forward-compatible unknown ContentPart payload in ATIF-v2.<n> (n > 0).',
    not: {
      anyOf: [
        ...cpPayloadKeys.map((k) => ({ required: [k] })),
        { type: 'object', properties: knownCpProps, additionalProperties: false },
      ],
    },
  });

  // OutputContentPartBase: same single-payload exclusivity without `action_id` (and reject `type: "action"`).
  const ocpBase = commonDefs.$defs.OutputContentPartBase;
  const ocpPayloadKeys = ['text', 'reasoning', 'data', 'source'];
  ocpBase.oneOf = ocpBase.oneOf.map((branch) => {
    const reqKey = branch.required?.[0];
    const others = ocpPayloadKeys.filter((k) => k !== reqKey).map((k) => ({ required: [k] }));
    const updated = { ...branch, not: { anyOf: others } };
    if (reqKey === 'source') {
      updated.properties = {
        type: { not: { enum: ['text', 'reasoning', 'data', 'action'] } },
      };
    }
    return updated;
  });
  const knownOcpProps = Object.fromEntries(Object.keys(ocpBase.properties).map((k) => [k, {}]));
  ocpBase.oneOf.push({
    description: 'Forward-compatible unknown OutputContentPart payload in ATIF-v2.<n> (n > 0).',
    not: {
      anyOf: [
        ...ocpPayloadKeys.map((k) => ({ required: [k] })),
        { type: 'object', properties: knownOcpProps, additionalProperties: false },
      ],
    },
  });

  // CanonicalVariantUnion: keep single-variant exclusivity strict across known semantic keys,
  // and allow zero known semantic variants ONLY with an unknown key (while remaining mutually
  // exclusive with branch 28 `mcp_tool` and rejecting `mcp` paired with a known semantic `type`).
  const canonProps = Object.keys(canonicalActions.$defs.CanonicalAction.properties);
  const nonSemanticCanonKeys = new Set(['type', 'reason', 'mcp', 'extensions']);
  const semanticKeys = canonProps.filter((k) => !nonSemanticCanonKeys.has(k));
  const variantUnion = canonicalActions.$defs.CanonicalVariantUnion;
  variantUnion.oneOf = variantUnion.oneOf.map((branch) => {
    const reqKey = branch.required?.[0];
    if (reqKey && reqKey !== 'mcp') {
      const others = semanticKeys.filter((k) => k !== reqKey).map((k) => ({ required: [k] }));
      return { ...branch, not: { anyOf: others } };
    }
    return branch;
  });
  const knownCanonProps = Object.fromEntries(canonProps.map((k) => [k, {}]));
  variantUnion.oneOf.push({
    description: 'Forward-compatible unknown CanonicalAction variant in ATIF-v2.<n> (n > 0).',
    not: {
      anyOf: [
        ...semanticKeys.map((k) => ({ required: [k] })),
        { type: 'object', properties: knownCanonProps, additionalProperties: false },
        {
          required: ['mcp'],
          anyOf: [
            { not: { required: ['type'] } },
            { type: 'object', properties: { type: { const: 'mcp_tool' } } },
            { type: 'object', properties: { type: { enum: semanticKeys } } },
          ],
        },
      ],
    },
  });

  return [commonDefs, canonicalActions, atifRecord];
}

function loadV2Validator() {
  const schemaDir = path.join(REPO_ROOT, 'spec', 'v2.0', 'schema');
  const schemaFiles = [
    'common-defs.schema.json',
    'canonical-actions.schema.json',
    'atif-record.schema.json',
  ];

  const ajv = new Ajv2020({ strict: true, strictRequired: false, allErrors: true });
  addFormats(ajv);

  const loaded = {};
  for (const name of schemaFiles) {
    const full = path.join(schemaDir, name);
    const rel = path.relative(REPO_ROOT, full);
    let schema;
    try {
      schema = JSON.parse(fs.readFileSync(full, 'utf8'));
    } catch (err) {
      recordFail(rel, `Invalid JSON: ${err.message}`);
      return null;
    }
    if (!ajv.validateSchema(schema)) {
      recordFail(rel, `Meta-schema errors: ${ajv.errorsText(ajv.errors)}`);
      return null;
    }
    ajv.addSchema(schema);
    loaded[name] = schema;
    recordPass();
  }

  let validateRecord;
  let validateCanonical;
  let ajvMinor;
  let validateRecordMinor;
  try {
    validateRecord = ajv.getSchema(loaded['atif-record.schema.json'].$id);
    validateCanonical = ajv.getSchema(loaded['canonical-actions.schema.json'].$id);
    if (!validateRecord || !validateCanonical) {
      throw new Error('Failed to retrieve compiled schemas by $id');
    }
    ajvMinor = new Ajv2020({ strict: true, strictRequired: false, allErrors: true });
    addFormats(ajvMinor);
    for (const relaxed of buildRelaxedV2MinorSchemas(loaded)) {
      ajvMinor.addSchema(relaxed);
    }
    validateRecordMinor = ajvMinor.getSchema(loaded['atif-record.schema.json'].$id);
    if (!validateRecordMinor) {
      throw new Error('Failed to retrieve compiled relaxed v2.x minor schema by $id');
    }
    validateRecord._minorValidator = validateRecordMinor;
    validateRecord._minorAjv = ajvMinor;
    recordPass();
  } catch (err) {
    recordFail('spec/v2.0/schema/', `Schema compilation failed: ${err.message}`);
    return null;
  }

  return { ajv, validateRecord, validateCanonical, ajvMinor, validateRecordMinor };
}

// ---------------------------------------------------------------------------
// 4. ATIF v2.0 Document Validator (Per-Line Schema + Cross-Line Invariants)
// ---------------------------------------------------------------------------

const INT32_MIN = -2147483648;
const INT32_MAX = 2147483647;
const INT64_MIN_BIG = -(1n << 63n);
const INT64_MAX_BIG = (1n << 63n) - 1n;
// In IEEE-754 float64, 2**63 === 9223372036854775808 is exact (used only for non-integer floats).
const INT64_FLOAT_LIMIT = 9223372036854775808;
const KNOWN_V2_RECORD_TYPES = new Set(['meta', 'event', 'session', 'trajectory', 'step', 'extension']);
const NEWER_V2_MINOR_RE = /^ATIF-v2\.([1-9]\d*)$/;

const PROTO_INT32_KEYS = new Set([
  'parent_step_id',
  'trajectory_depth',
  'step_count',
  'first_step_id',
  'step_id',
  'retry_count',
  'total_steps',
  'total_llm_calls',
  'step_id_start',
  'step_id_end',
  'line_start',
  'line_end',
  'exit_code',
  'response_status',
  'candidate_count',
  'count',
]);

const PROTO_INT64_KEYS = new Set([
  'seq',
  'size_bytes',
  'original_bytes',
  'context_window_tokens',
  'input_tokens',
  'output_tokens',
  'cache_read_tokens',
  'cache_write_tokens',
  'reasoning_tokens',
  'total_input_tokens',
  'total_output_tokens',
  'total_cache_read_tokens',
  'total_cache_write_tokens',
  'total_reasoning_tokens',
  'tokens_before',
  'tokens_after',
]);

const PROTO_INT64_ARRAY_KEYS = new Set(['prompt_token_ids', 'completion_token_ids']);

const OPAQUE_DICT_KEYS = new Set([
  'arguments',
  'data',
  'parameters',
  'input_schema',
  'output_schema',
  'annotations',
  'requested_schema',
  'headers',
  'extensions',
]);

/**
 * Scan raw JSON text with exact BigInt arithmetic for int64 fields so
 * 9223372036854775807 (2^63 - 1) is accepted instead of rounding to 2^63 in float64.
 */
function checkProtoInt64Literals(rawLine, label, errors) {
  const stack = [];
  const n = rawLine.length;
  let i = 0;
  let eventSeq = null;

  while (i < n) {
    const ch = rawLine[i];
    if (ch === ' ' || ch === '\t' || ch === '\r' || ch === '\n') {
      i += 1;
      continue;
    }
    const top = stack.length > 0 ? stack[stack.length - 1] : null;
    if (ch === '{') {
      const opaque = Boolean(top && (top.opaque || OPAQUE_DICT_KEYS.has(top.key)));
      stack.push({ kind: 'obj', expectingKey: true, key: null, opaque });
      i += 1;
      continue;
    }
    if (ch === '}') {
      stack.pop();
      i += 1;
      continue;
    }
    if (ch === '[') {
      const opaque = Boolean(top && (top.opaque || OPAQUE_DICT_KEYS.has(top.key)));
      const arrKey = top && top.kind === 'obj' ? top.key : null;
      stack.push({ kind: 'arr', expectingKey: false, key: arrKey, opaque });
      i += 1;
      continue;
    }
    if (ch === ']') {
      stack.pop();
      i += 1;
      continue;
    }
    if (ch === ':') {
      if (top && top.kind === 'obj') top.expectingKey = false;
      i += 1;
      continue;
    }
    if (ch === ',') {
      if (top && top.kind === 'obj') {
        top.expectingKey = true;
        top.key = null;
      }
      i += 1;
      continue;
    }
    if (ch === '"') {
      let end = i + 1;
      while (end < n) {
        const c = rawLine[end];
        if (c === '\\') {
          end += 2;
        } else if (c === '"') {
          break;
        } else {
          end += 1;
        }
      }
      if (top && top.kind === 'obj' && top.expectingKey) {
        top.key = JSON.parse(rawLine.slice(i, end + 1));
      }
      i = end + 1;
      continue;
    }
    if (ch === '-' || (ch >= '0' && ch <= '9')) {
      let end = i + 1;
      while (end < n && /[0-9eE.+\-]/.test(rawLine[end])) {
        end += 1;
      }
      const token = rawLine.slice(i, end);
      if (top && !top.opaque) {
        const isEventSeq =
          stack.length === 2 &&
          stack[0].kind === 'obj' &&
          stack[0].key === 'event' &&
          stack[1].kind === 'obj' &&
          !stack[1].expectingKey &&
          stack[1].key === 'seq';
        const isInt64Scalar = top.kind === 'obj' && !top.expectingKey && PROTO_INT64_KEYS.has(top.key);
        const isInt64ArrayItem = top.kind === 'arr' && PROTO_INT64_ARRAY_KEYS.has(top.key);
        if (isInt64Scalar || isInt64ArrayItem) {
          if (/^-?(0|[1-9]\d*)$/.test(token)) {
            const big = BigInt(token);
            if (big < INT64_MIN_BIG || big > INT64_MAX_BIG) {
              errors.push(`${label}.${top.key}: integer ${token} exceeds signed int64 range`);
            } else if (isEventSeq) {
              eventSeq = big;
            }
          } else {
            const num = Number(token);
            if (!Number.isFinite(num) || num < -INT64_FLOAT_LIMIT || num >= INT64_FLOAT_LIMIT) {
              errors.push(`${label}.${top.key}: integer ${token} exceeds signed int64 range`);
            } else if (isEventSeq && Number.isSafeInteger(num)) {
              eventSeq = BigInt(num);
            }
          }
        }
      }
      i = end;
      continue;
    }
    // true / false / null
    while (i < n && /[a-zA-Z]/.test(rawLine[i])) {
      i += 1;
    }
  }
  return { eventSeq };
}

function checkProtoInt32Ranges(root, label, errors) {
  const stack = [{ node: root, path: label }];
  while (stack.length > 0) {
    const { node, path: curPath } = stack.pop();
    if (!node || typeof node !== 'object') continue;
    if (Array.isArray(node)) {
      for (let i = 0; i < node.length; i += 1) {
        stack.push({ node: node[i], path: `${curPath}[${i}]` });
      }
      continue;
    }
    for (const [k, v] of Object.entries(node)) {
      if (OPAQUE_DICT_KEYS.has(k)) continue;
      const nextPath = `${curPath}.${k}`;
      if (PROTO_INT32_KEYS.has(k) && typeof v === 'number') {
        if (v < INT32_MIN || v > INT32_MAX) {
          errors.push(`${nextPath}: integer ${v} exceeds signed int32 range`);
        }
      } else if (v && typeof v === 'object') {
        stack.push({ node: v, path: nextPath });
      }
    }
  }
}

function checkTokenInclusivity(metrics, label, errors, isFinal = false) {
  if (!isPlainObject(metrics)) return;
  const inputKey = isFinal ? 'total_input_tokens' : 'input_tokens';
  const outputKey = isFinal ? 'total_output_tokens' : 'output_tokens';
  const cacheReadKey = isFinal ? 'total_cache_read_tokens' : 'cache_read_tokens';
  const cacheWriteKey = isFinal ? 'total_cache_write_tokens' : 'cache_write_tokens';
  const reasoningKey = isFinal ? 'total_reasoning_tokens' : 'reasoning_tokens';

  const hasCache = metrics[cacheReadKey] !== undefined || metrics[cacheWriteKey] !== undefined;
  if (hasCache && metrics[inputKey] === undefined) {
    errors.push(
      `${label}: ${inputKey} is required when ${cacheReadKey} or ${cacheWriteKey} is set`
    );
  } else if (typeof metrics[inputKey] === 'number') {
    const cacheSum =
      (typeof metrics[cacheReadKey] === 'number' ? metrics[cacheReadKey] : 0) +
      (typeof metrics[cacheWriteKey] === 'number' ? metrics[cacheWriteKey] : 0);
    if (hasCache && metrics[inputKey] < cacheSum) {
      errors.push(
        `${label}: ${inputKey} (${metrics[inputKey]}) < ${cacheReadKey} + ${cacheWriteKey} (${cacheSum})`
      );
    }
  }
  const hasReasoning = metrics[reasoningKey] !== undefined;
  if (hasReasoning && metrics[outputKey] === undefined) {
    errors.push(`${label}: ${outputKey} is required when ${reasoningKey} is set`);
  } else if (
    typeof metrics[outputKey] === 'number' &&
    typeof metrics[reasoningKey] === 'number' &&
    metrics[outputKey] < metrics[reasoningKey]
  ) {
    errors.push(
      `${label}: ${outputKey} (${metrics[outputKey]}) < ${reasoningKey} (${metrics[reasoningKey]})`
    );
  }
  if (Array.isArray(metrics.granular)) {
    for (let i = 0; i < metrics.granular.length; i += 1) {
      checkTokenInclusivity(metrics.granular[i], `${label}.granular[${i}]`, errors, false);
    }
  }
}

function checkCanonicalMetrics(canonical, label, errors) {
  if (!isPlainObject(canonical)) return;
  if (isPlainObject(canonical.subagent) && isPlainObject(canonical.subagent.usage)) {
    checkTokenInclusivity(canonical.subagent.usage, `${label}.subagent.usage`, errors, true);
  }
  if (isPlainObject(canonical.multi) && Array.isArray(canonical.multi.actions)) {
    for (let i = 0; i < canonical.multi.actions.length; i += 1) {
      checkCanonicalMetrics(canonical.multi.actions[i], `${label}.multi.actions[${i}]`, errors);
    }
  }
}

const EXT_NAMESPACE_RDNS_RE = /^[A-Za-z][A-Za-z0-9-]*(?:\.[A-Za-z0-9][A-Za-z0-9_-]*)+$/;
const EXT_NAMESPACE_URI_RE =
  /^[A-Za-z][A-Za-z0-9+.-]*:(?:%[0-9A-Fa-f]{2}|[A-Za-z0-9\-._~:/?[\]@!$&'()*+,;=])+(?:#(?:%[0-9A-Fa-f]{2}|[A-Za-z0-9\-._~:/?@!$&'()*+,;=])*)?$/;

function isValidExtensionNamespace(ns) {
  return typeof ns === 'string' && (EXT_NAMESPACE_RDNS_RE.test(ns) || EXT_NAMESPACE_URI_RE.test(ns));
}

function checkExtensionNamespaces(root, label, errors) {
  if (isPlainObject(root) && root.type === 'extension' && isPlainObject(root.extension)) {
    const ns = root.extension.namespace;
    if (typeof ns === 'string' && !isValidExtensionNamespace(ns)) {
      errors.push(
        `${label}.extension.namespace: invalid extension namespace ${JSON.stringify(ns)}; expected reverse-DNS domain or RFC 3986 URI`
      );
    }
  }
  const stack = [{ node: root, path: label }];
  while (stack.length > 0) {
    const { node, path: curPath } = stack.pop();
    if (!node || typeof node !== 'object') continue;
    if (Array.isArray(node)) {
      for (let i = 0; i < node.length; i += 1) {
        stack.push({ node: node[i], path: `${curPath}[${i}]` });
      }
      continue;
    }
    for (const [k, v] of Object.entries(node)) {
      if (k === 'extensions') {
        if (isPlainObject(v)) {
          for (const ns of Object.keys(v)) {
            if (!isValidExtensionNamespace(ns)) {
              errors.push(
                `${curPath}.extensions.${ns}: invalid extension namespace key ${JSON.stringify(ns)}; expected reverse-DNS domain or RFC 3986 URI`
              );
            }
          }
        }
        continue;
      }
      if (OPAQUE_DICT_KEYS.has(k)) continue;
      if (v && typeof v === 'object') {
        stack.push({ node: v, path: `${curPath}.${k}` });
      }
    }
  }
}

const KNOWN_DOCUMENT_META_KEYS = new Set([
  'schema_version',
  'document_type',
  'create_time',
  'manifest',
  'extensions',
]);

function stripUnknownMetaFields(text) {
  const lines = text.split(/\r?\n/);
  const firstIdx = lines.findIndex((l) => l.trim().length > 0);
  if (firstIdx === -1) return text;
  let obj;
  try {
    obj = JSON.parse(lines[firstIdx]);
  } catch {
    return text;
  }
  if (isPlainObject(obj) && obj.type === 'meta' && isPlainObject(obj.meta)) {
    const filteredMeta = {};
    for (const [k, v] of Object.entries(obj.meta)) {
      if (KNOWN_DOCUMENT_META_KEYS.has(k)) {
        filteredMeta[k] = v;
      }
    }
    lines[firstIdx] = JSON.stringify({ ...obj, meta: filteredMeta });
  }
  return lines.join('\n');
}

function validateV2Document(text, validateRecord, ajv, expectedMode = null, options = {}) {
  const effectiveText = options.allowUnknownMetaFields ? stripUnknownMetaFields(text) : text;
  const errors = [];
  const rawLines = effectiveText.split(/\r?\n/).filter((l) => l.trim().length > 0);
  if (rawLines.length === 0) {
    return ['Empty NDJSON document'];
  }

  let isNewerMinor = false;
  try {
    const firstParsed = JSON.parse(rawLines[0]);
    if (
      isPlainObject(firstParsed) &&
      firstParsed.type === 'meta' &&
      isPlainObject(firstParsed.meta) &&
      typeof firstParsed.meta.schema_version === 'string' &&
      NEWER_V2_MINOR_RE.test(firstParsed.meta.schema_version)
    ) {
      // Immutable spec/v2.0/schema/*.schema.json pins schema_version const "ATIF-v2.0" and
      // additionalProperties: false; for forward-compat ATIF-v2.<n> (n > 0) documents, validate
      // against the relaxed in-memory minor-version schema copy so required fields, types,
      // formats, bounds, closed document_type, and payload exclusivity stay enforced.
      isNewerMinor = true;
    }
  } catch {
    // Handled in the line-by-line JSON parse loop below.
  }

  const activeValidateRecord =
    isNewerMinor && validateRecord._minorValidator ? validateRecord._minorValidator : validateRecord;
  const activeAjv = isNewerMinor && validateRecord._minorAjv ? validateRecord._minorAjv : ajv;

  const records = [];
  for (let i = 0; i < rawLines.length; i += 1) {
    const lineNo = i + 1;
    let obj;
    try {
      obj = JSON.parse(rawLines[i]);
    } catch (err) {
      errors.push(`line ${lineNo}: invalid JSON (${err.message})`);
      continue;
    }
    if (!isPlainObject(obj)) {
      errors.push(`line ${lineNo}: expected JSON object record`);
      continue;
    }
    const ok = activeValidateRecord(obj);
    if (!ok) {
      errors.push(
        `line ${lineNo}: schema violation: ${activeAjv.errorsText(activeValidateRecord.errors)}`
      );
      continue;
    }
    checkProtoInt32Ranges(obj, `line ${lineNo}`, errors);
    const { eventSeq } = checkProtoInt64Literals(rawLines[i], `line ${lineNo}`, errors);
    checkExtensionNamespaces(obj, `line ${lineNo}`, errors);
    records.push({ lineNo, obj, eventSeq });
  }

  if (errors.length > 0) return errors;

  // Line 1 MUST be meta.
  const first = records[0].obj;
  if (first.type !== 'meta') {
    errors.push(`line 1: expected type "meta", got "${first.type}"`);
    return errors;
  }

  const docType = isPlainObject(first.meta) ? first.meta.document_type : undefined;
  if (docType !== 'events' && docType !== 'trajectories') {
    errors.push(`line 1: invalid document_type ${JSON.stringify(docType)}`);
    return errors;
  }
  if (expectedMode && docType !== expectedMode) {
    errors.push(`line 1: expected document_type "${expectedMode}", got "${docType}"`);
  }

  if (isPlainObject(first.meta) && isPlainObject(first.meta.manifest)) {
    const manifest = first.meta.manifest;
    if (Array.isArray(manifest.sessions)) {
      for (let i = 0; i < manifest.sessions.length; i += 1) {
        const sRec = manifest.sessions[i];
        if (isPlainObject(sRec) && isPlainObject(sRec.session) && isPlainObject(sRec.session.final_metrics)) {
          checkTokenInclusivity(
            sRec.session.final_metrics,
            `line 1 meta.manifest.sessions[${i}].session.final_metrics`,
            errors,
            true
          );
        }
      }
    }
    if (Array.isArray(manifest.trajectories)) {
      for (let i = 0; i < manifest.trajectories.length; i += 1) {
        const tRec = manifest.trajectories[i];
        if (
          isPlainObject(tRec) &&
          isPlainObject(tRec.trajectory) &&
          isPlainObject(tRec.trajectory.final_metrics)
        ) {
          checkTokenInclusivity(
            tRec.trajectory.final_metrics,
            `line 1 meta.manifest.trajectories[${i}].trajectory.final_metrics`,
            errors,
            true
          );
        }
      }
    }
  }

  const allowedBody =
    docType === 'events'
      ? new Set(['event', 'extension'])
      : new Set(['session', 'trajectory', 'step', 'extension']);

  // State tracking for cross-line normative invariants.
  const seenSessions = new Set();
  const trajectoriesSeenForSession = new Set();
  const seenTrajectories = new Map(); // trajectory_id -> { lineNo, trajectory, stepIds: [], actionIds: Set }
  const seenEventsByTraj = new Map(); // trajectory_id -> Set<event_id>
  const branchableEventsByTraj = new Map(); // trajectory_id -> Set<event_id> (non-trajectory/session events)
  const eventTrajStates = new Map(); // trajectory_id -> R2/R5/R7/R8/R9/R10 step-coalescing tracker
  let lastEventSeq = null;

  const R9_ALLOWED_STEP_KEYS = new Set(['source', 'metrics', 'stop_reason', 'step_id', 'event_ids']);
  const R9_EMPTY_LIST_OK_KEYS = new Set(['content', 'actions', 'citations']);

  function isR9LateMetricsOrStop(stepEv) {
    if (!isPlainObject(stepEv) || stepEv.source !== 'agent') return false;
    if (stepEv.metrics === undefined && stepEv.stop_reason === undefined) return false;
    if (stepEv.metrics === null && stepEv.stop_reason === null) return false;
    for (const [k, v] of Object.entries(stepEv)) {
      if (R9_ALLOWED_STEP_KEYS.has(k)) continue;
      if (R9_EMPTY_LIST_OK_KEYS.has(k) && Array.isArray(v) && v.length === 0) continue;
      return false;
    }
    return true;
  }

  function getEventTrajState(tid) {
    let st = eventTrajStates.get(tid);
    if (!st) {
      st = {
        actionOwnerStep: new Map(),
        stepDeclaredActions: new Map(),
        allDeclaredActions: new Set(),
        responseIdToStep: new Map(),
        pendingActionRefs: [],
        frozenUnresolvedRefs: [],
        nextStepToken: 1,
        currentStepToken: null,
        currentStepSource: null,
        currentStepResponseId: null,
        currentStepHasStopReason: false,
        currentStepObserved: false,
        lastAgentStepToken: null,
        headEventId: null,
        snapshots: new Map(),
        displacedTips: [],
        actionDeclEvent: new Map(),
      };
      eventTrajStates.set(tid, st);
    }
    return st;
  }

  function findDisplacedTipForEvent(st, declId) {
    const visited = new Set();
    let curr = st.headEventId;
    while (curr && !visited.has(curr)) {
      visited.add(curr);
      const snap = st.snapshots.get(curr);
      if (!snap) break;
      curr = snap.parentEventId;
    }
    for (let idx = 0; idx < st.displacedTips.length; idx += 1) {
      curr = st.displacedTips[idx];
      while (curr && !visited.has(curr)) {
        if (curr === declId) return idx;
        visited.add(curr);
        const snap = st.snapshots.get(curr);
        if (!snap) break;
        curr = snap.parentEventId;
      }
    }
    return -1;
  }

  function restoreEventBranchState(st, afterId) {
    for (const ref of st.pendingActionRefs) {
      const stepActs = st.stepDeclaredActions.get(ref.stepToken);
      if (!stepActs || !stepActs.has(ref.actionId)) {
        st.frozenUnresolvedRefs.push({ lineNo: ref.lineNo, actionId: ref.actionId, pi: ref.pi });
      }
    }
    const targetSnapId = afterId && st.snapshots.has(afterId) ? afterId : null;
    if (st.headEventId !== null && st.headEventId !== targetSnapId) {
      st.displacedTips.push(st.headEventId);
    }
    st.actionOwnerStep.clear();
    st.stepDeclaredActions.clear();
    st.responseIdToStep.clear();
    st.pendingActionRefs = [];
    if (!afterId || !st.snapshots.has(afterId)) {
      st.currentStepToken = null;
      st.currentStepSource = null;
      st.currentStepResponseId = null;
      st.currentStepHasStopReason = false;
      st.currentStepObserved = false;
      st.lastAgentStepToken = null;
      st.headEventId = null;
      return;
    }
    const snap = st.snapshots.get(afterId);
    st.currentStepToken = snap.currentStepToken;
    st.currentStepSource = snap.currentStepSource;
    st.currentStepResponseId = snap.currentStepResponseId;
    st.currentStepHasStopReason = snap.currentStepHasStopReason;
    st.currentStepObserved = snap.currentStepObserved;
    st.lastAgentStepToken = snap.lastAgentStepToken;
    st.headEventId = afterId;

    const chain = [];
    let curId = afterId;
    const visited = new Set();
    while (curId && !visited.has(curId)) {
      visited.add(curId);
      const node = st.snapshots.get(curId);
      if (!node) break;
      chain.push(node);
      curId = node.parentEventId;
    }
    for (let idx = chain.length - 1; idx >= 0; idx -= 1) {
      const node = chain[idx];
      for (const [aid, tok] of node.addedActions) {
        st.actionOwnerStep.set(aid, tok);
        if (!st.stepDeclaredActions.has(tok)) {
          st.stepDeclaredActions.set(tok, new Set());
        }
        st.stepDeclaredActions.get(tok).add(aid);
      }
      if (node.addedResponse) {
        st.responseIdToStep.set(node.addedResponse[0], node.addedResponse[1]);
      }
      for (const ref of node.addedActionRefs) {
        st.pendingActionRefs.push(ref);
      }
    }
  }

  function resolveAgentStepToken(st, respId, addedRespBox, stepSource = 'agent') {
    if (respId !== null && st.responseIdToStep.has(respId)) {
      return st.responseIdToStep.get(respId);
    }
    if (
      st.currentStepToken !== null &&
      st.currentStepSource === 'agent' &&
      !st.currentStepObserved &&
      ((respId !== null && respId === st.currentStepResponseId) ||
        (respId === null && !st.currentStepHasStopReason))
    ) {
      return st.currentStepToken;
    }
    const token = st.nextStepToken;
    st.nextStepToken += 1;
    st.currentStepToken = token;
    st.currentStepSource = stepSource;
    st.currentStepResponseId = respId;
    st.currentStepHasStopReason = false;
    st.currentStepObserved = false;
    if (stepSource === 'agent') {
      st.lastAgentStepToken = token;
    }
    if (respId !== null) {
      st.responseIdToStep.set(respId, token);
      addedRespBox.value = [respId, token];
    }
    return token;
  }

  for (let i = 1; i < records.length; i += 1) {
    const { lineNo, obj, eventSeq } = records[i];
    if (obj.type === 'meta') {
      errors.push(`line ${lineNo}: duplicate "meta" record not allowed`);
      continue;
    }
    if (!KNOWN_V2_RECORD_TYPES.has(obj.type)) {
      if (!isNewerMinor) {
        errors.push(`line ${lineNo}: unknown record type "${obj.type}"`);
      }
      continue;
    }
    if (!allowedBody.has(obj.type)) {
      errors.push(`line ${lineNo}: record type "${obj.type}" is not allowed in "${docType}" documents`);
      continue;
    }

    if (docType === 'events' && obj.type === 'event') {
      const ev = obj.event;
      if (!isPlainObject(ev)) {
        errors.push(`line ${lineNo}: "event" record requires an object "event" payload`);
        continue;
      }
      if (eventSeq !== null && eventSeq >= 1n && eventSeq <= INT64_MAX_BIG) {
        if (lastEventSeq !== null && eventSeq < lastEventSeq) {
          errors.push(
            `line ${lineNo}: event.seq (${eventSeq}) decreases below previous event.seq (${lastEventSeq})`
          );
        } else {
          lastEventSeq = eventSeq;
        }
      }
      const tid = obj.trajectory_id ?? `__session__:${obj.session_id}`;
      if (!seenEventsByTraj.has(tid)) seenEventsByTraj.set(tid, new Set());
      if (!branchableEventsByTraj.has(tid)) branchableEventsByTraj.set(tid, new Set());
      const seenEvs = seenEventsByTraj.get(tid);
      const branchableEvs = branchableEventsByTraj.get(tid);

      if (isPlainObject(ev.branch) && ev.branch.after_event_id !== undefined) {
        if (!branchableEvs.has(ev.branch.after_event_id)) {
          errors.push(
            `line ${lineNo}: event.branch.after_event_id "${ev.branch.after_event_id}" does not reference an earlier step/action/branch event in "${tid}"`
          );
        }
      }
      const isDuplicateEv = typeof ev.event_id === 'string' && seenEvs.has(ev.event_id);
      if (typeof ev.event_id === 'string' && !isDuplicateEv) {
        seenEvs.add(ev.event_id);
        if (ev.trajectory === undefined && ev.session === undefined) {
          branchableEvs.add(ev.event_id);
        }
      }

      if (typeof obj.trajectory_id === 'string' && obj.trajectory_id.length > 0) {
        const st = getEventTrajState(obj.trajectory_id);
        if (
          ev.branch !== undefined &&
          ev.action === undefined &&
          ev.trajectory === undefined &&
          ev.session === undefined
        ) {
          const afterId =
            isPlainObject(ev.branch) && typeof ev.branch.after_event_id === 'string'
              ? ev.branch.after_event_id
              : null;
          restoreEventBranchState(st, afterId);
        }
        const parentForSnap = st.headEventId;
        const addedActions = [];
        const addedRespBox = { value: null };
        const addedActionRefs = [];
        const respId =
          typeof ev.response_id === 'string' && ev.response_id.length > 0 ? ev.response_id : null;
        if (isPlainObject(ev.step)) {
          let stepToken = null;
          if (ev.step.source === 'user' || ev.step.source === 'system') {
            stepToken = st.nextStepToken;
            st.nextStepToken += 1;
            st.currentStepToken = null;
            st.currentStepSource = null;
            st.currentStepResponseId = null;
            st.currentStepHasStopReason = false;
            st.currentStepObserved = false;
          } else if (respId !== null && st.responseIdToStep.has(respId)) {
            stepToken = st.responseIdToStep.get(respId);
            if (stepToken === st.currentStepToken && typeof ev.step.stop_reason === 'string') {
              st.currentStepHasStopReason = true;
            }
          } else if (isR9LateMetricsOrStop(ev.step)) {
            stepToken = st.lastAgentStepToken;
            if (stepToken !== null) {
              if (respId !== null && !st.responseIdToStep.has(respId)) {
                st.responseIdToStep.set(respId, stepToken);
                addedRespBox.value = [respId, stepToken];
              }
              if (stepToken === st.currentStepToken && typeof ev.step.stop_reason === 'string') {
                st.currentStepHasStopReason = true;
              }
            }
          } else {
            const stepSource = typeof ev.step.source === 'string' ? ev.step.source : 'agent';
            stepToken = resolveAgentStepToken(st, respId, addedRespBox, stepSource);
            if (respId !== null) {
              if (!st.responseIdToStep.has(respId)) {
                st.responseIdToStep.set(respId, stepToken);
                addedRespBox.value = [respId, stepToken];
              }
              if (stepToken === st.currentStepToken && st.currentStepResponseId === null) {
                st.currentStepResponseId = respId;
              }
            }
            if (stepToken === st.currentStepToken && typeof ev.step.stop_reason === 'string') {
              st.currentStepHasStopReason = true;
            }
          }
          if (stepToken !== null) {
            if (!st.stepDeclaredActions.has(stepToken)) {
              st.stepDeclaredActions.set(stepToken, new Set());
            }
            const stepActs = st.stepDeclaredActions.get(stepToken);
            if (Array.isArray(ev.step.actions)) {
              const seenInEvent = new Set();
              for (const act of ev.step.actions) {
                if (!isPlainObject(act) || typeof act.action_id !== 'string') continue;
                const owner = st.actionOwnerStep.get(act.action_id);
                if (seenInEvent.has(act.action_id) || (owner !== undefined && owner !== stepToken)) {
                  errors.push(
                    `line ${lineNo}: duplicate-action-id "${act.action_id}" across distinct steps in trajectory "${obj.trajectory_id}"`
                  );
                } else {
                  if (owner === undefined) {
                    addedActions.push([act.action_id, stepToken]);
                  }
                  st.actionOwnerStep.set(act.action_id, stepToken);
                  stepActs.add(act.action_id);
                }
                seenInEvent.add(act.action_id);
                st.allDeclaredActions.add(act.action_id);
              }
            }
            if (Array.isArray(ev.step.content)) {
              for (let pi = 0; pi < ev.step.content.length; pi += 1) {
                const part = ev.step.content[pi];
                if (
                  isPlainObject(part) &&
                  typeof part.action_id === 'string' &&
                  part.action_id.length > 0 &&
                  !stepActs.has(part.action_id)
                ) {
                  const refEntry = { lineNo, stepToken, actionId: part.action_id, pi };
                  st.pendingActionRefs.push(refEntry);
                  addedActionRefs.push(refEntry);
                }
              }
            }
          }
        }
        let isDisplacedActionUpdate = false;
        let displacedActionId = null;
        if (
          isPlainObject(ev.action) &&
          typeof ev.action.action_id === 'string' &&
          ev.action.action_id.length > 0
        ) {
          const owner = st.actionOwnerStep.get(ev.action.action_id);
          if (owner !== undefined) {
            if (owner === st.currentStepToken) st.currentStepObserved = true;
            if (!st.stepDeclaredActions.has(owner)) {
              st.stepDeclaredActions.set(owner, new Set());
            }
            st.stepDeclaredActions.get(owner).add(ev.action.action_id);
          } else if (st.allDeclaredActions.has(ev.action.action_id)) {
            // Late { action } update for a displaced branch routes onto that branch's tip
            // without opening a phantom trunk step or advancing trunk headEventId.
            isDisplacedActionUpdate = true;
            displacedActionId = ev.action.action_id;
          } else {
            const stepToken = resolveAgentStepToken(st, respId, addedRespBox, 'agent');
            st.actionOwnerStep.set(ev.action.action_id, stepToken);
            if (!st.stepDeclaredActions.has(stepToken)) {
              st.stepDeclaredActions.set(stepToken, new Set());
            }
            st.stepDeclaredActions.get(stepToken).add(ev.action.action_id);
            addedActions.push([ev.action.action_id, stepToken]);
          }
          st.allDeclaredActions.add(ev.action.action_id);
        }
        const isOffPrevPatch =
          (ev.trajectory !== undefined || ev.session !== undefined) &&
          ev.step === undefined &&
          ev.action === undefined &&
          ev.branch === undefined;
        if (
          !isOffPrevPatch &&
          !isDisplacedActionUpdate &&
          typeof ev.event_id === 'string' &&
          ev.event_id.length > 0 &&
          !isDuplicateEv &&
          !st.snapshots.has(ev.event_id)
        ) {
          st.snapshots.set(ev.event_id, {
            parentEventId: parentForSnap,
            currentStepToken: st.currentStepToken,
            currentStepSource: st.currentStepSource,
            currentStepResponseId: st.currentStepResponseId,
            currentStepHasStopReason: st.currentStepHasStopReason,
            currentStepObserved: st.currentStepObserved,
            lastAgentStepToken: st.lastAgentStepToken,
            addedActions,
            addedResponse: addedRespBox.value,
            addedActionRefs,
          });
          for (const [aid, tok] of addedActions) {
            st.actionDeclEvent.set(aid, [ev.event_id, tok]);
          }
          st.headEventId = ev.event_id;
        } else if (
          isDisplacedActionUpdate &&
          displacedActionId !== null &&
          typeof ev.event_id === 'string' &&
          ev.event_id.length > 0 &&
          !isDuplicateEv &&
          !st.snapshots.has(ev.event_id)
        ) {
          const declInfo = st.actionDeclEvent.get(displacedActionId);
          if (declInfo !== undefined) {
            const [declEvId, declStepToken] = declInfo;
            const tipIdx = findDisplacedTipForEvent(st, declEvId);
            if (tipIdx !== -1) {
              const tipId = st.displacedTips[tipIdx];
              const tipSnap = st.snapshots.get(tipId);
              st.snapshots.set(ev.event_id, {
                parentEventId: tipId,
                currentStepToken: tipSnap.currentStepToken,
                currentStepSource: tipSnap.currentStepSource,
                currentStepResponseId: tipSnap.currentStepResponseId,
                currentStepHasStopReason: tipSnap.currentStepHasStopReason,
                currentStepObserved:
                  tipSnap.currentStepObserved || declStepToken === tipSnap.currentStepToken,
                lastAgentStepToken: tipSnap.lastAgentStepToken,
                addedActions: [],
                addedResponse: null,
                addedActionRefs: [],
              });
              st.displacedTips[tipIdx] = ev.event_id;
            }
          }
        }
      }

      if (isPlainObject(ev.session) && isPlainObject(ev.session.final_metrics)) {
        checkTokenInclusivity(
          ev.session.final_metrics,
          `line ${lineNo} event.session.final_metrics`,
          errors,
          true
        );
      }
      if (isPlainObject(ev.trajectory) && isPlainObject(ev.trajectory.final_metrics)) {
        checkTokenInclusivity(
          ev.trajectory.final_metrics,
          `line ${lineNo} event.trajectory.final_metrics`,
          errors,
          true
        );
      }
      if (isPlainObject(ev.step)) {
        if (isPlainObject(ev.step.metrics)) {
          checkTokenInclusivity(ev.step.metrics, `line ${lineNo} event.step.metrics`, errors);
        }
        if (Array.isArray(ev.step.actions)) {
          for (const act of ev.step.actions) {
            if (!isPlainObject(act)) continue;
            if (isPlainObject(act.metrics)) {
              checkTokenInclusivity(
                act.metrics,
                `line ${lineNo} event.step.actions(${act.action_id ?? ''}).metrics`,
                errors
              );
            }
            if (isPlainObject(act.canonical)) {
              checkCanonicalMetrics(
                act.canonical,
                `line ${lineNo} event.step.actions(${act.action_id ?? ''}).canonical`,
                errors
              );
            }
          }
        }
      }
      if (isPlainObject(ev.action)) {
        if (isPlainObject(ev.action.metrics)) {
          checkTokenInclusivity(ev.action.metrics, `line ${lineNo} event.action.metrics`, errors);
        }
        if (isPlainObject(ev.action.canonical)) {
          checkCanonicalMetrics(
            ev.action.canonical,
            `line ${lineNo} event.action.canonical`,
            errors
          );
        }
      }
    }

    if (docType === 'trajectories') {
      if (obj.type === 'session') {
        if (seenSessions.has(obj.session_id)) {
          errors.push(`line ${lineNo}: duplicate session_id "${obj.session_id}"`);
        }
        if (trajectoriesSeenForSession.has(obj.session_id)) {
          errors.push(
            `line ${lineNo}: "session" row for "${obj.session_id}" must precede all "trajectory" rows for that session`
          );
        }
        if (isPlainObject(obj.session) && isPlainObject(obj.session.final_metrics)) {
          checkTokenInclusivity(
            obj.session.final_metrics,
            `line ${lineNo} session.final_metrics`,
            errors,
            true
          );
        }
        seenSessions.add(obj.session_id);
      } else if (obj.type === 'trajectory') {
        if (obj.session_id) trajectoriesSeenForSession.add(obj.session_id);
        if (seenTrajectories.has(obj.trajectory_id)) {
          errors.push(`line ${lineNo}: duplicate trajectory_id "${obj.trajectory_id}"`);
          continue;
        }
        const t = obj.trajectory;
        if (!isPlainObject(t)) {
          errors.push(`line ${lineNo}: "trajectory" record requires an object "trajectory" payload`);
          continue;
        }
        if (isPlainObject(t.final_metrics)) {
          checkTokenInclusivity(t.final_metrics, `line ${lineNo} trajectory.final_metrics`, errors, true);
        }
        if (t.parent_trajectory_id === undefined) {
          if (t.trajectory_depth !== undefined && t.trajectory_depth !== 0) {
            errors.push(
              `line ${lineNo}: root trajectory "${obj.trajectory_id}" must have trajectory_depth == 0 when supplied (got ${t.trajectory_depth})`
            );
          }
          if (Array.isArray(t.ancestor_trajectory_ids) && t.ancestor_trajectory_ids.length > 0) {
            errors.push(
              `line ${lineNo}: root trajectory "${obj.trajectory_id}" must have empty ancestor_trajectory_ids when supplied`
            );
          }
        }
        if (t.parent_steps_excluded === true) {
          if (!t.parent_trajectory_id || !seenTrajectories.has(t.parent_trajectory_id)) {
            errors.push(
              `line ${lineNo}: parent_steps_excluded=true requires parent_trajectory_id "${t.parent_trajectory_id ?? ''}" earlier in the same file`
            );
          }
        }
        if (t.step_count === 0 && t.first_step_id !== undefined) {
          errors.push(`line ${lineNo}: first_step_id must be omitted when step_count == 0`);
        }
        if (Array.isArray(t.environments)) {
          const envNames = new Set();
          for (let ei = 0; ei < t.environments.length; ei += 1) {
            const env = t.environments[ei];
            if (!isPlainObject(env)) continue;
            const ename = env.name;
            if (t.environments.length > 1 && !ename) {
              errors.push(`line ${lineNo}: environments[${ei}].name is required when >1 environment is declared`);
            } else if (ename) {
              if (envNames.has(ename)) {
                errors.push(`line ${lineNo}: duplicate environments[${ei}].name "${ename}"`);
              }
              envNames.add(ename);
            }
          }
        }
        seenTrajectories.set(obj.trajectory_id, {
          lineNo,
          trajectory: t,
          stepIds: [],
          actionIds: new Set(),
        });
      } else if (obj.type === 'step') {
        const entry = seenTrajectories.get(obj.trajectory_id);
        if (!entry) {
          errors.push(
            `line ${lineNo}: "step" row for "${obj.trajectory_id}" appeared before its "trajectory" row`
          );
          continue;
        }
        const stObj = obj.step;
        if (!isPlainObject(stObj)) {
          errors.push(`line ${lineNo}: "step" record requires an object "step" payload`);
          continue;
        }
        const sid = stObj.step_id;
        if (entry.stepIds.length > 0) {
          const prev = entry.stepIds[entry.stepIds.length - 1];
          if (sid !== prev + 1) {
            errors.push(
              `line ${lineNo}: non-contiguous step_id ${sid} after ${prev} in trajectory "${obj.trajectory_id}"`
            );
          }
        } else if (entry.trajectory.first_step_id !== undefined && sid !== entry.trajectory.first_step_id) {
          errors.push(
            `line ${lineNo}: first step_id ${sid} does not match trajectory.first_step_id ${entry.trajectory.first_step_id}`
          );
        } else if (entry.trajectory.parent_steps_excluded !== true && entry.trajectory.first_step_id === undefined && sid !== 1) {
          errors.push(
            `line ${lineNo}: first step_id must be 1 for non-delta trajectory "${obj.trajectory_id}" (got ${sid})`
          );
        }
        entry.stepIds.push(sid);

        if (isPlainObject(stObj.metrics)) {
          checkTokenInclusivity(stObj.metrics, `line ${lineNo} step.metrics`, errors);
        }
        const stepActionIds = new Set();
        if (Array.isArray(stObj.actions)) {
          for (const action of stObj.actions) {
            if (!isPlainObject(action)) continue;
            if (entry.actionIds.has(action.action_id)) {
              errors.push(
                `line ${lineNo}: duplicate-action-id "${action.action_id}" within trajectory "${obj.trajectory_id}"`
              );
            }
            entry.actionIds.add(action.action_id);
            stepActionIds.add(action.action_id);
            if (isPlainObject(action.metrics)) {
              checkTokenInclusivity(action.metrics, `line ${lineNo} action(${action.action_id}).metrics`, errors);
            }
            if (isPlainObject(action.canonical)) {
              checkCanonicalMetrics(
                action.canonical,
                `line ${lineNo} action(${action.action_id}).canonical`,
                errors
              );
            }
          }
        }
        if (Array.isArray(stObj.content)) {
          for (let pi = 0; pi < stObj.content.length; pi += 1) {
            const part = stObj.content[pi];
            if (isPlainObject(part) && typeof part.action_id === 'string' && !stepActionIds.has(part.action_id)) {
              errors.push(
                `line ${lineNo}: step.content[${pi}].action_id "${part.action_id}" not found in step.actions`
              );
            }
          }
        }
      }
    }
  }

  if (docType === 'events') {
    for (const [tid, st] of eventTrajStates.entries()) {
      const emittedRefs = new Set();
      for (const ref of st.frozenUnresolvedRefs) {
        const key = `${ref.lineNo}:${ref.pi}:${ref.actionId}`;
        if (emittedRefs.has(key)) continue;
        emittedRefs.add(key);
        errors.push(
          `line ${ref.lineNo}: event.step.content[${ref.pi}].action_id "${ref.actionId}" not declared in the same logical step of trajectory "${tid}"`
        );
      }
      for (const ref of st.pendingActionRefs) {
        const stepActs = st.stepDeclaredActions.get(ref.stepToken);
        if (!stepActs || !stepActs.has(ref.actionId)) {
          const key = `${ref.lineNo}:${ref.pi}:${ref.actionId}`;
          if (emittedRefs.has(key)) continue;
          emittedRefs.add(key);
          errors.push(
            `line ${ref.lineNo}: event.step.content[${ref.pi}].action_id "${ref.actionId}" not declared in the same logical step of trajectory "${tid}"`
          );
        }
      }
    }
  }

  if (docType === 'trajectories') {
    for (const [tid, entry] of seenTrajectories.entries()) {
      if (
        isPlainObject(entry.trajectory) &&
        entry.trajectory.step_count !== undefined &&
        entry.trajectory.step_count !== entry.stepIds.length
      ) {
        errors.push(
          `trajectory "${tid}": declared step_count (${entry.trajectory.step_count}) != serialized step rows (${entry.stepIds.length})`
        );
      }
    }
    const color = new Map();
    const cyclicNodes = new Set();
    for (const startTid of seenTrajectories.keys()) {
      if ((color.get(startTid) ?? 0) !== 0) continue;
      const visitedOrder = [];
      const visitIndex = new Map();
      let cur = startTid;
      while (cur && seenTrajectories.has(cur)) {
        const state = color.get(cur) ?? 0;
        if (state === 2) break;
        if (state === 1) {
          for (let ci = visitIndex.get(cur); ci < visitedOrder.length; ci += 1) {
            cyclicNodes.add(visitedOrder[ci]);
          }
          errors.push(`trajectory "${cur}": cycle detected in parent_trajectory_id lineage`);
          break;
        }
        color.set(cur, 1);
        visitIndex.set(cur, visitedOrder.length);
        visitedOrder.push(cur);
        const curEntry = seenTrajectories.get(cur);
        cur = isPlainObject(curEntry?.trajectory) ? curEntry.trajectory.parent_trajectory_id : undefined;
      }
      for (const node of visitedOrder) {
        color.set(node, 2);
      }
    }

    const effMaxCache = new Map();
    const effVisiting = new Set();
    function effectiveContiguousMax(tid) {
      if (effMaxCache.has(tid)) return effMaxCache.get(tid);
      if (effVisiting.has(tid) || cyclicNodes.has(tid)) return 0;
      const entry = seenTrajectories.get(tid);
      if (!entry || !isPlainObject(entry.trajectory)) return 0;
      effVisiting.add(tid);
      let res = 0;
      const t = entry.trajectory;
      if (t.parent_steps_excluded !== true) {
        if (entry.stepIds.length > 0 && entry.stepIds[0] === 1) {
          let last = 1;
          for (let si = 1; si < entry.stepIds.length; si += 1) {
            if (entry.stepIds[si] !== last + 1) break;
            last = entry.stepIds[si];
          }
          res = last;
        }
      } else {
        const parentId = t.parent_trajectory_id;
        if (parentId && seenTrajectories.has(parentId) && !cyclicNodes.has(parentId)) {
          const parentMax = effectiveContiguousMax(parentId);
          const prefixEnd =
            entry.stepIds.length > 0
              ? entry.stepIds[0] - 1
              : t.first_step_id !== undefined
                ? t.first_step_id - 1
                : t.parent_step_id ?? 0;
          if (prefixEnd <= parentMax) {
            if (entry.stepIds.length > 0 && entry.stepIds[0] === prefixEnd + 1) {
              let last = entry.stepIds[0];
              for (let si = 1; si < entry.stepIds.length; si += 1) {
                if (entry.stepIds[si] !== last + 1) break;
                last = entry.stepIds[si];
              }
              res = last;
            } else {
              res = prefixEnd;
            }
          } else {
            res = parentMax;
          }
        }
      }
      effVisiting.delete(tid);
      effMaxCache.set(tid, res);
      return res;
    }

    for (const [tid, entry] of seenTrajectories.entries()) {
      const t = entry.trajectory;
      if (!isPlainObject(t) || t.parent_steps_excluded !== true || cyclicNodes.has(tid)) continue;
      const parentId = t.parent_trajectory_id;
      if (!parentId || !seenTrajectories.has(parentId) || cyclicNodes.has(parentId)) continue;
      const prefixEnd =
        entry.stepIds.length > 0
          ? entry.stepIds[0] - 1
          : t.first_step_id !== undefined
            ? t.first_step_id - 1
            : t.parent_step_id ?? 0;
      if (prefixEnd <= 0) continue;
      const parentMax = effectiveContiguousMax(parentId);
      if (prefixEnd > parentMax) {
        errors.push(
          `trajectory "${tid}": Delta child requires inherited steps 1..${prefixEnd} from parent "${parentId}", but parent chain only supplies 1..${parentMax}`
        );
      }
    }
  }

  return errors;
}

// ---------------------------------------------------------------------------
// 5. ATIF v1.x Document Validator (for conformance/v1/*)
// Checks keys against the union of v1.x fields while version-gating
// `session_id` (<= 1.6), `subagent_trajectory_ref` resolvability/lookup (>= 1.7),
// and `audio` ContentPart (>= 1.8).
// ---------------------------------------------------------------------------

const V1_TRAJECTORY_KEYS = new Set([
  'schema_version',
  'session_id',
  'trajectory_id',
  'agent',
  'steps',
  'notes',
  'final_metrics',
  'continued_trajectory_ref',
  'extra',
  'subagent_trajectories',
]);
const V1_AGENT_KEYS = new Set(['name', 'version', 'model_name', 'tool_definitions', 'extra']);
const V1_FINAL_METRICS_KEYS = new Set([
  'total_prompt_tokens',
  'total_completion_tokens',
  'total_cached_tokens',
  'total_cost_usd',
  'total_steps',
  'extra',
]);
const V1_STEP_KEYS = new Set([
  'step_id',
  'timestamp',
  'source',
  'model_name',
  'reasoning_effort',
  'message',
  'reasoning_content',
  'tool_calls',
  'observation',
  'metrics',
  'is_copied_context',
  'llm_call_count',
  'extra',
]);
const V1_AGENT_ONLY_STEP_FIELDS = [
  'model_name',
  'reasoning_effort',
  'reasoning_content',
  'tool_calls',
  'metrics',
];
const V1_TOOL_CALL_KEYS = new Set(['tool_call_id', 'function_name', 'arguments', 'extra']);
const V1_METRICS_KEYS = new Set([
  'prompt_tokens',
  'completion_tokens',
  'cached_tokens',
  'cost_usd',
  'prompt_token_ids',
  'completion_token_ids',
  'logprobs',
  'extra',
]);
const V1_OBSERVATION_KEYS = new Set(['results']);
const V1_OBSERVATION_RESULT_KEYS = new Set([
  'source_call_id',
  'content',
  'subagent_trajectory_ref',
  'extra',
]);
const V1_SUBAGENT_REF_KEYS = new Set(['trajectory_id', 'session_id', 'trajectory_path', 'extra']);
const V1_CONTENT_PART_KEYS = new Set(['type', 'text', 'source']);
const V1_IMAGE_SOURCE_KEYS = new Set(['media_type', 'path']);
const V1_AUDIO_SOURCE_KEYS = new Set(['media_type', 'path', 'duration_sec']);
const V1_IMAGE_MEDIA_TYPES = new Set(['image/jpeg', 'image/png', 'image/gif', 'image/webp']);
const V1_AUDIO_MEDIA_TYPES = new Set([
  'audio/wav',
  'audio/mpeg',
  'audio/mp4',
  'audio/aac',
  'audio/ogg',
  'audio/flac',
  'audio/webm',
  'audio/aiff',
]);
const V1_AUDIO_MEDIA_TYPE_ALIASES = new Set([
  'audio/mp3',
  'audio/mpga',
  'audio/x-mpeg',
  'audio/x-wav',
  'audio/wave',
  'audio/vnd.wave',
  'audio/x-m4a',
  'audio/m4a',
  'audio/x-aac',
  'audio/x-flac',
  'audio/x-aiff',
]);
const V1_URL_SCHEME_RE = /^[a-zA-Z][a-zA-Z0-9+.-]*:\/\/.+/;
const V1_ISO_TIMESTAMP_RE =
  /^\d{4}-\d{2}-\d{2}(?:[T ]\d{2}:\d{2}(?::\d{2}(?:\.\d+)?)?(?:Z|[+-]\d{2}:?\d{2})?)?$/;

function isPlainObject(value) {
  return value !== null && typeof value === 'object' && !Array.isArray(value);
}

function isNonNullish(value) {
  return value !== undefined && value !== null;
}

function checkAllowedKeys(obj, allowed, label, errors) {
  for (const key of Object.keys(obj)) {
    if (!allowed.has(key)) {
      errors.push(`${label}.${key}: unexpected field (extra fields are forbidden)`);
    }
  }
}

function checkOptionalString(obj, key, label, errors) {
  if (isNonNullish(obj[key]) && typeof obj[key] !== 'string') {
    errors.push(`${label}.${key}: must be a string if present`);
  }
}

function checkOptionalObject(obj, key, label, errors) {
  if (isNonNullish(obj[key]) && !isPlainObject(obj[key])) {
    errors.push(`${label}.${key}: must be a JSON object if present`);
  }
}

function checkOptionalInteger(obj, key, label, errors, { min = null } = {}) {
  if (!isNonNullish(obj[key])) return;
  const val = obj[key];
  if (typeof val !== 'number' || !Number.isInteger(val)) {
    errors.push(`${label}.${key}: must be an integer, got ${JSON.stringify(val)}`);
  } else if (min !== null && val < min) {
    errors.push(`${label}.${key}: must be >= ${min}, got ${val}`);
  }
}

function checkOptionalNumber(obj, key, label, errors, { min = null } = {}) {
  if (!isNonNullish(obj[key])) return;
  const val = obj[key];
  if (typeof val !== 'number' || !Number.isFinite(val)) {
    errors.push(`${label}.${key}: must be a finite number, got ${JSON.stringify(val)}`);
  } else if (min !== null && val < min) {
    errors.push(`${label}.${key}: must be >= ${min}, got ${val}`);
  }
}

function isValidV1MediaPath(value) {
  if (typeof value !== 'string' || value.length === 0) return false;
  if (value.includes('://')) return V1_URL_SCHEME_RE.test(value);
  return true;
}

function validateV1ContentParts(parts, minor, sv, label, errors) {
  const validTypes = minor >= 8 ? ['text', 'image', 'audio'] : ['text', 'image'];
  for (let pi = 0; pi < parts.length; pi += 1) {
    const part = parts[pi];
    const pp = `${label}[${pi}]`;
    if (!isPlainObject(part)) {
      errors.push(`${pp}: expected object`);
      continue;
    }
    checkAllowedKeys(part, V1_CONTENT_PART_KEYS, pp, errors);
    if (!validTypes.includes(part.type)) {
      errors.push(`${pp}.type: invalid type ${JSON.stringify(part.type)} for ${sv}`);
      continue;
    }
    if (part.type === 'text') {
      if (typeof part.text !== 'string') {
        errors.push(`${pp}.text: required string when type="text"`);
      }
      if (isNonNullish(part.source)) {
        errors.push(`${pp}.source: not allowed when type="text"`);
      }
      continue;
    }
    if (isNonNullish(part.text)) {
      errors.push(`${pp}.text: not allowed when type="${part.type}"`);
    }
    if (!isPlainObject(part.source)) {
      errors.push(`${pp}.source: required object when type="${part.type}"`);
      continue;
    }
    const src = part.source;
    const sp = `${pp}.source`;
    if (part.type === 'image') {
      checkAllowedKeys(src, V1_IMAGE_SOURCE_KEYS, sp, errors);
      if (typeof src.media_type !== 'string' || !V1_IMAGE_MEDIA_TYPES.has(src.media_type)) {
        errors.push(`${sp}.media_type: unsupported image media_type ${JSON.stringify(src.media_type)}`);
      }
      if (!isValidV1MediaPath(src.path)) {
        errors.push(`${sp}.path: required non-empty path or valid URL`);
      }
    } else {
      checkAllowedKeys(src, V1_AUDIO_SOURCE_KEYS, sp, errors);
      const normalizedAudioType =
        typeof src.media_type === 'string' ? src.media_type.trim().toLowerCase() : '';
      if (
        !V1_AUDIO_MEDIA_TYPES.has(normalizedAudioType) &&
        !V1_AUDIO_MEDIA_TYPE_ALIASES.has(normalizedAudioType)
      ) {
        errors.push(`${sp}.media_type: unsupported audio media_type ${JSON.stringify(src.media_type)}`);
      }
      if (!isValidV1MediaPath(src.path)) {
        errors.push(`${sp}.path: required non-empty path or valid URL`);
      }
      checkOptionalNumber(src, 'duration_sec', sp, errors, { min: 0 });
    }
  }
}

function collectEmbeddedV1TrajectoryIds(traj, out = new Set()) {
  if (!isPlainObject(traj)) return out;
  if (typeof traj.trajectory_id === 'string' && traj.trajectory_id.length > 0) {
    out.add(traj.trajectory_id);
  }
  if (Array.isArray(traj.subagent_trajectories)) {
    for (const sub of traj.subagent_trajectories) {
      collectEmbeddedV1TrajectoryIds(sub, out);
    }
  }
  return out;
}

function validateV1Document(doc, pathPrefix = 'root', knownSubagentIds = null) {
  const errors = [];
  if (!isPlainObject(doc)) {
    return [`${pathPrefix}: expected JSON object`];
  }
  checkAllowedKeys(doc, V1_TRAJECTORY_KEYS, pathPrefix, errors);

  const sv = doc.schema_version;
  const svMatch = typeof sv === 'string' ? sv.match(/^ATIF-v1\.([0-8])$/) : null;
  if (!svMatch) {
    errors.push(`${pathPrefix}.schema_version: expected ATIF-v1.0..ATIF-v1.8, got ${JSON.stringify(sv)}`);
  }
  const minor = svMatch ? Number(svMatch[1]) : 8;

  // session_id required in v1.0-v1.6, optional in v1.7+
  if (minor <= 6) {
    if (typeof doc.session_id !== 'string' || doc.session_id.length === 0) {
      errors.push(`${pathPrefix}.session_id: required non-empty string in ${sv}`);
    }
  } else {
    checkOptionalString(doc, 'session_id', pathPrefix, errors);
  }
  checkOptionalString(doc, 'trajectory_id', pathPrefix, errors);
  checkOptionalString(doc, 'notes', pathPrefix, errors);
  checkOptionalString(doc, 'continued_trajectory_ref', pathPrefix, errors);
  checkOptionalObject(doc, 'extra', pathPrefix, errors);

  // agent required with name & version
  if (!isPlainObject(doc.agent)) {
    errors.push(`${pathPrefix}.agent: required object`);
  } else {
    const ap = `${pathPrefix}.agent`;
    checkAllowedKeys(doc.agent, V1_AGENT_KEYS, ap, errors);
    if (typeof doc.agent.name !== 'string' || doc.agent.name.length === 0) {
      errors.push(`${ap}.name: required non-empty string`);
    }
    if (typeof doc.agent.version !== 'string' || doc.agent.version.length === 0) {
      errors.push(`${ap}.version: required non-empty string`);
    }
    checkOptionalString(doc.agent, 'model_name', ap, errors);
    if (isNonNullish(doc.agent.tool_definitions)) {
      if (!Array.isArray(doc.agent.tool_definitions)) {
        errors.push(`${ap}.tool_definitions: must be an array if present`);
      } else {
        for (let ti = 0; ti < doc.agent.tool_definitions.length; ti += 1) {
          if (!isPlainObject(doc.agent.tool_definitions[ti])) {
            errors.push(`${ap}.tool_definitions[${ti}]: expected object`);
          }
        }
      }
    }
    checkOptionalObject(doc.agent, 'extra', ap, errors);
  }

  if (isNonNullish(doc.final_metrics)) {
    const fp = `${pathPrefix}.final_metrics`;
    if (!isPlainObject(doc.final_metrics)) {
      errors.push(`${fp}: expected object`);
    } else {
      checkAllowedKeys(doc.final_metrics, V1_FINAL_METRICS_KEYS, fp, errors);
      checkOptionalInteger(doc.final_metrics, 'total_prompt_tokens', fp, errors);
      checkOptionalInteger(doc.final_metrics, 'total_completion_tokens', fp, errors);
      checkOptionalInteger(doc.final_metrics, 'total_cached_tokens', fp, errors);
      checkOptionalNumber(doc.final_metrics, 'total_cost_usd', fp, errors);
      checkOptionalInteger(doc.final_metrics, 'total_steps', fp, errors, { min: 0 });
      checkOptionalObject(doc.final_metrics, 'extra', fp, errors);
    }
  }

  const embeddedIds = knownSubagentIds ?? collectEmbeddedV1TrajectoryIds(doc);

  if (!Array.isArray(doc.steps) || doc.steps.length === 0) {
    errors.push(`${pathPrefix}.steps: required non-empty array`);
  } else {
    for (let i = 0; i < doc.steps.length; i += 1) {
      const step = doc.steps[i];
      const sp = `${pathPrefix}.steps[${i}]`;
      if (!isPlainObject(step)) {
        errors.push(`${sp}: expected object`);
        continue;
      }
      checkAllowedKeys(step, V1_STEP_KEYS, sp, errors);
      if (step.step_id !== i + 1) {
        errors.push(`${sp}.step_id: expected sequential ${i + 1}, got ${JSON.stringify(step.step_id)}`);
      }
      if (isNonNullish(step.timestamp)) {
        let tsValid = false;
        if (typeof step.timestamp === 'string' && V1_ISO_TIMESTAMP_RE.test(step.timestamp)) {
          const year = Number(step.timestamp.slice(0, 4));
          const month = Number(step.timestamp.slice(5, 7));
          const day = Number(step.timestamp.slice(8, 10));
          const probe = new Date(Date.UTC(year, month - 1, day));
          const calValid =
            probe.getUTCFullYear() === year &&
            probe.getUTCMonth() === month - 1 &&
            probe.getUTCDate() === day;
          tsValid = calValid && !Number.isNaN(Date.parse(step.timestamp));
        }
        if (!tsValid) {
          errors.push(`${sp}.timestamp: invalid ISO 8601 timestamp ${JSON.stringify(step.timestamp)}`);
        }
      }
      if (!['system', 'user', 'agent'].includes(step.source)) {
        errors.push(`${sp}.source: expected "system"|"user"|"agent", got ${JSON.stringify(step.source)}`);
      }
      checkOptionalString(step, 'model_name', sp, errors);
      if (
        isNonNullish(step.reasoning_effort) &&
        typeof step.reasoning_effort !== 'string' &&
        (typeof step.reasoning_effort !== 'number' || !Number.isFinite(step.reasoning_effort))
      ) {
        errors.push(`${sp}.reasoning_effort: must be a string or finite number if present`);
      }
      checkOptionalString(step, 'reasoning_content', sp, errors);
      if (isNonNullish(step.is_copied_context) && typeof step.is_copied_context !== 'boolean') {
        errors.push(`${sp}.is_copied_context: must be a boolean if present`);
      }
      checkOptionalInteger(step, 'llm_call_count', sp, errors, { min: 0 });
      checkOptionalObject(step, 'extra', sp, errors);

      if (step.source !== 'agent') {
        for (const field of V1_AGENT_ONLY_STEP_FIELDS) {
          if (isNonNullish(step[field])) {
            errors.push(`${sp}.${field}: only allowed when source is "agent"`);
          }
        }
      } else if (step.llm_call_count === 0) {
        for (const field of ['metrics', 'reasoning_content']) {
          if (isNonNullish(step[field])) {
            errors.push(`${sp}.${field}: must be absent when llm_call_count is 0 on an agent step`);
          }
        }
      }

      if (typeof step.message !== 'string' && !Array.isArray(step.message)) {
        errors.push(`${sp}.message: required string or ContentPart[]`);
      } else if (Array.isArray(step.message)) {
        validateV1ContentParts(step.message, minor, sv, `${sp}.message`, errors);
      }

      const stepToolCallIds = new Set();
      if (isNonNullish(step.tool_calls)) {
        if (!Array.isArray(step.tool_calls)) {
          errors.push(`${sp}.tool_calls: expected array`);
        } else {
          for (let ti = 0; ti < step.tool_calls.length; ti += 1) {
            const tc = step.tool_calls[ti];
            const tcp = `${sp}.tool_calls[${ti}]`;
            if (!isPlainObject(tc)) {
              errors.push(`${tcp}: expected object`);
              continue;
            }
            checkAllowedKeys(tc, V1_TOOL_CALL_KEYS, tcp, errors);
            if (typeof tc.tool_call_id !== 'string') {
              errors.push(`${tcp}.tool_call_id: required string`);
            } else {
              stepToolCallIds.add(tc.tool_call_id);
            }
            if (typeof tc.function_name !== 'string') {
              errors.push(`${tcp}.function_name: required string`);
            }
            if (!isPlainObject(tc.arguments)) {
              errors.push(`${tcp}.arguments: required JSON object`);
            }
            checkOptionalObject(tc, 'extra', tcp, errors);
          }
        }
      }

      if (isNonNullish(step.metrics)) {
        const mp = `${sp}.metrics`;
        if (!isPlainObject(step.metrics)) {
          errors.push(`${mp}: expected object`);
        } else {
          checkAllowedKeys(step.metrics, V1_METRICS_KEYS, mp, errors);
          checkOptionalInteger(step.metrics, 'prompt_tokens', mp, errors);
          checkOptionalInteger(step.metrics, 'completion_tokens', mp, errors);
          checkOptionalInteger(step.metrics, 'cached_tokens', mp, errors);
          checkOptionalNumber(step.metrics, 'cost_usd', mp, errors);
          for (const key of ['prompt_token_ids', 'completion_token_ids']) {
            if (isNonNullish(step.metrics[key])) {
              if (
                !Array.isArray(step.metrics[key]) ||
                !step.metrics[key].every((v) => typeof v === 'number' && Number.isInteger(v))
              ) {
                errors.push(`${mp}.${key}: must be an array of integers`);
              }
            }
          }
          if (isNonNullish(step.metrics.logprobs)) {
            if (
              !Array.isArray(step.metrics.logprobs) ||
              !step.metrics.logprobs.every((v) => typeof v === 'number' && Number.isFinite(v))
            ) {
              errors.push(`${mp}.logprobs: must be an array of finite numbers`);
            }
          }
          checkOptionalObject(step.metrics, 'extra', mp, errors);
        }
      }

      if (isNonNullish(step.observation)) {
        const op = `${sp}.observation`;
        if (!isPlainObject(step.observation)) {
          errors.push(`${op}: expected object`);
        } else {
          checkAllowedKeys(step.observation, V1_OBSERVATION_KEYS, op, errors);
          if (!Array.isArray(step.observation.results)) {
            errors.push(`${op}.results: required array`);
          } else {
            for (let ri = 0; ri < step.observation.results.length; ri += 1) {
              const res = step.observation.results[ri];
              const rp = `${op}.results[${ri}]`;
              if (!isPlainObject(res)) {
                errors.push(`${rp}: expected object`);
                continue;
              }
              checkAllowedKeys(res, V1_OBSERVATION_RESULT_KEYS, rp, errors);
              checkOptionalString(res, 'source_call_id', rp, errors);
              if (typeof res.source_call_id === 'string' && !stepToolCallIds.has(res.source_call_id)) {
                errors.push(
                  `${rp}.source_call_id: "${res.source_call_id}" not found in ${sp}.tool_calls`
                );
              }
              if (isNonNullish(res.content)) {
                if (typeof res.content !== 'string' && !Array.isArray(res.content)) {
                  errors.push(`${rp}.content: expected string or ContentPart[]`);
                } else if (Array.isArray(res.content)) {
                  validateV1ContentParts(res.content, minor, sv, `${rp}.content`, errors);
                }
              }
              checkOptionalObject(res, 'extra', rp, errors);
              if (isNonNullish(res.subagent_trajectory_ref)) {
                if (!Array.isArray(res.subagent_trajectory_ref)) {
                  errors.push(`${rp}.subagent_trajectory_ref: expected array`);
                } else {
                  for (let sri = 0; sri < res.subagent_trajectory_ref.length; sri += 1) {
                    const ref = res.subagent_trajectory_ref[sri];
                    const srp = `${rp}.subagent_trajectory_ref[${sri}]`;
                    if (!isPlainObject(ref)) {
                      errors.push(`${srp}: expected object`);
                      continue;
                    }
                    checkAllowedKeys(ref, V1_SUBAGENT_REF_KEYS, srp, errors);
                    checkOptionalString(ref, 'trajectory_id', srp, errors);
                    checkOptionalString(ref, 'session_id', srp, errors);
                    checkOptionalString(ref, 'trajectory_path', srp, errors);
                    checkOptionalObject(ref, 'extra', srp, errors);
                    if (
                      minor >= 7 &&
                      !isNonNullish(ref.trajectory_id) &&
                      !isNonNullish(ref.trajectory_path)
                    ) {
                      errors.push(
                        `${srp}: must specify at least one of trajectory_id or trajectory_path`
                      );
                    }
                    if (
                      minor >= 7 &&
                      typeof ref.trajectory_id === 'string' &&
                      ref.trajectory_id.length > 0 &&
                      !isNonNullish(ref.trajectory_path)
                    ) {
                      if (!embeddedIds.has(ref.trajectory_id)) {
                        errors.push(
                          `${srp}: trajectory_id "${ref.trajectory_id}" not found in subagent_trajectories`
                        );
                      }
                    }
                  }
                }
              }
            }
          }
        }
      }
    }
  }

  if (isNonNullish(doc.subagent_trajectories)) {
    if (!Array.isArray(doc.subagent_trajectories)) {
      errors.push(`${pathPrefix}.subagent_trajectories: expected array`);
    } else {
      const seenSubIds = new Set();
      for (let i = 0; i < doc.subagent_trajectories.length; i += 1) {
        const sub = doc.subagent_trajectories[i];
        const subPath = `${pathPrefix}.subagent_trajectories[${i}]`;
        if (isPlainObject(sub)) {
          if (typeof sub.trajectory_id !== 'string' || sub.trajectory_id.length === 0) {
            errors.push(`${subPath}.trajectory_id: required non-empty string for embedded subagents`);
          } else if (seenSubIds.has(sub.trajectory_id)) {
            errors.push(
              `${subPath}.trajectory_id: duplicate trajectory_id "${sub.trajectory_id}" within subagent_trajectories`
            );
          } else {
            seenSubIds.add(sub.trajectory_id);
          }
        }
        errors.push(...validateV1Document(sub, subPath, embeddedIds));
      }
    }
  }

  return errors;
}

// ---------------------------------------------------------------------------
// 6. Validate Examples & Conformance Suite
// ---------------------------------------------------------------------------

function validateExamples(v2) {
  const v2Examples = [
    { file: 'spec/v2.0/examples/session.atif-e.jsonl', mode: 'events' },
    { file: 'spec/v2.0/examples/session.atif.jsonl', mode: 'trajectories' },
  ];

  for (const ex of v2Examples) {
    const full = path.join(REPO_ROOT, ex.file);
    if (!fs.existsSync(full)) {
      recordFail(ex.file, 'Missing example fixture');
      continue;
    }
    const errs = validateV2Document(fs.readFileSync(full, 'utf8'), v2.validateRecord, v2.ajv, ex.mode);
    if (errs.length > 0) {
      recordFail(ex.file, errs.join(' | '));
    } else {
      recordPass();
    }
  }

  // spec/v1.8/examples/*.json are RFC 0001 Section V native harness prior-art snapshots; verify valid JSON.
  const v1ExamplesDir = path.join(REPO_ROOT, 'spec', 'v1.8', 'examples');
  if (fs.existsSync(v1ExamplesDir)) {
    for (const file of walkFiles(v1ExamplesDir, (f) => f.endsWith('.json'))) {
      const rel = path.relative(REPO_ROOT, file);
      try {
        JSON.parse(fs.readFileSync(file, 'utf8'));
        recordPass();
      } catch (err) {
        recordFail(rel, `Invalid JSON: ${err.message}`);
      }
    }
  }
}

const CONFORMANCE_RULE_SLUG_RE = /^[a-z][a-z0-9]*(-[a-z0-9]+)*$/;
const CONFORMANCE_CASE_DIR_RE = /^[a-z0-9][a-z0-9._-]*$/;
const CONFORMANCE_RULE_CATEGORIES = new Set([
  'framing',
  'identity',
  'ordering',
  'semantics',
  'v1',
  'reader',
  'consolidation',
  'migration',
]);
const CONFORMANCE_RULE_SEVERITIES = new Set(['ERROR', 'WARNING', 'INFO']);
const CONFORMANCE_CASE_META_KEYS = new Set(['description', 'rules']);
const CONFORMANCE_CONSOLIDATION_CASE_META_KEYS = new Set([
  'description',
  'rules',
  'allow_invalid_input',
  'allow_invalid_output',
  'self_contained',
]);
const CONFORMANCE_HYDRATION_CASE_META_KEYS = new Set(['description', 'recompute']);
const CONFORMANCE_MIGRATION_CASE_META_KEYS = new Set([
  'description',
  'rules',
  'roundtrip',
  'trajectory_id',
  'parent_trajectory_id',
]);
const CONFORMANCE_READER_CASE_META_KEYS = new Set([
  'description',
  'rules',
  'allow_unknown_meta_fields',
]);
const CONFORMANCE_READER_FIXTURE_FILES = new Set([
  'input.atif-e.jsonl',
  'expected.atif-e.jsonl',
  'input.atif.jsonl',
  'expected.atif.jsonl',
]);
const CONFORMANCE_CASE_OPTIONAL_FILES = new Set(['case.json', 'NOTES.md']);

const CONFORMANCE_V1_RULE_CATEGORIES = new Set(['v1']);
const CONFORMANCE_V1_EXTRA_RULE_SLUGS = new Set(['invalid-document-framing', 'invalid-json']);
const CONFORMANCE_V2_VALIDATION_RULE_CATEGORIES = new Set([
  'framing',
  'identity',
  'ordering',
  'semantics',
]);
const CONFORMANCE_READER_RULE_CATEGORIES = new Set(['reader']);
const CONFORMANCE_CONSOLIDATION_RULE_CATEGORIES = new Set(['consolidation']);
const CONFORMANCE_MIGRATION_RULE_CATEGORIES = new Set(['migration']);

const CONFORMANCE_SUITES = [
  {
    relDir: 'v1/valid',
    kind: 'v1_trajectory',
    expectValid: true,
    inputFile: 'input.json',
    allowedRuleCategories: CONFORMANCE_V1_RULE_CATEGORIES,
    allowedRuleSlugs: CONFORMANCE_V1_EXTRA_RULE_SLUGS,
  },
  {
    relDir: 'v1/invalid',
    kind: 'v1_trajectory',
    expectValid: false,
    inputFile: 'input.json',
    allowedRuleCategories: CONFORMANCE_V1_RULE_CATEGORIES,
    allowedRuleSlugs: CONFORMANCE_V1_EXTRA_RULE_SLUGS,
  },
  {
    relDir: 'v2/adapters/antigravity-cli',
    kind: 'v2_adapter',
    expectValid: true,
    inputFile: 'input.jsonl',
    expectedFile: 'expected.atif.jsonl',
    allowedRuleCategories: new Set(),
  },
  {
    relDir: 'v2/events/valid',
    kind: 'v2_events',
    expectValid: true,
    inputFile: 'input.atif-e.jsonl',
    allowedRuleCategories: CONFORMANCE_V2_VALIDATION_RULE_CATEGORIES,
  },
  {
    relDir: 'v2/events/invalid',
    kind: 'v2_events',
    expectValid: false,
    inputFile: 'input.atif-e.jsonl',
    allowedRuleCategories: CONFORMANCE_V2_VALIDATION_RULE_CATEGORIES,
  },
  {
    relDir: 'v2/trajectories/valid',
    kind: 'v2_trajectories',
    expectValid: true,
    inputFile: 'input.atif.jsonl',
    allowedRuleCategories: CONFORMANCE_V2_VALIDATION_RULE_CATEGORIES,
  },
  {
    relDir: 'v2/trajectories/invalid',
    kind: 'v2_trajectories',
    expectValid: false,
    inputFile: 'input.atif.jsonl',
    allowedRuleCategories: CONFORMANCE_V2_VALIDATION_RULE_CATEGORIES,
  },
  {
    relDir: 'v2/consolidation',
    kind: 'v2_consolidation',
    expectValid: true,
    inputFile: 'input.atif-e.jsonl',
    expectedFile: 'expected.atif.jsonl',
    allowedRuleCategories: CONFORMANCE_CONSOLIDATION_RULE_CATEGORIES,
  },
  {
    relDir: 'v2/hydration',
    kind: 'v2_hydration',
    expectValid: true,
    inputFile: 'input.atif.jsonl',
    expectedFile: 'expected.atif.jsonl',
    allowedRuleCategories: null,
  },
  {
    relDir: 'v2/migration',
    kind: 'v2_migration',
    expectValid: true,
    inputFile: 'input.json',
    expectedFile: 'expected.atif.jsonl',
    allowedRuleCategories: CONFORMANCE_MIGRATION_RULE_CATEGORIES,
  },
  {
    relDir: 'v2/reader',
    kind: 'v2_reader',
    expectValid: true,
    allowedRuleCategories: CONFORMANCE_READER_RULE_CATEGORIES,
  },
];

function compareAscii(a, b) {
  return a < b ? -1 : a > b ? 1 : 0;
}

function hasExactKeys(obj, expectedKeys) {
  const keys = Object.keys(obj);
  return keys.length === expectedKeys.length && expectedKeys.every((k) => Object.hasOwn(obj, k));
}

function isRealDirectory(dirPath) {
  try {
    const stat = fs.lstatSync(dirPath);
    return !stat.isSymbolicLink() && stat.isDirectory();
  } catch {
    return false;
  }
}

function isRealFile(filePath) {
  try {
    const stat = fs.lstatSync(filePath);
    return !stat.isSymbolicLink() && stat.isFile();
  } catch {
    return false;
  }
}

function checkFixedDirectory(dirPath, relLabel, expectedFiles, expectedDirs) {
  if (!isRealDirectory(dirPath)) {
    recordFail(relLabel, 'Missing or non-directory path (symlinks are forbidden)');
    return null;
  }

  const allowedFiles = new Set(expectedFiles);
  const allowedDirs = new Set(expectedDirs);
  const seenFiles = new Set();
  const seenDirs = new Set();
  const errs = [];

  const entries = fs
    .readdirSync(dirPath, { withFileTypes: true })
    .sort((a, b) => compareAscii(a.name, b.name));

  for (const entry of entries) {
    if (entry.isSymbolicLink()) {
      errs.push(`forbidden symlink "${entry.name}"`);
    } else if (entry.isFile()) {
      if (!allowedFiles.has(entry.name)) {
        errs.push(`unexpected file "${entry.name}"`);
      } else {
        seenFiles.add(entry.name);
      }
    } else if (entry.isDirectory()) {
      if (!allowedDirs.has(entry.name)) {
        errs.push(`unexpected directory "${entry.name}"`);
      } else {
        seenDirs.add(entry.name);
      }
    } else {
      errs.push(`unexpected non-regular entry "${entry.name}"`);
    }
  }

  for (const name of expectedFiles) {
    if (!seenFiles.has(name)) {
      errs.push(`missing required file "${name}"`);
    }
  }
  for (const name of expectedDirs) {
    if (!seenDirs.has(name)) {
      errs.push(`missing required directory "${name}"`);
    }
  }

  if (errs.length > 0) {
    recordFail(relLabel, errs.join('; '));
  } else {
    recordPass();
  }
  return seenDirs;
}

function validateConformanceRules(conformanceDir) {
  const rulesPath = path.join(conformanceDir, 'rules.json');
  const label = 'conformance/rules.json';
  if (!isRealFile(rulesPath)) {
    recordFail(label, 'Missing or non-regular file conformance/rules.json');
    return null;
  }

  let doc;
  try {
    doc = JSON.parse(fs.readFileSync(rulesPath, 'utf8'));
  } catch (err) {
    recordFail(label, `Invalid JSON: ${err.message}`);
    return null;
  }

  if (!isPlainObject(doc)) {
    recordFail(label, 'Expected top-level JSON object');
    return null;
  }

  const errs = [];
  if (!hasExactKeys(doc, ['schema_version', 'rules'])) {
    errs.push(
      `Expected exact top-level keys ["schema_version", "rules"], got ${JSON.stringify(Object.keys(doc))}`
    );
  }
  if (doc.schema_version !== '1.0') {
    errs.push(`schema_version must be "1.0", got ${JSON.stringify(doc.schema_version)}`);
  }
  if (!isPlainObject(doc.rules)) {
    errs.push('rules must be a JSON object');
    recordFail(label, errs.join('; '));
    return null;
  }

  const knownRules = new Map();
  for (const slug of Object.keys(doc.rules).sort(compareAscii)) {
    const rp = `rules[${JSON.stringify(slug)}]`;
    if (!CONFORMANCE_RULE_SLUG_RE.test(slug)) {
      errs.push(`${rp}: rule key must match ${CONFORMANCE_RULE_SLUG_RE}`);
    }
    const def = doc.rules[slug];
    if (!isPlainObject(def)) {
      knownRules.set(slug, null);
      errs.push(`${rp}: expected JSON object`);
      continue;
    }
    knownRules.set(slug, typeof def.category === 'string' ? def.category : null);
    if (!hasExactKeys(def, ['category', 'severities', 'summary'])) {
      errs.push(
        `${rp}: expected exact keys ["category", "severities", "summary"], got ${JSON.stringify(Object.keys(def))}`
      );
    }
    if (typeof def.category !== 'string' || !CONFORMANCE_RULE_CATEGORIES.has(def.category)) {
      errs.push(`${rp}.category: invalid category ${JSON.stringify(def.category)}`);
    }
    if (!Array.isArray(def.severities) || def.severities.length === 0) {
      errs.push(`${rp}.severities: must be a non-empty array`);
    } else {
      const seenSev = new Set();
      for (let i = 0; i < def.severities.length; i += 1) {
        const sev = def.severities[i];
        if (typeof sev !== 'string' || !CONFORMANCE_RULE_SEVERITIES.has(sev)) {
          errs.push(`${rp}.severities[${i}]: invalid severity ${JSON.stringify(sev)}`);
        } else if (seenSev.has(sev)) {
          errs.push(`${rp}.severities[${i}]: duplicate severity ${JSON.stringify(sev)}`);
        } else {
          seenSev.add(sev);
        }
      }
    }
    if (typeof def.summary !== 'string' || def.summary.trim().length === 0) {
      errs.push(`${rp}.summary: must be a non-empty string`);
    }
  }

  if (errs.length > 0) {
    recordFail(label, errs.join('; '));
  } else {
    recordPass();
  }
  return knownRules;
}

function validateNdjsonObjectSyntax(text) {
  const rawLines = text.split(/\r?\n/).filter((l) => l.trim().length > 0);
  if (rawLines.length === 0) {
    return ['Empty NDJSON document'];
  }
  const errors = [];
  for (let i = 0; i < rawLines.length; i += 1) {
    const lineNo = i + 1;
    let obj;
    try {
      obj = JSON.parse(rawLines[i]);
    } catch (err) {
      errors.push(`line ${lineNo}: invalid JSON (${err.message})`);
      continue;
    }
    if (!isPlainObject(obj)) {
      errors.push(`line ${lineNo}: expected JSON object record`);
    }
  }
  return errors;
}

function validateCaseMetadata(caseJsonPath, caseId, knownRules, options = {}) {
  const {
    allowUnknownMetaFieldsKey = false,
    allowConsolidationFlags = false,
    allowRecomputeKey = false,
    allowMigrationKeys = false,
    allowRulesKey = true,
    allowedRuleCategories = null,
    allowedRuleSlugs = null,
    requireNonEmptyRules = false,
  } = options;
  const label = `conformance[${caseId}]/case.json`;
  let meta;
  try {
    meta = JSON.parse(fs.readFileSync(caseJsonPath, 'utf8'));
  } catch (err) {
    recordFail(label, `Invalid JSON: ${err.message}`);
    return null;
  }

  if (!isPlainObject(meta)) {
    recordFail(label, 'Expected JSON object');
    return null;
  }

  const allowedKeys = allowUnknownMetaFieldsKey
    ? CONFORMANCE_READER_CASE_META_KEYS
    : allowConsolidationFlags
      ? CONFORMANCE_CONSOLIDATION_CASE_META_KEYS
      : allowRecomputeKey
        ? CONFORMANCE_HYDRATION_CASE_META_KEYS
        : allowMigrationKeys
          ? CONFORMANCE_MIGRATION_CASE_META_KEYS
          : CONFORMANCE_CASE_META_KEYS;
  const errs = [];
  for (const key of Object.keys(meta)) {
    if (!allowedKeys.has(key)) {
      errs.push(`unexpected key "${key}"`);
    }
  }
  if (Object.hasOwn(meta, 'description')) {
    if (typeof meta.description !== 'string' || meta.description.trim().length === 0) {
      errs.push('description must be a non-empty string');
    }
  }
  if (allowUnknownMetaFieldsKey && Object.hasOwn(meta, 'allow_unknown_meta_fields')) {
    if (typeof meta.allow_unknown_meta_fields !== 'boolean') {
      errs.push('allow_unknown_meta_fields must be a boolean');
    }
  }
  if (allowConsolidationFlags) {
    for (const flagKey of ['allow_invalid_input', 'allow_invalid_output', 'self_contained']) {
      if (Object.hasOwn(meta, flagKey) && typeof meta[flagKey] !== 'boolean') {
        errs.push(`${flagKey} must be a boolean`);
      }
    }
  }
  if (allowRecomputeKey && Object.hasOwn(meta, 'recompute')) {
    if (typeof meta.recompute !== 'boolean') {
      errs.push('recompute must be a boolean');
    }
  }
  if (allowMigrationKeys) {
    if (Object.hasOwn(meta, 'roundtrip') && typeof meta.roundtrip !== 'boolean') {
      errs.push('roundtrip must be a boolean');
    }
    for (const strKey of ['trajectory_id', 'parent_trajectory_id']) {
      if (
        Object.hasOwn(meta, strKey) &&
        (typeof meta[strKey] !== 'string' || meta[strKey].trim().length === 0)
      ) {
        errs.push(`${strKey} must be a non-empty string`);
      }
    }
  }
  if (allowRulesKey && Object.hasOwn(meta, 'rules')) {
    if (!Array.isArray(meta.rules)) {
      errs.push('rules must be an array of rule slugs');
    } else {
      if (requireNonEmptyRules && meta.rules.length === 0) {
        errs.push('rules must be a non-empty array for invalid conformance cases');
      }
      const seen = new Set();
      for (let i = 0; i < meta.rules.length; i += 1) {
        const slug = meta.rules[i];
        if (typeof slug !== 'string') {
          errs.push(`rules[${i}]: must be a string, got ${JSON.stringify(slug)}`);
        } else if (seen.has(slug)) {
          errs.push(`rules[${i}]: duplicate rule slug "${slug}"`);
        } else {
          seen.add(slug);
          if (knownRules !== null) {
            if (!knownRules.has(slug)) {
              errs.push(`rules[${i}]: unknown rule slug "${slug}" (not in conformance/rules.json)`);
            } else if (allowedRuleCategories !== null) {
              const ruleCategory = knownRules.get(slug);
              const inAllowedCategory =
                typeof ruleCategory === 'string' && allowedRuleCategories.has(ruleCategory);
              const inAllowedSlugs = allowedRuleSlugs !== null && allowedRuleSlugs.has(slug);
              if (typeof ruleCategory === 'string' && !inAllowedCategory && !inAllowedSlugs) {
                const expectedDesc = [
                  `category in ${JSON.stringify([...allowedRuleCategories])}`,
                  ...(allowedRuleSlugs ? [`slug in ${JSON.stringify([...allowedRuleSlugs])}`] : []),
                ].join(' or ');
                errs.push(
                  `rules[${i}]: rule slug "${slug}" has category "${ruleCategory}", expected ${expectedDesc}`
                );
              }
            }
          }
        }
      }
    }
  } else if (requireNonEmptyRules) {
    errs.push('rules is required and must be a non-empty array for invalid conformance cases');
  }

  if (errs.length > 0) {
    recordFail(label, errs.join('; '));
  } else {
    recordPass();
  }
  return meta;
}

function validateConformance(v2) {
  const conformanceDir = path.join(REPO_ROOT, 'conformance');
  const rootDirs = checkFixedDirectory(
    conformanceDir,
    'conformance/',
    ['README.md', 'rules.json'],
    ['v1', 'v2']
  );
  if (!rootDirs) return;

  const knownRules = validateConformanceRules(conformanceDir);

  const v1Dirs = rootDirs.has('v1')
    ? checkFixedDirectory(path.join(conformanceDir, 'v1'), 'conformance/v1/', [], ['valid', 'invalid'])
    : null;
  const v2Dirs = rootDirs.has('v2')
    ? checkFixedDirectory(
        path.join(conformanceDir, 'v2'),
        'conformance/v2/',
        [],
        ['adapters', 'events', 'trajectories', 'consolidation', 'hydration', 'migration', 'reader']
      )
    : null;
  const v2EventsDirs = v2Dirs?.has('events')
    ? checkFixedDirectory(
        path.join(conformanceDir, 'v2', 'events'),
        'conformance/v2/events/',
        [],
        ['valid', 'invalid']
      )
    : null;
  const v2TrajDirs = v2Dirs?.has('trajectories')
    ? checkFixedDirectory(
        path.join(conformanceDir, 'v2', 'trajectories'),
        'conformance/v2/trajectories/',
        [],
        ['valid', 'invalid']
      )
    : null;
  const v2AdapterDirs = v2Dirs?.has('adapters')
    ? checkFixedDirectory(
        path.join(conformanceDir, 'v2', 'adapters'),
        'conformance/v2/adapters/',
        [],
        ['antigravity-cli']
      )
    : null;

  const verifiedSuiteRelDirs = new Set();
  if (v1Dirs?.has('valid')) verifiedSuiteRelDirs.add('v1/valid');
  if (v1Dirs?.has('invalid')) verifiedSuiteRelDirs.add('v1/invalid');
  if (v2EventsDirs?.has('valid')) verifiedSuiteRelDirs.add('v2/events/valid');
  if (v2EventsDirs?.has('invalid')) verifiedSuiteRelDirs.add('v2/events/invalid');
  if (v2TrajDirs?.has('valid')) verifiedSuiteRelDirs.add('v2/trajectories/valid');
  if (v2TrajDirs?.has('invalid')) verifiedSuiteRelDirs.add('v2/trajectories/invalid');
  if (v2Dirs?.has('consolidation')) verifiedSuiteRelDirs.add('v2/consolidation');
  if (v2Dirs?.has('hydration')) verifiedSuiteRelDirs.add('v2/hydration');
  if (v2Dirs?.has('migration')) verifiedSuiteRelDirs.add('v2/migration');
  if (v2Dirs?.has('reader')) verifiedSuiteRelDirs.add('v2/reader');
  if (v2AdapterDirs?.has('antigravity-cli')) verifiedSuiteRelDirs.add('v2/adapters/antigravity-cli');

  for (const suite of CONFORMANCE_SUITES) {
    if (!verifiedSuiteRelDirs.has(suite.relDir)) {
      continue;
    }
    const suiteDir = path.join(conformanceDir, suite.relDir);
    const suiteLabel = `conformance/${suite.relDir}/`;
    const isMigrationSuite = suite.kind === 'v2_migration';

    const entries = fs
      .readdirSync(suiteDir, { withFileTypes: true })
      .sort((a, b) => compareAscii(a.name, b.name));

    const caseNames = [];
    let sawMigrationReadme = false;
    for (const entry of entries) {
      if (entry.isSymbolicLink()) {
        recordFail(suiteLabel, `Forbidden symlink "${entry.name}" in suite directory`);
        continue;
      }
      if (isMigrationSuite && entry.isFile() && entry.name === 'README.md') {
        sawMigrationReadme = true;
        recordPass();
        continue;
      }
      if (!entry.isDirectory()) {
        recordFail(suiteLabel, `Unexpected loose file or non-directory "${entry.name}" in suite directory`);
        continue;
      }
      if (!CONFORMANCE_CASE_DIR_RE.test(entry.name)) {
        recordFail(
          suiteLabel,
          `Invalid case directory name "${entry.name}" (must match ${CONFORMANCE_CASE_DIR_RE})`
        );
        continue;
      }
      caseNames.push(entry.name);
    }

    if (isMigrationSuite && !sawMigrationReadme) {
      recordFail(suiteLabel, 'Missing required README.md documenting com.harborframework.v1 keys');
    }

    if (caseNames.length === 0) {
      recordFail(suiteLabel, 'Suite directory must contain at least one valid case directory');
      continue;
    }

    const isReaderSuite = suite.kind === 'v2_reader';
    const isConsolidationSuite = suite.kind === 'v2_consolidation';
    const isHydrationSuite = suite.kind === 'v2_hydration';
    const requiredFiles = isReaderSuite
      ? []
      : suite.expectedFile
        ? [suite.inputFile, suite.expectedFile]
        : [suite.inputFile];
    const allowedFiles = isReaderSuite
      ? new Set([...CONFORMANCE_READER_FIXTURE_FILES, ...CONFORMANCE_CASE_OPTIONAL_FILES])
      : new Set([...requiredFiles, ...CONFORMANCE_CASE_OPTIONAL_FILES]);

    for (const caseName of caseNames) {
      const caseId = `${suite.relDir}/${caseName}`;
      const label = `conformance[${caseId}]`;
      const caseDir = path.join(suiteDir, caseName);

      const caseEntries = fs
        .readdirSync(caseDir, { withFileTypes: true })
        .sort((a, b) => compareAscii(a.name, b.name));

      const seenFiles = new Set();
      let hasRefsDir = false;
      const hygieneErrs = [];
      for (const entry of caseEntries) {
        if (entry.isSymbolicLink()) {
          hygieneErrs.push(`forbidden symlink "${entry.name}"`);
        } else if (entry.isDirectory()) {
          if (isMigrationSuite && entry.name === 'refs') {
            hasRefsDir = true;
          } else {
            hygieneErrs.push(`unexpected subdirectory "${entry.name}"`);
          }
        } else if (!entry.isFile()) {
          hygieneErrs.push(`unexpected non-regular entry "${entry.name}"`);
        } else if (!allowedFiles.has(entry.name)) {
          hygieneErrs.push(`unexpected file "${entry.name}"`);
        } else {
          seenFiles.add(entry.name);
        }
      }

      let missingRequired = false;
      let readerExpectedFile = null;
      let readerExpectedMode = null;
      if (isReaderSuite) {
        const hasEventsInput = seenFiles.has('input.atif-e.jsonl');
        const hasEventsExpected = seenFiles.has('expected.atif-e.jsonl');
        const hasTrajInput = seenFiles.has('input.atif.jsonl');
        const hasTrajExpected = seenFiles.has('expected.atif.jsonl');
        const hasAnyEvents = hasEventsInput || hasEventsExpected;
        const hasAnyTraj = hasTrajInput || hasTrajExpected;

        if (hasAnyEvents && hasAnyTraj) {
          hygieneErrs.push('must not mix .atif-e.jsonl and .atif.jsonl fixture files');
          missingRequired = true;
        } else if (hasEventsInput && hasEventsExpected) {
          readerExpectedFile = 'expected.atif-e.jsonl';
          readerExpectedMode = 'events';
        } else if (hasTrajInput && hasTrajExpected) {
          readerExpectedFile = 'expected.atif.jsonl';
          readerExpectedMode = 'trajectories';
        } else if (hasAnyEvents) {
          if (!hasEventsInput) hygieneErrs.push('missing required file "input.atif-e.jsonl"');
          if (!hasEventsExpected) hygieneErrs.push('missing required file "expected.atif-e.jsonl"');
          missingRequired = true;
        } else if (hasAnyTraj) {
          if (!hasTrajInput) hygieneErrs.push('missing required file "input.atif.jsonl"');
          if (!hasTrajExpected) hygieneErrs.push('missing required file "expected.atif.jsonl"');
          missingRequired = true;
        } else {
          hygieneErrs.push(
            'missing required fixture pair (input.atif-e.jsonl + expected.atif-e.jsonl OR input.atif.jsonl + expected.atif.jsonl)'
          );
          missingRequired = true;
        }
      } else {
        for (const req of requiredFiles) {
          if (!seenFiles.has(req)) {
            hygieneErrs.push(`missing required file "${req}"`);
            missingRequired = true;
          }
        }
      }

      if (hygieneErrs.length > 0) {
        recordFail(label, hygieneErrs.join('; '));
      }

      let caseMeta = null;
      if (seenFiles.has('case.json')) {
        caseMeta = validateCaseMetadata(path.join(caseDir, 'case.json'), caseId, knownRules, {
          allowUnknownMetaFieldsKey: isReaderSuite,
          allowConsolidationFlags: isConsolidationSuite,
          allowRecomputeKey: isHydrationSuite,
          allowMigrationKeys: isMigrationSuite,
          allowRulesKey: !isHydrationSuite,
          allowedRuleCategories: suite.allowedRuleCategories,
          allowedRuleSlugs: suite.allowedRuleSlugs ?? null,
          requireNonEmptyRules: !suite.expectValid,
        });
      } else if (!suite.expectValid) {
        recordFail(
          label,
          'Invalid conformance case must include case.json with a non-empty "rules" array'
        );
      }

      if (missingRequired) continue;

      if (isReaderSuite) {
        const expectedPath = path.join(caseDir, readerExpectedFile);
        const expErrs = validateV2Document(
          fs.readFileSync(expectedPath, 'utf8'),
          v2.validateRecord,
          v2.ajv,
          readerExpectedMode,
          { allowUnknownMetaFields: caseMeta?.allow_unknown_meta_fields === true }
        );
        if (expErrs.length > 0) {
          recordFail(
            label,
            `Invalid reader expected (${caseId}/${readerExpectedFile}): ${expErrs.join(' | ')}`
          );
        } else {
          recordPass();
        }
        continue;
      }

      const inputPath = path.join(caseDir, suite.inputFile);
      if (suite.kind === 'v1_trajectory') {
        let errs = [];
        try {
          const doc = JSON.parse(fs.readFileSync(inputPath, 'utf8'));
          errs = validateV1Document(doc);
        } catch (err) {
          errs = [`Invalid JSON: ${err.message}`];
        }
        const isValid = errs.length === 0;
        if (isValid !== suite.expectValid) {
          recordFail(
            label,
            suite.expectValid
              ? `Expected valid v1 fixture but failed: ${errs.join(' | ')}`
              : 'Expected invalid v1 fixture to fail, but it passed!'
          );
        } else {
          recordPass();
        }
      } else if (suite.kind === 'v2_adapter') {
        const expectedPath = path.join(caseDir, suite.expectedFile);
        const expErrs = validateV2Document(
          fs.readFileSync(expectedPath, 'utf8'),
          v2.validateRecord,
          v2.ajv,
          'trajectories'
        );
        if (expErrs.length > 0) {
          recordFail(
            label,
            `Invalid adapter expected (${caseId}/${suite.expectedFile}): ${expErrs.join(' | ')}`
          );
        } else {
          recordPass();
        }
      } else if (suite.kind === 'v2_events' || suite.kind === 'v2_trajectories') {
        const mode = suite.kind === 'v2_events' ? 'events' : 'trajectories';
        const errs = validateV2Document(
          fs.readFileSync(inputPath, 'utf8'),
          v2.validateRecord,
          v2.ajv,
          mode
        );
        const isValid = errs.length === 0;
        if (isValid !== suite.expectValid) {
          recordFail(
            label,
            suite.expectValid
              ? `Expected valid ${mode} fixture but failed: ${errs.join(' | ')}`
              : `Expected invalid ${mode} fixture to fail, but it passed!`
          );
        } else {
          recordPass();
        }
      } else if (suite.kind === 'v2_consolidation') {
        const allowInvalidInput = caseMeta?.allow_invalid_input === true;
        const allowInvalidOutput = caseMeta?.allow_invalid_output === true;
        const inputText = fs.readFileSync(inputPath, 'utf8');
        if (allowInvalidInput) {
          const syntaxErrs = validateNdjsonObjectSyntax(inputText);
          if (syntaxErrs.length > 0) {
            recordFail(
              label,
              `Malformed NDJSON in consolidation input (${caseId}/${suite.inputFile}): ${syntaxErrs.join(' | ')}`
            );
            continue;
          }
          const inputErrs = validateV2Document(inputText, v2.validateRecord, v2.ajv, 'events');
          if (inputErrs.length === 0) {
            recordFail(
              label,
              `allow_invalid_input is true for ${caseId}/${suite.inputFile}, but strict v2 events validation passed`
            );
            continue;
          }
        } else {
          const inputErrs = validateV2Document(inputText, v2.validateRecord, v2.ajv, 'events');
          if (inputErrs.length > 0) {
            recordFail(
              label,
              `Invalid consolidation input (${caseId}/${suite.inputFile}): ${inputErrs.join(' | ')}`
            );
            continue;
          }
        }

        const expectedPath = path.join(caseDir, suite.expectedFile);
        const expectedText = fs.readFileSync(expectedPath, 'utf8');
        if (allowInvalidOutput) {
          const syntaxErrs = validateNdjsonObjectSyntax(expectedText);
          if (syntaxErrs.length > 0) {
            recordFail(
              label,
              `Malformed NDJSON in consolidation expected (${caseId}/${suite.expectedFile}): ${syntaxErrs.join(' | ')}`
            );
            continue;
          }
          const expErrs = validateV2Document(
            expectedText,
            v2.validateRecord,
            v2.ajv,
            'trajectories'
          );
          if (expErrs.length === 0) {
            recordFail(
              label,
              `allow_invalid_output is true for ${caseId}/${suite.expectedFile}, but strict v2 trajectories validation passed`
            );
          } else {
            recordPass();
          }
        } else {
          const expErrs = validateV2Document(
            expectedText,
            v2.validateRecord,
            v2.ajv,
            'trajectories'
          );
          if (expErrs.length > 0) {
            recordFail(
              label,
              `Invalid consolidation expected (${caseId}/${suite.expectedFile}): ${expErrs.join(' | ')}`
            );
          } else {
            recordPass();
          }
        }
      } else if (suite.kind === 'v2_hydration') {
        const inputErrs = validateV2Document(
          fs.readFileSync(inputPath, 'utf8'),
          v2.validateRecord,
          v2.ajv,
          'trajectories'
        );
        if (inputErrs.length > 0) {
          recordFail(
            label,
            `Invalid hydration input (${caseId}/${suite.inputFile}): ${inputErrs.join(' | ')}`
          );
          continue;
        }
        const expectedPath = path.join(caseDir, suite.expectedFile);
        const expErrs = validateV2Document(
          fs.readFileSync(expectedPath, 'utf8'),
          v2.validateRecord,
          v2.ajv,
          'trajectories'
        );
        if (expErrs.length > 0) {
          recordFail(
            label,
            `Invalid hydration expected (${caseId}/${suite.expectedFile}): ${expErrs.join(' | ')}`
          );
        } else {
          recordPass();
        }
      } else if (suite.kind === 'v2_migration') {
        let inputErrs = [];
        try {
          const v1Doc = JSON.parse(fs.readFileSync(inputPath, 'utf8'));
          inputErrs = validateV1Document(v1Doc);
        } catch (err) {
          inputErrs = [`Invalid JSON: ${err.message}`];
        }
        if (inputErrs.length > 0) {
          recordFail(
            label,
            `Invalid migration v1 input (${caseId}/${suite.inputFile}): ${inputErrs.join(' | ')}`
          );
          continue;
        }

        let refsOk = true;
        if (hasRefsDir) {
          const refsDir = path.join(caseDir, 'refs');
          const refEntries = fs
            .readdirSync(refsDir, { withFileTypes: true })
            .sort((a, b) => compareAscii(a.name, b.name));
          const refErrs = [];
          let refCount = 0;
          for (const refEntry of refEntries) {
            if (refEntry.isSymbolicLink()) {
              refErrs.push(`refs/${refEntry.name}: forbidden symlink`);
            } else if (!refEntry.isFile()) {
              refErrs.push(`refs/${refEntry.name}: expected regular .json file`);
            } else if (!refEntry.name.endsWith('.json')) {
              refErrs.push(`refs/${refEntry.name}: unexpected non-.json file in refs/`);
            } else {
              refCount += 1;
              try {
                const refDoc = JSON.parse(
                  fs.readFileSync(path.join(refsDir, refEntry.name), 'utf8')
                );
                const docErrs = validateV1Document(refDoc, `refs/${refEntry.name}`);
                refErrs.push(...docErrs);
              } catch (err) {
                refErrs.push(`refs/${refEntry.name}: invalid JSON (${err.message})`);
              }
            }
          }
          if (refCount === 0 && refErrs.length === 0) {
            refErrs.push('refs/: directory must contain at least one .json file');
          }
          if (refErrs.length > 0) {
            recordFail(label, `Invalid migration refs/ (${caseId}): ${refErrs.join(' | ')}`);
            refsOk = false;
          } else {
            recordPass();
          }
        }

        const expectedPath = path.join(caseDir, suite.expectedFile);
        const expErrs = validateV2Document(
          fs.readFileSync(expectedPath, 'utf8'),
          v2.validateRecord,
          v2.ajv,
          'trajectories'
        );
        if (expErrs.length > 0) {
          recordFail(
            label,
            `Invalid migration expected (${caseId}/${suite.expectedFile}): ${expErrs.join(' | ')}`
          );
        } else if (refsOk) {
          recordPass();
        }
      }
    }
  }
}

// ---------------------------------------------------------------------------
// Main
// ---------------------------------------------------------------------------

export { loadV2Validator, validateV2Document };

let isMain = false;
if (typeof process.argv[1] === 'string') {
  try {
    isMain = fs.realpathSync(process.argv[1]) === fs.realpathSync(fileURLToPath(import.meta.url));
  } catch {
    isMain = false;
  }
}

if (isMain) {
  validateSpecFrontmatter();
  validateV2RelativeLinks();
  const v2 = loadV2Validator();
  if (v2) {
    validateExamples(v2);
    validateConformance(v2);
  }

  if (failures.length > 0) {
    console.error(`FAIL: ${failures.length} of ${totalChecks} checks failed:\n`);
    for (const msg of failures) {
      console.error(`  - ${msg}`);
    }
    process.exit(1);
  }

  console.log(
    `PASS: All ${totalChecks} spec, frontmatter, schema, example, and conformance checks succeeded.`
  );
}
