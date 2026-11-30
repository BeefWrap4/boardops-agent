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
    client = TestClient(app)

    health = client.get("/health")
    assert health.status_code == 200
    assert health.json()["status"] == "ok"

    resp = client.get("/sim/scenarios/fpga_crc_bitstream_fail/preprocess")
    assert resp.status_code == 200
    payload = resp.json()
    assert payload["storm_summary"]["first_abnormal_event"]["alarm_code"] == "FPGA_CRC_FAIL"
    assert len(payload["decoded_registers"]) == 1
    anomalies = payload["decoded_registers"][0]["anomalies"]
    assert any("CRC_ERROR" in a for a in anomalies)
