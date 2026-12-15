"""v4.0 企业级双模真鉴权（JWT/API Key）、五维 RBAC、多用户会话隔离与静态 IAM 治理测试集。"""

from __future__ import annotations

import tempfile
from pathlib import Path

from fastapi.testclient import TestClient

from boardops.auth import (
    AuthService,
    Principal,
    attenuate_principal_for_subagent,
    can_approve_tool,
    evaluate_tool_risk,
)
from boardops.auth.crypto import (
    decode_jwt,
    decrypt_secret_json,
    encode_jwt,
    encrypt_secret_json,
    hash_password,
    verify_password,
)
from boardops.config import Settings, get_settings
from boardops.ops.trace_store import TraceAndMemoryStore


def test_crypto_password_jwt_and_secret_envelope() -> None:
    hashed = hash_password("S3cur3#BoardOps")
    assert verify_password("S3cur3#BoardOps", hashed) is True
    assert verify_password("wrong", hashed) is False

    tok = encode_jwt({"sub": "u_admin", "role": "platform_admin"}, "test-secret", expire_hours=2)
    claims = decode_jwt(tok, "test-secret")
    assert claims is not None and claims["sub"] == "u_admin"
    assert decode_jwt(tok, "wrong-secret") is None

    enc = encrypt_secret_json({"Authorization": "Bearer ext-token-123"}, "master-key-32b")
    assert "ext-token-123" not in enc
    dec = decrypt_secret_json(enc, "master-key-32b")
    assert dec["Authorization"] == "Bearer ext-token-123"


def test_rbac_matrix_and_subagent_privilege_attenuation() -> None:
    admin = Principal(
        user_id="u_admin",
        tenant_id="default",
        username="admin",
        display_name="Admin",
        role="platform_admin",
        dept="admin",
        security_clearance=2,
    )
    eng = Principal(
        user_id="u_rf",
        tenant_id="default",
        username="rf_eng",
        display_name="RF",
        role="engineer",
        dept="rf_hw",
        security_clearance=2,
    )
    guest = Principal(
        user_id="u_g",
        tenant_id="default",
        username="guest",
        display_name="Guest",
        role="guest",
        dept="guest",
        security_clearance=0,
    )

    assert evaluate_tool_risk(guest, "write", "boardops-oam-ops") == "block"
    assert evaluate_tool_risk(eng, "write", "boardops-oam-ops") == "ask_user"
    assert (
        can_approve_tool(
            eng, "write", "boardops-oam-ops", tool_name="boardops-oam-ops__write_workspace_file"
        )
        is True
    )
    assert (
        can_approve_tool(
            eng,
            "write",
            "boardops-oam-ops",
            tool_name="boardops-oam-ops__oam_upgrade_standby_and_switch",
        )
        is False
    )
    assert (
        can_approve_tool(
            admin,
            "write",
            "boardops-oam-ops",
            tool_name="boardops-oam-ops__oam_upgrade_standby_and_switch",
        )
        is True
    )

    # 子代理权限铁律：只降不升
    child_ro = attenuate_principal_for_subagent(admin, read_only=True)
    assert child_ro.role == "viewer" and "tools:write" not in child_ro.scopes
    assert evaluate_tool_risk(child_ro, "write", "boardops-diagnostics") == "block"


def test_auth_service_login_api_keys_and_iam_crud() -> None:
    with tempfile.TemporaryDirectory() as tmp:
        store = TraceAndMemoryStore(Path(tmp) / "iam.db")
        try:
            svc = AuthService(store, Settings(seed_default_users=True))
            login_res = svc.login("admin", "BoardOps#Admin2026")
            assert login_res is not None
            admin_p, jwt_tok = login_res
            assert admin_p.role == "platform_admin"
            assert svc.authenticate_token(jwt_tok) is not None

            # 创建新用户 -> 登录 -> 停用 -> 立即失效
            u_new = svc.create_user_by_admin(
                admin_p,
                username="alice_hw",
                display_name="Alice",
                password="Alice#Password99",
                role="engineer",
                dept="rf_hw",
                security_clearance=2,
            )
            alice_login = svc.login("alice_hw", "Alice#Password99")
            assert alice_login is not None
            alice_p, alice_jwt = alice_login

            # 签发个人 Scoped API Key -> 可认证 -> 吊销后失效
            ak = svc.create_user_api_key(alice_p, name="ci-ro", scopes=["chat", "tools:read"])
            ak_p = svc.authenticate_token(ak["plaintext_key"])
            assert ak_p is not None and ak_p.auth_method == "api_key"
            assert evaluate_tool_risk(ak_p, "write", "boardops-oam-ops") == "block"
            assert svc.revoke_api_key(alice_p, ak["key_id"]) is True
            assert svc.authenticate_token(ak["plaintext_key"]) is None

            # 停用账号后已有 JWT 立即失效
            svc.update_user_by_admin(admin_p, u_new["user_id"], is_active=False)
            assert svc.authenticate_token(alice_jwt) is None
            audits = store.list_iam_audit_logs(tenant_id="default")
            assert len(audits) >= 4
        finally:
            store.close()


