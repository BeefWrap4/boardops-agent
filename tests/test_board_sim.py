"""Unit tests for synthetic board scenarios, alarm-storm aggregation, and API endpoints."""

from fastapi.testclient import TestClient

from boardops.api.main import app
from boardops.simulator.board_sim import aggregate_alarm_storm, build_builtin_scenarios


def test_alarm_storm_aggregation_preserves_causal_order() -> None:
    scenarios = build_builtin_scenarios()
    s1 = scenarios["pll_unlock_cascade"]
    summary = aggregate_alarm_storm(s1.events)

    assert summary.raw_event_count == 54
    assert summary.unique_cluster_count == 3
    assert summary.noise_reduction_pct > 90.0
    assert summary.first_abnormal_event is not None
    assert summary.first_abnormal_event.device == "PLL_LMK04828"
    assert summary.first_abnormal_event.alarm_code == "PLL_REF_LOS"
    assert summary.first_abnormal_event.count == 31


def test_fastapi_preprocess_endpoint() -> None:
    import boardops.api.main as api_main
    from boardops.auth import AuthService
    from boardops.config import Settings, get_settings

    client = TestClient(app)

    health = client.get("/health")
    assert health.status_code == 200
    assert health.json()["status"] == "ok"

    # AUTH_MODE=required 下 /sim/scenarios/* 与 /tools/* 均要求鉴权（匿名返回 401）
    assert client.get("/sim/scenarios").status_code == 401
    assert client.get("/sim/scenarios/fpga_crc_bitstream_fail/preprocess").status_code == 401
    assert client.get("/tools/register-schemas").status_code == 401
    assert (
        client.post(
            "/tools/parse-register",
            json={"schema_id": "TI_LMK04828_PLL_STATUS", "hex_value": "0x05"},
        ).status_code
        == 401
    )

    seeded = AuthService(
        api_main.get_trace_store(),
        Settings(seed_default_users=True, jwt_secret=get_settings().jwt_secret),
    )
    login = seeded.login("oncall_lead", "BoardOps#Oncall2026")
    assert login is not None
    hdr = {"Authorization": f"Bearer {login[1]}"}

    resp = client.get("/sim/scenarios/fpga_crc_bitstream_fail/preprocess", headers=hdr)
    assert resp.status_code == 200
    payload = resp.json()
    assert payload["storm_summary"]["first_abnormal_event"]["alarm_code"] == "FPGA_CRC_FAIL"
    assert len(payload["decoded_registers"]) == 1
    anomalies = payload["decoded_registers"][0]["anomalies"]
    assert any("CRC_ERROR" in a for a in anomalies)
