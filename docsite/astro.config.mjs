import { defineConfig } from 'astro/config';
import { unified } from '@astrojs/markdown-remark';
import starlight from '@astrojs/starlight';
import react from '@astrojs/react';
import sitemap from '@astrojs/sitemap';
import remarkMath from 'remark-math';
import rehypeKatex from 'rehype-katex';
import { buildStarlightSidebar, getSiteUrl } from './src/lib/spec-loader';
import { remarkPeleMermaid } from './src/lib/remark-pele-mermaid';
import { remarkPierreHighlights } from './src/lib/remark-pierre-highlights';
import { rehypeAtifSpec } from './src/lib/rehype-spec';

const siteUrl = getSiteUrl().replace(/\/+$/, '');

export default defineConfig({
  site: siteUrl,
  output: 'static',
  build: {
    format: 'directory',
  },
  trailingSlash: 'ignore',
  markdown: {
    syntaxHighlight: false,
    processor: unified({
      remarkPlugins: [remarkMath, remarkPeleMermaid, remarkPierreHighlights],
      rehypePlugins: [rehypeKatex, rehypeAtifSpec],
    }),
  },
  integrations: [
    starlight({
      title: 'ATIF',
      description:
        'Agent Trajectory Interchange Format — Open standard for streaming AI agent events, consolidated trajectories, canonical actions, and warehouse analytics.',
      favicon: '/favicon.svg',
      social: [
        {
          icon: 'github',
          label: 'GitHub',
          href: 'https://github.com/harbor-framework/atif',
        },
      ],
      customCss: ['./src/styles/custom.css'],
      expressiveCode: false,
      components: {
        Head: './src/components/starlight/Head.astro',
        SiteTitle: './src/components/starlight/SiteTitle.astro',
        Header: './src/components/starlight/Header.astro',
        PageTitle: './src/components/starlight/PageTitle.astro',
        Footer: './src/components/starlight/Footer.astro',
      },
      sidebar: buildStarlightSidebar(),
      credits: false,
      pagination: true,
    }),
    react(),
    sitemap({
      customPages: [`${siteUrl}/.well-known/skills/atif/SKILL.md`],
    }),
  ],
});
