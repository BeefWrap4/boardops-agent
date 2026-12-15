import { useCallback, useRef, useState } from 'react';
import { boardopsApi } from '../api/client';
import { streamPostSse } from '../api/sse';
import type {
  ChatMessageRecord,
  ContextTelemetry,
  PendingCheckpoint,
  PermissionPreset,
  ProviderName,
  ToolStepItem,
} from '../types/api';

export interface StreamingDraft {
  content: string;
  steps: ToolStepItem[];
  runId?: string;
  lastEventId?: string;
}

export interface SendMessageParams {
  sessionId: string | null;
  projectId?: string;
  message: string;
  enabledPlugins: string[];
  provider?: ProviderName;
  model?: string;
  permissionPreset: PermissionPreset;
  imageBase64?: string;
  imageMime?: string;
  onSessionBound?: (sessionId: string) => void;
  onCompleted?: (sessionId: string) => void;
}

export function useChatStream() {
  const [messages, setMessages] = useState<ChatMessageRecord[]>([]);
  const [telemetry, setTelemetry] = useState<ContextTelemetry>({});
  const [pendingCheckpoints, setPendingCheckpoints] = useState<PendingCheckpoint[]>([]);
  const [streaming, setStreaming] = useState(false);
  const [draft, setDraft] = useState<StreamingDraft | null>(null);
  const [streamError, setStreamError] = useState<string | null>(null);

  const abortRef = useRef<AbortController | null>(null);
  const activeRunIdRef = useRef<string | null>(null);
  const loadGenerationRef = useRef(0);

  const clearConversation = useCallback(() => {
    loadGenerationRef.current += 1;
    abortRef.current?.abort();
    abortRef.current = null;
    activeRunIdRef.current = null;
    setMessages([]);
    setTelemetry({});
    setPendingCheckpoints([]);
    setDraft(null);
    setStreaming(false);
    setStreamError(null);
  }, []);

  const loadSession = useCallback(async (sessionId: string) => {
    const gen = ++loadGenerationRef.current;
    setStreamError(null);
    try {
      const data = await boardopsApi.getSessionMessages(sessionId);
      if (gen !== loadGenerationRef.current) {
        return;
      }
      setMessages(data.messages || []);
      setTelemetry(data.context_telemetry || {});
      setPendingCheckpoints(data.pending_checkpoints || []);
    } catch (err) {
      if (gen === loadGenerationRef.current) {
        setStreamError(err instanceof Error ? err.message : '加载会话历史失败');
      }
    }
  }, []);

  const cancelActiveRun = useCallback(async () => {
    const rid = activeRunIdRef.current;
    abortRef.current?.abort();
    abortRef.current = null;
    setStreaming(false);
    if (rid) {
      activeRunIdRef.current = null;
      try {
        await boardopsApi.cancelRun(rid);
      } catch {
        // best-effort cascade cancel
      }
    }
  }, []);

  const sendMessage = useCallback(async (params: SendMessageParams) => {
    const trimmed = params.message.trim();
    if (!trimmed) {
      return;
    }

    abortRef.current?.abort();
    const controller = new AbortController();
    abortRef.current = controller;
    activeRunIdRef.current = null;

    setStreamError(null);
    setStreaming(true);
    setDraft({ content: '', steps: [] });
    setMessages((prev) => [...prev, { role: 'user', content: trimmed }]);

    let boundSessionId = params.sessionId || '';
    let accContent = '';
    const accSteps: ToolStepItem[] = [];

    try {
      await streamPostSse({
        url: '/chat/stream',
        signal: controller.signal,
        body: {
          session_id: params.sessionId || undefined,
          project_id: params.projectId || undefined,
          message: trimmed,
          enabled_plugins: params.enabledPlugins,
          provider: params.provider,
          model: params.model,
          permission_preset: params.permissionPreset,
          image_base64: params.imageBase64 || undefined,
          image_mime: params.imageMime || undefined,
          use_cache: true,
        },
        onRunId: (rid) => {
          activeRunIdRef.current = rid;
          setDraft((prev) => (prev ? { ...prev, runId: rid } : prev));
        },
        onFrame: (frame) => {
          const ev = frame.event;
          const payload = frame.data;

          if (typeof payload.session_id === 'string' && payload.session_id && !boundSessionId) {
            boundSessionId = payload.session_id;
            params.onSessionBound?.(boundSessionId);
          }

          if (ev === 'token' && typeof payload.delta === 'string') {
            accContent += payload.delta;
            setDraft((prev) => ({
              content: accContent,
              steps: [...accSteps],
              runId: prev?.runId,
              lastEventId: frame.id ?? prev?.lastEventId,
            }));
          } else if (ev === 'step') {
            const stepItem: ToolStepItem = {
              call_id: typeof payload.call_id === 'string' ? payload.call_id : undefined,
              plugin: typeof payload.plugin === 'string' ? payload.plugin : undefined,
              tool_name: typeof payload.tool_name === 'string' ? payload.tool_name : undefined,
              status: typeof payload.status === 'string' ? payload.status : 'ok',
              risk_level: typeof payload.risk_level === 'string' ? payload.risk_level : 'read',
              duration_ms: typeof payload.duration_ms === 'number' ? payload.duration_ms : undefined,
              input_preview:
                typeof payload.input_preview === 'string' ? payload.input_preview : undefined,
              output_preview:
                typeof payload.output_preview === 'string' ? payload.output_preview : undefined,
              summary: typeof payload.summary === 'string' ? payload.summary : undefined,
            };
            accSteps.push(stepItem);
            setDraft((prev) => ({
              content: accContent,
              steps: [...accSteps],
              runId: prev?.runId,
              lastEventId: frame.id ?? prev?.lastEventId,
            }));
          } else if (ev === 'approval_required') {
            const ckptId =
              typeof payload.checkpoint_id === 'string'
                ? payload.checkpoint_id
                : typeof payload.thread_id === 'string'
                  ? payload.thread_id
                  : '';
            if (ckptId) {
              const cp: PendingCheckpoint = {
                checkpoint_id: ckptId,
                session_id: boundSessionId,
                plugin: typeof payload.plugin === 'string' ? payload.plugin : 'boardops-oam-ops',
                tool_name:
                  typeof payload.tool_name === 'string'
                    ? payload.tool_name
                    : 'high_risk_write_action',
                arguments:
                  payload.arguments && typeof payload.arguments === 'object'
                    ? (payload.arguments as Record<string, unknown>)
                    : {},
                risk_level: typeof payload.risk_level === 'string' ? payload.risk_level : 'high',
                tainted: Boolean(payload.tainted),
                status: 'pending',
              };
              setPendingCheckpoints((prev) => [
                cp,
                ...prev.filter((item) => item.checkpoint_id !== ckptId),
              ]);
            }
          } else if (ev === 'done') {
            const finalAnswer =
              typeof payload.answer === 'string' && payload.answer ? payload.answer : accContent;
            if (payload.context_telemetry && typeof payload.context_telemetry === 'object') {
              setTelemetry(payload.context_telemetry as ContextTelemetry);
            }
            setMessages((prev) => [
              ...prev,
              {
                role: 'assistant',
                content: finalAnswer,
                meta: {
                  model: typeof payload.model === 'string' ? payload.model : undefined,
                  provider: typeof payload.provider === 'string' ? payload.provider : undefined,
                  steps: [...accSteps],
                  timing:
                    payload.timing && typeof payload.timing === 'object'
                      ? (payload.timing as { model_ms?: number; tool_ms?: number })
                      : undefined,
                },
              },
            ]);
            setDraft(null);
          } else if (ev === 'error') {
            const errMsg =
              typeof payload.message === 'string' ? payload.message : '流式生成发生错误';
            setStreamError(errMsg);
          }
        },
      });

      if (boundSessionId) {
        params.onCompleted?.(boundSessionId);
      }
    } catch (err) {
      if (!(err instanceof DOMException && err.name === 'AbortError')) {
        setStreamError(err instanceof Error ? err.message : '流式请求失败');
      }
    } finally {
      abortRef.current = null;
      activeRunIdRef.current = null;
      setStreaming(false);
      setDraft(null);
    }
  }, []);

  const resolveApproval = useCallback(
    async (
      sessionId: string,
      checkpoint: PendingCheckpoint,
      approved: boolean,
      reason: string,
    ) => {
      setStreamError(null);
      const isCkpt = checkpoint.checkpoint_id.startsWith('ckpt_');
      const res = await boardopsApi.approveInChat(sessionId, {
        checkpoint_id: isCkpt ? checkpoint.checkpoint_id : '',
        thread_id: isCkpt ? '' : checkpoint.checkpoint_id,
        approved,
        reason,
      });
      setPendingCheckpoints((prev) =>
        prev.filter((item) => item.checkpoint_id !== checkpoint.checkpoint_id),
      );
      await loadSession(sessionId);
      return res;
    },
    [loadSession],
  );

  return {
    messages,
    telemetry,
    pendingCheckpoints,
    streaming,
    draft,
    streamError,
    setStreamError,
    loadSession,
    clearConversation,
    sendMessage,
    cancelActiveRun,
    resolveApproval,
  };
}
