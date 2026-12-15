"""Elasticsearch 8.x 企业级混合检索后端（实现 RetrievalStorePort）。

核心工程设计：
1. 零重型 SDK 依赖：基于 httpx.Client 直连 ES 8.x REST API（支持连接池、超时控制、Basic Auth / API Key、OTel 追踪与 MockTransport 单测）。
2. 硬件与通信词法双保险：
   - 主文 `child_text` 自动适配 `ik_max_word / ik_smart`（集群装有 analysis-ik 时）或 `standard` 兜底；
   - 独立 `hardware_tokens` 字段写入 `hardware_tokenize()` 词元（精确保留 0x182 / 79h / R105 / ALM_PLL_UNLOCK / 中文 2-gram），彻底杜绝通用分词器切碎十六进制与下划线寄存器名。
3. 原生 `int8_hnsw` 稠密向量 + 前置 ACL 过滤 + 应用层 RRF：
   - 避开 ES 社区版 RRF 商业许可限制，用单次 `_msearch` 并发执行「BM25 多字段召回」与「HNSW 前置 ACL Filter kNN 召回」，再在应用层执行自适应权重 RRF（命中寄存器精确查询自动拉高 BM25 权重）。
4. Copy-on-Write 增量更新：先 `_bulk` 写入带 `ingest_batch_id` 的新切片，再 `_delete_by_query(conflicts=proceed)` 清理旧批次残余切片。
"""

from __future__ import annotations

import json
import logging
import re
from typing import Any

import httpx

from boardops.ops.security import ACLContext, chunk_allowed_for_acl
from boardops.rag.parser import StructuredChunk
from boardops.rag.store_port import (
    RetrievedDocument,
    build_chunk_payload,
    hardware_tokenize,
    rrf_fuse,
)

logger = logging.getLogger(__name__)

_HEX_REG_QUERY_RE = re.compile(r"\b0x([0-9a-fA-F]{1,6})\b")
_H_SUFFIX_REG_QUERY_RE = re.compile(r"\b([0-9a-fA-F]{2,4})h\b", re.IGNORECASE)
_SHORT_REG_QUERY_RE = re.compile(r"\bR(\d{1,3})\b", re.IGNORECASE)
_UPPER_REG_NAME_RE = re.compile(r"\b[A-Z][A-Z0-9]{1,8}_[A-Z0-9_]{2,28}\b")
_REG_SPEC_INTENT_KEYWORDS = (
    "位域",
    "寄存器",
    "定义",
    "手册",
    "默认",
    "复位值",
    "register",
    "bit",
    "field",
    "table",
    "datasheet",
    "reset",
)


def _extract_exact_register_terms(query_text: str, *, limit: int = 32) -> list[str]:
    """抽取查询中的精确寄存器关键词变体（适配 ES keyword 字段 `registers` 精确 terms 匹配）。"""
    seen: set[str] = set()
    out: list[str] = []

    def _add(tok: str) -> None:
        if tok and tok not in seen and len(out) < limit:
            seen.add(tok)
            out.append(tok)

    for raw_hex in _HEX_REG_QUERY_RE.findall(query_text):
        val = int(raw_hex, 16)
        for cand in (
            f"0x{raw_hex}",
            f"0x{raw_hex.lower()}",
            f"0x{raw_hex.upper()}",
            f"0x{val:x}",
            f"0x{val:X}",
            f"0x{val:03x}",
            f"0x{val:03X}",
            f"0x{val:04x}",
            f"0x{val:04X}",
        ):
            _add(cand)

    for raw_h in _H_SUFFIX_REG_QUERY_RE.findall(query_text):
        val = int(raw_h, 16)
        for cand in (
            f"0x{val:x}",
            f"0x{val:X}",
            f"0x{val:02x}",
            f"0x{val:02X}",
            f"{raw_h.lower()}h",
            f"{raw_h.upper()}h",
        ):
            _add(cand)

    for num in _SHORT_REG_QUERY_RE.findall(query_text):
        _add(f"R{num}")
        _add(f"r{num}")

    for sym in _UPPER_REG_NAME_RE.findall(query_text):
        _add(sym)
        _add(sym.lower())

    return out


def _is_register_spec_query(query_text: str) -> bool:
    low = query_text.lower()
    return any(kw in low for kw in _REG_SPEC_INTENT_KEYWORDS)


