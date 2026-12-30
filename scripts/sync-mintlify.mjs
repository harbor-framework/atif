#!/usr/bin/env node
/**
 * Deterministic generator synchronizing canonical `spec/` sources into
 * `docs-mintlify/` so `spec/` remains pure, immutable, Mintlify-free CommonMark.
 *
 * Usage:
 *   node scripts/sync-mintlify.mjs           # Write generated files
 *   node scripts/sync-mintlify.mjs --check   # Fail if docs-mintlify/ is out of sync
 */

import fs from 'node:fs';
import path from 'node:path';
import YAML from 'yaml';

const repoRoot = path.resolve(import.meta.dirname, '..');
const specRoot = path.join(repoRoot, 'spec');
const mintRoot = path.join(repoRoot, 'docs-mintlify');

const RAW_GITHUB_SPEC_BASE =
  'https://raw.githubusercontent.com/harbor-framework/atif/main/spec';

const checkOnly = process.argv.includes('--check');

function parseMarkdownWithFrontmatter(raw) {
  const normalized = raw.replace(/\r\n/g, '\n');
  const match = normalized.match(/^---\n([\s\S]*?)\n---\n?([\s\S]*)$/);
  if (!match) {
    return { frontmatter: {}, body: normalized };
  }
  const frontmatter = YAML.parse(match[1]) ?? {};
  return { frontmatter, body: match[2] };
}

function compareSemverDesc(a, b) {
  if (a.major !== b.major) return b.major - a.major;
  return b.minor - a.minor;
}

function formatReferenceSidebarTitle(slug, title) {
  switch (slug) {
    case 'canonical-actions':
      return 'Canonical Actions';
    case 'projections':
      return 'Wire & Warehouse Projections';
    case 'harness-examples':
      return 'Harness Examples';
    case 'v1-migration':
      return 'v1.x Migration';
    default:
      return title.replace(/^ATIF\s+v\d+\.\d+\s+/i, '').trim() || slug;
  }
}

function discoverVersions() {
  const entries = fs.readdirSync(specRoot, { withFileTypes: true });
  const raw = [];

  for (const entry of entries) {
    if (!entry.isDirectory()) continue;
    const match = entry.name.match(/^v(\d+)\.(\d+)$/);
    if (!match) continue;
    const specFile = path.join(specRoot, entry.name, 'SPEC.md');
    if (!fs.existsSync(specFile)) continue;

    const { frontmatter } = parseMarkdownWithFrontmatter(fs.readFileSync(specFile, 'utf8'));
    const changelogFile = path.join(specRoot, entry.name, 'CHANGELOG.md');
    const refsDir = path.join(specRoot, entry.name, 'references');
    const references = [];

    if (fs.existsSync(refsDir)) {
      for (const refEntry of fs.readdirSync(refsDir, { withFileTypes: true })) {
        if (!refEntry.isFile() || !refEntry.name.endsWith('.md')) continue;
        const refPath = path.join(refsDir, refEntry.name);
        const refFm = parseMarkdownWithFrontmatter(fs.readFileSync(refPath, 'utf8')).frontmatter;
        const slug = refEntry.name.replace(/\.md$/, '');
        references.push({
          slug,
          filePath: refPath,
          title: typeof refFm.title === 'string' ? refFm.title : slug,
          sidebarTitle: formatReferenceSidebarTitle(
            slug,
            typeof refFm.title === 'string' ? refFm.title : slug
          ),
          description: typeof refFm.description === 'string' ? refFm.description : '',
          order: typeof refFm.order === 'number' ? refFm.order : 50,
          pageId: `spec/${entry.name}/references/${slug}`,
        });
      }
      references.sort((a, b) => a.order - b.order || a.slug.localeCompare(b.slug));
    }

    raw.push({
      dirName: entry.name,
      major: Number(match[1]),
      minor: Number(match[2]),
      status: frontmatter.status === 'draft' ? 'draft' : 'final',
      title:
        typeof frontmatter.title === 'string'
          ? frontmatter.title
          : `ATIF ${entry.name} Specification`,
      description:
        typeof frontmatter.description === 'string'
          ? frontmatter.description
          : `ATIF ${entry.name} specification.`,
      releaseDate: typeof frontmatter.release_date === 'string' ? frontmatter.release_date : '',
      specFile,
      changelogFile: fs.existsSync(changelogFile) ? changelogFile : null,
      references,
    });
  }

  raw.sort(compareSemverDesc);

  const finalVersions = raw.filter((v) => v.status === 'final');
  const latest = finalVersions[0] ?? raw[0];
  const highestByMajor = new Map();
  for (const v of finalVersions) {
    if (!highestByMajor.has(v.major)) {
      highestByMajor.set(v.major, v.dirName);
    }
  }

  return raw.map((v) => {
    let role;
    if (v.status === 'draft') {
      role = 'draft';
    } else if (latest && v.dirName === latest.dirName) {
      role = 'latest';
    } else if (latest && v.major < latest.major && highestByMajor.get(v.major) === v.dirName) {
      role = 'legacy';
    } else {
      role = 'archived';
    }
    return { ...v, role };
  });
}

