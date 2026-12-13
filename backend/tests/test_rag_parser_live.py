import os
import time
from hashlib import sha256
from pathlib import Path

import pytest
from test_rag_canonical import source_plan

FIXTURE_ENV = "RAG_R07_TEST_INPUTS"
PROBE_PROFILE = "r07-isolated-smoke-v1"


@pytest.mark.asyncio
async def test_real_parser_formats_in_no_network_child(tmp_path):
    inputs = os.environ.get(FIXTURE_ENV)
    if not inputs:
        pytest.skip("显式提供 R07 合成文件和本地模型后才运行")
    base = Path(inputs)
    if not Path("/usr/bin/sandbox-exec").is_file():
        pytest.skip("本次 R07 实测隔离配置为 macOS")

    from app.rag.parsing.isolated import run_isolated_parser
    from app.rag.parsing.process import registry_for

    models = base / "models"
    registry = registry_for(PROBE_PROFILE, models)
    cases = (
        (
            "synthetic.docx",
            "application/vnd.openxmlformats-officedocument.wordprocessingml.document",
            "员工制度",
        ),
        (
            "synthetic.pptx",
            "application/vnd.openxmlformats-officedocument.presentationml.presentation",
            "第 2 页内容",
        ),
        (
            "synthetic.xlsx",
            "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
            "350",
        ),
        ("synthetic_scan.pdf", "application/pdf", "Travel limit 350 CNY"),
        ("synthetic_native.pdf", "application/pdf", "Native text policy"),
        ("synthetic_mixed.pdf", "application/pdf", "Travel limit 350 CNY"),
        ("synthetic_rotated.jpg", "image/jpeg", "员工出差住宿报销标准"),
        ("synthetic_scan.png", "image/png", "员工出差住宿报销标准"),
    )
    report = {
        "profile": PROBE_PROFILE,
        "config_sha256": registry.config_sha256,
        "network": "macOS deny network*",
        "cases": [],
    }
    for name, mime, expected in cases:
        payload = (base / name).read_bytes()
        path = tmp_path / "object"
        plan = source_plan(path, payload, mime, registry)
        start = time.monotonic()
        document = await run_isolated_parser(
            path,
            plan,
            python=base / "venv" / "bin" / "python",
            models=models,
            config_version=PROBE_PROFILE,
            wall_seconds=50,
            cpu_seconds=40,
            rss_bytes=4 * 1024**3,
            os_isolator=(
                "/usr/bin/sandbox-exec",
                "-p",
                "(version 1) (allow default) (deny network*)",
            ),
        )
        assert document.status == "parsed", (name, document.warnings)
        element = next(
            item for item in document.elements if expected in item.model_dump_json()
        )
        if mime == "application/pdf":
            assert element.source_spans[0].page == 1
            assert element.source_spans[0].coordinate_system == "pdf_top_left_pt"
            if name == "synthetic_native.pdf":
                assert not document.ocr_observations
            else:
                assert {item.page for item in document.ocr_observations} == {1}
            if name == "synthetic_mixed.pdf":
                assert (
                    sum(item.text == "Native text policy" for item in document.elements)
                    == 1
                )
                assert {reading.text for reading in document.ocr_observations} >= {
                    "Travel limit 350 CNY",
                    "员工出差住宿报销标准",
                }
        if mime in {"image/png", "image/jpeg"}:
            assert element.source_spans[0].frame == 1
            assert element.ocr_confidence >= 0.75
        if name.endswith(".pptx"):
            assert element.source_spans[0].slide == 2
        if name.endswith(".xlsx"):
            assert len(document.element_relations) == 4
            notes = [edge for edge in document.element_relations if edge.kind == "note"]
            assert {edge.evidence[0].ref for edge in notes} == {"A1:B2", "A5:B6"}
            assert [
                item.source_spans[0].cell_range
                for item in document.elements
                if item.type == "table"
            ] == ["A1:B2", "A5:B6"]
        report["cases"].append(
            {
                "fixture": name,
                "format": mime,
                "sha256": sha256(payload).hexdigest(),
                "seconds": round(time.monotonic() - start, 3),
                "elements": len(document.elements),
                "status": document.status,
            }
        )
    print(report)
