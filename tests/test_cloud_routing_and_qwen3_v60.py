"""M1.2 单元测试：MiniMax 云端主力接入、L2 涉密数据主权防出云红线与 Qwen3 Embedding/Reranker 套件。"""

from __future__ import annotations

import json
import math
from types import SimpleNamespace
from typing import Any

import httpx

from boardops.config import Settings
from boardops.llm.client import (
    LLMGateway,
    is_cloud_provider,
    list_available_models,
    parse_fallback_chain,
)
from boardops.rag.embedders import (
    EmbedderProtocol,
    OpenAICompatEmbedder,
    create_embedder,
    format_qwen3_query,
    mrl_truncate_and_normalize,
)
from boardops.rag.hybrid_v2 import LocalBgeReranker
from boardops.rag.rerankers import NoopReranker, Qwen3Reranker, create_reranker


class _FakeCompletions:
    def __init__(
        self, *, text: str = "<think>internal</think>Clean answer.", fail: bool = False
    ) -> None:
        self.text = text
        self.fail = fail
        self.last_kwargs: dict[str, Any] = {}

    def create(self, **kwargs: Any) -> Any:
        self.last_kwargs = kwargs
        if self.fail:
            raise RuntimeError("backend transient timeout")
        if kwargs.get("stream"):
            chunks = [
                SimpleNamespace(
                    usage=None,
                    choices=[
                        SimpleNamespace(
                            delta=SimpleNamespace(
                                content="<think>plan</think>Hello ", tool_calls=[]
                            )
                        )
                    ],
                ),
                SimpleNamespace(
                    usage=SimpleNamespace(
                        prompt_tokens=120,
                        completion_tokens=20,
                        prompt_tokens_details=SimpleNamespace(cached_tokens=80),
                    ),
                    choices=[
                        SimpleNamespace(delta=SimpleNamespace(content="world!", tool_calls=[]))
                    ],
                ),
            ]
            return iter(chunks)
        return SimpleNamespace(
            usage=SimpleNamespace(
                prompt_tokens=100,
                completion_tokens=15,
                total_tokens=115,
                prompt_tokens_details=SimpleNamespace(cached_tokens=64),
            ),
            choices=[SimpleNamespace(message=SimpleNamespace(content=self.text))],
        )


class _FakeOpenAIClient:
    def __init__(self, completions: _FakeCompletions) -> None:
        self.chat = SimpleNamespace(completions=completions)

    def close(self) -> None:
        return


def test_minimax_generate_redacts_secrets_and_strips_think() -> None:
    """验证 MiniMax 云端生成自动脱敏敏感 IP/密钥、剥离 <think> 并采集 cached_tokens。"""
    cfg = Settings(
        allow_dev_defaults=True,
        default_llm_provider="minimax",
        minimax_api_key="sk-test-minimax-key",
        minimax_model="MiniMax-M2.5",
    )
    gw = LLMGateway(cfg)
    fake_comp = _FakeCompletions(
        text="<think>reasoning step</think>\nRoot cause is HUB-01 firmware."
    )
    gw._minimax_client = _FakeOpenAIClient(fake_comp)  # type: ignore[assignment]

    resp = gw.generate("Check board at 10.22.33.44 register 0x182", provider="minimax")
    assert resp.provider == "minimax"
    assert resp.model == "MiniMax-M2.5"
    assert resp.text == "Root cause is HUB-01 firmware."
    assert resp.cached_tokens == 64
    sent_user_msg = fake_comp.last_kwargs["messages"][-1]["content"]
    assert "10.22.33.44" not in sent_user_msg
    assert any("PRIVATE_IP" in tag for tag in resp.redacted_tags)


def test_confidential_data_sovereignty_blocks_cloud_fallback_and_routes_local() -> None:
    """验证涉密红线：L2 文档强制落本地私有 8B，且 local 失败时严禁静默降级至 MiniMax/Gemini。"""
    cfg = Settings(
        allow_dev_defaults=True,
        default_llm_provider="minimax",
        local_llm_model="boardops-qwen3-8b:v2-dpo",
        local_fallback_model="",
        minimax_api_key="sk-test-minimax-key",
        llm_fallback_chain="minimax:MiniMax-M2.5,gemini:gemini-4-hydrogen",
        allow_cloud_fallback_for_confidential=False,
    )
    gw = LLMGateway(cfg)

    # 1. L2 涉密请求强制路由本地私有模型
    prov, mod, forced = gw.route_for_security_level("minimax", "MiniMax-M2.5", security_level=2)
    assert forced is True
    assert prov == "local"
    assert mod == "boardops-qwen3-8b:v2-dpo"

    # 2. L0 公开请求正常走 MiniMax
    prov0, mod0, forced0 = gw.route_for_security_level("minimax", "MiniMax-M2.5", security_level=0)
    assert forced0 is False
    assert prov0 == "minimax"
    assert mod0 == "MiniMax-M2.5"

    # 3. local 通道流式调用失败时，绝不静默降级到 MiniMax 云端
    gw._local_client = _FakeOpenAIClient(_FakeCompletions(fail=True))  # type: ignore[assignment]
    mm_comp = _FakeCompletions(text="should not be called")
    gw._minimax_client = _FakeOpenAIClient(mm_comp)  # type: ignore[assignment]
    try:
        list(
            gw.generate_agent_turn_stream([{"role": "user", "content": "secret"}], provider="local")
        )
        raise AssertionError("Expected local failure without silent cloud fallback")
    except RuntimeError as exc:
        assert "timeout" in str(exc)
    assert mm_comp.last_kwargs == {}