function resolveSpecHref(rawHref, sourceFilePath) {
  if (
    rawHref.startsWith('http://') ||
    rawHref.startsWith('https://') ||
    rawHref.startsWith('mailto:') ||
    rawHref.startsWith('#') ||
    rawHref.startsWith('/')
  ) {
    return null;
  }

  const [hrefPath, hashPart] = rawHref.split('#');
  if (!hrefPath) return null;
  const hash = hashPart ? `#${hashPart}` : '';

  const resolvedAbs = path.resolve(path.dirname(sourceFilePath), hrefPath);
  const relFromSpec = path.relative(specRoot, resolvedAbs).replace(/\\/g, '/');
  if (relFromSpec.startsWith('..')) return null;

  if (relFromSpec === 'CHANGELOG.md') {
    return `/spec/changelog${hash}`;
  }

  const versionMatch = relFromSpec.match(/^(v\d+\.\d+)\/(.+)$/);
  if (!versionMatch) return null;
  const [, vDir, subPath] = versionMatch;

  if (subPath === 'SPEC.md') {
    return `/spec/${vDir}${hash}`;
  }
  if (subPath === 'CHANGELOG.md') {
    return `/spec/${vDir}/changelog${hash}`;
  }

  const refMatch = subPath.match(/^references\/([^/]+)\.md$/);
  if (refMatch) {
    return `/spec/${vDir}/references/${refMatch[1]}${hash}`;
  }

  // Raw schema & example files: Mintlify natively serves .json/.yaml on all
  // plans; .proto, .sql, and .jsonl link to canonical raw GitHub URLs.
  if (subPath.startsWith('schema/') || subPath.startsWith('examples/')) {
    return `${RAW_GITHUB_SPEC_BASE}/${vDir}/${subPath}${hash}`;
  }

  return null;
}

const ALERT_TAG = {
  NOTE: 'Note',
  TIP: 'Tip',
  IMPORTANT: 'Info',
  WARNING: 'Warning',
  CAUTION: 'Warning',
};

