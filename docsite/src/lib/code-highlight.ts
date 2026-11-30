import {
  codeToHtml,
  isSupportedLanguage,
  minDark,
  minLight,
  type Lang,
  type Theme,
} from '@pierre/highlights';

const decoder = new TextDecoder();

/**
 * Min Light with improved comment contrast (#78828c vs original #C2C3C5) so
 * comments stay clearly legible on light cool-paper surfaces while keeping
 * Min's quiet monochrome-first palette intact.
 */
const atifMinLight: Theme = {
  ...minLight,
  style: {
    ...minLight.style,
    syntax: {
      ...(minLight.style.syntax ?? {}),
      comment: { color: '#78828c' },
      'comment.doc': { color: '#78828c' },
    },
  },
};

const THEMES = {
  light: atifMinLight,
  dark: minDark,
};

const LANG_DISPLAY: Record<string, string> = {
  ts: 'TS',
  typescript: 'TS',
  tsx: 'TSX',
  js: 'JS',
  javascript: 'JS',
  jsx: 'JSX',
  json: 'JSON',
  jsonc: 'JSONC',
  jsonl: 'JSONL',
  sql: 'SQL',
  proto: 'PROTO',
  protobuf: 'PROTO',
  py: 'PYTHON',
  python: 'PYTHON',
  sh: 'SH',
  bash: 'BASH',
  shell: 'SHELL',
  yaml: 'YAML',
  yml: 'YAML',
  md: 'MD',
  markdown: 'MD',
  text: 'TEXT',
  txt: 'TEXT',
  plaintext: 'TEXT',
};

const LANG_ALIASES: Record<string, string> = {
  txt: 'text',
  plaintext: 'text',
  sh: 'bash',
  shell: 'bash',
  proto: 'protobuf',
  py: 'python',
};

function resolveLang(lang?: string | null): Lang | 'text' {
  const normalized = (lang ?? 'text').trim().toLowerCase();
  const mapped = LANG_ALIASES[normalized] ?? normalized;
  if (mapped === 'text' || mapped === '') return 'text';
  return isSupportedLanguage(mapped) ? (mapped as Lang) : 'text';
}

