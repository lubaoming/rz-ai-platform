import { isValidElement, useEffect, useState, type ReactNode } from 'react';
import ReactMarkdown from 'react-markdown';
import remarkGfm from 'remark-gfm';
import rehypeHighlight from 'rehype-highlight';
import TableActions from './TableActions';
import MermaidRenderer from './MermaidRenderer';
import { ImageLightbox } from './ImageLightbox';
import client from '../api/client';
import { cn } from '@/lib/utils';

/** Markdown 图片：/api 产物 URL 需 Bearer → 先拉 blob；点击打开全屏放大。 */
function MarkdownImage({ src, alt }: { src?: string; alt?: string }) {
  const [url, setUrl] = useState<string | null>(null);
  const [failed, setFailed] = useState(false);
  const [open, setOpen] = useState(false);
  const isApi = !!src && src.startsWith('/api/');

  useEffect(() => {
    if (!src || !isApi) return;
    let cancelled = false;
    let objectUrl: string | null = null;
    setFailed(false);
    const rel = src.replace(/^\/api\/v1/, '');
    client.get(rel, { responseType: 'blob' })
      .then((resp) => {
        if (cancelled) return;
        objectUrl = URL.createObjectURL(resp.data);
        setUrl(objectUrl);
      })
      .catch(() => { if (!cancelled) setFailed(true); });
    return () => {
      cancelled = true;
      if (objectUrl) URL.revokeObjectURL(objectUrl);
    };
  }, [src, isApi]);

  if (!src) return null;
  if (isApi && failed) {
    return <span className="text-xs text-muted-foreground">{alt || '图片加载失败'}</span>;
  }
  const displaySrc = isApi ? url : src;
  if (!displaySrc) return null;
  return (
    <>
      <img
        src={displaySrc}
        alt={alt || ''}
        onClick={(e) => {
          e.stopPropagation();
          setOpen(true);
        }}
        className="max-w-full cursor-zoom-in rounded"
      />
      {open && (
        <ImageLightbox src={displaySrc} alt={alt} onClose={() => setOpen(false)} />
      )}
    </>
  );
}

/**
 * 助手 Markdown 的渲染规则（聊天回答与 .md 产物预览共用同一套）。
 *
 * - 外链：联网调研会产出模型写的来源链接，必须新窗口打开 + rel=noopener，
 *   并显示域名让用户看清去哪（模型生成的 URL 不可信，不能让它静默接管当前页）。
 * - 表格：包 TableActions（复制/导出）。
 * - 代码块：language-mermaid 走本地 MermaidRenderer。
 */
const markdownComponents = {
  a: ({ href, children }: { href?: string; children?: ReactNode }) => {
    let host = '';
    try {
      host = href ? new URL(href).hostname : '';
    } catch {
      host = '';
    }
    return (
      <a
        href={href}
        target="_blank"
        rel="noopener noreferrer"
        title={href}
        className="break-all text-primary underline underline-offset-2 hover:opacity-80"
      >
        {children}
        {host && <span className="ml-1 text-xs text-muted-foreground">({host})</span>}
      </a>
    );
  },
  table: ({ children }: { children?: ReactNode }) => {
    return (
      <TableActions>
        <table className="assistant-table">{children}</table>
      </TableActions>
    );
  },
  img: ({ src, alt }: { src?: string; alt?: string }) => (
    <MarkdownImage src={typeof src === 'string' ? src : undefined} alt={alt} />
  ),
  pre: ({ children }: { children?: ReactNode }) => {
    // mermaid 渲染成 div，不能再套进 <pre>
    const first = Array.isArray(children) ? children[0] : children;
    if (isValidElement(first) && first.type === MermaidRenderer) return <>{children}</>;
    return <pre className="overflow-x-auto rounded-lg bg-muted p-3 my-3">{children}</pre>;
  },
  code: ({ className, children }: { className?: string; children?: ReactNode }) => {
    const raw = String(children);
    // rehype-highlight 可能给已有类名追加 hljs，故用 includes 判断
    if (className?.includes('language-mermaid')) {
      return <MermaidRenderer code={raw.replace(/\n$/, '')} />;
    }
    // 块级：高亮后 children 是 token 元素树（不能 String 化），无语言的围栏块以换行结尾；
    // <pre> 外壳统一由上面的 pre 组件提供，这里只返回 <code>，避免 <pre><pre> 嵌套。
    if (className?.includes('hljs') || raw.endsWith('\n')) {
      return (
        <code className={cn(className, 'text-xs font-mono')}>{children}</code>
      );
    }
    return (
      <code className="rounded bg-muted px-1 py-0.5 text-xs font-mono">{children}</code>
    );
  },
};

/**
 * 统一的 Markdown 渲染块。
 *
 * 外层带 `assistant-msg` —— 标题/列表/表格/引用等排版样式都挂在该作用域下
 * （见 `web/src/index.css`），所以产物预览必须套同一层，否则排版会散掉。
 */
export function MarkdownContent({
  content,
  className,
}: {
  content: string;
  className?: string;
}) {
  return (
    <div className={cn('assistant-msg max-w-none', className)}>
      {/*
        ⚠️ `singleTilde: false` —— 只让 `~~成对~~` 才是删除线，**单个 `~` 原样显示**。
        为什么必须关：中文里 `~` 当**区间符**太常见（模型和人都这么写：`25.4~26.1℃`、`30~60%`），
        而 remark-gfm 的删除线**默认允许单个 `~`**
        （`micromark-extension-gfm-strikethrough` 的 `singleTilde` 默认 true）→
        一行里第 1、2 个 `~` 会配成一对、把中间整段划掉 ——
        实测：「重要告警 30~60%，紧急告警 20~80%」渲染成了划掉的 "3060%"、"2080%"。
      */}
      <ReactMarkdown
        remarkPlugins={[[remarkGfm, { singleTilde: false }]]}
        rehypePlugins={[[rehypeHighlight, { detect: false, ignoreMissing: true }]]}
        components={markdownComponents}
      >
        {content}
      </ReactMarkdown>
    </div>
  );
}

export default MarkdownContent;
