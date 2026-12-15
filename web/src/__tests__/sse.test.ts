import { describe, expect, it } from 'vitest';
import { parseSseChunk } from '../api/sse';

describe('parseSseChunk', () => {
  it('parses multi-frame chunks with Last-Event-ID and preserves trailing partial frame', () => {
    const chunk1 = [
      'id: 1730001-0',
      'event: token',
      'data: {"delta":"PLL "}',
      '',
      'id: 1730001-1',
      'event: step',
      'data: {"tool_name":"boardops-diagnostics__inspect_offline_logs","status":"ok"}',
      '',
      'id: 1730001-2',
      'event: approval_required',
      'data: {"checkpoint_id":"ckpt_123"',
    ].join('\n');

    const first = parseSseChunk('', chunk1);
    expect(first.frames).toHaveLength(2);
    expect(first.frames[0]).toEqual({
      id: '1730001-0',
      event: 'token',
      data: { delta: 'PLL ' },
    });
    expect(first.frames[1].event).toBe('step');
    expect(first.rest).toContain('ckpt_123');

    const second = parseSseChunk(first.rest, ',"risk_level":"high"}\n\n');
    expect(second.frames).toHaveLength(1);
    expect(second.frames[0]).toEqual({
      id: '1730001-2',
      event: 'approval_required',
      data: { checkpoint_id: 'ckpt_123', risk_level: 'high' },
    });
    expect(second.rest).toBe('');
  });

  it('ignores heartbeat comments and normalizes CRLF separators', () => {
    const raw = ': keepalive\r\n\r\nid: 42-0\r\nevent: done\r\ndata: {"answer":"ok"}\r\n\r\n';
    const res = parseSseChunk('', raw);
    expect(res.frames).toHaveLength(1);
    expect(res.frames[0].id).toBe('42-0');
    expect(res.frames[0].data.answer).toBe('ok');
  });
});