function convertGitHubAlertsOutsideFences(markdown) {
  const lines = markdown.split('\n');
  const out = [];
  let inFence = false;
  let fenceChar = '';

  for (let i = 0; i < lines.length; i++) {
    const line = lines[i];
    const fenceMatch = line.match(/^\s*(`{3,}|~{3,})/);
    if (fenceMatch) {
      const marker = fenceMatch[1][0];
      if (!inFence) {
        inFence = true;
        fenceChar = marker;
      } else if (marker === fenceChar) {
        inFence = false;
        fenceChar = '';
      }
      out.push(line);
      continue;
    }

    if (!inFence) {
      const alertMatch = line.match(/^>\s*\[!(NOTE|TIP|IMPORTANT|WARNING|CAUTION)\]\s*(.*)$/i);
      if (alertMatch) {
        const tag = ALERT_TAG[alertMatch[1].toUpperCase()] ?? 'Note';
        const bodyLines = [];
        if (alertMatch[2]) bodyLines.push(alertMatch[2]);
        while (i + 1 < lines.length && /^>/.test(lines[i + 1])) {
          i++;
          bodyLines.push(lines[i].replace(/^>\s?/, ''));
        }
        out.push(`<${tag}>`);
        out.push(...bodyLines);
        out.push(`</${tag}>`);
        continue;
      }
    }

    out.push(line);
  }

  return out.join('\n');
}

function transformBodyForMintlify(rawBody, sourceFilePath) {
  let text = rawBody.replace(/\r\n/g, '\n').trim();

  // Strip a single redundant leading H1 (Mintlify renders H1 from frontmatter title)
  text = text.replace(/^#\s+[^\n]+\n+/, '');

  text = convertGitHubAlertsOutsideFences(text);

  const lines = text.split('\n');
  let inFence = false;
  let fenceChar = '';

  const transformed = lines.map((line) => {
    const fenceMatch = line.match(/^(\s*)(`{3,}|~{3,})(.*)$/);
    if (fenceMatch) {
      const [, indent, ticks, rest] = fenceMatch;
      const marker = ticks[0];
      if (!inFence) {
        inFence = true;
        fenceChar = marker;
        // Convert Expressive Code `title="file"` meta to Mintlify bare filename syntax
        const titleMatch = rest.match(/^(\S+)\s+title=(?:"([^"]+)"|'([^']+)'|(\S+))(.*)$/);
        if (titleMatch) {
          const [, lang, q1, q2, q3, trailing] = titleMatch;
          const fileName = q1 ?? q2 ?? q3;
          return `${indent}${ticks}${lang} ${fileName}${trailing}`;
        }
        return line;
      } else if (marker === fenceChar && rest.trim() === '') {
        inFence = false;
        fenceChar = '';
        return line;
      }
      return line;
    }

    if (inFence) return line;

    // Self-close void HTML tags outside inline code spans (required by MDX / `mint validate`)
    let updated = line
      .split(/(`[^`\n]*`)/g)
      .map((seg, idx) => {
        if (idx % 2 === 1) return seg; // inline code span
        return seg
          .replace(/<br\s*>/gi, '<br />')
          .replace(/<hr\s*>/gi, '<hr />');
      })
      .join('');

    // Rewrite relative spec/ links outside inline code spans
    updated = updated.replace(
      /(!?\[[^\]]*\]\()([^)\s]+)([^)]*\))/g,
      (full, prefix, rawHref, suffix) => {
        const resolved = resolveSpecHref(rawHref, sourceFilePath);
        return resolved ? `${prefix}${resolved}${suffix}` : full;
      }
    );

    return updated;
  });

  return transformed.join('\n').trim();
}

function buildStatusBanner(version, latest) {
  if (!version || version.role === 'latest' || !latest) return '';
  if (version.role === 'draft') {
    return [
      '<Info>',
      `  **Working draft** — ATIF ${version.dirName} is under development. For production use, see the latest finalized specification: [ATIF ${latest.dirName}](/spec/${latest.dirName}).`,
      '</Info>',
      '',
    ].join('\n');
  }
  if (version.role === 'legacy') {
    return [
      '<Warning>',
      `  **Legacy** — ATIF ${version.dirName} is the final release of the v${version.major}.x line. New work should target [ATIF ${latest.dirName}](/spec/${latest.dirName}); see the [migration guide](/guides/migrating-from-v1) for upgrading.`,
      '</Warning>',
      '',
    ].join('\n');
  }
  return [
    '<Info>',
    `  **Archived** — ATIF ${version.dirName} is preserved verbatim for historical reference. New work should target [ATIF ${latest.dirName}](/spec/${latest.dirName}).`,
    '</Info>',
    '',
  ].join('\n');
}

function yamlScalar(value) {
  return JSON.stringify(String(value ?? '').trim());
}

function renderMdxDocument({ title, description, sidebarTitle, sourceRel, banner, body, appendix }) {
  const fmLines = ['---', `title: ${yamlScalar(title)}`];
  if (sidebarTitle && sidebarTitle !== title) {
    fmLines.push(`sidebarTitle: ${yamlScalar(sidebarTitle)}`);
  }
  if (description) {
    fmLines.push(`description: ${yamlScalar(description)}`);
  }
  fmLines.push('---', '');

  const parts = [
    fmLines.join('\n').trimEnd(),
    `{/* AUTO-GENERATED from ${sourceRel} — do not edit directly. Run: node scripts/sync-mintlify.mjs */}`,
  ];
  if (banner) parts.push(banner.trimEnd());
  parts.push(body);
  if (appendix) parts.push(appendix.trimEnd());

  return parts.join('\n\n') + '\n';
}

function buildProjectionsSchemaAppendix(vDir) {
  const items = [
    {
      fileName: 'atif.proto',
      lang: 'protobuf',
      desc: 'Normative proto3 wire definitions for AtifRecord, TrajectoryEvent, Session, Trajectory, Step, Action, and CanonicalAction.',
    },
    {
      fileName: 'warehouse.sql',
      lang: 'sql',
      desc: 'Normalized six-table BigQuery / DuckDB / Parquet warehouse DDL.',
    },
  ];

  const blocks = [];
  for (const item of items) {
    const abs = path.join(specRoot, vDir, 'schema', item.fileName);
    if (!fs.existsSync(abs)) continue;
    const raw = fs.readFileSync(abs, 'utf8').replace(/\r\n/g, '\n').replace(/\n$/, '');
    const lineCount = raw.split('\n').length;
    const rawUrl = `${RAW_GITHUB_SPEC_BASE}/${vDir}/schema/${item.fileName}`;
    blocks.push(
      [
        `<Accordion title="${item.fileName} (${lineCount} lines)" defaultOpen={${item.fileName === 'atif.proto'}}>`,
        `${item.desc} [View raw on GitHub](${rawUrl}).`,
        '',
        `\`\`\`\`${item.lang} ${item.fileName}`,
        raw,
        '````',
        '</Accordion>',
      ].join('\n')
    );
  }

  if (blocks.length === 0) return '';
  return [
    '---',
    '',
    '## Canonical Schema Sources',
    '',
    `Embedded directly from \`spec/${vDir}/schema/\` by \`scripts/sync-mintlify.mjs\` so prose and schemas never drift.`,
    '',
    '<AccordionGroup>',
    ...blocks,
    '</AccordionGroup>',
  ].join('\n');
}

