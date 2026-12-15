import { Fragment, useState } from 'react';

interface MarkdownRendererProps {
  content: string;
  onSelectCitation?: (citation: string) => void;
}

type BlockNode =
  | { type: 'heading'; level: number; text: string }
  | { type: 'code'; lang: string; code: string }
  | { type: 'table'; headers: string[]; rows: string[][] }
  | { type: 'list'; ordered: boolean; items: string[] }
  | { type: 'blockquote'; lines: string[] }
  | { type: 'hr' }
  | { type: 'paragraph'; text: string };

const SAFE_URL_RE = /^(?:https?:\/\/|\/)/i;
const INLINE_TOKEN_RE =
  /(`[^`]+`|\*\*[^*]+\*\*|\[[^\]]+\]\([^)]+\)|(?:[A-Za-z0-9_.-]+\.(?:pdf|md|log|txt|yaml|yml|c|h|py|json)(?![A-Za-z0-9_])(?:\s*P\.\d+|:L\d+(?:-L\d+)?)?))/g;

function isTableSeparator(line: string): boolean {
  const trimmed = line.trim();
  if (!trimmed.includes('|')) {
    return false;
  }
  const cells = trimmed
    .replace(/^\|/, '')
    .replace(/\|$/, '')
    .split('|')
    .map((c) => c.trim());
  return cells.length > 0 && cells.every((c) => /^:?-{3,}:?$/.test(c));
}

function splitTableRow(line: string): string[] {
  return line
    .trim()
    .replace(/^\|/, '')
    .replace(/\|$/, '')
    .split('|')
    .map((c) => c.trim());
}

function parseBlocks(raw: string): BlockNode[] {
  const lines = raw.replace(/\r\n/g, '\n').split('\n');
  const blocks: BlockNode[] = [];
  let i = 0;

  while (i < lines.length) {
    const line = lines[i];
    const trimmed = line.trim();

    if (!trimmed) {
      i += 1;
      continue;
    }

    // Fenced code block (with diff syntax highlighting support)
    if (trimmed.startsWith('```')) {
      const lang = trimmed.slice(3).trim().toLowerCase();
      const codeLines: string[] = [];
      i += 1;
      while (i < lines.length && !lines[i].trim().startsWith('```')) {
        codeLines.push(lines[i]);
        i += 1;
      }
      if (i < lines.length) {
        i += 1;
      }
      blocks.push({ type: 'code', lang, code: codeLines.join('\n') });
      continue;
    }

    // Horizontal rule
    if (/^(?:-{3,}|\*{3,}|_{3,})$/.test(trimmed)) {
      blocks.push({ type: 'hr' });
      i += 1;
      continue;
    }

    // Heading
    const hMatch = /^(#{1,4})\s+(.+)$/.exec(trimmed);
    if (hMatch) {
      blocks.push({ type: 'heading', level: hMatch[1].length, text: hMatch[2].trim() });
      i += 1;
      continue;
    }

    // GFM Table
    if (trimmed.includes('|') && i + 1 < lines.length && isTableSeparator(lines[i + 1])) {
      const headers = splitTableRow(line);
      const rows: string[][] = [];
      i += 2;
      while (i < lines.length && lines[i].trim().includes('|') && !lines[i].trim().startsWith('```')) {
        rows.push(splitTableRow(lines[i]));
        i += 1;
      }
      blocks.push({ type: 'table', headers, rows });
      continue;
    }

    // Blockquote
    if (trimmed.startsWith('>')) {
      const qLines: string[] = [];
      while (i < lines.length && lines[i].trim().startsWith('>')) {
        qLines.push(lines[i].trim().replace(/^>\s?/, ''));
        i += 1;
      }
      blocks.push({ type: 'blockquote', lines: qLines });
      continue;
    }

    // Unordered or ordered list
    const isUl = /^[-*+]\s+/.test(trimmed);
    const isOl = /^\d+\.\s+/.test(trimmed);
    if (isUl || isOl) {
      const ordered = isOl;
      const items: string[] = [];
      while (i < lines.length) {
        const cur = lines[i].trim();
        if (ordered && /^\d+\.\s+/.test(cur)) {
          items.push(cur.replace(/^\d+\.\s+/, ''));
          i += 1;
        } else if (!ordered && /^[-*+]\s+/.test(cur)) {
          items.push(cur.replace(/^[-*+]\s+/, ''));
          i += 1;
        } else {
          break;
        }
      }
      blocks.push({ type: 'list', ordered, items });
      continue;
    }

    // Paragraph
    const paraLines: string[] = [];
    while (i < lines.length) {
      const cur = lines[i].trim();
      if (
        !cur ||
        cur.startsWith('```') ||
        cur.startsWith('>') ||
        /^(#{1,4})\s+/.test(cur) ||
        /^[-*+]\s+/.test(cur) ||
        /^\d+\.\s+/.test(cur) ||
        /^(?:-{3,}|\*{3,}|_{3,})$/.test(cur) ||
        (cur.includes('|') && i + 1 < lines.length && isTableSeparator(lines[i + 1]))
      ) {
        break;
      }
      paraLines.push(lines[i]);
      i += 1;
    }
    blocks.push({ type: 'paragraph', text: paraLines.join('\n') });
  }

  return blocks;
}

