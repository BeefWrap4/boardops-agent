"""v7.0 Phase 1 产品化基座端到端测试：自动高熵密钥、零配置 /setup、动态加密模型供应商热重载与实时运营时序指标。"""

from __future__ import annotations

import json
import threading
from http.server import BaseHTTPRequestHandler, HTTPServer
from pathlib import Path
from typing import Any

import pytest
from fastapi.testclient import TestClient

from boardops.api import main as api_main
from boardops.auth.crypto import decrypt_secret_json
from boardops.config import Settings, get_settings
from boardops.llm.provider_registry import ModelProviderRegistry, provider_secret_aad
from boardops.ops.instance_secrets import DEV_PLACEHOLDER_SECRETS, ensure_instance_secrets


def _reset_api_singletons() -> None:
    api_main._shutdown_singletons()
    get_settings.cache_clear()


class _FakeModelsHandler(BaseHTTPRequestHandler):
    def do_GET(self) -> None:
        if self.path.rstrip("/").endswith("/models"):
            body = json.dumps(
                {
                    "object": "list",
                    "data": [
                        {"id": "qwen3:8b", "object": "model"},
                        {"id": "deepseek-r1:14b", "object": "model"},
                    ],
                }
            ).encode("utf-8")
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)
            return
        self.send_response(404)
        self.end_headers()

    def log_message(self, format: str, *args: Any) -> None:
        return


def test_instance_secrets_zero_config_generate_and_persist(tmp_path: Path) -> None:
    """零 .env 启动自动生成 0600 持久化 CSPRNG 密钥；重启复用相同密钥；显式强密钥不落盘。"""
    db_path = tmp_path / "data" / "boardops.db"
    cfg1 = Settings(
        auth_mode="required",
        demo_mode=False,
        allow_dev_defaults=False,
        trace_db_path=db_path,
    )
    info1 = ensure_instance_secrets(cfg1)
    assert info1["source"] == "generated"
    assert len(info1["generated"]) == 3
    secrets_file = Path(str(info1["path"]))
    assert secrets_file.exists()
    cfg1.validate_production_security()
    assert cfg1.jwt_secret not in DEV_PLACEHOLDER_SECRETS
    assert len(cfg1.jwt_secret) >= 32
    assert len(cfg1.secret_encryption_key) >= 32
    assert len(cfg1.mcp_approval_secret) >= 32

    # 模拟重启：新 Settings 实例必须从同一文件加载完全一致的密钥
    cfg2 = Settings(
        auth_mode="required",
        demo_mode=False,
        allow_dev_defaults=False,
        trace_db_path=db_path,
    )
    info2 = ensure_instance_secrets(cfg2)
    assert info2["source"] == "file"
    assert info2["generated"] == []
    assert cfg2.jwt_secret == cfg1.jwt_secret
    assert cfg2.secret_encryption_key == cfg1.secret_encryption_key
    assert cfg2.mcp_approval_secret == cfg1.mcp_approval_secret

    # 显式强环境变量配置时不应写入本地密钥文件
    env_dir = tmp_path / "env_only"
    cfg_env = Settings(
        auth_mode="required",
        demo_mode=False,
        allow_dev_defaults=False,
        trace_db_path=env_dir / "boardops.db",
        jwt_secret="J" * 40,
        secret_encryption_key="E" * 40,
        mcp_approval_secret="M" * 40,
    )
    info_env = ensure_instance_secrets(cfg_env)
    assert info_env["source"] == "env"
    assert not (env_dir / "instance_secrets.json").exists()

    # 关闭自动生成开关时维持严格 Fail-Closed
    cfg_disabled = Settings(
        auth_mode="required",
        demo_mode=False,
        allow_dev_defaults=False,
        auto_generate_instance_secrets=False,
        trace_db_path=tmp_path / "disabled" / "boardops.db",
    )
    assert ensure_instance_secrets(cfg_disabled)["source"] == "disabled"
    with pytest.raises(RuntimeError):
        cfg_disabled.validate_production_security()