function buildSkillMd(versions, latest) {
  const primary =
    (latest && latest.major >= 2 ? latest : versions.find((v) => v.major >= 2)) ??
    latest ??
    versions[0];
  const vDir = primary.dirName;
  const isDraft = primary.role === 'draft';
  const legacy = versions.find((v) => v.role === 'legacy');
  const finalizedFallback = !legacy && latest && latest.dirName !== vDir ? latest : null;

  const rows = [
    `| Core ${vDir} Specification${isDraft ? ' (Working Draft)' : ''} | [\`/spec/${vDir}/index.md\`](/spec/${vDir}/index.md) | Dual-mode NDJSON spec, lineage, actions, compaction, blobs |`,
    `| Full Docs Bundle | [\`/llms-full.txt\`](https://atif.harborframework.com/llms-full.txt) | Complete Mintlify site concatenated in Markdown |`,
  ];

  for (const ref of primary.references) {
    rows.push(
      `| ${ref.sidebarTitle} | [\`/${ref.pageId}.md\`](/${ref.pageId}.md) | ${ref.description || 'Companion reference'} |`
    );
  }

  for (const schemaFile of [
    ['Record JSON Schema', 'atif-record.schema.json', true],
    ['Canonical Actions Schema', 'canonical-actions.schema.json', true],
    ['Common Defs Schema', 'common-defs.schema.json', true],
    ['Protobuf (`atif.proto`)', 'atif.proto', false],
    ['Warehouse DDL (`warehouse.sql`)', 'warehouse.sql', false],
  ]) {
    const [label, fileName, hostedLocal] = schemaFile;
    const href = hostedLocal
      ? `/schema/${vDir}/${fileName}`
      : `${RAW_GITHUB_SPEC_BASE}/${vDir}/schema/${fileName}`;
    rows.push(`| ${label} | [\`${fileName}\`](${href}) | Machine-readable schema |`);
  }

  for (const exFile of ['session.atif-e.jsonl', 'session.atif.jsonl']) {
    const href = `${RAW_GITHUB_SPEC_BASE}/${vDir}/examples/${exFile}`;
    rows.push(`| Reference Fixture (\`${exFile}\`) | [\`${exFile}\`](${href}) | Valid ${vDir} NDJSON example |`);
  }

  if (legacy) {
    rows.push(
      `| Legacy ${legacy.dirName} Specification | [\`/spec/${legacy.dirName}/index.md\`](/spec/${legacy.dirName}/index.md) | Final ATIF v${legacy.major}.x single-document JSON spec |`
    );
  } else if (finalizedFallback) {
    rows.push(
      `| Latest Finalized ${finalizedFallback.dirName} Specification | [\`/spec/${finalizedFallback.dirName}/index.md\`](/spec/${finalizedFallback.dirName}/index.md) | Final ATIF v${finalizedFallback.major}.x single-document JSON spec |`
    );
  }

  rows.push(
    '| v1.x to v2.0 Migration Guide | [`/guides/migrating-from-v1.md`](/guides/migrating-from-v1.md) | Practical upgrade path and breaking changes |',
    `| Master Changelog | [\`/spec/changelog.md\`](/spec/changelog.md) | Version timeline from v1.0 through ${vDir} |`
  );

  return [
    '---',
    'name: atif',
    'description: Agent Trajectory Interchange Format (ATIF v2.0) specification index, schemas, and migration references. Use when reading, generating, validating, consolidating, or migrating ATIF v1.x or v2.0 agent trajectories.',
    '---',
    '',
    '# ATIF (Agent Trajectory Interchange Format)',
    '',
    `ATIF ${vDir}${isDraft ? ' (working draft)' : ''} is a unified NDJSON standard for AI agent interaction traces with two document modes sharing one \`AtifRecord\` envelope: append-only runtime **events** (\`.atif-e.jsonl\`, \`document_type: "events"\`) and consolidated **trajectories** (\`.atif.jsonl\` / \`.atif.tar.zst\`, \`document_type: "trajectories"\`).`,
    'Readers dispatch on line 1 `meta.document_type` (never filename alone), fold event streams deterministically into contiguous `1..N` steps via 3-phase consolidation, and validate lines against JSON Schema 2020-12.',
    'Every page on this site exposes a raw `.md` mirror (append `.md` or send `Accept: text/markdown`).',
    '',
    '## Canonical References',
    '',
    '| Resource | Location | Purpose |',
    '| :--- | :--- | :--- |',
    ...rows,
    '',
    '## Quick Validation Checklist',
    '',
    '1. Verify line 1 is `{"type":"meta","meta":{"schema_version":"ATIF-v2.0","document_type":"events"|"trajectories",...}}`.',
    `2. Validate each NDJSON line against \`/schema/${vDir}/atif-record.schema.json\` (resolving \`$ref\` via \`canonical-actions.schema.json\` and \`common-defs.schema.json\`).`,
    '3. Keep `events` rows (`event`, `extension`) strictly separated from `trajectories` rows (`session`, `trajectory`, `step`, `extension`).',
    '',
  ].join('\n');
}

