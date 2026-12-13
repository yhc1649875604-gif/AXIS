import re
from collections import defaultdict

from app.rag.parsing.canonical import Evidence, Relation

_MARKER = re.compile(r"(?P<type>[图表])\s*(?P<number>[0-9]+(?:[.－-][0-9]+)*)")
_DIRECT = re.compile(
    r"^\s*(?:根据|参见|详见|见)?\s*[图表]\s*[0-9]+(?:[.－-][0-9]+)*(?:\s*[：:]|\s*中)"
)
_CRITICAL = re.compile(r"单位|[金数]额|适用|必须|条件|元\s*/|美元|百分比|上限")
_UNIT = re.compile(r"(?:^|[，。；： ])(?:单位|金额以)")
_LAYOUT = re.compile(r"以下为|如下表|下表|上表|如图|下图|单位|适用|金额以")
_CONTINUED = re.compile(r"[（(]\s*续\s*[）)]")


def _label(token):
    match = _MARKER.match(token.strip())
    if match is None:
        return None
    return match["type"], match["number"].replace("－", "-")


def resolve_relations(elements, native_relations=()):
    """在当前工件内重新核对端点与编号。全篇重复时保留不确定性。"""
    by_id = {item.element_id: item for item in elements}
    relation_index = {
        (edge.from_element_id, edge.to_element_id, edge.kind): edge
        for edge in native_relations
    }
    labels = defaultdict(set)
    label_origins = {}
    for relation in native_relations:
        if relation.kind != "caption" or relation.status != "confirmed":
            continue
        source, target = by_id[relation.from_element_id], by_id[relation.to_element_id]
        marker = _label(target.text or "")
        if marker and (
            (marker[0] == "表" and source.type == "table")
            or (marker[0] == "图" and source.type == "image")
        ):
            labels[marker].add(source.element_id)
            label_origins[marker, source.element_id] = target
    for element in elements:
        if element.type == "table" and element.table.title:
            marker = _label(element.table.title)
            if marker and marker[0] == "表":
                labels[marker].add(element.element_id)
                label_origins.setdefault((marker, element.element_id), element)

    warnings = set()
    critical = False
    for marker, owners in labels.items():
        if marker[0] != "表":
            continue
        parts = [(by_id[key], label_origins[marker, key]) for key in owners]
        originals = [
            (item, origin) for item, origin in parts if not _is_continued(item, origin)
        ]
        for item, origin in parts:
            if not _is_continued(item, origin):
                continue
            if len(parts) != 2 or len(originals) != 1:
                warnings.add("continuation_identity_ambiguous")
                critical = True
                continue
            original, original_label = originals[0]
            item_pages = {span.page for span in item.source_spans}
            original_pages = {span.page for span in original.source_spans}
            verified = (
                None not in item_pages | original_pages
                and min(item_pages) == max(original_pages) + 1
                and item.table.headers
                and item.table.headers == original.table.headers
                and item.table.column_count == original.table.column_count
                and item.order > original.order
            )
            if not verified:
                warnings.add("continuation_layout_or_columns_unverified")
                critical = True
            spans = tuple(
                dict.fromkeys(
                    (
                        *item.source_spans,
                        *origin.source_spans,
                        *original.source_spans,
                        *original_label.source_spans,
                    )
                )
            )
            relation_index[item.element_id, original.element_id, "continues"] = (
                Relation(
                    from_element_id=item.element_id,
                    to_element_id=original.element_id,
                    kind="continues",
                    status="confirmed" if verified else "unconfirmed",
                    evidence=(
                        Evidence(
                            kind="explicit_source",
                            ref=origin.text if origin is not item else item.table.title,
                            source_spans=spans,
                        ),
                    ),
                )
            )
    for index, target in enumerate(elements):
        text = target.text or ""
        if target.type not in {"paragraph", "caption", "quote"} or not text:
            continue
        explicit = _DIRECT.match(text)
        if explicit:
            match = _MARKER.search(explicit[0])
            marker = _label(match[0])
            owners = labels[marker]
            if not owners:
                warnings.add("explicit_structure_target_unverified")
                critical |= bool(_CRITICAL.search(text))
            for source_id in sorted(owners):
                source, origin = by_id[source_id], label_origins[marker, source_id]
                if target.element_id in {source_id, origin.element_id}:
                    continue
                status = "confirmed" if len(owners) == 1 else "unconfirmed"
                if status == "unconfirmed":
                    warnings.add("explicit_structure_label_ambiguous")
                    critical |= bool(_CRITICAL.search(text))
                spans = tuple(
                    dict.fromkeys(
                        (
                            *source.source_spans,
                            *origin.source_spans,
                            *target.source_spans,
                        )
                    )
                )
                key = (source_id, target.element_id, "explanation")
                relation_index[key] = Relation(
                    from_element_id=source_id,
                    to_element_id=target.element_id,
                    kind="explanation",
                    status=status,
                    evidence=(
                        Evidence(
                            kind="explicit_source", ref=match[0], source_spans=spans
                        ),
                    ),
                )
        elif _LAYOUT.search(text):
            possible = [
                source
                for source in elements[max(0, index - 1) : index + 2]
                if source.type in {"table", "image"}
                and source.section_path == target.section_path
                and any(
                    (a.page, a.slide, a.sheet) == (b.page, b.slide, b.sheet)
                    for a in source.source_spans
                    for b in target.source_spans
                )
            ]
            for source in possible:
                warnings.add("layout_relation_unverified")
                critical |= bool(_CRITICAL.search(text))
                kind = "unit" if _UNIT.search(text) else "explanation"
                key = (source.element_id, target.element_id, kind)
                relation_index.setdefault(
                    key,
                    Relation(
                        from_element_id=source.element_id,
                        to_element_id=target.element_id,
                        kind=kind,
                        status="candidate" if len(possible) == 1 else "unconfirmed",
                        evidence=(
                            Evidence(
                                kind="layout_hint",
                                source_spans=(
                                    *source.source_spans,
                                    *target.source_spans,
                                ),
                            ),
                        ),
                    ),
                )
    unit_groups = defaultdict(list)
    for key, relation in relation_index.items():
        if relation.kind == "unit" and relation.status != "confirmed":
            unit_groups[key[0]].append(key)
    for keys in unit_groups.values():
        if len(keys) > 1 and len({by_id[key[1]].text for key in keys}) > 1:
            warnings.add("relation_conflict")
            critical = True
            for key in keys:
                relation_index[key] = relation_index[key].model_copy(
                    update={"status": "unconfirmed"}
                )
    return (
        tuple(relation_index[key] for key in sorted(relation_index)),
        tuple(sorted(warnings)),
        critical,
    )


def _is_continued(item, origin):
    return (
        _CONTINUED.search(origin.text if origin is not item else item.table.title or "")
        is not None
    )
