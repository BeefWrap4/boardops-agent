"""v4.1 企业级扩展槽位自动化测试：Docker 真隔离沙箱、OIDC RS256 JWKS 验签、防风暴双通道 SIEM 告警与 MCP 白名单。"""

from __future__ import annotations

import json
import tempfile
import time
from pathlib import Path
from typing import Any

import jwt
from cryptography.hazmat.primitives.asymmetric import rsa
from jwt.algorithms import RSAAlgorithm

from boardops.auth.providers import OIDCIdentityProvider
from boardops.auth.service import AuthService
from boardops.config import Settings
from boardops.harness.mcp_hub import validate_external_url
from boardops.harness.sandbox import (
    DockerSandboxExecutor,
    SubprocessASTSandbox,
    create_sandbox_executor,
)
from boardops.ops.audit_sink import WebhookSIEMAuditSink, sign_webhook_body
from boardops.ops.trace_store import TraceAndMemoryStore


def test_docker_sandbox_zero_trust_flags_and_fallback() -> None:
    sbx = DockerSandboxExecutor(image="python:3.12-slim", memory="256m", cpus="0.5", pids_limit=64)
    cmd = sbx.build_docker_command("bops-sbx-test")
    assert "--network=none" in cmd
    assert "--read-only" in cmd
    assert "--cap-drop=ALL" in cmd
    assert "--security-opt=no-new-privileges" in cmd
    assert "65534:65534" in cmd
    assert "64" in cmd

    # DEMO_MODE / ast 配置下永远选零依赖 AST 沙箱，不依赖 Docker
    demo_sbx = create_sandbox_executor(Settings(demo_mode=True, sandbox_backend="auto"))
    assert isinstance(demo_sbx, SubprocessASTSandbox)

    # 若本机 Docker Daemon 不可用，auto 回退到 AST 沙箱；若可用则直接真容器验证断网 + 只读根文件系统
    if sbx.is_available():
        res = sbx.run_python("result = sum(i * i for i in range(1, 101))", timeout_sec=8.0)
        assert res["ok"] is True and res["result"] == "338350"
        assert res["backend"] == "docker_ephemeral_container"
        assert res["isolation"]["network"] == "none"
        assert res["isolation"]["read_only_rootfs"] is True

        # 验证 --read-only 物理拦截写入根文件系统
        ro_res = sbx.run_python("open('/pwned.txt', 'w').write('x')", timeout_sec=8.0)
        assert ro_res["ok"] is False and (
            "Read-only" in ro_res.get("error", "") or "Permission" in ro_res.get("error", "")
        )

        # 验证 --network=none 物理拦截外联
        net_res = sbx.run_python(
            "import socket\ns = socket.create_connection(('1.1.1.1', 80), timeout=1)",
            timeout_sec=8.0,
        )
        assert net_res["ok"] is False


