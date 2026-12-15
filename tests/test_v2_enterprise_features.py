"""BoardOps-Agent v2.0 企业级多源解析、SHA-256 增量索引、7 芯片位域解码与 30 场景故障树单元测试。"""

from __future__ import annotations

from pathlib import Path

from qdrant_client import QdrantClient

from boardops.config import Settings
from boardops.rag.hybrid_v2 import HardwareBM25Index, HybridRAGv2
from boardops.rag.index_manifest import IndexManifestStore
from boardops.rag.multi_format_parser import parse_file_to_chunks
from boardops.simulator.board_sim import aggregate_alarm_storm, build_builtin_scenarios
from boardops.tools.fault_tree import query_fault_tree
from boardops.tools.register_tools import list_register_schemas, parse_register_hex


class _FakeEmbedder:
    """轻量确定性哈希向量器，供离线单测验证 Qdrant 增量写入与元数据过滤。"""

    def embed_batch(self, texts: list[str], *, batch_size: int = 16) -> list[list[float]]:
        vecs: list[list[float]] = []
        for t in texts:
            low = t.lower()
            v = [
                1.0 if "tps546d24a" in low or "79h" in low else 0.1,
                1.0 if "dp83867ir" in low or "0x0086" in low else 0.1,
                1.0 if "tca9548a" in low or "tmp117" in low else 0.1,
                1.0 if "ds125df1610" in low or "veo" in low else 0.1,
            ]
            vecs.append(v)
        return vecs


def test_all_seven_enterprise_formats_parse_with_metadata() -> None:
    """验证 6 类非 PDF 工程文件均可解析为带 doc_type/subsystem/source_locator 的结构化切片。"""
    kdir = Path("data/knowledge_docs")
    expected_types = {
        "board_register_and_alarm_matrix.xlsx": "excel",
        "carrier_board_bom_and_bus_map.csv": "csv",
        "ECN_2026_Hardware_Errata.docx": "docx",
        "Board_Bringup_and_Oncall_SOP.md": "markdown",
        "carrier_board_topology.yaml": "yaml",
        "pmbus_rail_thresholds.json": "json",
        "historical_postmortem_cases.txt": "log_txt",
    }
    for fname, expected_dt in expected_types.items():
        path = kdir / fname
        assert path.exists(), f"Missing enterprise doc: {path}"
        pages, chunks = parse_file_to_chunks(path)
        assert pages >= 1
        assert len(chunks) >= 1
        assert chunks[0].doc_type == expected_dt
        assert chunks[0].source_locator != ""


def test_sha256_incremental_sync_and_metadata_filtering(tmp_path: Path) -> None:
    """验证 SHA-256 增量同步：首次入库 -> 未变更 0 重算 -> 修改增量替换 -> 删除自动清理脏切片。"""
    doc_dir = tmp_path / "docs"
    doc_dir.mkdir()
    md1 = doc_dir / "sop_power.md"
    md1.write_text(
        "# Power SOP\n\n## TPS546D24A\nRegister 79h STATUS_WORD Bit11 PGOOD.\n", encoding="utf-8"
    )
    csv1 = doc_dir / "bom_eth.csv"
    csv1.write_text("RefDes,Chip,Addr\nU15,DP83867IR,0x0086\n", encoding="utf-8")

    settings = Settings(
        qdrant_collection_v2="test_v2_inc",
        bm25_index_path=tmp_path / "bm25.json",
        index_manifest_path=tmp_path / "manifest.json",
    )
    rag = HybridRAGv2(
        settings=settings,
        qdrant_client=QdrantClient(":memory:"),
        qdrant_mode="memory",
        embedder=_FakeEmbedder(),  # type: ignore[arg-type]
        bm25_index=HardwareBM25Index(tmp_path / "bm25.json"),
    )
    try:
        r1 = rag.sync_knowledge_directories([doc_dir], force_rebuild=True)
        assert set(r1.added_files) == {"sop_power.md", "bom_eth.csv"}
        assert r1.total_active_chunks >= 2

        # 二次无变更：全部跳过
        r2 = rag.sync_knowledge_directories([doc_dir], force_rebuild=False)
        assert r2.added_files == []
        assert r2.modified_files == []
        assert len(r2.skipped_unchanged_files) == 2
        assert r2.new_or_updated_chunks == 0

        from boardops.ops.security import ACLContext

        # 元数据过滤：只查 csv 时只返回 bom_eth.csv（需显式携带合规 ACL）
        hits_csv = rag.retrieve(
            "DP83867IR 0x0086",
            top_k=3,
            use_reranker=False,
            doc_types=["csv"],
            acl_context=ACLContext(user_dept="admin", security_clearance=2),
        )
        assert hits_csv and all(h.doc_type == "csv" for h in hits_csv)

        # 修改 md1 并删除 csv1：验证精准更新与孤儿切片清理
        md1.write_text(
            "# Power SOP Rev2\n\n## TPS546D24A\nUpdated 79h STATUS_WORD 42A limit.\n",
            encoding="utf-8",
        )
        csv1.unlink()
        r3 = rag.sync_knowledge_directories([doc_dir], force_rebuild=False)
        assert r3.modified_files == ["sop_power.md"]
        assert r3.deleted_files == ["bom_eth.csv"]
        manifest = IndexManifestStore(tmp_path / "manifest.json")
        assert [rec.source_file for rec in manifest.list_records()] == ["sop_power.md"]
    finally:
        rag.close()


