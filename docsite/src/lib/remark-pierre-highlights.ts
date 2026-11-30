import {
  parseCodeMetaTitle,
  renderCodeBlockHtml,
  renderJsonlBlockHtml,
} from './code-highlight';

interface MdastNode {
  type: string;
  lang?: string | null;
  meta?: string | null;
  value?: string;
  children?: MdastNode[];
}

/**
 * Build-time remark plugin powered by `@pierre/highlights` (Min Light / Min Dark).
 *
 * Runs right after `remarkPeleMermaid` so Mermaid diagrams are already compiled
 * to SVGs, and transforms every remaining fenced code block into ATIF's unified
 * `.atif-code` frame — upgrading valid `jsonl` blocks into the interactive
 * wrapped + click-to-expand smart-compact JSONL viewer.
 */
export function remarkPierreHighlights() {
  return (tree: MdastNode) => {
    const visit = (node: MdastNode) => {
      if (!Array.isArray(node.children)) return;

      for (let i = 0; i < node.children.length; i++) {
        const child = node.children[i];
        if (child.type === 'code' && typeof child.value === 'string') {
          const lang = (child.lang ?? '').trim().toLowerCase();
          if (lang === 'mermaid') continue;
          const title = parseCodeMetaTitle(child.meta);
          const html =
            lang === 'jsonl'
              ? renderJsonlBlockHtml(child.value, title)
              : renderCodeBlockHtml(child.value, lang || 'text', title);

          node.children[i] = {
            type: 'html',
            value: html,
          };
          continue;
        }
        visit(child);
      }
    };

    visit(tree);
  };
}
