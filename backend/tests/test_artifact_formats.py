"""Real file bytes through Workspace and publication. The OSS endpoint is a fixture."""

import asyncio
import hashlib
import tempfile
import zipfile
from io import BytesIO
from types import SimpleNamespace

import pikepdf
import pytest
from PIL import Image
from test_agent_runs_migration import (
    ledger_sessions as ledger_sessions,
    pg16 as pg16,
    run_sessions as run_sessions,
    start_ledger_run,
)
from test_artifact_publication import artifact_sessions as artifact_sessions
from test_artifact_snapshot_resources import DISK_PROFILE

from app.assets.clients.asset_oss_reader import ObjectSnapshot
from app.assets.models.artifact import ARTIFACT_PUBLISH, PUBLISH_ARTIFACT
from app.assets.repositories.artifact_repository import (
    artifact_by_execution,
    artifact_usage,
)
from app.assets.runtime.artifact_tool import artifact_tool
from app.assets.services.artifact_publication import ArtifactPublication
from app.harness.services.run_execution_service import (
    ExecutionRequest,
    RunExecutionService,
)
from app.tools.runtime.agent_tools import ToolExecutor
from app.tools.services.tool_registry import ToolAccess, ToolRegistry
from app.workspace.services.files import WorkspaceFiles

PKG = "http://schemas.openxmlformats.org/package/2006"
REL = "http://schemas.openxmlformats.org/officeDocument/2006/relationships"
DOC = "http://schemas.openxmlformats.org/wordprocessingml/2006/main"
SHEET = "http://schemas.openxmlformats.org/spreadsheetml/2006/main"
SLIDE = "http://schemas.openxmlformats.org/presentationml/2006/main"
TYPE = "application/vnd.openxmlformats-officedocument"


def packaged_office(main, kind, xml, extra=()):
    descriptors = [(main, f"{TYPE}.{kind}.main+xml", xml), *extra]
    manifest = f'<Types xmlns="{PKG}/content-types"><Default Extension="rels" ContentType="application/vnd.openxmlformats-package.relationships+xml"/>'
    manifest += (
        "".join(
            f'<Override PartName="/{path}" ContentType="{mime}"/>'
            for path, mime, _ in descriptors
            if mime
        )
        + "</Types>"
    )
    source = BytesIO()
    with zipfile.ZipFile(source, "w", zipfile.ZIP_DEFLATED) as archive:
        archive.writestr("[Content_Types].xml", manifest)
        archive.writestr(
            "_rels/.rels",
            f'<Relationships xmlns="{PKG}/relationships"><Relationship Id="rId1" Type="{REL}/officeDocument" Target="{main}"/></Relationships>',
        )
        for path, _, body in descriptors:
            archive.writestr(path, body)
    return source.getvalue()


def sample_files():
    fixtures = {
        "report.docx": packaged_office(
            "word/document.xml",
            "wordprocessingml.document",
            f'<w:document xmlns:w="{DOC}"><w:body><w:p><w:r><w:t>AXIS fixture</w:t></w:r></w:p></w:body></w:document>',
        ),
        "report.xlsx": packaged_office(
            "xl/workbook.xml",
            "spreadsheetml.sheet",
            f'<workbook xmlns="{SHEET}" xmlns:r="{REL}"><sheets><sheet name="Summary" sheetId="1" r:id="rId1"/></sheets></workbook>',
            [
                (
                    "xl/_rels/workbook.xml.rels",
                    None,
                    f'<Relationships xmlns="{PKG}/relationships"><Relationship Id="rId1" Type="{REL}/worksheet" Target="worksheets/sheet1.xml"/></Relationships>',
                ),
                (
                    "xl/worksheets/sheet1.xml",
                    f"{TYPE}.spreadsheetml.worksheet+xml",
                    f'<worksheet xmlns="{SHEET}"><sheetData><row r="1"><c r="A1"><v>42</v></c></row></sheetData></worksheet>',
                ),
            ],
        ),
        "report.pptx": packaged_office(
            "ppt/presentation.xml",
            "presentationml.presentation",
            f'<p:presentation xmlns:p="{SLIDE}" xmlns:r="{REL}"><p:sldIdLst><p:sldId id="256" r:id="rId1"/></p:sldIdLst><p:sldSz cx="9144000" cy="6858000"/><p:notesSz cx="6858000" cy="9144000"/></p:presentation>',
            [
                (
                    "ppt/_rels/presentation.xml.rels",
                    None,
                    f'<Relationships xmlns="{PKG}/relationships"><Relationship Id="rId1" Type="{REL}/slide" Target="slides/slide1.xml"/></Relationships>',
                ),
                (
                    "ppt/slides/slide1.xml",
                    f"{TYPE}.presentationml.slide+xml",
                    f'<p:sld xmlns:p="{SLIDE}"><p:cSld name="AXIS fixture"><p:spTree><p:nvGrpSpPr><p:cNvPr id="1" name=""/><p:cNvGrpSpPr/><p:nvPr/></p:nvGrpSpPr><p:grpSpPr/></p:spTree></p:cSld></p:sld>',
                ),
            ],
        ),
        "report.html": b"<!doctype html><html><title>AXIS</title><body><p>42</p></body></html>\n",
        "report.txt": b"AXIS fixture: 42\n",
        "report.md": b"# AXIS\n\nResult: 42\n",
        "report.json": b'{"result":42}\n',
    }
    output = BytesIO()
    with pikepdf.Pdf.new() as doc:
        doc.add_blank_page(page_size=(320, 240))
        doc.save(output)
    fixtures["report.pdf"] = output.getvalue()
    for kind, suffix in (("PNG", "png"), ("JPEG", "jpeg")):
        output = BytesIO()
        Image.new("RGB", (8, 8), "purple").save(output, format=kind)
        fixtures[f"report.{suffix}"] = output.getvalue()
    return fixtures