def test_minimax_agent_turn_stream_and_model_discovery() -> None:
    """验证 MiniMax 流式 Agent 通道与 Model Picker 目录枚举。"""
    cfg = Settings(
        allow_dev_defaults=True,
        demo_mode=True,
        default_llm_provider="minimax",
        minimax_api_key="sk-test-minimax-key",
        minimax_model="MiniMax-M2.5",
        minimax_fallback_model="MiniMax-M2.5-highspeed",
    )
    gw = LLMGateway(cfg)
    gw._minimax_client = _FakeOpenAIClient(_FakeCompletions())  # type: ignore[assignment]

    events = list(
        gw.generate_agent_turn_stream([{"role": "user", "content": "hi"}], provider="minimax")
    )
    tokens = "".join(e["delta"] for e in events if e["type"] == "token")
    usage = next(e for e in events if e["type"] == "usage")
    assert tokens == "Hello world!"
    assert usage["provider"] == "minimax"
    assert usage["cached_tokens"] == 80

    catalog = list_available_models(cfg)
    assert catalog["minimax_configured"] is True
    assert any(m["provider"] == "minimax" and m["id"] == "MiniMax-M2.5" for m in catalog["models"])
    assert is_cloud_provider("minimax") is True
    assert parse_fallback_chain("minimax:MiniMax-M2.5,local:qwen3:8b") == [
        ("minimax", "MiniMax-M2.5"),
        ("local", "qwen3:8b"),
    ]


def test_qwen3_embedder_mrl_and_reranker_factories() -> None:
    """验证 Qwen3-Embedding MRL 1024d 截断归一化、指令包装、OpenAICompatEmbedder 与 Reranker 工厂。"""
    raw = [3.0, 4.0, 10.0, 20.0]
    normed = mrl_truncate_and_normalize(raw, target_dim=2)
    assert len(normed) == 2
    assert math.isclose(normed[0], 0.6, rel_tol=1e-6)
    assert math.isclose(normed[1], 0.8, rel_tol=1e-6)

    q_fmt = format_qwen3_query("LMK04828 0x182")
    assert q_fmt.startswith("Instruct:") and "Query: LMK04828 0x182" in q_fmt

    captured: dict[str, Any] = {}

    def _mock_emb(req: httpx.Request) -> httpx.Response:
        captured["body"] = json.loads(req.content.decode("utf-8"))
        return httpx.Response(
            200,
            json={
                "data": [
                    {"index": 0, "embedding": [1.0, 2.0, 3.0, 4.0]},
                ]
            },
        )

    client = httpx.Client(transport=httpx.MockTransport(_mock_emb), base_url="http://emb.local/v1")
    emb = OpenAICompatEmbedder(
        base_url="http://emb.local/v1",
        model="Qwen/Qwen3-Embedding-4B",
        target_dim=2,
        use_qwen3_instruction=True,
        http_client=client,
    )
    assert isinstance(emb, EmbedderProtocol)
    vecs = emb.embed_batch(["0x182 lock detect"], is_query=True)
    assert len(vecs) == 1 and len(vecs[0]) == 2
    assert captured["body"]["input"][0].startswith("Instruct:")
    emb.close()

    cfg_none = Settings(
        allow_dev_defaults=True, reranker_backend="none", embed_provider="openai_compat"
    )
    assert isinstance(create_embedder(cfg_none), OpenAICompatEmbedder)
    assert isinstance(create_reranker(cfg_none, bge_cls=LocalBgeReranker), NoopReranker)
    cfg_q3 = Settings(allow_dev_defaults=True, reranker_backend="qwen3")
    assert isinstance(create_reranker(cfg_q3, bge_cls=LocalBgeReranker), Qwen3Reranker)