class ElasticsearchRetrievalStore:
    """Elasticsearch 8.x 原生混合检索后端（BM25 + int8_hnsw kNN + Fail-Closed 前置 ACL + RRF）。"""

    backend_name: str = "elasticsearch"
    supports_native_hybrid: bool = True

    def __init__(
        self,
        base_url: str,
        index_name: str,
        *,
        username: str = "",
        password: str = "",
        api_key: str = "",
        use_ik_analyzer: bool = False,
        timeout_sec: float = 15.0,
        number_of_shards: int = 1,
        number_of_replicas: int = 0,
        refresh_on_write: str = "wait_for",
        http_client: httpx.Client | None = None,
    ) -> None:
        self.base_url = base_url.rstrip("/")
        self.collection_name = index_name.strip() or "boardops_kb_v2"
        self.use_ik_analyzer = bool(use_ik_analyzer)
        self.number_of_shards = max(1, int(number_of_shards))
        self.number_of_replicas = max(0, int(number_of_replicas))
        self.refresh_on_write = refresh_on_write
        self._owns_client = http_client is None
        self._index_ready = False

        if http_client is not None:
            self._client = http_client
        else:
            headers: dict[str, str] = {"Accept": "application/json"}
            if api_key.strip():
                headers["Authorization"] = f"ApiKey {api_key.strip()}"
            auth = (username, password) if (username and password and not api_key.strip()) else None
            self._client = httpx.Client(
                base_url=self.base_url,
                headers=headers,
                auth=auth,
                timeout=timeout_sec,
            )

    def _detect_ik_available(self) -> bool:
        """若显式请求 IK 分词，探测集群是否已安装 analysis-ik 插件；未安装时安全降级 standard 防建表崩溃。"""
        if not self.use_ik_analyzer:
            return False
        try:
            resp = self._client.get("/_cat/plugins", params={"format": "json"})
            if resp.status_code == 200:
                plugins = resp.json()
                return any("analysis-ik" in str(p.get("component", "")).lower() for p in plugins)
        except Exception as exc:  # noqa: BLE001
            logger.debug("ES plugin probe failed, falling back to standard analyzer: %s", exc)
        return False

    def build_index_body(
        self, vector_dim: int, *, ik_enabled: bool | None = None
    ) -> dict[str, Any]:
        """构建 ES 8.x 索引 Settings 与 Mapping（int8_hnsw + 硬件词元 + 强类型 ACL 字段）。"""
        use_ik = self.use_ik_analyzer if ik_enabled is None else bool(ik_enabled)
        text_analyzer = "ik_max_word" if use_ik else "standard"
        search_analyzer = "ik_smart" if use_ik else "standard"

        return {
            "settings": {
                "number_of_shards": self.number_of_shards,
                "number_of_replicas": self.number_of_replicas,
                "refresh_interval": "1s",
                "analysis": {
                    "analyzer": {
                        "hardware_whitespace": {
                            "type": "custom",
                            "tokenizer": "whitespace",
                            "filter": ["lowercase"],
                        }
                    }
                },
            },
            "mappings": {
                "dynamic": "true",
                "properties": {
                    "chunk_id": {"type": "keyword"},
                    "source_file": {"type": "keyword"},
                    "page": {"type": "integer"},
                    "chunk_index": {"type": "integer"},
                    "section_title": {
                        "type": "text",
                        "analyzer": text_analyzer,
                        "search_analyzer": search_analyzer,
                    },
                    "registers": {"type": "keyword"},
                    "has_table": {"type": "boolean"},
                    "doc_type": {"type": "keyword"},
                    "subsystem": {"type": "keyword"},
                    "chip_models": {"type": "keyword"},
                    "source_locator": {"type": "keyword"},
                    "allowed_depts": {"type": "keyword"},
                    "security_level": {"type": "integer"},
                    "tenant_id": {"type": "keyword"},
                    "ingest_batch_id": {"type": "keyword"},
                    "parse_tier": {"type": "keyword"},
                    "image_ref": {"type": "keyword"},
                    "doc_domain": {"type": "keyword"},
                    "child_text": {
                        "type": "text",
                        "analyzer": text_analyzer,
                        "search_analyzer": search_analyzer,
                    },
                    "hardware_tokens": {
                        "type": "text",
                        "analyzer": "hardware_whitespace",
                        "search_analyzer": "hardware_whitespace",
                    },
                    "parent_text": {"type": "text", "index": False},
                    "dense_vector": {
                        "type": "dense_vector",
                        "dims": int(vector_dim),
                        "index": True,
                        "similarity": "cosine",
                        "index_options": {
                            "type": "int8_hnsw",
                            "m": 16,
                            "ef_construction": 100,
                        },
                    },
                },
            },
        }

    def index_exists(self) -> bool:
        resp = self._client.head(f"/{self.collection_name}")
        exists = resp.status_code == 200
        self._index_ready = exists
        return exists

    def ensure_index(self, vector_dim: int) -> None:
        if self._index_ready or self.index_exists():
            return
        ik_ok = self._detect_ik_available()
        if self.use_ik_analyzer and not ik_ok:
            logger.warning(
                "ES cluster does not have analysis-ik installed; creating index '%s' with standard + hardware_tokens.",
                self.collection_name,
            )
        body = self.build_index_body(vector_dim, ik_enabled=ik_ok)
        resp = self._client.put(f"/{self.collection_name}", json=body)
        if resp.status_code not in (200, 201):
            # 并发创建场景下容忍 resource_already_exists_exception
            if resp.status_code == 400 and "resource_already_exists_exception" in resp.text:
                self._index_ready = True
                return
            raise RuntimeError(
                f"ES 创建索引 '{self.collection_name}' 失败 ({resp.status_code}): {resp.text[:400]}"
            )
        self._index_ready = True

    def delete_index(self) -> None:
        self._index_ready = False
        resp = self._client.delete(f"/{self.collection_name}")
        if resp.status_code not in (200, 404):
            raise RuntimeError(
                f"ES 删除索引 '{self.collection_name}' 失败 ({resp.status_code}): {resp.text[:400]}"
            )

    def upsert_chunks(
        self,
        chunks: list[StructuredChunk],
        dense_vectors: list[list[float] | None],
        *,
        allowed_depts: list[str] | None = None,
        security_level: int | None = None,
        tenant_id: str | None = None,
        ingest_batch_id: str | None = None,
        batch_size: int = 200,
    ) -> int:
        if not chunks:
            return 0
        total_written = 0
        step = max(1, int(batch_size))
        for start in range(0, len(chunks), step):
            chunk_slice = chunks[start : start + step]
            vec_slice = dense_vectors[start : start + step]
            ndjson_lines: list[str] = []
            for chunk, vec in zip(chunk_slice, vec_slice, strict=True):
                doc = build_chunk_payload(
                    chunk,
                    allowed_depts=allowed_depts,
                    security_level=security_level,
                    tenant_id=tenant_id,
                    ingest_batch_id=ingest_batch_id,
                )
                doc["hardware_tokens"] = " ".join(hardware_tokenize(chunk.child_text))
                if vec is not None:
                    doc["dense_vector"] = [float(x) for x in vec]
                ndjson_lines.append(
                    json.dumps(
                        {"index": {"_index": self.collection_name, "_id": chunk.chunk_id}},
                        ensure_ascii=False,
                    )
                )
                ndjson_lines.append(json.dumps(doc, ensure_ascii=False))
            body_str = "\n".join(ndjson_lines) + "\n"
            params: dict[str, str] = {}
            if self.refresh_on_write:
                params["refresh"] = self.refresh_on_write
            resp = self._client.post(
                "/_bulk",
                params=params,
                content=body_str.encode("utf-8"),
                headers={"Content-Type": "application/x-ndjson"},
            )
            if resp.status_code not in (200, 201):
                raise RuntimeError(f"ES _bulk 写入失败 ({resp.status_code}): {resp.text[:400]}")
            data = resp.json()
            if data.get("errors"):
                first_err = next(
                    (
                        item.get("index", {}).get("error")
                        for item in data.get("items", [])
                        if item.get("index", {}).get("error")
                    ),
                    "unknown bulk error",
                )
                raise RuntimeError(f"ES _bulk 存在单条写入错误: {first_err}")
            total_written += len(chunk_slice)
        return total_written

    def delete_source(
        self,
        source_file: str,
        *,
        tenant_id: str | None = None,
        tenant_ids: set[str] | None = None,
        exclude_batch_id: str | None = None,
    ) -> None:
        if not self.index_exists():
            return
        must_conds: list[dict[str, Any]] = [{"term": {"source_file": source_file}}]
        if tenant_id is not None:
            must_conds.append({"term": {"tenant_id": tenant_id}})
        elif tenant_ids is not None:
            sorted_tids = sorted(tenant_ids)
            if "default" in tenant_ids:
                must_conds.append(
                    {
                        "bool": {
                            "should": [
                                {"terms": {"tenant_id": sorted_tids}},
                                {"bool": {"must_not": [{"exists": {"field": "tenant_id"}}]}},
                            ],
                            "minimum_should_match": 1,
                        }
                    }
                )
            else:
                must_conds.append({"terms": {"tenant_id": sorted_tids}})
        must_not: list[dict[str, Any]] = []
        if exclude_batch_id:
            must_not.append({"term": {"ingest_batch_id": exclude_batch_id}})
        query_body: dict[str, Any] = {
            "query": {
                "bool": {
                    "filter": must_conds,
                    **({"must_not": must_not} if must_not else {}),
                }
            }
        }
        params: dict[str, str] = {"conflicts": "proceed"}
        if self.refresh_on_write:
            params["refresh"] = "true"
        resp = self._client.post(
            f"/{self.collection_name}/_delete_by_query", params=params, json=query_body
        )
        if resp.status_code not in (200, 404):
            raise RuntimeError(f"ES _delete_by_query 失败 ({resp.status_code}): {resp.text[:400]}")

    def build_acl_filters(
        self,
        acl_context: ACLContext,
        *,
        doc_types: list[str] | None = None,
        subsystems: list[str] | None = None,
        chip_models: list[str] | None = None,
    ) -> list[dict[str, Any]]:
        """构造严格 Fail-Closed 的 ES bool.filter 前置 ACL 约束（与 Qdrant / 本地校验完全同口径）。"""
        filters: list[dict[str, Any]] = [
            {"range": {"security_level": {"lte": int(acl_context.security_clearance)}}},
        ]
        if doc_types:
            filters.append({"terms": {"doc_type": list(doc_types)}})
        if subsystems:
            filters.append({"terms": {"subsystem": list(subsystems)}})
        if chip_models:
            norm_chips = [c.strip().upper() for c in chip_models if str(c).strip()]
            if norm_chips:
                filters.append({"terms": {"chip_models": norm_chips}})

        if acl_context.tenant_id == "default":
            filters.append(
                {
                    "bool": {
                        "should": [
                            {"terms": {"tenant_id": ["default", "__shared__"]}},
                            {"bool": {"must_not": [{"exists": {"field": "tenant_id"}}]}},
                        ],
                        "minimum_should_match": 1,
                    }
                }
            )
        else:
            filters.append({"terms": {"tenant_id": [acl_context.tenant_id, "__shared__"]}})

        if acl_context.user_dept.lower() != "admin":
            filters.append(
                {
                    "terms": {
                        "allowed_depts": sorted({acl_context.user_dept.lower(), "public"}),
                    }
                }
            )
        return filters

    def search(
        self,
        query_text: str,
        *,
        query_vector: list[float] | None,
        acl_context: ACLContext,
        top_k: int,
        recall_k: int = 25,
        doc_types: list[str] | None = None,
        subsystems: list[str] | None = None,
        chip_models: list[str] | None = None,
        has_exact_reg: bool = False,
    ) -> list[RetrievedDocument]:
        """执行 ES 8.x 双路混合检索：单次 `_msearch` 并发执行 BM25 + 前置 ACL HNSW kNN，应用层 RRF 融合。"""
        if not self._index_ready and not self.index_exists():
            raise RuntimeError(
                f"Elasticsearch 索引 '{self.collection_name}' 尚未初始化，请先执行入库同步。"
            )
        acl_filters = self.build_acl_filters(
            acl_context,
            doc_types=doc_types,
            subsystems=subsystems,
            chip_models=chip_models,
        )
        # 限制查询侧词元上限（<=128 去重词元）避免超长问句触发 ES 8.x max_clause_count=1024 导致 HTTP 400
        dedup_hw_toks = list(dict.fromkeys(hardware_tokenize(query_text)))[:128]
        hw_tok_str = " ".join(dedup_hw_toks)
        safe_bm25_query = query_text[:1200]
        bm25_size = max(recall_k + (10 if has_exact_reg else 0), top_k)

        bm25_should: list[dict[str, Any]] = [
            {
                "multi_match": {
                    "query": safe_bm25_query,
                    "fields": ["child_text^2.0", "section_title^1.6"],
                    "type": "best_fields",
                }
            }
        ]
        exact_reg_terms = _extract_exact_register_terms(query_text)
        if exact_reg_terms:
            bm25_should.append({"terms": {"registers": exact_reg_terms, "boost": 5.5}})
        if hw_tok_str:
            bm25_should.append(
                {
                    "match": {
                        "hardware_tokens": {
                            "query": hw_tok_str,
                            "boost": 3.2 if has_exact_reg else 2.2,
                        }
                    }
                }
            )
        if has_exact_reg and _is_register_spec_query(query_text):
            bm25_should.append({"term": {"doc_type": {"value": "datasheet_pdf", "boost": 1.6}}})
            bm25_should.append({"term": {"has_table": {"value": True, "boost": 1.3}}})
        bm25_body: dict[str, Any] = {
            "size": bm25_size,
            "_source": {"excludes": ["dense_vector", "hardware_tokens"]},
            "query": {
                "bool": {
                    "filter": acl_filters,
                    "should": bm25_should,
                    "minimum_should_match": 1,
                }
            },
        }

        ndjson_parts: list[str] = [
            json.dumps({"index": self.collection_name}),
            json.dumps(bm25_body, ensure_ascii=False),
        ]
        if query_vector is not None:
            knn_k = max(recall_k, top_k)
            knn_body: dict[str, Any] = {
                "size": knn_k,
                "_source": {"excludes": ["dense_vector", "hardware_tokens"]},
                "knn": {
                    "field": "dense_vector",
                    "query_vector": [float(x) for x in query_vector],
                    "k": knn_k,
                    "num_candidates": max(100, knn_k * 4),
                    "filter": {"bool": {"filter": acl_filters}},
                },
            }
            ndjson_parts.append(json.dumps({"index": self.collection_name}))
            ndjson_parts.append(json.dumps(knn_body, ensure_ascii=False))

        msearch_payload = "\n".join(ndjson_parts) + "\n"
        resp = self._client.post(
            "/_msearch",
            content=msearch_payload.encode("utf-8"),
            headers={"Content-Type": "application/x-ndjson"},
        )
        if resp.status_code != 200:
            raise RuntimeError(f"ES _msearch 检索失败 ({resp.status_code}): {resp.text[:400]}")

        responses = resp.json().get("responses", [])
        if not responses:
            return []

        payload_map: dict[str, dict[str, Any]] = {}
        bm25_ids: list[str] = []
        dense_ids: list[str] = []

        bm25_resp = responses[0]
        if bm25_resp.get("error"):
            raise RuntimeError(f"ES BM25 子查询报错: {bm25_resp['error']}")
        for hit in bm25_resp.get("hits", {}).get("hits", []):
            cid = str(hit.get("_id", ""))
            src = dict(hit.get("_source") or {})
            if cid and chunk_allowed_for_acl(src, acl_context):
                bm25_ids.append(cid)
                payload_map[cid] = src

        if len(responses) > 1:
            knn_resp = responses[1]
            if knn_resp.get("error"):
                logger.warning("ES kNN 子查询降级（仅保留 BM25 路）: %s", knn_resp["error"])
            else:
                for hit in knn_resp.get("hits", {}).get("hits", []):
                    cid = str(hit.get("_id", ""))
                    src = dict(hit.get("_source") or {})
                    if cid and chunk_allowed_for_acl(src, acl_context):
                        dense_ids.append(cid)
                        payload_map.setdefault(cid, src)

        dense_weight = 1.0 if has_exact_reg else 1.45
        bm25_weight = 1.55 if has_exact_reg else 1.0
        fused = rrf_fuse(
            dense_ids, bm25_ids, k=60, dense_weight=dense_weight, bm25_weight=bm25_weight
        )

        out: list[RetrievedDocument] = []
        for cid, score in fused[: max(top_k, recall_k)]:
            doc = payload_map.get(cid)
            if doc is not None:
                out.append(
                    RetrievedDocument(
                        chunk_id=cid,
                        score=float(score),
                        payload=doc,
                        backend=self.backend_name,
                    )
                )
        return out

    def count_documents(self) -> int:
        if not self.index_exists():
            return 0
        resp = self._client.get(f"/{self.collection_name}/_count")
        if resp.status_code != 200:
            return 0
        return int(resp.json().get("count", 0))

    def close(self) -> None:
        if self._owns_client:
            self._client.close()