function buildDocsJson(versions, latest) {
  const drafts = versions.filter((v) => v.role === 'draft');
  const legacy = versions.find((v) => v.role === 'legacy');
  const archived = versions.filter((v) => v.role === 'archived');

  const navVersions = [];

  if (latest) {
    const latestSpecPages = [`spec/${latest.dirName}/index`];
    if (latest.changelogFile) latestSpecPages.push(`spec/${latest.dirName}/changelog`);

    const latestGroups = [
      {
        group: 'Getting started',
        pages: [
          'index',
          'guides/quickstart',
          'explainer',
          'guides/migrating-from-v1',
          'guides/sdks-and-tooling',
          'guides/writing-an-adapter',
          'guides/opentelemetry',
          'guides/opencode',
          'guides/ecosystem',
          'guides/governance',
          'ai-agents',
        ],
      },
      {
        group: `Specification (${latest.dirName})`,
        pages: latestSpecPages,
      },
    ];

    if (latest.references.length > 0) {
      latestGroups.push({
        group: `${latest.dirName} References`,
        pages: latest.references.map((r) => r.pageId),
      });
    }

    if (!legacy && archived.length > 0) {
      latestGroups.push({
        group: 'Archived specifications',
        pages: archived.map((v) => `spec/${v.dirName}/index`),
      });
    }

    const changelogPages = ['spec/changelog'];
    if (latest.changelogFile) changelogPages.push(`spec/${latest.dirName}/changelog`);
    if (legacy?.changelogFile) changelogPages.push(`spec/${legacy.dirName}/changelog`);

    const changelogGroups = [
      {
        group: 'Releases',
        pages: changelogPages,
      },
    ];
    if (!legacy && archived.length > 0) {
      const archivedChangelogs = archived
        .filter((v) => v.changelogFile)
        .map((v) => `spec/${v.dirName}/changelog`);
      if (archivedChangelogs.length > 0) {
        changelogGroups.push({
          group: 'Archived changelogs',
          pages: archivedChangelogs,
        });
      }
    }

    navVersions.push({
      version: latest.dirName,
      default: true,
      tag: 'Latest',
      tabs: [
        {
          tab: 'Docs',
          groups: latestGroups,
        },
        {
          tab: 'Changelog',
          groups: changelogGroups,
        },
      ],
    });
  }

  for (const draft of drafts) {
    const pages = [`spec/${draft.dirName}/index`];
    if (draft.changelogFile) pages.push(`spec/${draft.dirName}/changelog`);
    if (draft.major >= 2) pages.push('explainer');
    const groups = [{ group: `Working Draft (${draft.dirName})`, pages }];
    if (draft.references.length > 0) {
      groups.push({
        group: `${draft.dirName} References`,
        pages: draft.references.map((r) => r.pageId),
      });
    }
    navVersions.push({
      version: draft.dirName,
      tag: 'Draft',
      tabs: [{ tab: 'Docs', groups }],
    });
  }

  if (legacy) {
    const legacyPages = [`spec/${legacy.dirName}/index`];
    if (legacy.changelogFile) legacyPages.push(`spec/${legacy.dirName}/changelog`);
    legacyPages.push('guides/migrating-from-v1');

    const legacyGroups = [
      {
        group: `Specification (${legacy.dirName})`,
        pages: legacyPages,
      },
    ];

    if (archived.length > 0) {
      legacyGroups.push({
        group: 'Archived specifications',
        pages: archived.map((v) => `spec/${v.dirName}/index`),
      });
      const archivedChangelogs = archived
        .filter((v) => v.changelogFile)
        .map((v) => `spec/${v.dirName}/changelog`);
      if (archivedChangelogs.length > 0) {
        legacyGroups.push({
          group: 'Archived changelogs',
          pages: ['spec/changelog', ...archivedChangelogs],
        });
      }
    }

    navVersions.push({
      version: legacy.dirName,
      tag: 'Legacy',
      tabs: [
        {
          tab: 'Docs',
          groups: legacyGroups,
        },
      ],
    });
  }

  const latestHref = latest ? `/spec/${latest.dirName}` : '/spec/v2.0';

  const config = {
    $schema: 'https://mintlify.com/docs.json',
    name: 'ATIF',
    theme: 'luma',
    colors: {
      primary: '#111111',
      light: '#3F3F46',
      dark: '#F4F4F5',
    },
    favicon: '/logo/favicon.svg',
    logo: {
      light: '/logo/logo-light.svg',
      dark: '/logo/logo-dark.svg',
    },
    appearance: {
      default: 'system',
    },
    fonts: {
      family: 'Geist',
    },
    icons: {
      library: 'lucide',
    },
    background: {
      color: {
        light: '#FAFAFA',
        dark: '#09090B',
      },
    },
    styling: {
      eyebrows: 'breadcrumbs',
      codeblocks: 'system',
    },
    navbar: {
      links: [
        {
          label: 'Harbor Docs',
          href: 'https://docs.harborframework.com',
        },
        {
          type: 'github',
          href: 'https://github.com/harbor-framework/atif',
        },
      ],
    },
    footer: {
      socials: {
        github: 'https://github.com/harbor-framework/atif',
        discord: 'https://discord.gg/QVvyhRw5UQ',
      },
      links: [
        {
          header: 'Specification',
          items: [
            { label: `ATIF ${latest?.dirName ?? 'v2.0'}`, href: latestHref },
            { label: 'Canonical Actions', href: '/spec/v2.0/references/canonical-actions' },
            { label: 'Changelog', href: '/spec/changelog' },
            { label: 'Conformance Suite', href: 'https://github.com/harbor-framework/atif/tree/main/conformance' },
          ],
        },
        {
          header: 'Machine-Readable',
          items: [
            { label: 'AI Agents & Skill', href: '/ai-agents' },
            { label: 'llms.txt', href: 'https://atif.harborframework.com/llms.txt' },
            { label: 'llms-full.txt', href: 'https://atif.harborframework.com/llms-full.txt' },
            { label: 'JSON Schema', href: '/schema/v2.0/atif-record.schema.json' },
          ],
        },
        {
          header: 'Community',
          items: [
            { label: 'GitHub', href: 'https://github.com/harbor-framework/atif' },
            { label: 'Harbor', href: 'https://docs.harborframework.com' },
            { label: 'Discord', href: 'https://discord.gg/QVvyhRw5UQ' },
          ],
        },
      ],
    },
    contextual: {
      options: ['copy', 'view', 'claude', 'chatgpt'],
      display: 'header',
    },
    seo: {
      metatags: {
        canonical: 'https://atif.harborframework.com',
      },
    },
    redirects: [
      {
        source: '/spec',
        destination: latestHref,
        permanent: false,
      },
      {
        source: '/spec/v2.0/references/migration-and-extensions',
        destination: '/spec/v2.0/references/v1-migration',
        permanent: true,
      },
      {
        source: '/validator',
        destination: '/guides/quickstart#validate-with-json-schema-2020-12',
        permanent: false,
      },
    ],
    navigation: {
      global: {
        anchors: [
          {
            anchor: 'GitHub',
            icon: 'github',
            href: 'https://github.com/harbor-framework/atif',
          },
          {
            anchor: 'Harbor Docs',
            icon: 'book-open',
            href: 'https://docs.harborframework.com',
          },
          {
            anchor: 'Agent Skill',
            icon: 'bot',
            href: '/ai-agents',
          },
        ],
      },
      versions: navVersions,
    },
  };

  return JSON.stringify(config, null, 2) + '\n';
}

