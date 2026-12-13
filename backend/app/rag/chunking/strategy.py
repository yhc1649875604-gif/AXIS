import ast
import re
from collections import defaultdict
from dataclasses import dataclass, replace
from itertools import accumulate

from pydantic import Field, model_validator

from app.rag.chunking.contract import (
    ChunkRecord,
    SourceGroups,
)
from app.rag.runtime.identity import RagDataError, canonical_json, digest, tokenizer_identity
from app.rag.parsing.canonical import Contract, TextRange
from app.rag.runtime.source_ranges import _cell_rectangle
from app.rag.runtime.text import (
    ARCH_MAX_TOKENS,
    PAIR_TEMPLATE,
    QUERY_MAX_TOKENS,
    TEXT_TEMPLATE,
    RerankBudget,
    count_tokens,
    make_embedding_text,
)

_SENTENCE_BOUNDARY = re.compile(r"(?<=[。！？!?；;])\s*|(?<=\.)\s+(?=[A-Z])")
_ANAPHORA = re.compile(
    r"^\s*(?:上述|前述|如上|该项|该方案|该文件|其适用|否则|其中|同上)"
)
_MEASURE = re.compile(
    r"金额|币种|价格|费用|成本|售价|税额|报销|单价|重量|长度|数量|限额"
)
_UNIT = re.compile(
    r"单位|人民币|美元|公斤|千克|毫?米|百分比|[（(]元|元\s*/|%|CNY|USD|[0-9]\s*元", re.I
)
_ID_ONLY = re.compile(r"^\s*[表图]\s*[0-9.-]+(?:\s*[（(]续[）)])?\s*$")
_GENERIC = frozenset(
    {
        "名称",
        "职级",
        "金额",
        "数值",
        "单位",
        "编号",
        "项目",
        "值",
        "备注",
        "级别",
        "日期",
    }
)


class ChunkConfig(Contract):
    strategy_version: str = "canonical-structure-v1"
    ordinary_target: int = Field(default=350, ge=300, le=400)
    ordinary_limit: int = Field(default=450, ge=1, le=450)
    parent_target_min: int = Field(default=800, ge=1)
    parent_limit: int = Field(default=1200, ge=1)
    overlap_tokens: int = Field(default=0, ge=0)
    structural_limit: int = Field(ge=1, le=ARCH_MAX_TOKENS)
    embedding_limit: int = Field(ge=1, le=ARCH_MAX_TOKENS)
    pair_limit: int = Field(gt=0, le=ARCH_MAX_TOKENS)
    query_reserved: int = Field(default=QUERY_MAX_TOKENS, ge=1, le=QUERY_MAX_TOKENS)
    varchar_bytes: int = Field(default=65535, ge=1, le=65535)
    spans_bytes: int = Field(default=61440, ge=1, le=61440)
    shard_count_limit: int = Field(gt=0)
    shard_token_limit: int = Field(gt=0)

    @model_validator(mode="after")
    def check_bounds(self):
        if (
            self.ordinary_target > self.ordinary_limit
            or self.parent_target_min > self.parent_limit
            or self.structural_limit > self.embedding_limit
            or self.ordinary_limit > self.embedding_limit
            or self.overlap_tokens not in {0, 30, 60}
            or self.pair_limit <= self.query_reserved + RerankBudget.special_tokens
        ):
            raise ValueError("分块、精排和分片配置不一致")
        return self


@dataclass(frozen=True)
class Piece:
    text: str
    spans: tuple
    headings: tuple[str, ...]
    kind: str
    source_object_id: str | None = None
    context: str | None = None
    context_spans: tuple = ()
    chunk_id: str | None = None


class ReviewRequired(ValueError):
    pass


def _assemble(pieces):
    first = pieces[0]
    return replace(
        first,
        text="\n\n".join(item.text for item in pieces),
        spans=tuple(dict.fromkeys(span for item in pieces for span in item.spans)),
    )