@pytest.mark.asyncio
async def test_representative_file_types_use_same_publication_path(artifact_sessions):
    sessions, refs = artifact_sessions
    engine = sessions.kw["bind"]
    scope, run = await start_ledger_run(sessions, refs)
    samples = sample_files()
    objects = {}

    class ObjectStore:
        bucket = "fixture"

        async def verify_artifact(self, key, size, mime, sha256, *, source):
            if source is not None:
                assert key not in objects
                objects[key] = source.read()
            if key in objects:
                assert (
                    len(objects[key]) == size
                    and hashlib.sha256(objects[key]).digest() == sha256
                )
                return ObjectSnapshot('"fixture"', size, mime, None)
            return None

    with tempfile.TemporaryDirectory(prefix="axis-formats-fixture-") as directory:
        from pathlib import Path

        root = Path(directory)
        files = WorkspaceFiles(root)
        files.initialize(scope.user_id, run.id)
        outputs = root / str(scope.user_id) / str(run.id) / "outputs"
        outputs.mkdir()
        for name, data in samples.items():
            (outputs / name).write_bytes(data)

        async def export(scope, run_id, generation, path, open_output):
            def copy():
                writer = None
                size = 0

                class Sink:
                    def write(self, chunk):
                        writer.write(chunk)

                def reserve(announced):
                    nonlocal writer, size
                    size, writer = announced, open_output(announced)

                files.export_output(
                    scope.user_id, run_id, path, Sink(), announce_size=reserve
                )
                writer.flush()
                return size

            return await asyncio.to_thread(copy)

        publication = ArtifactPublication(
            sessions,
            engine,
            SimpleNamespace(export_output=export),
            ObjectStore(),
            platform_bytes=1024**2,
            host_disk_reserve_bytes=DISK_PROFILE.host_disk_reserve_bytes,
        )
        ledger = RunExecutionService(sessions)
        tools = ToolExecutor(ToolRegistry([artifact_tool(publication)]), sessions)
        access = ToolAccess(scope, frozenset({ARTIFACT_PUBLISH}), "")
        try:
            for name, data in samples.items():
                request = ExecutionRequest(
                    scope,
                    run.id,
                    run.generation,
                    "tool",
                    "formats-fixture",
                    PUBLISH_ARTIFACT,
                    name,
                )
                result = await tools.run_harness(
                    ledger,
                    access,
                    run_id=run.id,
                    generation=run.generation,
                    message_id=request.message_id,
                    call_id=name,
                    name=request.operation,
                    arguments={"path": f"outputs/{name}", "title": "AXIS 格式验收"},
                )
                sha = hashlib.sha256(data).hexdigest()
                assert result["sha256"] == sha and result["size_bytes"] == len(data)
                assert result["format_checked"] is (
                    not name.endswith((".html", ".json"))
                )
                async with sessions() as db:
                    artifact, asset = await artifact_by_execution(
                        db, request.identity()
                    )
                    assert (
                        artifact.published_at
                        and asset.status == "ready"
                        and str(asset.id) == result["artifact_id"]
                    )
                    assert (
                        bytes(asset.verified_sha256).hex() == sha
                        and objects[asset.object_key] == data
                    )
                print(
                    f"fixture_format={name} bytes={len(data)} sha256={sha} format_checked={result['format_checked']}"
                )
            async with sessions() as db:
                assert (
                    (await artifact_usage(db, run.id, scope.user_id))[0]
                    == len(samples)
                    == 10
                )
            assert len(objects) == 10
        finally:
            await engine.dispose()