function buildExplainerSnippet(htmlSource) {
  return [
    '// AUTO-GENERATED from docs-mintlify/assets/atif-v2-explainer.html — do not edit directly.',
    '// Run: node scripts/sync-mintlify.mjs',
    '',
    `const EXPLAINER_HTML = ${JSON.stringify(htmlSource)};`,
    '',
    'const parseSlideHash = () => {',
    '  if (typeof window === "undefined") return null;',
    '  const m = window.location.hash.match(/^#(?:slide-)?(\\d+)$/i);',
    '  if (!m) return null;',
    '  const n = Number.parseInt(m[1], 10);',
    '  return Number.isFinite(n) && n >= 1 ? n - 1 : null;',
    '};',
    '',
    'export const AtifExplainer = () => {',
    '  const iframeRef = useRef(null);',
    '  const [topOffset, setTopOffset] = useState(48);',
    '  const [isDark, setIsDark] = useState(false);',
    '',
    '  useEffect(() => {',
    '    const measure = () => {',
    '      const nav = document.querySelector("#navbar, header");',
    '      if (!nav) return;',
    '      const rect = nav.getBoundingClientRect();',
    '      if (rect.bottom > 0 && rect.bottom < 200) {',
    '        setTopOffset(Math.round(rect.bottom));',
    '      }',
    '    };',
    '    measure();',
    '    window.addEventListener("resize", measure);',
    '',
    '    const postToDeck = (msg) => {',
    '      const win = iframeRef.current && iframeRef.current.contentWindow;',
    '      if (win) win.postMessage(msg, "*");',
    '    };',
    '',
    '    const readDark = () => document.documentElement.classList.contains("dark");',
    '    setIsDark(readDark());',
    '',
    '    const syncTheme = () => {',
    '      const dark = readDark();',
    '      setIsDark(dark);',
    '      postToDeck({ type: "atif-explainer:theme", theme: dark ? "dark" : "light" });',
    '    };',
    '',
    '    let ready = false;',
    '    const initialSlide = parseSlideHash();',
    '',
    '    const onMessage = (event) => {',
    '      const win = iframeRef.current && iframeRef.current.contentWindow;',
    '      if (!win || event.source !== win) return;',
    '      const data = event.data;',
    '      if (!data || typeof data !== "object") return;',
    '      if (data.type === "atif-explainer:ready") {',
    '        ready = true;',
    '        const dark = readDark();',
    '        setIsDark(dark);',
    '        const targetSlide = parseSlideHash() ?? initialSlide;',
    '        postToDeck({',
    '          type: "atif-explainer:init",',
    '          embedded: true,',
    '          theme: dark ? "dark" : "light",',
    '          slide: targetSlide,',
    '        });',
    '      } else if (ready && data.type === "atif-explainer:slide" && typeof data.index === "number") {',
    '        const nextHash = data.index === 0 ? "" : `#slide-${data.index + 1}`;',
    '        const nextUrl = window.location.pathname + window.location.search + nextHash;',
    '        if (window.location.hash !== nextHash) {',
    '          window.history.replaceState(null, "", nextUrl);',
    '        }',
    '      }',
    '    };',
    '',
    '    const onHashChange = () => {',
    '      const targetSlide = parseSlideHash();',
    '      if (targetSlide !== null) {',
    '        postToDeck({ type: "atif-explainer:go", slide: targetSlide });',
    '      }',
    '    };',
    '',
    '    const onKeyDown = (event) => {',
    '      const tag = event.target && event.target.tagName;',
    '      if (tag === "INPUT" || tag === "TEXTAREA" || tag === "SELECT") return;',
    '      if (event.metaKey || event.ctrlKey || event.altKey) return;',
    '      if (document.querySelector(\'[role="dialog"]\')) return;',
    '      const forwarded = new Set([',
    '        "ArrowRight", "ArrowLeft", "PageDown", "PageUp", "Home", "End",',
    '        "t", "T", "Escape", "d", "D",',
    '      ]);',
    '      if (forwarded.has(event.key)) {',
    '        event.preventDefault();',
    '        postToDeck({ type: "atif-explainer:key", key: event.key });',
    '      }',
    '    };',
    '',
    '    const observer = new MutationObserver(syncTheme);',
    '    observer.observe(document.documentElement, { attributes: true, attributeFilter: ["class"] });',
    '    window.addEventListener("message", onMessage);',
    '    window.addEventListener("hashchange", onHashChange);',
    '    window.addEventListener("keydown", onKeyDown);',
    '',
    '    return () => {',
    '      window.removeEventListener("resize", measure);',
    '      window.removeEventListener("message", onMessage);',
    '      window.removeEventListener("hashchange", onHashChange);',
    '      window.removeEventListener("keydown", onKeyDown);',
    '      observer.disconnect();',
    '    };',
    '  }, []);',
    '',
    '  return (',
    '    <div',
    '      style={{',
    '        width: "100%",',
    '        height: `calc(100dvh - ${topOffset}px)`,',
    '        overflow: "hidden",',
    '        background: isDark ? "#09090b" : "#fafafa",',
    '      }}',
    '    >',
    '      <iframe',
    '        ref={iframeRef}',
    '        srcDoc={EXPLAINER_HTML}',
    '        title="ATIF v2.0 Interactive Explainer"',
    '        sandbox="allow-scripts allow-forms allow-popups allow-presentation"',
    '        style={{ width: "100%", height: "100%", border: 0, display: "block", background: "transparent" }}',
    '      />',
    '    </div>',
    '  );',
    '};',
    '',
  ].join('\n');
}