function escapeHtml(str: string): string {
  return str
    .replace(/&/g, '&amp;')
    .replace(/</g, '&lt;')
    .replace(/>/g, '&gt;')
    .replace(/"/g, '&quot;');
}

function extractInnerCode(html: string): string {
  const match = html.match(/<code>([\s\S]*)<\/code>/);
  return match ? match[1] : html;
}

/**
 * Highlights a code snippet with `@pierre/highlights` (Min Light / Min Dark)
 * using dual CSS custom properties (`--hls-light` / `--hls-dark`) and returns
 * the inner `<code>` HTML.
 */
export function highlightCodeInnerHtml(code: string, lang?: string | null): string {
  const resolved = resolveLang(lang);
  if (resolved === 'text') {
    return escapeHtml(code);
  }
  const bytes = codeToHtml(code, {
    lang: resolved,
    themes: THEMES,
    defaultColor: false,
  });
  return extractInnerCode(decoder.decode(bytes));
}

/**
 * Inserts `<wbr>` break opportunities right after JSON punctuation tokens
 * (`,` and `{`) in `@pierre/highlights` HTML so soft-wrapped NDJSON lines
 * break cleanly between keys without ever adding characters to `.textContent`.
 */
function addJsonWrapBreaks(highlightedHtml: string): string {
  return highlightedHtml.replace(
    /(<span\b[^>]*>)([^<]*)(<\/span>)/g,
    (full, open: string, text: string, close: string) => {
      // Only split pure punctuation spans (never string literals containing commas/braces)
      if (!/^[\s{}\[\],:]+$/.test(text)) return full;
      const withBreaks = text.replace(/([,{])/g, '$1<wbr>');
      return `${open}${withBreaks}${close}`;
    }
  );
}

function stringifyInlineSpaced(val: unknown): string {
  if (val === null || typeof val !== 'object') return JSON.stringify(val);
  if (Array.isArray(val)) {
    if (val.length === 0) return '[]';
    return `[${val.map(stringifyInlineSpaced).join(', ')}]`;
  }
  const entries = Object.entries(val as Record<string, unknown>);
  if (entries.length === 0) return '{}';
  return `{ ${entries.map(([k, v]) => `${JSON.stringify(k)}: ${stringifyInlineSpaced(v)}`).join(', ')} }`;
}

/**
 * Formats a parsed JSON value in "smart compact" style: expands top-level and
 * major container structures cleanly while keeping short leaf objects/arrays
 * inline with breathable spacing up to `maxWidth` columns.
 */
export function formatSmartCompactJson(val: unknown, indent = 0, maxWidth = 86): string {
  const inline = stringifyInlineSpaced(val);
  if (inline.length + indent <= maxWidth || val === null || typeof val !== 'object') {
    return inline;
  }
  const pad = ' '.repeat(indent);
  const childPad = ' '.repeat(indent + 2);
  if (Array.isArray(val)) {
    const items = val.map((item) => childPad + formatSmartCompactJson(item, indent + 2, maxWidth));
    return `[\n${items.join(',\n')}\n${pad}]`;
  }
  const entries = Object.entries(val as Record<string, unknown>).map(
    ([k, v]) => `${childPad}${JSON.stringify(k)}: ${formatSmartCompactJson(v, indent + 2, maxWidth)}`
  );
  return `{\n${entries.join(',\n')}\n${pad}}`;
}

const COPY_ICON = `<svg class="atif-code__icon atif-code__icon--copy" width="13" height="13" viewBox="0 0 16 16" fill="none" aria-hidden="true"><rect x="5.25" y="5.25" width="8.5" height="8.5" rx="1.5" stroke="currentColor" stroke-width="1.4"/><path d="M10.75 5.25V3.5a1.5 1.5 0 0 0-1.5-1.5H3.5A1.5 1.5 0 0 0 2 3.5v5.75a1.5 1.5 0 0 0 1.5 1.5h1.75" stroke="currentColor" stroke-width="1.4"/></svg>`;
const CHECK_ICON = `<svg class="atif-code__icon atif-code__icon--check" width="13" height="13" viewBox="0 0 16 16" fill="none" aria-hidden="true"><path d="M3.25 8.5 6.5 11.75 12.75 4.5" stroke="currentColor" stroke-width="1.7" stroke-linecap="round" stroke-linejoin="round"/></svg>`;
const CHEVRON_ICON = `<svg class="atif-jsonl__chev" width="10" height="10" viewBox="0 0 12 12" fill="none" aria-hidden="true"><path d="M4.25 2.75 7.75 6l-3.5 3.25" stroke="currentColor" stroke-width="1.5" stroke-linecap="round" stroke-linejoin="round"/></svg>`;

export function parseCodeMetaTitle(meta?: string | null): string | null {
  if (!meta) return null;
  const quoted = meta.match(/\btitle=(?:"([^"]+)"|'([^']+)')/);
  if (quoted) return quoted[1] ?? quoted[2] ?? null;
  const bare = meta.match(/\btitle=([^\s]+)/);
  return bare ? bare[1] : null;
}

function renderBarLabel(title: string | null, lang?: string | null): string {
  if (title) {
    return `<span class="atif-code__title"><span class="atif-code__dot" aria-hidden="true"></span>${escapeHtml(title)}</span>`;
  }
  const key = (lang ?? 'text').trim().toLowerCase();
  const label = LANG_DISPLAY[key] ?? (key ? key.toUpperCase() : 'TEXT');
  return `<span class="atif-code__lang">${escapeHtml(label)}</span>`;
}

/**
 * Renders a standard syntax-highlighted code block using the unified `.atif-code` frame.
 */
export function renderCodeBlockHtml(
  code: string,
  lang?: string | null,
  title?: string | null
): string {
  const trimmed = code.replace(/\n$/, '');
  const inner = highlightCodeInnerHtml(trimmed, lang);
  const langAttr = escapeHtml((lang ?? 'text').trim().toLowerCase() || 'text');

  return [
    `<figure class="atif-code not-content" data-lang="${langAttr}">`,
    `  <div class="atif-code__bar">`,
    `    ${renderBarLabel(title ?? null, lang)}`,
    `    <div class="atif-code__actions">`,
    `      <button type="button" class="atif-code__btn" data-atif-copy aria-label="Copy code">`,
    `        ${COPY_ICON}${CHECK_ICON}<span data-atif-copy-label>Copy</span>`,
    `      </button>`,
    `    </div>`,
    `  </div>`,
    `  <div class="atif-code__body">`,
    `    <pre class="atif-code__pre highlights"><code>${inner}</code></pre>`,
    `  </div>`,
    `</figure>`,
  ].join('\n');
}

/**
 * Renders a `jsonl` block as wrapped NDJSON lines with disclosure arrows +
 * physical line numbers (`1..N`) that expand in place into smart-compact JSON.
 * Falls back to `renderCodeBlockHtml` if any non-empty line is not valid JSON.
 */
export function renderJsonlBlockHtml(code: string, title?: string | null): string {
  const rawLines = code
    .replace(/\r\n/g, '\n')
    .split('\n')
    .filter((l) => l.trim().length > 0);

  if (rawLines.length === 0) {
    return renderCodeBlockHtml(code, 'jsonl', title);
  }

  const parsedLines: Array<{ raw: string; parsed: unknown }> = [];
  for (const line of rawLines) {
    try {
      parsedLines.push({ raw: line, parsed: JSON.parse(line) });
    } catch {
      return renderCodeBlockHtml(code, 'jsonl', title);
    }
  }

  const rowsHtml = parsedLines
    .map(({ raw, parsed }, idx) => {
      const lineNo = idx + 1;
      const wrappedHtml = addJsonWrapBreaks(highlightCodeInnerHtml(raw, 'json'));
      const compactStr = formatSmartCompactJson(parsed, 0, 86);
      const expandedHtml = highlightCodeInnerHtml(compactStr, 'json');

      return [
        `    <div class="atif-jsonl__row" data-jsonl-row data-expanded="false">`,
        `      <button type="button" class="atif-jsonl__gutter" data-jsonl-gutter aria-expanded="false" aria-label="Toggle formatted JSON for line ${lineNo}">`,
        `        ${CHEVRON_ICON}<span class="atif-jsonl__num">${lineNo}</span>`,
        `      </button>`,
        `      <div class="atif-jsonl__cell" data-jsonl-cell>`,
        `        <pre class="atif-jsonl__pre atif-jsonl__pre--wrapped highlights"><code data-jsonl-raw>${wrappedHtml}</code></pre>`,
        `        <pre class="atif-jsonl__pre atif-jsonl__pre--expanded highlights" hidden><code>${expandedHtml}</code></pre>`,
        `      </div>`,
        `    </div>`,
      ].join('\n');
    })
    .join('\n');

  return [
    `<figure class="atif-code atif-code--jsonl not-content" data-lang="jsonl" data-atif-jsonl>`,
    `  <div class="atif-code__bar">`,
    `    ${renderBarLabel(title ?? null, 'jsonl')}`,
    `    <div class="atif-code__actions">`,
    `      <button type="button" class="atif-code__btn" data-jsonl-toggle-all>Expand all</button>`,
    `      <span class="atif-code__sep" aria-hidden="true"></span>`,
    `      <button type="button" class="atif-code__btn" data-atif-copy aria-label="Copy raw NDJSON">`,
    `        ${COPY_ICON}${CHECK_ICON}<span data-atif-copy-label>Copy</span>`,
    `      </button>`,
    `    </div>`,
    `  </div>`,
    `  <div class="atif-jsonl">`,
    rowsHtml,
    `  </div>`,
    `</figure>`,
  ].join('\n');
}