function CodeBlockView({ lang, code }: { lang: string; code: string }) {
  const [copied, setCopied] = useState(false);
  const isDiff = lang === 'diff' || lang === 'patch';

  const handleCopy = async () => {
    try {
      await navigator.clipboard.writeText(code);
      setCopied(true);
      window.setTimeout(() => setCopied(false), 1800);
    } catch {
      // clipboard unavailable in restricted environments
    }
  };

  return (
    <div className="my-2.5 rounded-xl border border-slate-200 bg-slate-950 text-slate-100 overflow-hidden">
      <div className="px-3 py-1.5 bg-slate-900 border-b border-slate-800 flex items-center justify-between text-[11px] font-mono text-slate-400">
        <span>{lang || 'text'}</span>
        <button
          type="button"
          onClick={() => void handleCopy()}
          className="px-2 py-0.5 rounded bg-slate-800 hover:bg-slate-700 text-slate-200 transition"
        >
          {copied ? '已复制' : '复制代码'}
        </button>
      </div>
      <pre className="p-3 overflow-x-auto text-xs font-mono leading-relaxed">
        {isDiff ? (
          <code>
            {code.split('\n').map((ln, idx) => {
              let lineCls = 'block text-slate-200';
              if (ln.startsWith('+') && !ln.startsWith('+++')) {
                lineCls = 'block bg-emerald-950/80 text-emerald-300 px-1 -mx-1';
              } else if (ln.startsWith('-') && !ln.startsWith('---')) {
                lineCls = 'block bg-rose-950/80 text-rose-300 px-1 -mx-1';
              } else if (ln.startsWith('@@')) {
                lineCls = 'block text-sky-300 font-semibold';
              }
              return (
                <span key={idx} className={lineCls}>
                  {ln || ' '}
                </span>
              );
            })}
          </code>
        ) : (
          <code>{code}</code>
        )}
      </pre>
    </div>
  );
}

function renderInline(text: string, onSelectCitation?: (citation: string) => void) {
  const parts: React.ReactNode[] = [];
  let lastIdx = 0;
  let match: RegExpExecArray | null;
  INLINE_TOKEN_RE.lastIndex = 0;

  while ((match = INLINE_TOKEN_RE.exec(text)) !== null) {
    if (match.index > lastIdx) {
      parts.push(<Fragment key={`t-${lastIdx}`}>{text.slice(lastIdx, match.index)}</Fragment>);
    }
    const token = match[0];
    const key = `m-${match.index}`;

    if (token.startsWith('`') && token.endsWith('`')) {
      parts.push(
        <code
          key={key}
          className="px-1.5 py-0.5 rounded bg-slate-100 text-slate-800 font-mono text-[12px]"
        >
          {token.slice(1, -1)}
        </code>,
      );
    } else if (token.startsWith('**') && token.endsWith('**')) {
      parts.push(
        <strong key={key} className="font-semibold text-ink">
          {token.slice(2, -2)}
        </strong>,
      );
    } else if (token.startsWith('[')) {
      const lm = /^\[([^\]]+)\]\(([^)]+)\)$/.exec(token);
      if (lm) {
        const label = lm[1];
        const href = lm[2].trim();
        if (SAFE_URL_RE.test(href)) {
          parts.push(
            <a
              key={key}
              href={href}
              target="_blank"
              rel="noopener noreferrer"
              className="text-cobalt underline hover:text-blue-800"
            >
              {label}
            </a>,
          );
        } else {
          parts.push(<span key={key}>{label}</span>);
        }
      } else {
        parts.push(<Fragment key={key}>{token}</Fragment>);
      }
    } else if (onSelectCitation) {
      parts.push(
        <button
          key={key}
          type="button"
          onClick={() => onSelectCitation(token)}
          className="inline-flex items-center px-1.5 py-0.5 mx-0.5 rounded bg-blue-50 hover:bg-blue-100 text-cobalt font-mono text-[11px] border border-blue-200/80 transition"
        >
          {token}
        </button>,
      );
    } else {
      parts.push(
        <code
          key={key}
          className="px-1 py-0.5 rounded bg-slate-100 text-slate-800 font-mono text-[12px]"
        >
          {token}
        </code>,
      );
    }
    lastIdx = match.index + token.length;
  }

  if (lastIdx < text.length) {
    parts.push(<Fragment key={`e-${lastIdx}`}>{text.slice(lastIdx)}</Fragment>);
  }
  return parts;
}