def test_api_dual_mode_jwt_isolation_and_rbac_enforcement(monkeypatch) -> None:
    import boardops.api.main as api_main

    monkeypatch.setenv("AUTH_MODE", "demo_impersonate")
    monkeypatch.setenv("SEED_DEFAULT_USERS", "true")
    monkeypatch.setenv("ALLOW_DEV_DEFAULTS", "true")
    get_settings.cache_clear()
    api_main._AUTH_SERVICE = None
    try:
        client = TestClient(api_main.app)

        # 1. Demo 换签真 JWT：guest 与 rf_eng 可演示切换，admin 严禁通过 demo-switch 免密提权
        origin_hdr = {"Origin": "http://testserver"}
        r_guest = client.post(
            "/auth/demo-switch", headers=origin_hdr, json={"username": "guest_user"}
        )
        assert r_guest.status_code == 200
        tok_guest = r_guest.json()["token"]

        r_eng = client.post("/auth/demo-switch", headers=origin_hdr, json={"username": "rf_eng"})
        assert r_eng.status_code == 200
        tok_eng = r_eng.json()["token"]

        r_admin_demo = client.post(
            "/auth/demo-switch", headers=origin_hdr, json={"username": "admin"}
        )
        assert r_admin_demo.status_code == 400

        # admin 必须走真实密码登录 /auth/login
        r_admin = client.post(
            "/auth/login",
            json={"username": "admin", "password": "BoardOps#Admin2026"},
        )
        assert r_admin.status_code == 200
        tok_admin = r_admin.json()["token"]

        # 2. guest 访问 /ops/overview 和 /iam/users 严格 403（即使伪造 X-User-Role 头也无效）
        h_guest_spoof = {
            "Authorization": f"Bearer {tok_guest}",
            "X-User-Role": "oncall_admin",
            "X-Security-Clearance": "2",
        }
        assert client.get("/ops/overview", headers=h_guest_spoof).status_code == 403
        assert client.get("/iam/users", headers=h_guest_spoof).status_code == 403

        # 3. 跨用户会话严格隔离：rf_eng 创建的会话，guest 看不到也不能读/删
        s_eng = client.post(
            "/chat/sessions",
            json={"title": "RF 机密测试会话"},
            headers={"Authorization": f"Bearer {tok_eng}"},
        )
        assert s_eng.status_code == 200
        sid_eng = s_eng.json()["session_id"]

        assert (
            client.get(
                f"/chat/sessions/{sid_eng}/messages",
                headers={"Authorization": f"Bearer {tok_guest}"},
            ).status_code
            == 404
        )
        assert (
            client.delete(
                f"/chat/sessions/{sid_eng}", headers={"Authorization": f"Bearer {tok_guest}"}
            ).status_code
            == 404
        )
        guest_sessions = client.get(
            "/chat/sessions", headers={"Authorization": f"Bearer {tok_guest}"}
        ).json()
        assert all(s["session_id"] != sid_eng for s in guest_sessions)

        # 4. admin 可管理静态 IAM，查看用户列表与审计日志
        iam_users = client.get("/iam/users", headers={"Authorization": f"Bearer {tok_admin}"})
        assert iam_users.status_code == 200 and len(iam_users.json()) >= 4
        assert all("password_hash" not in u for u in iam_users.json())

        # 清理测试会话
        assert (
            client.delete(
                f"/chat/sessions/{sid_eng}", headers={"Authorization": f"Bearer {tok_eng}"}
            ).status_code
            == 200
        )
    finally:
        monkeypatch.delenv("AUTH_MODE", raising=False)
        monkeypatch.delenv("SEED_DEFAULT_USERS", raising=False)
        monkeypatch.delenv("ALLOW_DEV_DEFAULTS", raising=False)
        get_settings.cache_clear()
        api_main._AUTH_SERVICE = None
