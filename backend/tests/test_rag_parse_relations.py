from app.rag.parsing.canonical import Element, Evidence, Relation, SourceSpan, Table
from app.rag.parsing.relations import resolve_relations


def element(key, order, *, text=None, title=None, page=6, image=False):
    table = None
    if text is None and not image:
        table = Table(
            title=title,
            rows=(("P1", "350"),),
            headers=("职级", "金额"),
            row_count=2,
            column_count=2,
        )
    return Element(
        element_id=key,
        order=order,
        text=text,
        table=table,
        type="image" if image else "table" if table else "paragraph",
        source_spans=(SourceSpan(element_id=key, precision="element", page=page),),
    )


def test_explicit_unique_table_ignores_unrelated_neighbors():
    unrelated = element("traffic", 1, text="交通费用按票据报销。")
    explicit = element("intro", 2, text="表 7：员工出差住宿报销标准，单位元/晚。")
    table = element("table", 3, title="表 7")
    links, warnings, blocked = resolve_relations((unrelated, explicit, table))
    (confirmed,) = links
    assert (confirmed.from_element_id, confirmed.to_element_id, confirmed.status) == (
        "table",
        "intro",
        "confirmed",
    )
    assert confirmed.evidence[0].ref == "表 7"
    assert not warnings and not blocked
    links, warnings, blocked = resolve_relations(
        (unrelated, explicit, table, element("duplicate", 4, title="表 7"))
    )
    assert all(link.status == "unconfirmed" for link in links)
    assert blocked and "explicit_structure_label_ambiguous" in warnings


def test_continuation_needs_explicit_title_and_original_headers():
    first = element("previous", 1, title="表 3", page=12)
    current = element("continuation", 2, title="表 3（续）", page=13)
    links, warnings, blocked = resolve_relations((first, current))
    (link,) = links
    assert (link.kind, link.status, link.from_element_id, link.to_element_id) == (
        "continues",
        "confirmed",
        "continuation",
        "previous",
    )
    assert not warnings and not blocked
    wrong = element("continuation", 2, title="表 3（续）", page=14)
    links, _, blocked = resolve_relations((first, wrong))
    assert blocked and links[0].status == "unconfirmed"
    assert not resolve_relations((first, element("other", 2, page=13)))[0]


def test_native_caption_allows_explicit_figure_reference(tmp_path):
    image = element("image", 1, image=True)
    note = element("caption", 2, text="图 1 员工住宿报销流程")
    details = element("details", 3, text="图 1 中，主管审批后提交财务复核。")
    caption = Relation(
        from_element_id=image.element_id,
        to_element_id=note.element_id,
        kind="caption",
        status="confirmed",
        evidence=(
            Evidence(
                kind="native_structure",
                ref="test-image#caption",
                source_spans=(*image.source_spans, *note.source_spans),
            ),
        ),
    )
    links, _, blocked = resolve_relations((image, note, details), (caption,))
    assert {link.kind for link in links if link.status == "confirmed"} == {
        "caption",
        "explanation",
    }
    assert not blocked
    assert not any(
        link.status == "confirmed"
        for link in resolve_relations((image, note, details))[0]
    )


def test_conflicting_units_and_layout_only_do_not_confirm():
    left = element("yuan", 1, text="金额以元/晚计。")
    table = element("table", 2)
    right = element("dollars", 3, text="金额以美元/晚计。")
    links, warnings, blocked = resolve_relations((left, table, right))
    assert len(links) == 2 and all(
        link.kind == "unit" and link.status == "unconfirmed" for link in links
    )
    assert blocked and "relation_conflict" in warnings
    generic = element("overview", 1, text="以下为员工出差住宿报销标准，单位元/晚。")
    links, _, blocked = resolve_relations((generic, table))
    assert blocked and links[0].status == "candidate"