def test_oidc_jwks_rs256_verification_jit_and_alg_confusion_defense() -> None:
    priv_key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
    pub_jwk = json.loads(RSAAlgorithm.to_jwk(priv_key.public_key()))
    pub_jwk["kid"] = "k-2026-rot1"
    pub_jwk["use"] = "sig"
    pub_jwk["alg"] = "RS256"

    issuer = "https://idp.example.internal"
    aud = "boardops-web"

    provider = OIDCIdentityProvider(
        issuer_url=issuer,
        audience=aud,
        jwks_uri="https://idp.example.internal/jwks.json",
        role_claim="groups",
        group_role_map={"boardops-admins": "platform_admin", "sre-oncall": "oncall_admin"},
        allowed_tenants={"corp_a"},
    )
    provider._fetch_jwks_keys = lambda force_refresh=False: [pub_jwk]  # type: ignore[method-assign]

    now = int(time.time())
    valid_token = jwt.encode(
        {
            "iss": issuer,
            "aud": aud,
            "sub": "sso-user-9001",
            "email": "alice.sso@corp.example",
            "name": "Alice SSO",
            "hd": "corp_a",
            "groups": ["sre-oncall"],
            "iat": now,
            "exp": now + 600,
        },
        priv_key,
        algorithm="RS256",
        headers={"kid": "k-2026-rot1"},
    )

    with tempfile.TemporaryDirectory() as tmp:
        store = TraceAndMemoryStore(Path(tmp) / "oidc.db")
        try:
            svc = AuthService(store, Settings(oidc_issuer_url=issuer, oidc_audience=aud))
            svc.oidc_provider = provider

            exchanged = svc.oidc_exchange(valid_token)
            assert exchanged is not None
            principal, local_jwt = exchanged
            assert principal.username == "alice.sso"
            assert principal.role == "oncall_admin"
            assert principal.tenant_id == "corp_a"
            assert principal.auth_method == "oidc_jwt"
            assert svc.authenticate_token(local_jwt) is not None

            # 1. 过期 Token 必须拒绝
            expired_tok = jwt.encode(
                {"iss": issuer, "aud": aud, "sub": "sso-1", "exp": now - 60},
                priv_key,
                algorithm="RS256",
                headers={"kid": "k-2026-rot1"},
            )
            assert svc.oidc_exchange(expired_tok) is None

            # 2. alg=none / HS256 算法混淆攻击必须拒绝
            hs_attack = jwt.encode(
                {
                    "iss": issuer,
                    "aud": aud,
                    "sub": "evil",
                    "groups": ["boardops-admins"],
                    "exp": now + 300,
                },
                "fake-hmac-secret-key-at-least-32-bytes-long",
                algorithm="HS256",
                headers={"kid": "k-2026-rot1"},
            )
            assert svc.oidc_exchange(hs_attack) is None

            # 3. 错误受众 aud 必须拒绝
            bad_aud = jwt.encode(
                {"iss": issuer, "aud": "other-app", "sub": "sso-2", "exp": now + 300},
                priv_key,
                algorithm="RS256",
                headers={"kid": "k-2026-rot1"},
            )
            assert svc.oidc_exchange(bad_aud) is None
        finally:
            store.close()


def test_dual_channel_audit_sink_microbatch_hmac_and_anti_storm_coalescing() -> None:
    siem_deliveries: list[tuple[dict[str, Any], dict[str, str], bytes]] = []
    alert_deliveries: list[tuple[dict[str, Any], dict[str, str]]] = []
    secret = "whsec_boardops_test_2026"

    def _fake_post(url: str, body_bytes: bytes, headers: dict[str, str]) -> int:
        parsed = json.loads(body_bytes.decode("utf-8"))
        if url.endswith("/siem"):
            siem_deliveries.append((parsed, headers, body_bytes))
        else:
            alert_deliveries.append((parsed, headers))
        return 200

    sink = WebhookSIEMAuditSink(
        webhook_url="https://siem.example.com/siem",
        webhook_secret=secret,
        batch_size=10,
        alert_webhook_url="https://im.example.com/feishu",
        alert_format="feishu",
        alert_min_severity="high",
        alert_cooldown_sec=300.0,
        alert_burst_threshold=5,
        alert_max_per_min=3,
        http_post_fn=_fake_post,
    )

    t0 = 1000.0
    # 1. 普通 info 事件与零星 medium 越权不打扰人类群
    for i in range(4):
        sink.emit("login", {"tenant_id": "default", "actor": f"u{i}"}, now_ts=t0 + i)
        sink.emit("rbac_denied", {"tenant_id": "default", "actor": "guest_user"}, now_ts=t0 + i)
    assert len(alert_deliveries) == 0

    # 2. 同一用户 60s 内第 5 次 rbac_denied 触发阈值升级，发 1 条告警
    sink.emit(
        "rbac_denied",
        {"tenant_id": "default", "actor": "guest_user", "trace_id": "tr_burst"},
        now_ts=t0 + 10,
    )
    assert len(alert_deliveries) == 1
    assert "msg_type" in alert_deliveries[0][0]
    # 严禁人类告警消息中出现任何代审批按钮
    assert "批准并执行" not in json.dumps(alert_deliveries[0][0], ensure_ascii=False)

    # 3. 模拟 40 次高频间接提示词注入风暴：5 分钟冷却窗内仅发 1 条首报，其余 39 条全部折叠
    for i in range(40):
        sink.emit(
            "prompt_injection_detected",
            {"tenant_id": "default", "actor": f"u_{i % 3}", "trace_id": f"tr_inj_{i}"},
            severity="high",
            now_ts=t0 + 20 + i * 0.5,
        )
    assert len(alert_deliveries) == 2  # 仅增 1 条首报，绝不发 40 条轰炸群！
    stats = sink.get_stats()
    assert stats["alerts_coalesced_folded"] == 39

    # 4. 冷却窗到期后 flush：发出 1 条带累计折叠次数 39 的汇总摘要
    sink.flush(now_ts=t0 + 400.0)
    assert len(alert_deliveries) == 3
    summary_text = json.dumps(alert_deliveries[-1][0], ensure_ascii=False)
    assert "39" in summary_text

    # 5. SIEM 机器通道应收到 100% 原始微批事件，且每批 HMAC 签名精确匹配
    total_siem_events = sum(d[0]["count"] for d in siem_deliveries)
    assert total_siem_events == stats["events_received"] == 49
    for _, hdrs, raw_bytes in siem_deliveries:
        assert hdrs["X-BoardOps-Signature"] == sign_webhook_body(raw_bytes, secret)