def _mapped_span(element, start, end):
    output = []
    for span in element.source_spans:
        if span.text_range is None:
            output.append(span)
            continue
        left, right = max(start, span.text_range.start), min(end, span.text_range.end)
        if left < right:
            output.append(
                span.model_copy(update={"text_range": TextRange(start=left, end=right)})
            )
    if not output:
        raise RagDataError("子段落与 Canonical 的原文位置无法对账")
    return tuple(output)


def _projection(value):
    if value is None:
        return ""
    if isinstance(value, bool):
        return "true" if value else "false"
    return (
        str(value)
        .replace("\\", "\\\\")
        .replace("|", "\\|")
        .replace("\r", "\\r")
        .replace("\n", "\\n")
    )


def _table_text(headings, rows):
    matrix = [headings, ["---"] * len(headings), *rows]
    return "\n".join(
        "| " + " | ".join(_projection(item) for item in row) + " |" for row in matrix
    )


def _table_row_spans(element, first, stop):
    if first == 0 and stop == len(element.table.rows):
        return element.source_spans
    output = []
    for span in element.source_spans:
        if (
            span.sheet is None
            or span.cell_range is None
            or span.native_ref == "xlsx:verified_merged_header"
        ):
            output.append(span)
            continue
        _, top, _, bottom = _cell_rectangle(span.cell_range)
        if bottom - top + 1 != element.table.row_count:
            raise ReviewRequired("table_xlsx_row_mapping_unverified")
        start, end = span.cell_range.replace("$", "").split(":")
        left = re.match(r"[A-Z]+", start)[0]
        right = re.match(r"[A-Z]+", end)[0]
        # 表头与正文行分别定位，避免把不在当前行组的记录标入来源。
        output.extend(
            [
                span.model_copy(update={"cell_range": f"{left}{top}:{right}{top}"}),
                span.model_copy(
                    update={
                        "cell_range": f"{left}{top + first + 1}:{right}{top + stop}"
                    }
                ),
            ]
        )
    return tuple(output)


def _pdf_form(element):
    # 表内原生键值表单无需虚构列标题。记录身份、每个字段和页码均来自原件。
    table = element.table
    if (
        table.headers
        or table.column_count != 2
        or len(table.rows) < 3
        or {span.coordinate_system for span in element.source_spans}
        != {"pdf_top_left_pt"}
        or len({span.page for span in element.source_spans}) != 1
        or table.rows[0][0] not in {"记录编号", "表单编号"}
    ):
        return None
    keys = [row[0] for row in table.rows]
    if len(set(keys)) != len(keys) or any(
        not isinstance(key, str)
        or not re.fullmatch(r"[\u3400-\u9fffA-Za-z]{2,24}", key)
        or not isinstance(value, str)
        or not value.strip()
        for key, value in table.rows
    ):
        return None
    return "\n".join(f"{key}：{_projection(value)}" for key, value in table.rows)


def _matching_support(element, by_id, links):
    valid = {
        relation.to_element_id
        for relation in links.get(element.element_id, ())
        if relation.kind
        in {
            "heading",
            "caption",
            "explanation",
            "unit",
            "note",
            "condition",
            "variable_definition",
            "header",
        }
        and relation.status == "confirmed"
    }
    return sorted(
        (by_id[key] for key in valid if by_id[key].text and by_id[key].text.strip()),
        key=lambda item: item.order,
    )


def _add_support(piece, targets):
    return replace(
        piece,
        context="\n".join(item.text for item in targets),
        context_spans=tuple(
            dict.fromkeys(span for target in targets for span in target.source_spans)
        ),
    )


