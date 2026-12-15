export interface ParsedSseFrame {
  id?: string;
  event: string;
  data: Record<string, unknown>;
}

/**
 * 纯函数 SSE 块解析器：按标准 `\n\n`（兼容 `\r\n\r\n`）切分帧并保留未完整缓冲，
 * 支持 `id:`（Last-Event-ID 断线续传）、`event:` 与多行 `data:` 拼接。
 */
export function parseSseChunk(
  buffer: string,
  incoming: string,
): { frames: ParsedSseFrame[]; rest: string } {
  const normalized = (buffer + incoming).replace(/\r\n/g, '\n');
  const blocks = normalized.split('\n\n');
  const rest = blocks.pop() ?? '';
  const frames: ParsedSseFrame[] = [];

  for (const rawBlock of blocks) {
    const trimmed = rawBlock.trim();
    if (!trimmed) {
      continue;
    }
    let id: string | undefined;
    let eventName = 'message';
    const dataLines: string[] = [];

    for (const line of rawBlock.split('\n')) {
      if (line.startsWith(':')) {
        continue;
      }
      if (line.startsWith('id:')) {
        id = line.slice(3).trim();
      } else if (line.startsWith('event:')) {
        eventName = line.slice(6).trim() || 'message';
      } else if (line.startsWith('data:')) {
        dataLines.push(line.slice(5).trimStart());
      }
    }

    if (dataLines.length === 0) {
      continue;
    }
    const rawData = dataLines.join('\n');
    try {
      const parsed = JSON.parse(rawData) as unknown;
      const obj =
        parsed && typeof parsed === 'object' && !Array.isArray(parsed)
          ? (parsed as Record<string, unknown>)
          : { value: parsed };
      frames.push({ id, event: eventName, data: obj });
    } catch {
      frames.push({ id, event: eventName, data: { raw: rawData } });
    }
  }

  return { frames, rest };
}

export interface StreamPostOptions {
  url: string;
  body: Record<string, unknown>;
  signal: AbortSignal;
  lastEventId?: string;
  onRunId?: (runId: string) => void;
  onFrame: (frame: ParsedSseFrame) => void;
}

/**
 * POST SSE 客户端：支持 HttpOnly Cookie 同源鉴权、AbortController 取消与 Last-Event-ID 断线续传。
 */
export async function streamPostSse(opts: StreamPostOptions): Promise<string | undefined> {
  const headers: Record<string, string> = {
    'Content-Type': 'application/json',
    Accept: 'text/event-stream',
  };
  if (opts.lastEventId) {
    headers['Last-Event-ID'] = opts.lastEventId;
  }

  const resp = await fetch(opts.url, {
    method: 'POST',
    credentials: 'same-origin',
    headers,
    body: JSON.stringify(opts.body),
    signal: opts.signal,
  });

  if (!resp.ok) {
    let detail = `HTTP ${resp.status}`;
    try {
      const errJson = (await resp.json()) as { detail?: string; error_msg?: string };
      detail = errJson.detail || errJson.error_msg || detail;
    } catch {
      // ignore non-json error body
    }
    throw new Error(detail);
  }

  const runId = resp.headers.get('X-Run-Id') || undefined;
  if (runId && opts.onRunId) {
    opts.onRunId(runId);
  }

  if (!resp.body) {
    return undefined;
  }

  const reader = resp.body.getReader();
  const decoder = new TextDecoder('utf-8');
  let buffer = '';
  let lastId = opts.lastEventId;

  while (true) {
    const { value, done } = await reader.read();
    if (done) {
      break;
    }
    const chunkText = decoder.decode(value, { stream: true });
    const { frames, rest } = parseSseChunk(buffer, chunkText);
    buffer = rest;
    for (const frame of frames) {
      if (frame.id) {
        lastId = frame.id;
      }
      opts.onFrame(frame);
    }
  }

  if (buffer.trim()) {
    const { frames } = parseSseChunk(buffer, '\n\n');
    for (const frame of frames) {
      if (frame.id) {
        lastId = frame.id;
      }
      opts.onFrame(frame);
    }
  }

  return lastId;
}