def test_mcp_private_host_allowlist_still_blocks_cloud_metadata(monkeypatch: Any) -> None:
    import socket

    real_getaddrinfo = socket.getaddrinfo

    def _fake_getaddrinfo(host: str, port: Any, *args: Any, **kwargs: Any) -> Any:
        if host == "ext-mcp-demo":
            return [(socket.AF_INET, socket.SOCK_STREAM, 6, "", ("10.220.0.15", int(port or 8012)))]
        return real_getaddrinfo(host, port, *args, **kwargs)

    monkeypatch.setattr(socket, "getaddrinfo", _fake_getaddrinfo)
    assert (
        validate_external_url(
            "http://ext-mcp-demo:8012/mcp", allowed_private_hosts={"ext-mcp-demo"}
        )[0]
        is True
    )
    assert (
        validate_external_url("http://127.0.0.1:8010/mcp", allowed_private_hosts={"ext-mcp-demo"})[
            0
        ]
        is False
    )
    # 即使显式 allow_private=True 也绝不可放行云元数据地址
    assert (
        validate_external_url("http://169.254.169.254/latest/meta-data/", allow_private=True)[0]
        is False
    )
    assert (
        validate_external_url(
            "http://metadata.google.internal/computeMetadata/v1/", allow_private=True
        )[0]
        is False
    )


def test_external_streamable_http_mcp_end_to_end_connect_encrypt_and_isolate(
    monkeypatch: Any,
) -> None:
    """拉起真实第三方 Streamable HTTP MCP 服务，验证热发现、AES-GCM 密文存储、防越权代理与外源输出隔离。"""
    import importlib.util
    import socket
    import threading

    import uvicorn

    from boardops.harness.mcp_hub import MCPHub

    srv_path = Path(__file__).resolve().parents[1] / "examples" / "external_mcp_demo" / "server.py"
    spec = importlib.util.spec_from_file_location("ext_mcp_demo_server", srv_path)
    assert spec is not None and spec.loader is not None
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    ext_app = mod.app

    monkeypatch.setenv("EXT_MCP_AUTH_TOKEN", "top-secret-mcp-tok")
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        port = s.getsockname()[1]

    config = uvicorn.Config(ext_app, host="127.0.0.1", port=port, log_level="error")
    server = uvicorn.Server(config)
    th = threading.Thread(target=server.run, daemon=True)
    th.start()
    try:
        deadline = time.time() + 5.0
        while not server.started and time.time() < deadline:
            time.sleep(0.05)
        assert server.started

        url = f"http://127.0.0.1:{port}/mcp"
        with tempfile.TemporaryDirectory() as tmp:
            store = TraceAndMemoryStore(Path(tmp) / "mcp_e2e.db")
            try:
                hub = MCPHub(store=store, settings=Settings(mcp_allow_private_hosts="127.0.0.1"))

                # 1. 错误 Token 应探测失败
                import httpx

                try:
                    hub.connect_runtime_server(
                        name="corp-ops",
                        url=url,
                        owner_scope="user",
                        tenant_id="default",
                        owner_user_id="u_alice",
                        auth_headers={"Authorization": "Bearer wrong"},
                    )
                    raise AssertionError("Wrong external MCP token should fail")
                except (httpx.HTTPStatusError, RuntimeError):
                    pass

                # 2. 正确 Token 探测 3 个工具，且落盘密文中不得包含明文 Token
                rec = hub.connect_runtime_server(
                    name="corp-ops",
                    url=url,
                    owner_scope="user",
                    tenant_id="default",
                    owner_user_id="u_alice",
                    auth_headers={"Authorization": "Bearer top-secret-mcp-tok"},
                )
                assert rec["tool_count"] == 3
                assert set(rec["discovered_tools"]) == {
                    "ticket_search",
                    "service_status",
                    "ticket_create",
                }
                raw_row = store.get_runtime_mcp_server(rec["server_id"])
                assert raw_row is not None
                assert "top-secret-mcp-tok" not in raw_row["encrypted_headers"]

                # 3. 本人正常调用外部 MCP 工具
                res = hub.invoke_runtime_server_tool(
                    rec["server_id"],
                    "ticket_search",
                    {"status": "open"},
                    tenant_id="default",
                    user_id="u_alice",
                )
                assert res["count"] >= 2

                # 4. 他人越权调用个人外部 MCP（Confused Deputy）必须被拒绝
                try:
                    hub.invoke_runtime_server_tool(
                        rec["server_id"],
                        "ticket_search",
                        {"status": "open"},
                        tenant_id="default",
                        user_id="u_bob",
                    )
                    raise AssertionError("Cross-user access to personal runtime MCP must fail")
                except PermissionError:
                    pass
            finally:
                store.close()
    finally:
        server.should_exit = True
        th.join(timeout=3.0)