function collectGeneratedFiles() {
  const files = new Map();
  const versions = discoverVersions();
  const latest = versions.find((v) => v.role === 'latest') ?? versions[0];

  // 1. Master spec/CHANGELOG.md
  const masterChangelog = path.join(specRoot, 'CHANGELOG.md');
  if (fs.existsSync(masterChangelog)) {
    const { frontmatter, body } = parseMarkdownWithFrontmatter(
      fs.readFileSync(masterChangelog, 'utf8')
    );
    files.set(
      'spec/changelog.mdx',
      Buffer.from(
        renderMdxDocument({
          title: frontmatter.title ?? 'ATIF Specification Changelog',
          sidebarTitle: 'Version History',
          description: frontmatter.description ?? 'Complete ATIF version timeline.',
          sourceRel: 'spec/CHANGELOG.md',
          banner: '',
          body: transformBodyForMintlify(body, masterChangelog),
        }),
        'utf8'
      )
    );
  }

  // 2. All discovered spec/vX.Y/ versions, changelogs, and references
  for (const v of versions) {
    const banner = buildStatusBanner(v, latest);

    const specParsed = parseMarkdownWithFrontmatter(fs.readFileSync(v.specFile, 'utf8'));
    files.set(
      `spec/${v.dirName}/index.mdx`,
      Buffer.from(
        renderMdxDocument({
          title: v.title,
          sidebarTitle:
            v.role === 'latest' || v.role === 'legacy' || v.role === 'draft'
              ? 'Core Specification'
              : `ATIF ${v.dirName}`,
          description: v.description,
          sourceRel: `spec/${v.dirName}/SPEC.md`,
          banner,
          body: transformBodyForMintlify(specParsed.body, v.specFile),
        }),
        'utf8'
      )
    );

    if (v.changelogFile) {
      const clParsed = parseMarkdownWithFrontmatter(fs.readFileSync(v.changelogFile, 'utf8'));
      files.set(
        `spec/${v.dirName}/changelog.mdx`,
        Buffer.from(
          renderMdxDocument({
            title: clParsed.frontmatter.title ?? `ATIF ${v.dirName} Changelog`,
            sidebarTitle: `${v.dirName} Changelog`,
            description:
              clParsed.frontmatter.description ?? `Release notes for ATIF ${v.dirName}.`,
            sourceRel: `spec/${v.dirName}/CHANGELOG.md`,
            banner,
            body: transformBodyForMintlify(clParsed.body, v.changelogFile),
          }),
          'utf8'
        )
      );
    }

    for (const ref of v.references) {
      const refParsed = parseMarkdownWithFrontmatter(fs.readFileSync(ref.filePath, 'utf8'));
      const appendix =
        ref.slug === 'projections' ? buildProjectionsSchemaAppendix(v.dirName) : '';
      files.set(
        `${ref.pageId}.mdx`,
        Buffer.from(
          renderMdxDocument({
            title: ref.title,
            sidebarTitle: ref.sidebarTitle,
            description: ref.description,
            sourceRel: `spec/${v.dirName}/references/${ref.slug}.md`,
            banner,
            body: transformBodyForMintlify(refParsed.body, ref.filePath),
            appendix,
          }),
          'utf8'
        )
      );
    }

    // 3. Copy Mintlify-supported static schema files (.json, .yaml) verbatim
    const schemaDir = path.join(specRoot, v.dirName, 'schema');
    if (fs.existsSync(schemaDir)) {
      for (const entry of fs.readdirSync(schemaDir, { withFileTypes: true })) {
        if (!entry.isFile()) continue;
        if (entry.name.endsWith('.json') || entry.name.endsWith('.yaml')) {
          files.set(
            `schema/${v.dirName}/${entry.name}`,
            fs.readFileSync(path.join(schemaDir, entry.name))
          );
        }
      }
    }
  }

  // 4. Custom Mintlify root skill.md override
  files.set('skill.md', Buffer.from(buildSkillMd(versions, latest), 'utf8'));

  // 5. Standalone single-file ATIF v2.0 interactive explainer wrapped as a Mintlify JSX snippet
  const explainerHtmlPath = path.join(mintRoot, 'assets', 'atif-v2-explainer.html');
  if (fs.existsSync(explainerHtmlPath)) {
    const htmlSource = fs.readFileSync(explainerHtmlPath, 'utf8').replace(/\r\n/g, '\n');
    files.set('snippets/atif-explainer.jsx', Buffer.from(buildExplainerSnippet(htmlSource), 'utf8'));
  }

  // 6. Generated docs.json with derived navigation.versions
  files.set('docs.json', Buffer.from(buildDocsJson(versions, latest), 'utf8'));

  return files;
}