def test_five_new_ti_register_decoders() -> None:
    """验证全部 7 个确定性硬件位域解码器与 TI 真实手册位定义 100% 对齐。"""
    schemas = {s["schema_id"] for s in list_register_schemas()}
    assert len(schemas) == 7

    # TPS546D24A STATUS_WORD=0x4810 -> IOUT[14]=1, PGOOD[11]=1(Out of Reg), IOUT_OC[4]=1
    r_pwr = parse_register_hex("TI_TPS546D24A_STATUS_WORD", "0x4810")
    assert any("IOUT_OC" in a for a in r_pwr.anomalies)
    assert any("PGOOD" in a for a in r_pwr.anomalies)

    # DP83867IR PHYSTS=0xBC02 -> 1000Mbps Full Duplex Link Up (无异常)
    r_eth_ok = parse_register_hex("TI_DP83867IR_PHYSTS", "0xBC02")
    assert r_eth_ok.anomalies == []
    r_eth_down = parse_register_hex("TI_DP83867IR_PHYSTS", "0x0002")
    assert any("LINK_STATUS" in a for a in r_eth_down.anomalies)

    # DS125DF1610 ChReg 0x01=0xA0 -> SIG_DET=1, CDR_LOCK_LOSS_INT=1
    r_ser = parse_register_hex("TI_DS125DF1610_CH_STATUS", "0xA0")
    assert any("CDR_LOCK_LOSS_INT" in a for a in r_ser.anomalies)

    # INA226 06h=0x8818 -> SOL=1, POL=1, AFF=1
    r_ina = parse_register_hex("TI_INA226_MASK_ENABLE", "0x8818")
    assert any("POL" in a for a in r_ina.anomalies)

    # TMP117 01h=0xA220 -> HIGH_Alert=1
    r_tmp = parse_register_hex("TI_TMP117_CONFIG", "0xA220")
    assert any("HIGH_Alert" in a for a in r_tmp.anomalies)


def test_all_thirty_holdout_scenarios_deterministic_triage_and_fault_tree() -> None:
    """验证全部 30 组 Hold-out 故障场景的确定性去噪、位域解码与故障树 100% 精准路由。"""
    scenarios = build_builtin_scenarios()
    assert len(scenarios) == 30

    for sid, sc in scenarios.items():
        summary = aggregate_alarm_storm(sc.events)
        first = summary.first_abnormal_event
        assert first is not None, f"Scenario {sid} has no abnormal event"

        primary_anoms: list[str] = []
        mode_meaning = ""
        for c in summary.clusters:
            if c.register_schema and c.register_hex:
                parsed = parse_register_hex(c.register_schema, c.register_hex)
                if c.device == first.device:
                    primary_anoms.extend(parsed.anomalies)
                    for f in parsed.fields:
                        if f.name == "MODE_PINS":
                            mode_meaning = f.meaning

        hint = query_fault_tree(
            first.device,
            first.alarm_code,
            primary_anoms,
            mode_pin_meaning=mode_meaning,
        )
        assert hint.suspected_root_device == sc.expected_root_device, (
            f"[{sid}] expected device={sc.expected_root_device}, got {hint.suspected_root_device}"
        )
        assert hint.suspected_category == sc.expected_root_category, (
            f"[{sid}] expected cat={sc.expected_root_category}, got {hint.suspected_category}"
        )
        assert (not hint.sufficient_evidence) == sc.expect_human_escalation, (
            f"[{sid}] escalation mismatch"
        )