def test_online_feedback_to_dpo_flywheel_pii_scrub_and_holdout_leakage_filter() -> None:
    """验证线上 👍/👎 反馈自动导出 DPO 偏好对时严格执行 PII 脱敏与 Hold-out 防泄露剔除。"""
    import importlib.util

    fb_path = Path(__file__).resolve().parents[1] / "eval" / "feedback_to_dpo.py"
    spec = importlib.util.spec_from_file_location("feedback_to_dpo", fb_path)
    assert spec is not None and spec.loader is not None
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)

    with tempfile.TemporaryDirectory() as tmp:
        st = TraceAndMemoryStore(Path(tmp) / "fb_dpo.db")
        try:
            st.upsert_chat_session(
                session_id="s1",
                title="fb",
                enabled_plugins=["boardops-rag"],
                tenant_id="default",
                owner_user_id="u_rf_eng",
            )
            # Case A: 真实业务坏例 + 同会话含内网 IP 的正反馈修正回答
            st.append_chat_message(
                session_id="s1",
                role="user",
                content="请帮我分析单板 10.20.30.40 电源纹波偏大的排查顺序",
            )
            bad_id = st.append_chat_message(
                session_id="s1", role="assistant", content="随便换个电容就行。"
            )
            st.save_message_feedback(
                tenant_id="default",
                user_id="u_rf_eng",
                session_id="s1",
                message_id=str(bad_id),
                rating=-1,
                reason="缺少量测步骤",
            )

            st.append_chat_message(
                session_id="s1",
                role="user",
                content="请帮我分析单板 10.20.30.40 电源纹波偏大的排查顺序",
            )
            good_id = st.append_chat_message(
                session_id="s1",
                role="assistant",
                content="1. 核查 10.20.30.40 测点 20MHz 带宽探头接地环路；2. 读取 PMBus 状态字确认相数。",
            )
            st.save_message_feedback(
                tenant_id="default",
                user_id="u_rf_eng",
                session_id="s1",
                message_id=str(good_id),
                rating=1,
            )

            # Case B: 撞车 Hold-out 评测集的问题必须被剔除，禁止数据泄露
            st.append_chat_message(
                session_id="s1", role="user", content="/decode LMK04828 0x182 0x05"
            )
            leak_bad_id = st.append_chat_message(
                session_id="s1", role="assistant", content="错误解码"
            )
            st.save_message_feedback(
                tenant_id="default",
                user_id="u_rf_eng",
                session_id="s1",
                message_id=str(leak_bad_id),
                rating=-1,
            )

            pairs, rep = mod.build_dpo_pairs_from_store(
                st,
                tenant_id="default",
                holdout_prompts=["/decode LMK04828 0x182 0x05"],
            )
            assert rep["exported_dpo_pairs"] == 1
            assert rep["skipped_holdout_leakage"] == 1
            assert rep["pii_redacted_pairs"] == 1
            assert "10.20.30.40" not in pairs[0]["prompt"]
            assert "10.20.30.40" not in pairs[0]["chosen"]
        finally:
            st.close()