def test_first_run_setup_wizard_atomic_and_permanent_lock(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """空库零配置启动 -> /setup/status=needs_setup -> /setup/initialize 原子建档并建默认模型源 -> 二次调用永久 404。"""
    db_path = tmp_path / "fresh" / "boardops.db"
    monkeypatch.setenv("AUTH_MODE", "required")
    monkeypatch.setenv("DEMO_MODE", "false")
    monkeypatch.setenv("ALLOW_DEV_DEFAULTS", "false")
    monkeypatch.setenv("SEED_DEFAULT_USERS", "false")
    monkeypatch.setenv("BOOTSTRAP_ADMIN_PASSWORD", "")
    monkeypatch.setenv("TRACE_DB_PATH", str(db_path))
    monkeypatch.setenv("PG_DSN", "")
    monkeypatch.setenv("REDIS_URL", "")
    monkeypatch.delenv("JWT_SECRET", raising=False)
    monkeypatch.delenv("SECRET_ENCRYPTION_KEY", raising=False)
    monkeypatch.delenv("MCP_APPROVAL_SECRET", raising=False)
    _reset_api_singletons()

    try:
        with TestClient(api_main.app) as client:
            # 1) 零 .env 自动密钥落盘且 /setup/status 提示需初始化
            assert (db_path.parent / "instance_secrets.json").exists()
            st = client.get("/setup/status")
            assert st.status_code == 200
            st_data = st.json()
            assert st_data["needs_setup"] is True
            assert st_data["initialized"] is False
            assert len(st_data["provider_presets"]) >= 5

            # /setup 路由返回严格 CSP HTML
            setup_page = client.get("/setup")
            assert setup_page.status_code == 200
            assert "script-src 'self'" in setup_page.headers.get("content-security-policy", "")

            # 2) 弱密码被拦截（400）
            weak_resp = client.post(
                "/setup/initialize",
                json={
                    "org_name": "Chengdu AI Lab",
                    "username": "founder",
                    "display_name": "Founder Admin",
                    "password": "aaaaaaaaaaaa",
                },
            )
            assert weak_resp.status_code == 400

            # 3) 合法提交：原子创建首个 platform_admin + 加密接入首个模型供应商 + 自动登录
            init_resp = client.post(
                "/setup/initialize",
                json={
                    "org_name": "Chengdu AI Lab",
                    "username": "founder",
                    "display_name": "Founder Admin",
                    "password": "BoardOps#Prod2026!",
                    "initial_provider": {
                        "name": "DeepSeek Cloud",
                        "provider_type": "openai_compat",
                        "base_url": "https://api.deepseek.com/v1",
                        "api_key": "sk-deepseek-secret-998877",
                        "default_model": "deepseek-chat",
                        "models": ["deepseek-chat", "deepseek-reasoner"],
                        "is_default": True,
                    },
                },
            )
            assert init_resp.status_code == 200
            init_data = init_resp.json()
            assert init_data["initialized"] is True
            assert init_data["principal"]["username"] == "founder"
            assert init_data["principal"]["role"] == "platform_admin"
            assert init_data["provider"]["name"] == "DeepSeek Cloud"
            assert init_data["provider"]["has_api_key"] is True
            assert "sk-deepseek-secret-998877" not in json.dumps(init_data)
            token = init_data["token"]

            # 4) 初始化后 /setup/status 永久为 initialized=True，二次 /setup/initialize 永久返回 404
            st_after = client.get("/setup/status").json()
            assert st_after["needs_setup"] is False
            assert st_after["initialized"] is True
            assert st_after["provider_presets"] == []

            # 清除首启签发的会话 Cookie，验证匿名二次调用 /setup/initialize 永久返回 404
            client.cookies.clear()
            second_resp = client.post(
                "/setup/initialize",
                json={
                    "org_name": "Attacker Org",
                    "username": "hacker",
                    "display_name": "Hacker",
                    "password": "BoardOps#Hack2026!",
                },
            )
            assert second_resp.status_code == 404

            # 5) 刚创建的动态模型供应商立即可在 /models 生效，且设为默认
            models_resp = client.get("/models", headers={"Authorization": f"Bearer {token}"})
            assert models_resp.status_code == 200
            m_data = models_resp.json()
            assert m_data["default_provider"] == "openai_compat"
            assert m_data["default_model"] == "deepseek-chat"
            assert m_data["dynamic_provider_count"] == 1
    finally:
        _reset_api_singletons()


def test_dynamic_model_providers_crud_encryption_ssrf_and_live_probe(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """动态模型供应商：RBAC、AES-GCM AAD 加密落库、SSRF 拦截、实时连通性探测与 LLMGateway 热重载/数据主权路由。"""
    db_path = tmp_path / "providers.db"
    monkeypatch.setenv("AUTH_MODE", "required")
    monkeypatch.setenv("DEMO_MODE", "false")
    monkeypatch.setenv("ALLOW_DEV_DEFAULTS", "true")
    monkeypatch.setenv("SEED_DEFAULT_USERS", "true")
    monkeypatch.setenv("TRACE_DB_PATH", str(db_path))
    monkeypatch.setenv("PG_DSN", "")
    monkeypatch.setenv("REDIS_URL", "")
    _reset_api_singletons()

    # 启动本机临时模拟 OpenAI /models 服务端用于真实连通性探测
    server = HTTPServer(("127.0.0.1", 0), _FakeModelsHandler)
    port = server.server_address[1]
    srv_thread = threading.Thread(target=server.serve_forever, daemon=True)
    srv_thread.start()

    try:
        with TestClient(api_main.app) as client:
            admin_tok = client.post(
                "/auth/login", json={"username": "admin", "password": "BoardOps#Admin2026"}
            ).json()["token"]
            eng_tok = client.post(
                "/auth/login", json={"username": "rf_eng", "password": "BoardOps#Eng2026"}
            ).json()["token"]
            admin_hdr = {"Authorization": f"Bearer {admin_tok}"}
            eng_hdr = {"Authorization": f"Bearer {eng_tok}"}

            # 1) 非管理员禁止创建/查看模型供应商
            assert client.get("/settings/providers", headers=eng_hdr).status_code == 403
            assert (
                client.post(
                    "/settings/providers",
                    headers=eng_hdr,
                    json={
                        "name": "Nope",
                        "provider_type": "openai_compat",
                        "base_url": "https://api.deepseek.com/v1",
                        "default_model": "deepseek-chat",
                    },
                ).status_code
                == 403
            )

            # 2) SSRF 防护：云端供应商禁止指向本机/元数据；本地私有供应商也严禁指向 169.254.169.254
            assert (
                client.post(
                    "/settings/providers",
                    headers=admin_hdr,
                    json={
                        "name": "Bad Cloud Loopback",
                        "provider_type": "openai_compat",
                        "base_url": f"http://127.0.0.1:{port}/v1",
                        "default_model": "evil",
                    },
                ).status_code
                == 400
            )
            assert (
                client.post(
                    "/settings/providers",
                    headers=admin_hdr,
                    json={
                        "name": "Bad Local Metadata",
                        "provider_type": "local",
                        "base_url": "http://169.254.169.254/latest/meta-data",
                        "default_model": "evil",
                    },
                ).status_code
                == 400
            )

            # 3) 创建合法本地私有供应商并真实执行 DNS 钉扎连通性探测
            create_local = client.post(
                "/settings/providers",
                headers=admin_hdr,
                json={
                    "name": "Local Lab vLLM",
                    "provider_type": "local",
                    "base_url": f"http://127.0.0.1:{port}/v1",
                    "api_key": "local-secret-token-1234",
                    "default_model": "qwen3:8b",
                    "models": ["qwen3:8b"],
                    "is_default": True,
                },
            )
            assert create_local.status_code == 200
            local_item = create_local.json()
            pid = local_item["provider_id"]
            assert local_item["api_key_masked"] == "loca••••1234"
            assert local_item["is_cloud"] is False

            # 验证底层数据库为 aesgcm2$ 信封密文且绑定租户+行 AAD
            store = api_main.get_trace_store()
            raw_row = store.get_llm_provider(pid, tenant_id="default", include_secret=True)
            assert raw_row is not None
            assert raw_row["encrypted_api_key"].startswith("aesgcm2$")
            dec = decrypt_secret_json(
                raw_row["encrypted_api_key"],
                get_settings().secret_encryption_key,
                aad=provider_secret_aad("default", pid),
            )
            assert dec["api_key"] == "local-secret-token-1234"
            from cryptography.exceptions import InvalidTag

            with pytest.raises((InvalidTag, ValueError)):
                decrypt_secret_json(
                    raw_row["encrypted_api_key"],
                    get_settings().secret_encryption_key,
                    aad=provider_secret_aad("other-tenant", pid),
                )

            # 4) 实时连通性测试返回 ok=True 及发现的模型清单
            test_resp = client.post(f"/settings/providers/{pid}/test", headers=admin_hdr)
            assert test_resp.status_code == 200
            t_data = test_resp.json()
            assert t_data["ok"] is True
            assert t_data["status_code"] == 200
            assert "qwen3:8b" in t_data["discovered_models"]
            assert "deepseek-r1:14b" in t_data["discovered_models"]
            assert t_data["provider"]["last_test_status"] == "ok"

            # 5) 再新增一个云端默认供应商，验证热更新与 L2 涉密强制回落本地数据主权路由
            create_cloud = client.post(
                "/settings/providers",
                headers=admin_hdr,
                json={
                    "name": "Alibaba DashScope",
                    "provider_type": "openai_compat",
                    "base_url": "https://dashscope.aliyuncs.com/compatible-mode/v1",
                    "api_key": "sk-dashscope-99887766",
                    "default_model": "qwen-plus",
                    "models": ["qwen-plus", "qwen-max"],
                    "is_default": True,
                },
            )
            assert create_cloud.status_code == 200
            cloud_id = create_cloud.json()["provider_id"]

            gw = api_main.get_llm_gateway()
            # L0 普通请求命中动态云端默认
            p0, m0, rerouted0 = gw.route_for_security_level(
                None, None, security_level=0, tenant_id="default"
            )
            assert (p0, m0, rerouted0) == ("openai_compat", "qwen-plus", False)
            # L2 涉密上下文强制回落已配置的本地动态私有模型 qwen3:8b
            p2, m2, rerouted2 = gw.route_for_security_level(
                None, None, security_level=2, tenant_id="default"
            )
            assert (p2, m2, rerouted2) == ("local", "qwen3:8b", True)

            # 6) PATCH 留空 API Key 时保留原密文；DELETE 后立即从列表移除
            patch_resp = client.patch(
                f"/settings/providers/{cloud_id}",
                headers=admin_hdr,
                json={"default_model": "qwen-max"},
            )
            assert patch_resp.status_code == 200
            assert patch_resp.json()["default_model"] == "qwen-max"
            assert patch_resp.json()["has_api_key"] is True
            assert patch_resp.json()["api_key_masked"] == "sk-d••••7766"

            # 跨租户隔离检查
            reg = ModelProviderRegistry(store, get_settings())
            assert reg.list_providers(tenant_id="tenant_other") == []
            assert reg.delete_provider(cloud_id, tenant_id="tenant_other") is False

            del_resp = client.delete(f"/settings/providers/{cloud_id}", headers=admin_hdr)
            assert del_resp.status_code == 200
            assert del_resp.json()["deleted"] is True
    finally:
        server.shutdown()
        server.server_close()
        _reset_api_singletons()


def test_ops_metrics_timeseries_live_and_benchmark_renderer(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """实时 /ops/metrics/timeseries 严格按租户聚合真实表数据，且离线评测报告渲染器独立运行零报错。"""
    db_path = tmp_path / "ops_ts.db"
    monkeypatch.setenv("AUTH_MODE", "required")
    monkeypatch.setenv("DEMO_MODE", "false")
    monkeypatch.setenv("ALLOW_DEV_DEFAULTS", "true")
    monkeypatch.setenv("SEED_DEFAULT_USERS", "true")
    monkeypatch.setenv("TRACE_DB_PATH", str(db_path))
    monkeypatch.setenv("PG_DSN", "")
    monkeypatch.setenv("REDIS_URL", "")
    _reset_api_singletons()

    try:
        with TestClient(api_main.app) as client:
            store = api_main.get_trace_store()
            # 写入本租户与隔离租户的真实 trace / checkpoint / session_event
            store.save_trace(
                endpoint="/chat/stream",
                provider="openai_compat",
                model="deepseek-chat",
                cache_hit=False,
                verified=True,
                latency_ms=120.0,
                total_tokens=450,
                input_summary="q1",
                output_summary="a1",
                tenant_id="default",
                owner_user_id="u_admin",
            )
            store.save_trace(
                endpoint="/rag/v2/query/stream",
                provider="local",
                model="qwen3:8b",
                cache_hit=True,
                verified=True,
                latency_ms=40.0,
                total_tokens=150,
                input_summary="q2",
                output_summary="a2",
                tenant_id="default",
                owner_user_id="u_admin",
            )
            store.save_trace(
                endpoint="/chat/stream",
                provider="local",
                model="other-tenant-secret",
                cache_hit=False,
                verified=False,
                latency_ms=9999.0,
                total_tokens=99999,
                input_summary="other",
                output_summary="other",
                tenant_id="tenant_isolated",
                owner_user_id="u_other",
            )
            store.create_tool_checkpoint(
                checkpoint_id="ckpt_ts_1",
                session_id="sess_ts_1",
                tenant_id="default",
                owner_user_id="u_admin",
                plugin="boardops-oam-ops",
                tool_name="switch_bank",
                arguments={"target": "standby"},
                risk_level="write",
                tainted=False,
                idempotency_key="idem_ts_1",
                loop_messages=[],
                pending_call_id="call_1",
                acl={},
            )

            admin_tok = client.post(
                "/auth/login", json={"username": "admin", "password": "BoardOps#Admin2026"}
            ).json()["token"]
            eng_tok = client.post(
                "/auth/login", json={"username": "rf_eng", "password": "BoardOps#Eng2026"}
            ).json()["token"]

            client.cookies.clear()
            assert client.get("/ops/metrics/timeseries").status_code == 401
            assert (
                client.get(
                    "/ops/metrics/timeseries", headers={"Authorization": f"Bearer {eng_tok}"}
                ).status_code
                == 403
            )

            ts_resp = client.get(
                "/ops/metrics/timeseries?window_hours=24&bucket=hour",
                headers={"Authorization": f"Bearer {admin_tok}"},
            )
            assert ts_resp.status_code == 200
            ts = ts_resp.json()
            assert len(ts["series"]) == 24
            assert ts["summary"]["total_requests"] == 2
            assert ts["summary"]["cache_hits"] == 1
            assert ts["summary"]["total_tokens"] == 600
            assert ts["summary"]["pending_approvals"] == 1
            # 严禁混入隔离租户数据
            models_seen = {m["model"] for m in ts["by_model"]}
            assert "other-tenant-secret" not in models_seen
            assert {"deepseek-chat", "qwen3:8b"} == models_seen

            # 7 天按天聚合返回连续 7 桶
            ts_7d = client.get(
                "/ops/metrics/timeseries?window_hours=168&bucket=day",
                headers={"Authorization": f"Bearer {admin_tok}"},
            ).json()
            assert ts_7d["bucket"] == "day"
            assert len(ts_7d["series"]) == 7

        # 验证离线基准报告独立渲染脚本（Markdown + 零外链 HTML）
        import re
        import sys

        eval_dir = Path(__file__).resolve().parents[1] / "eval"
        if str(eval_dir) not in sys.path:
            sys.path.insert(0, str(eval_dir))
        import render_benchmark_report as rbr

        entries = rbr.load_benchmark_artifacts()
        md_out = rbr.render_markdown(entries)
        html_out = rbr.render_html(entries)
        assert "离线评测与基准报告" in md_out
        assert not re.search(r'(?:src|href)=["\']https?://', html_out, re.IGNORECASE)
        assert "<!doctype html>" in html_out.lower()
    finally:
        _reset_api_singletons()