function walkManagedDir(relDir) {
  const absDir = path.join(mintRoot, relDir);
  const found = [];
  if (!fs.existsSync(absDir)) return found;
  const walk = (dir) => {
    for (const entry of fs.readdirSync(dir, { withFileTypes: true })) {
      const full = path.join(dir, entry.name);
      if (entry.isDirectory()) {
        walk(full);
      } else if (entry.isFile()) {
        found.push(path.relative(mintRoot, full).replace(/\\/g, '/'));
      }
    }
  };
  walk(absDir);
  return found.sort();
}

const expectedFiles = collectGeneratedFiles();
const managedRoots = ['spec', 'schema'];
const existingManaged = managedRoots.flatMap((d) => walkManagedDir(d));
const staleFiles = existingManaged.filter((rel) => !expectedFiles.has(rel));

if (checkOnly) {
  const drifted = [];
  for (const [rel, expectedBuf] of [...expectedFiles.entries()].sort((a, b) =>
    a[0].localeCompare(b[0])
  )) {
    const abs = path.join(mintRoot, rel);
    if (!fs.existsSync(abs)) {
      drifted.push(`missing: docs-mintlify/${rel}`);
      continue;
    }
    const actualBuf = fs.readFileSync(abs);
    if (Buffer.compare(actualBuf, expectedBuf) !== 0) {
      drifted.push(`out-of-date: docs-mintlify/${rel}`);
    }
  }
  for (const rel of staleFiles) {
    drifted.push(`stale: docs-mintlify/${rel}`);
  }

  if (drifted.length > 0) {
    console.error(
      `FAIL: docs-mintlify/ is out of sync with spec/ (${drifted.length} issue(s)).\n` +
        `Run \`node scripts/sync-mintlify.mjs\` and commit the updated files:\n` +
        drifted.map((d) => `  - ${d}`).join('\n')
    );
    process.exit(1);
  }
  console.log(
    `PASS: docs-mintlify/ is strictly in sync with spec/ (${expectedFiles.size} generated files verified).`
  );
} else {
  for (const rel of staleFiles) {
    fs.unlinkSync(path.join(mintRoot, rel));
  }
  for (const [rel, buf] of expectedFiles.entries()) {
    const abs = path.join(mintRoot, rel);
    fs.mkdirSync(path.dirname(abs), { recursive: true });
    fs.writeFileSync(abs, buf);
  }
  console.log(
    `Synced ${expectedFiles.size} generated files into docs-mintlify/ (removed ${staleFiles.length} stale file(s)).`
  );
}