def _independent_function(node):
    if not isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
        return False
    body = tuple(ast.walk(node))
    if any(
        isinstance(child, (ast.Global, ast.Nonlocal, ast.Import, ast.ImportFrom))
        for child in body
    ):
        return False
    if node.decorator_list or node.args.defaults or any(node.args.kw_defaults):
        return False
    bound = {item.arg for item in body if isinstance(item, ast.arg)} | {
        item.id
        for item in body
        if isinstance(item, ast.Name) and isinstance(item.ctx, ast.Store)
    }
    return all(
        item.id in bound
        for item in body
        if isinstance(item, ast.Name) and isinstance(item.ctx, ast.Load)
    )


class Chunker:
    def __init__(self, policy, embedding_tokenizer, reranker_tokenizer):
        self.policy = policy
        self.embedding = embedding_tokenizer
        self.reranker = reranker_tokenizer
        self.rerank_budget = RerankBudget(policy.pair_limit, policy.query_reserved)
        self.embedding_tokenizer_sha256 = digest(
            tokenizer_identity(embedding_tokenizer)
        )
        self.reranker_tokenizer_sha256 = digest(tokenizer_identity(reranker_tokenizer))
        self.pair_config_sha256 = digest(
            [
                PAIR_TEMPLATE,
                self.reranker_tokenizer_sha256,
                policy.pair_limit,
                policy.query_reserved,
                self.rerank_budget.special_tokens,
            ]
        )
        self.strategy_config_hash = digest(
            [
                policy.model_dump(mode="json"),
                TEXT_TEMPLATE,
                self.embedding_tokenizer_sha256,
                self.reranker_tokenizer_sha256,
                self.pair_config_sha256,
            ]
        )

    def _footprint(self, piece, parent=None):
        groups = SourceGroups(
            chunk=piece.spans,
            context=piece.context_spans,
            parent=parent.spans if parent else (),
        )
        if (
            any(
                value and len(value.encode("utf-8")) > self.policy.varchar_bytes
                for value in (
                    piece.text,
                    piece.context,
                    parent.text if parent else None,
                )
            )
            or len(canonical_json(groups.model_dump(mode="json")))
            > self.policy.spans_bytes
        ):
            raise ReviewRequired("chunk_utf8_capacity")
        text = make_embedding_text(piece.text, piece.context)
        tokens = count_tokens(self.embedding, text)
        reranker_tokens = self.rerank_budget.text_token_count(self.reranker, text)
        maximum = (
            self.policy.ordinary_limit
            if piece.kind in {"text", "list", "quote"}
            else self.policy.structural_limit
        )
        if tokens > maximum:
            raise ReviewRequired("embedding_input_exceeds_budget")
        if reranker_tokens > self.rerank_budget.text_limit:
            raise ReviewRequired("reranker_pair_exceeds_budget")
        if tokens > self.policy.shard_token_limit:
            raise ReviewRequired("logical_shard_token_budget")
        return text, tokens, reranker_tokens, groups

    def _ordinary(self, element, targets):
        text = element.text
        kind = element.type if element.type in {"list", "quote"} else "text"
        piece = Piece(text, element.source_spans, element.section_path, kind)
        if _ANAPHORA.search(text):
            if not targets:
                raise ReviewRequired("text_antecedent_unverified")
            piece = _add_support(piece, targets[:1])
        try:
            self._footprint(piece)
            return [piece]
        except ReviewRequired:
            if kind != "text":
                raise
        boundaries = [
            0,
            *(m.end() for m in _SENTENCE_BOUNDARY.finditer(text)),
            len(text),
        ]
        parts = []
        for start, end in zip(boundaries, boundaries[1:]):
            if not text[start:end].strip():
                continue
            if _ANAPHORA.search(text[start:end]) and not piece.context:
                raise ReviewRequired("subsentence_antecedent_unverified")
            part = replace(
                piece, text=text[start:end], spans=_mapped_span(element, start, end)
            )
            self._footprint(part)
            parts.append(part)
        return parts

    def _table(self, element, targets, condition_ids=frozenset()):
        table = element.table
        if any(
            cell.cache_missing or cell.row_span > 1 or cell.column_span > 1
            for cell in table.cells
        ):
            raise ReviewRequired("table_protected_merge_or_formula")
        form = _pdf_form(element)
        if form is not None:
            piece = Piece(
                form,
                element.source_spans,
                element.section_path,
                "table",
                element.element_id,
            )
            # 键值表单不拆记录，不跨页补身份。超出长度仍按保护结构阻断。
            self._footprint(piece)
            return [piece]
        headings = table.headers
        if (
            not headings
            or any(not label.strip() for label in headings)
            or len(set(headings)) < len(headings)
            or not table.rows
        ):
            raise ReviewRequired("table_header_or_records_unverified")
        local = " ".join(filter(None, (table.title, *headings)))
        needs_topic = (not table.title or _ID_ONLY.fullmatch(table.title)) and not any(
            label not in _GENERIC for label in headings
        )
        needs_unit = bool(_MEASURE.search(local)) and not _UNIT.search(local)
        # 结构齐全的表也可能受明确适用条件约束。只消费已确认的条件边，不用相邻正文猜测。
        table_text = _table_text(headings, table.rows)
        context = [
            item
            for item in targets
            if item.element_id in condition_ids
            and item.text not in table_text
            and item.text != table.title
        ]
        if needs_topic or needs_unit:
            contextual = [
                item for item in targets if item.type != "heading" or item.text.strip()
            ]
            if needs_unit:
                contextual = [item for item in contextual if _UNIT.search(item.text)]
            if not contextual:
                raise ReviewRequired("table_topic_or_unit_unverified")
            # 多条不同单位或范围无法证实等价时保持整批待复核。
            unit_texts = {item.text for item in contextual if _UNIT.search(item.text)}
            if needs_unit and len(unit_texts) != 1:
                raise ReviewRequired("table_context_conflicts")
            context = list(
                dict.fromkeys([item.element_id for item in (*context, *contextual[:1])])
            )
            context = [item for item in targets if item.element_id in context]
        piece = Piece(
            "", element.source_spans, element.section_path, "table", element.element_id
        )
        if context:
            piece = _add_support(piece, context)
        if table.title:
            prefix = table.title + "\n"
        else:
            prefix = ""
        output, rows = [], []
        first = 0
        for index, row in enumerate(table.rows):
            proposal = replace(piece, text=prefix + _table_text(headings, [*rows, row]))
            try:
                self._footprint(proposal)
            except ReviewRequired:
                if not rows:
                    raise
                output.append(
                    replace(
                        piece,
                        text=prefix + _table_text(headings, rows),
                        spans=_table_row_spans(element, first, index),
                    )
                )
                rows = [row]
                first = index
                self._footprint(
                    replace(piece, text=prefix + _table_text(headings, rows))
                )
            else:
                rows.append(row)
        if rows:
            output.append(
                replace(
                    piece,
                    text=prefix + _table_text(headings, rows),
                    spans=_table_row_spans(element, first, len(table.rows)),
                )
            )
        for view in output:
            self._footprint(view)
        return output

    def _protected(self, element, targets):
        kind = element.type
        if kind == "image":
            text = element.ocr_text or element.description
            if not element.image_ref or not text:
                raise ReviewRequired("image_evidence_unverified")
        elif kind in {"formula", "clause", "step"}:
            text = element.text
            if not targets:
                raise ReviewRequired(f"{kind}_required_context_unverified")
        else:
            text = element.text
        piece = Piece(
            text, element.source_spans, element.section_path, kind, element.element_id
        )
        if targets and (
            kind in {"formula", "clause", "step"}
            or kind == "image"
            and count_tokens(self.embedding, text) < 12
        ):
            piece = _add_support(piece, targets[:1])
        try:
            self._footprint(piece)
            return [piece]
        except ReviewRequired:
            if kind != "code":
                raise
        try:
            tree = ast.parse(text)
        except SyntaxError:
            raise ReviewRequired("oversize_unsupported_code_structure") from None
        if len(tree.body) < 2 or not all(
            _independent_function(node) for node in tree.body
        ):
            raise ReviewRequired("code_dependencies_unverified")
        # AST 行号映射回原内容。整段代码按原顺序分配，包含注释、空行与缩进。
        offsets = [0, *accumulate(len(line) for line in text.splitlines(keepends=True))]
        boundaries = [
            0,
            *(offsets[node.lineno - 1] for node in tree.body[1:]),
            len(text),
        ]
        views = []
        for start, end in zip(boundaries, boundaries[1:]):
            view = replace(
                piece, text=text[start:end], spans=_mapped_span(element, start, end)
            )
            self._footprint(view)
            views.append(view)
        return views

    def _piece_groups(self, canonical, links):
        by_id = {element.element_id: element for element in canonical.elements}
        diagnostics = set(canonical.warnings)
        groups, run = [], []
        support_only = {
            relation.to_element_id
            for edges in links.values()
            for relation in edges
            if relation.status == "confirmed"
            and relation.kind in {"header", "caption", "unit", "note"}
        }
        active_section = None
        for element in canonical.elements:
            key = element.element_id
            location = tuple(
                dict.fromkeys(span.slide for span in element.source_spans if span.slide)
            )
            section = element.section_path, location
            normal = (
                element.type in {"paragraph", "list", "quote"}
                and key not in support_only
            )
            if run and (section != active_section or not normal):
                groups.append(run)
                run = []
            if element.type == "heading":
                continue
            if key in support_only or element.type == "caption":
                if key not in support_only:
                    diagnostics.add("caption_origin_unverified")
                continue
            targets = _matching_support(element, by_id, links)
            try:
                if normal:
                    if not element.text:
                        raise ReviewRequired("empty_text_evidence")
                    parts = self._ordinary(element, targets)
                elif element.type == "table":
                    condition_ids = {
                        edge.to_element_id
                        for edge in links.get(key, ())
                        if edge.kind == "condition" and edge.status == "confirmed"
                    }
                    parts = self._table(element, targets, condition_ids)
                else:
                    parts = self._protected(element, targets)
            except ReviewRequired as exc:
                diagnostics.add(str(exc))
                if run:
                    groups.append(run)
                    run = []
                continue
            if normal:
                active_section = section
                run.extend(parts)
            else:
                groups.extend([part] for part in parts)
        if run:
            groups.append(run)
        return groups, diagnostics

    def _pack_text(self, run):
        if len(run) < 2:
            return run
        result, active = [], []
        for piece in run:
            if active and (
                active[0].kind != piece.kind or piece.context or active[0].context
            ):
                result.append(_assemble(active))
                active = []
            combined = _assemble([*active, piece]) if active else piece
            if active:
                try:
                    _, tokens, _, _ = self._footprint(combined)
                except ReviewRequired:
                    tokens = self.policy.ordinary_limit + 1
                if tokens > self.policy.ordinary_target:
                    result.append(_assemble(active))
                    overlap = active[-1]
                    active = []
                    if (
                        self.policy.overlap_tokens
                        and count_tokens(self.embedding, overlap.text)
                        <= self.policy.overlap_tokens
                    ):
                        try:
                            self._footprint(_assemble([overlap, piece]))
                        except ReviewRequired:
                            pass
                        else:
                            active = [overlap]
            active.append(piece)
        if active:
            result.append(_assemble(active))
        return result

    def _parent_groups(self, units):
        active = []
        for piece in units:
            proposed = _assemble([*active, piece])
            if (
                active
                and count_tokens(self.embedding, proposed.text)
                > self.policy.parent_limit
            ):
                yield active
                active = []
            active.append(piece)
        if active:
            yield active

    def _with_parent(self, units):
        if len(units) < 2 or any(
            piece.context or piece.kind != "text" for piece in units
        ):
            return None
        if (
            not units[0].headings
            and len({span.element_id for piece in units for span in piece.spans}) != 1
        ):
            return None
        parent = _assemble(units)
        token_count = count_tokens(self.embedding, parent.text)
        if not self.policy.parent_target_min <= token_count <= self.policy.parent_limit:
            return None
        try:
            for piece in units:
                self._footprint(piece, parent)
        except ReviewRequired:
            return None
        return parent

    def _record(
        self,
        piece,
        plan,
        canonical_hash,
        sequence,
        *,
        role,
        parent=None,
    ):
        bge_length, groups = (
            None,
            SourceGroups(chunk=piece.spans),
        )
        if role == "retrieval":
            _, bge_length, _, groups = self._footprint(piece, parent)
        source = groups.model_dump(mode="json")
        content_hash = digest(
            [
                piece.kind,
                piece.text,
                piece.context,
                piece.source_object_id,
                source["chunk"],
                source["context"],
            ]
        )
        chunk_id = digest(
            [
                str(plan.document_version_id),
                canonical_hash,
                self.policy.strategy_version,
                self.strategy_config_hash,
                role,
                source["chunk"],
                sequence,
                content_hash,
            ]
        )
        record = ChunkRecord(
            chunk_id=chunk_id,
            knowledge_base_id=plan.knowledge_base_id,
            document_id=plan.document_id,
            document_version_id=plan.document_version_id,
            chunk_role=role,
            chunk_type=piece.kind,
            parent_chunk_id=parent.chunk_id if parent else None,
            source_object_id=piece.source_object_id,
            source_element_ids=tuple(
                dict.fromkeys(span.element_id for span in piece.spans)
            ),
            heading_path=piece.headings,
            source_spans=groups,
            sequence=sequence,
            chunk_content=piece.text,
            context_text=piece.context,
            parent_content=parent.text if parent else None,
            token_count=bge_length,
            strategy_version=self.policy.strategy_version,
            strategy_config_hash=self.strategy_config_hash,
            parser_artifact_hash=canonical_hash,
            content_hash=content_hash,
        )
        return record

    def build_chunks(self, scope, canonical):
        # 同一解析内容和分块规则生成相同的块身份，工件位置不参与。
        canonical_hash = digest(canonical.model_dump(mode="json"))
        chunks, diagnostics = self._build_chunks(scope, canonical, canonical_hash)
        if diagnostics:
            raise ReviewRequired(",".join(sorted(diagnostics)))
        return tuple(row for row in chunks if row.chunk_role == "retrieval")

    def _build_chunks(self, plan, canonical, canonical_hash):
        links = defaultdict(list)
        for edge in canonical.element_relations:
            links[edge.from_element_id].append(edge)
        groups, diagnostics = self._piece_groups(canonical, links)
        chunks = []

        for group in groups:
            for partition in self._parent_groups(self._pack_text(group)):
                parent = self._with_parent(partition)
                if parent is not None:
                    parent_record = self._record(
                        parent,
                        plan,
                        canonical_hash,
                        len(chunks) + 1,
                        role="context",
                    )
                    chunks.append(parent_record)
                    parent = replace(parent, chunk_id=parent_record.chunk_id)
                for piece in partition:
                    row = self._record(
                        piece,
                        plan,
                        canonical_hash,
                        len(chunks) + 1,
                        role="retrieval",
                        parent=parent,
                    )
                    chunks.append(row)
        if not any(row.chunk_role == "retrieval" for row in chunks):
            diagnostics.add("no_retrievable_chunks")
        return chunks, diagnostics

    def batches(self, rows):
        active, max_tokens = [], 0
        for item in rows:
            tokens = item.token_count
            if active and (
                len(active) >= self.policy.shard_count_limit
                or (len(active) + 1) * max(max_tokens, tokens)
                > self.policy.shard_token_limit
            ):
                yield tuple(active)
                active, max_tokens = [], 0
            active.append(item)
            max_tokens = max(max_tokens, tokens)
        if active:
            yield tuple(active)
