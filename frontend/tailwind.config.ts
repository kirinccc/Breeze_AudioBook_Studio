import type { Config } from "tailwindcss";

export default {
  content: ["./index.html", "./src/**/*.{vue,ts,tsx}"],
  theme: {
    extend: {
      colors: {
        "ink-bg": "var(--ink-bg)",
        "ink-surface": "var(--ink-surface)",
        "ink-subtle": "var(--ink-surface-subtle)",
        "ink-text": "var(--ink-text)",
        "ink-secondary": "var(--ink-text-secondary)",
        "ink-tertiary": "var(--ink-text-tertiary)",
        "ink-line": "var(--ink-line)",
        "ink-chip": "var(--ink-chip)",
        "ink-solid-fg": "var(--ink-on-solid)",
        "ink-ok": "var(--ink-semantic-ok)",
        "ink-warn": "var(--ink-semantic-warn)",
        "ink-err": "var(--ink-semantic-err)",
        "studio-accent": "var(--studio-accent)",
        "studio-accent-hover": "var(--studio-accent-hover)",
        "studio-accent-soft": "var(--studio-accent-soft)",
      },
      boxShadow: {
        "studio-sm": "var(--studio-shadow-sm)",
        "studio-md": "var(--studio-shadow-md)",
      },
      fontFamily: {
        sans: [
          "Inter",
          "-apple-system",
          "BlinkMacSystemFont",
          "Segoe UI",
          "PingFang SC",
          "Hiragino Sans GB",
          "Microsoft YaHei UI",
          "sans-serif",
        ],
        serif: ['"LXGW WenKai"', '"Songti SC"', '"Noto Serif SC"', "serif"],
        mono: ['"JetBrains Mono"', '"Cascadia Mono"', "Consolas", "monospace"],
      },
    },
  },
  plugins: [],
} satisfies Config;