export function extractCitations(content: string): string[] {
  const found = new Set<string>();
  const re =
    /[A-Za-z0-9_.-]+\.(?:pdf|md|log|txt|yaml|yml|c|h|py|json)(?![A-Za-z0-9_])(?:\s*P\.\d+|:L\d+(?:-L\d+)?)?/g;
  let m: RegExpExecArray | null;
  while ((m = re.exec(content)) !== null) {
    found.add(m[0]);
  }
  return Array.from(found);
}

export function MarkdownRenderer({ content, onSelectCitation }: MarkdownRendererProps) {
  const blocks = parseBlocks(content || '');

  return (
    <div className="space-y-2.5 text-sm leading-relaxed text-ink break-words">
      {blocks.map((block, idx) => {
        if (block.type === 'heading') {
          const cls =
            block.level === 1
              ? 'text-base font-bold text-ink mt-3'
              : block.level === 2
                ? 'text-sm font-bold text-ink mt-2.5'
                : 'text-xs font-semibold text-slate-800 mt-2';
          return (
            <div key={idx} className={cls}>
              {renderInline(block.text, onSelectCitation)}
            </div>
          );
        }
        if (block.type === 'code') {
          return <CodeBlockView key={idx} lang={block.lang} code={block.code} />;
        }
        if (block.type === 'hr') {
          return <hr key={idx} className="border-line my-3" />;
        }
        if (block.type === 'blockquote') {
          return (
            <blockquote
              key={idx}
              className="border-l-2 border-slate-300 bg-slate-50/80 pl-3 py-1.5 text-xs text-slate-700 rounded-r-lg"
            >
              {block.lines.map((ln, lIdx) => (
                <p key={lIdx}>{renderInline(ln, onSelectCitation)}</p>
              ))}
            </blockquote>
          );
        }
        if (block.type === 'table') {
          return (
            <div key={idx} className="overflow-x-auto rounded-xl border border-line my-2">
              <table className="w-full text-left text-xs border-collapse">
                <thead className="bg-slate-50 border-b border-line">
                  <tr>
                    {block.headers.map((h, hIdx) => (
                      <th key={hIdx} className="px-3 py-2 font-semibold text-ink">
                        {renderInline(h, onSelectCitation)}
                      </th>
                    ))}
                  </tr>
                </thead>
                <tbody>
                  {block.rows.map((row, rIdx) => (
                    <tr key={rIdx} className="border-b border-slate-100 last:border-0">
                      {row.map((cell, cIdx) => (
                        <td key={cIdx} className="px-3 py-1.5 text-slate-700 align-top">
                          {renderInline(cell, onSelectCitation)}
                        </td>
                      ))}
                    </tr>
                  ))}
                </tbody>
              </table>
            </div>
          );
        }
        if (block.type === 'list') {
          const Tag = block.ordered ? 'ol' : 'ul';
          const listCls = block.ordered
            ? 'list-decimal pl-5 space-y-1'
            : 'list-disc pl-5 space-y-1';
          return (
            <Tag key={idx} className={listCls}>
              {block.items.map((item, iIdx) => (
                <li key={iIdx}>{renderInline(item, onSelectCitation)}</li>
              ))}
            </Tag>
          );
        }
        return (
          <p key={idx} className="whitespace-pre-wrap">
            {renderInline(block.text, onSelectCitation)}
          </p>
        );
      })}
    </div>
  );
}
