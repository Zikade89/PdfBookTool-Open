"""AI 校对目录：本机页码锚定、页码/增删建议必须先过证据与人工确认。"""

from __future__ import annotations

import json
from pathlib import Path

import fitz
import httpx
import pytest

from pdf_book_tool.domain.provider_settings import ProviderSettings
from pdf_book_tool.domain.toc import TocCandidate
from pdf_book_tool.services.ocr import toc_audit
from pdf_book_tool.services.ocr.title_repair import TitleRepairError
from pdf_book_tool.services.ocr.toc_audit import (
    ADD,
    CONFIRMED,
    MOVED,
    OUT_OF_RANGE,
    PAGE,
    REMOVE,
    UNKNOWN,
    PendingChange,
    PageAnchor,
    anchor_pages,
    apply_pending,
    audit_toc,
    build_audit_payload,
    detect_offset_shifts,
    merge_audit,
    parse_audit_reply,
)

FIRST_PAGE = 4  # 印刷第 1 页 = PDF 第 4 页


def _book(
    path: Path,
    *,
    pages: int = 20,
    blank_footer: frozenset[int] = frozenset(),
    shift_at: int | None = None,
) -> Path:
    """每个页面的页脚印上它自己的印刷页码。

    ``shift_at`` 用来模拟"中间插了一张没编号的图版"：从那一页起，印刷页码与
    "PDF 页 − first_page + 1" 的固定对应关系就不再成立了——这正是本机锚定要抓的
    那种页码错位。
    """

    document = fitz.open()
    for number in range(1, pages + 1):
        page = document.new_page(width=595, height=842)
        page.insert_text((60, 300), f"chapter body of pdf page {number}", fontsize=11)
        printed = number - 3 - (1 if shift_at is not None and number >= shift_at else 0)
        if printed >= 1 and number not in blank_footer and number > 1:
            page.insert_text((300, 812), str(printed), fontsize=9)
    document.save(str(path))
    document.close()
    return path


def _candidate(title: str, page: int, level: int = 1) -> TocCandidate:
    return TocCandidate(
        title=title, level=level, page=page, confidence=None, source="text-layer"
    )


# ------------------------------------------------------------------- 本机锚定


def test_anchor_confirms_moves_and_reports_unknown(tmp_path: Path) -> None:
    # 第 11 页起插了一页没编号的图版：印刷页码与固定偏移不再一致。
    pdf = _book(
        tmp_path / "book.pdf",
        blank_footer=frozenset({15, 16, 17, 18, 19}),
        shift_at=11,
    )
    candidates = (
        _candidate("第一章　绪论", 4),        # 页脚印着 1 → confirmed
        _candidate("第二章　文献综述", 12),  # 页脚印着 8，印刷 9 在第 13 页 → moved 到 13
        _candidate("第三章　研究方法", 17),  # 附近几页都没有页脚数字 → unknown
        _candidate("第四章　结论", 25),      # 超出 20 页 → out_of_range
        _candidate("前言", 2),               # 在正文首页之前 → unknown
    )
    anchors = anchor_pages(pdf, candidates, first_page=FIRST_PAGE, window=3)

    statuses = [anchor.status for anchor in anchors]
    assert statuses == [CONFIRMED, MOVED, UNKNOWN, OUT_OF_RANGE, UNKNOWN]
    assert anchors[0].found_page == 4
    assert anchors[1].found_page == 13, "印刷 9 印在第 13 页的页脚上"
    assert anchors[1].printed_page == 9
    assert anchors[2].found_page is None
    assert "前置页" in anchors[4].evidence
    assert all(anchor.pdf_page == candidate.page for anchor, candidate in zip(anchors, candidates))


def test_anchor_on_a_scanned_book_is_honest_about_no_text_layer(tmp_path: Path) -> None:
    document = fitz.open()
    for _ in range(6):
        page = document.new_page(width=595, height=842)
        page.draw_rect(fitz.Rect(50, 50, 500, 700), fill=(0.8, 0.8, 0.8))
    scanned = tmp_path / "scanned.pdf"
    document.save(str(scanned))
    document.close()

    anchors = anchor_pages(
        scanned, (_candidate("第一章", 5),), first_page=1, window=2
    )

    assert anchors[0].status == UNKNOWN
    assert "没有文字层" in anchors[0].evidence, "扫描件要如实说本机核不了，而不是说页码错"


def test_anchor_pages_without_a_readable_pdf_is_unknown(tmp_path: Path) -> None:
    missing = tmp_path / "nope.pdf"
    anchors = anchor_pages(missing, (_candidate("第一章", 3),), first_page=1)
    assert anchors[0].status == UNKNOWN
    assert "无法打开" in anchors[0].evidence


# --------------------------------------------------------------------- 提问


def test_payload_carries_titles_printed_pages_and_local_evidence(tmp_path: Path) -> None:
    pdf = _book(tmp_path / "book.pdf", shift_at=11)
    candidates = (_candidate("第一章", 4), _candidate("第二章", 12))
    anchors = anchor_pages(pdf, candidates, first_page=FIRST_PAGE, window=3)

    body = build_audit_payload(
        candidates,
        anchors,
        model="qwen-flash",
        first_page=FIRST_PAGE,
        page_count=20,
    )
    text = str(body["messages"][1]["content"])  # type: ignore[index]

    assert '"printed_page": 1' in text and '"printed_page": 9' in text
    assert "页眉/页脚" in text, "本机核对结论要交给模型，它才知道哪些页码已经被证实"
    payload = text.split("输入条目：\n", 1)[1]
    assert '"page":' not in payload.replace('"printed_page":', ""), "不要送 PDF 页码"
    assert "enable_thinking" in body and body["enable_thinking"] is False
    assert body["response_format"] == {"type": "json_object"}


def test_payload_numbering_offset_for_the_second_batch() -> None:
    body = build_audit_payload(
        (_candidate("第一章", 4), _candidate("第二章", 10)),
        model="m",
        first_page=1,
        page_count=20,
        index_offset=40,
    )
    text = str(body["messages"][1]["content"])  # type: ignore[index]
    assert '"index": 40' in text and '"index": 41' in text


def test_parse_audit_reply_tolerates_fences_and_reads_changes() -> None:
    reply = (
        "好的，结果如下：\n```json\n"
        '{"items": [{"title": "第一章", "level": 1}], '
        '"changes": [{"action": "add", "index": 1, "title": "第二章", "page": 30}]}\n'
        "```"
    )
    items, changes = parse_audit_reply(reply, expected=1)
    assert items[0]["title"] == "第一章"
    assert changes[0]["action"] == "add"


def test_parse_audit_reply_rejects_a_different_entry_count() -> None:
    with pytest.raises(TitleRepairError):
        parse_audit_reply('{"items": []}', expected=3)


# --------------------------------------------------------------------- 合并


def test_merge_applies_titles_and_ignores_a_model_invented_page(tmp_path: Path) -> None:
    """模型给的页码一律不采信——它没有依据（实测它会编出一串 220/230/240…）。"""

    pdf = _book(tmp_path / "book.pdf")
    candidates = (_candidate("第一章 ⋯⋯", 4), _candidate("第二章 ......", 10))
    anchors = anchor_pages(pdf, candidates, first_page=FIRST_PAGE, window=3)

    merged, pending, suspicions, titles, levels, dropped, substantive = merge_audit(
        candidates,
        (
            {"title": "第一章", "level": 1, "page": 10, "reason": "目录里写的是 10"},
            {"title": "第二章", "level": 2, "page_suspect": "与上一条相差太多"},
        ),
        (),
        anchors=anchors,
        first_page=FIRST_PAGE,
        page_count=20,
    )

    assert titles == 2 and levels == 1 and dropped == 0
    assert substantive == 0, "这两条都只是去引线点/省略号，不算实质性改写"
    assert [item.title for item in merged] == ["第一章", "第二章"]
    assert [item.level for item in merged] == [1, 2]
    assert [item.page for item in merged] == [4, 10], "页码绝不能在这一步被改掉"
    assert merged[0].reviewed is False and merged[1].reviewed is False
    assert pending == (), "模型给的页码数字不进建议列表（没有本机证据）"
    assert len(suspicions) == 1
    assert suspicions[0].index == 1 and "相差太多" in suspicions[0].reason
    assert "页眉/页脚确实印着 7" in suspicions[0].reason, "可疑提示要附上本机核对结论"


def test_merge_reports_a_page_shift_proved_by_the_page_footer(tmp_path: Path) -> None:
    """模型看不出来的页码错位（它看不到页面），本机页脚能证明。"""

    pdf = _book(tmp_path / "book.pdf", shift_at=11)
    candidates = (_candidate("第二章", 12),)  # 固定偏移失效：印刷 9 其实在第 13 页
    anchors = anchor_pages(pdf, candidates, first_page=FIRST_PAGE, window=3)
    assert anchors[0].status == MOVED

    _merged, pending, suspicions, *_ = merge_audit(
        candidates,
        ({"title": "第二章", "level": 1},),
        (),
        anchors=anchors,
        first_page=FIRST_PAGE,
        page_count=20,
    )

    assert suspicions == ()
    assert len(pending) == 1
    suggestion = pending[0]
    assert suggestion.kind == PAGE and suggestion.verified is True
    assert suggestion.page == 13 and suggestion.evidence_label == "本机已核验"
    assert "页眉/页脚" in suggestion.reason, "依据要写清是哪一页的页脚"
    assert "第 13 页" in suggestion.suggested


def test_merge_turns_add_and_remove_into_pending_and_drops_junk(tmp_path: Path) -> None:
    candidates = (_candidate("第一章", 4), _candidate("第二章", 10))
    merged, pending, _suspicions, *_ = merge_audit(
        candidates,
        ({"title": "第一章"}, {"title": "第二章"}),
        (
            {"action": "add", "index": 1, "title": "第一章第二节", "level": 2, "page": 8},
            {"action": "remove", "index": 0, "reason": "这不是目录条目"},
            {"action": "insert", "index": 0},          # 未知动作 → 丢弃
            {"action": "add", "index": 1, "title": ""},  # 缺标题 → 丢弃
            {"action": "remove", "index": 99},         # 越界 → 丢弃
        ),
        first_page=1,
        page_count=20,
    )

    assert [item.page for item in merged] == [4, 10]
    kinds = [(item.kind, item.index) for item in pending]
    assert kinds == [(ADD, 1), (REMOVE, 0)]
    assert pending[0].page == 8 and pending[0].level == 2
    assert pending[0].evidence_label == "仅 AI 判断"


def test_merge_rejects_a_page_suggestion_outside_the_book() -> None:
    candidates = (_candidate("第一章", 4),)
    _merged, pending, suspicions, *_ = merge_audit(
        candidates,
        ({"title": "第一章", "page_suspect": "页码 900 超出全书"},),
        (),
        first_page=1,
        page_count=20,
    )
    assert pending == (), "模型给的页码数字从不进建议列表"
    assert len(suspicions) == 1, "但它觉得可疑这件事要告诉用户"


def test_merge_requires_the_same_entry_count() -> None:
    with pytest.raises(TitleRepairError):
        merge_audit((_candidate("第一章", 4),), (), (), first_page=1)


# ----------------------------------------------------------------- 应用选择


def test_apply_pending_moves_pages_deletes_and_inserts_in_the_right_places() -> None:
    candidates = (
        _candidate("第一章", 4),
        _candidate("第二章", 10),
        _candidate("第三章", 20),
    )
    accepted = (
        PendingChange(kind=PAGE, index=2, title="第三章", current="", suggested="", reason="", page=18),
        PendingChange(kind=ADD, index=1, title="第一章　第二节", current="", suggested="", reason="", page=8, level=2),
        PendingChange(kind=REMOVE, index=0, title="第一章", current="", suggested="", reason=""),
    )

    result = apply_pending(candidates, accepted)

    assert [item.title for item in result] == ["第一章　第二节", "第二章", "第三章"]
    assert [item.page for item in result] == [8, 10, 18]
    assert result[0].level == 2 and result[0].source == "ai-audit"
    assert all(item.reviewed is False for item in result)


def test_apply_pending_can_append_at_the_end() -> None:
    candidates = (_candidate("第一章", 4),)
    result = apply_pending(
        candidates,
        (PendingChange(kind=ADD, index=1, title="第二章", current="", suggested="", reason="", page=9),),
    )
    assert [item.title for item in result] == ["第一章", "第二章"]


# ---------------------------------------------------------------- 端到端调用


def _settings() -> ProviderSettings:
    return ProviderSettings(
        api_base_url="https://api.example.com/v1",
        model="qwen-flash",
        secret_reference="ref-1",
    )


def test_audit_toc_runs_anchors_then_batches_the_model_call(tmp_path: Path) -> None:
    pdf = _book(tmp_path / "book.pdf", shift_at=11)
    candidates = (_candidate("第一章 ⋯⋯", 4), _candidate("第二章 ......", 12))
    seen: list[list[dict]] = []
    progress: list[str] = []

    def handler(request: httpx.Request) -> httpx.Response:
        body = json.loads(request.content.decode("utf-8"))
        payload = json.loads(
            str(body["messages"][1]["content"]).split("输入条目：\n", 1)[1]
        )
        seen.append(payload)
        items = []
        for entry in payload:
            item = {
                "title": entry["title"].replace(" ⋯⋯", "").replace(" ......", ""),
                "level": 1,
            }
            if entry["printed_page"] == 9:
                item["page_suspect"] = "这一条被怀疑页码不对"
            items.append(item)
        return httpx.Response(
            200,
            json={
                "choices": [
                    {
                        "message": {
                            "content": json.dumps(
                                {"items": items, "changes": []}, ensure_ascii=False
                            )
                        }
                    }
                ]
            },
        )

    client = httpx.Client(transport=httpx.MockTransport(handler))
    outcome = audit_toc(
        candidates,
        pdf=pdf,
        first_page=FIRST_PAGE,
        page_count=20,
        settings=_settings(),
        api_key="k",
        client=client,
        chunk_size=1,
        on_progress=progress.append,
    )
    client.close()

    assert len(seen) == 2, "条目按 chunk_size 分批"
    assert [entry["index"] for entry in seen[1]] == [1], "第二批要带全局序号"
    assert seen[0][0]["printed_page"] == 1
    assert any("本机核对页码" in line for line in progress)
    assert [item.title for item in outcome.candidates] == ["第一章", "第二章"]
    assert [item.page for item in outcome.candidates] == [4, 12], "页码仍由本机保留"
    assert [item.level for item in outcome.candidates] == [1, 1]
    # 页码建议只有一条，而且带本机证据（第 12 页的页脚印的是 8，印刷 9 在第 13 页）。
    assert len(outcome.pending) == 1
    assert outcome.pending[0].verified is True and outcome.pending[0].page == 13
    assert outcome.pending[0].title == "第二章", "标题已被 AI 清理过"
    assert "还没有生效" in outcome.notes
    assert "不是 AI 猜的" in outcome.notes
    assert [item.index for item in outcome.suspicions] == [1], "AI 的怀疑只作提示"
    assert "页码可疑" in outcome.notes
    assert outcome.anchors and outcome.anchors[0].status == CONFIRMED
    assert "分 2 批完成" in outcome.notes


def test_audit_toc_splits_a_batch_when_the_model_returns_the_wrong_count() -> None:
    """真实脏目录上模型会自作主张删条目：整批作废太浪费，拆半重试。"""

    candidates = tuple(_candidate(f"第{index + 1}章　标题 ......", 4 + index * 3) for index in range(4))
    sizes: list[int] = []
    progress: list[str] = []

    def handler(request: httpx.Request) -> httpx.Response:
        payload = json.loads(
            str(json.loads(request.content.decode("utf-8"))["messages"][1]["content"]).split(
                "输入条目：\n", 1
            )[1]
        )
        sizes.append(len(payload))
        items = payload if len(payload) <= 2 else payload[:2]  # 4 条时故意少给两条
        return httpx.Response(
            200,
            json={"choices": [{"message": {"content": json.dumps({"items": items})}}]},
        )

    client = httpx.Client(transport=httpx.MockTransport(handler))
    outcome = audit_toc(
        candidates,
        settings=_settings(),
        api_key="k",
        client=client,
        chunk_size=4,
        on_progress=progress.append,
    )
    client.close()

    assert sizes == [4, 2, 2], "第一次整批返回 2 条 → 拆成两半各一次"
    assert len(outcome.candidates) == 4, "拆半后 4 条都要回来（一条都不能丢）"
    assert [item.title for item in outcome.candidates] == [
        f"第{index + 1}章　标题 ......" for index in range(4)
    ]
    assert [item.page for item in outcome.candidates] == [4, 7, 10, 13], "页码不受分批影响"
    assert any("拆成两半重试" in line for line in progress)
    assert "拆成 3 次请求" in outcome.notes


def test_audit_toc_reports_an_http_error() -> None:
    client = httpx.Client(
        transport=httpx.MockTransport(lambda request: httpx.Response(401, text="bad key"))
    )
    with pytest.raises(TitleRepairError) as error:
        audit_toc(
            (_candidate("第一章", 4),),
            settings=_settings(),
            api_key="k",
            client=client,
        )
    client.close()
    assert "401" in str(error.value)


def test_audit_toc_needs_entries_and_a_key() -> None:
    with pytest.raises(TitleRepairError):
        audit_toc((), settings=_settings(), api_key="k")
    with pytest.raises(TitleRepairError):
        audit_toc((_candidate("第一章", 4),), settings=_settings(), api_key="")


def test_audit_works_without_a_pdf_but_says_so(tmp_path: Path) -> None:
    client = httpx.Client(
        transport=httpx.MockTransport(
            lambda request: httpx.Response(
                200,
                json={"choices": [{"message": {"content": '{"items": [{"title": "第一章"}]}'}}]},
            )
        )
    )
    outcome = audit_toc(
        (_candidate("第一章", 4),),
        settings=_settings(),
        api_key="k",
        client=client,
    )
    client.close()
    assert outcome.anchors == ()
    assert [item.title for item in outcome.candidates] == ["第一章"]


def test_prompt_forbids_inventing_titles_and_page_numbers() -> None:
    """实测：不给约束时模型会按自己对这本书的了解补写标题、还会凭空编页码。"""

    body = build_audit_payload(
        (_candidate("第一章 ⋯⋯", 4),), model="m", first_page=1, page_count=20
    )
    text = str(body["messages"][1]["content"])  # type: ignore[index]

    assert "绝对不要" in text and "已有知识" in text, "要明确禁止用模型自己的知识改写标题"
    assert "最严重的错误" in text, "要明确禁止把标题整体错位"
    assert "page_suspect" in text
    assert "不要给出题目的 PDF 页码" in text, "页码的值只能来自本机证据"


def test_a_big_title_rewrite_warns_the_user_to_spot_check() -> None:
    """只去引线点的清理不该报警；真换了内容的才提醒抽查。"""

    from pdf_book_tool.services.ocr.toc_audit import _describe

    leaders_only = _describe(9, 2, (), (), 0, 1, (), total=10, substantive=0)
    assert "实质性改写" not in leaders_only, "去引线点不算大改，别吓唬用户"

    invented = _describe(9, 2, (), (), 0, 1, (), total=10, substantive=9)
    assert "实质性改写" in invented and "撤销 AI 校对" in invented

    few = _describe(3, 2, (), (), 0, 1, (), total=10, substantive=3)
    assert "实质性改写" not in few


def test_cosmetic_title_cleanup_is_not_counted_as_a_rewrite() -> None:
    from pdf_book_tool.services.ocr.toc_audit import _is_cosmetic

    assert _is_cosmetic("商品形式之无意识．．．．．．．．", "商品形式之无意识") is True
    assert _is_cosmetic("一、问题的提出 ......", "一 问题的提出") is True
    assert _is_cosmetic("w ．心B", "第二章　马克思与弗洛伊德") is False


def test_title_anchor_confirms_and_moves_without_printed_numbers(tmp_path: Path) -> None:
    path = tmp_path / "titles.pdf"
    with fitz.open() as document:
        for number in range(7):
            page = document.new_page()
            page.insert_text((60, 80), "第一章 绪论" if number == 2 else
                             "第二章 方法" if number in (4, 5) else "普通正文", fontname="china-s")
        document.save(path)
    anchors = anchor_pages(path, (_candidate("第一章 绪论", 3),
                                  _candidate("第二章 方法", 6)), first_page=1)
    assert anchors[0].status == CONFIRMED
    assert "正文标题命中" in anchors[0].evidence
    assert anchors[1].status == MOVED and anchors[1].found_page == 5
    assert "第 6 页未见标题" in anchors[1].evidence or "第 6 页" in anchors[1].evidence


def test_title_anchor_matches_common_variant_characters(tmp_path: Path) -> None:
    path = tmp_path / "variant_title.pdf"
    with fitz.open() as document:
        page = document.new_page()
        page.insert_text((60, 80), "校點説明", fontname="china-s")
        document.save(path)
    anchor = anchor_pages(path, (_candidate("校點說明", 1),), first_page=1)[0]
    assert anchor.status == CONFIRMED
    assert "正文标题命中" in anchor.evidence
    assert toc_audit._title_core("説録爲裏眞敎靑黃") == toc_audit._title_core("說錄為裡真教青黄")


def test_vertical_side_number_anchor(tmp_path: Path) -> None:
    path = tmp_path / "side.pdf"
    with fitz.open() as document:
        for number in range(30):
            page = document.new_page()
            page.insert_text((250, 220), "古籍正文", fontname="china-s")
            if number == 27:
                for index, char in enumerate("二八"):
                    page.insert_text((560, 300 + index * 25), char, fontname="china-s")
        document.save(path)
    with fitz.open(path) as document:
        assert 28 in toc_audit._band_numbers(document[27])
    assert anchor_pages(path, (_candidate("卷第一", 28),), first_page=1)[0].status == CONFIRMED


def test_detect_offset_shifts_two_runs_and_singleton() -> None:
    anchors = [PageAnchor(i, i + 10, None, status, found, "") for i, status, found in (
        (0, CONFIRMED, 10), (1, MOVED, 10), (2, MOVED, 11),
        (3, UNKNOWN, None), (4, MOVED, 16), (5, MOVED, 17),
        (6, MOVED, 18), (7, CONFIRMED, 17), (8, MOVED, 19),
    )]
    shifts = detect_offset_shifts(anchors)
    assert [(shift.start_index, shift.end_index, shift.delta, shift.count) for shift in shifts] == [
        (1, 2, -1, 2), (4, 6, 2, 3),
    ]
    assert "缺扫页" in shifts[0].summary and "多扫" in shifts[1].summary


def test_detect_offset_shifts_skips_unknown_but_stops_at_confirmed() -> None:
    anchors = [PageAnchor(i, i + 10, None, status, found, "") for i, status, found in (
        (0, MOVED, 12), (1, UNKNOWN, None), (2, MOVED, 14),
        (3, CONFIRMED, 13), (4, MOVED, 16), (5, MOVED, 17),
    )]
    shifts = detect_offset_shifts(anchors)
    assert [(shift.start_index, shift.end_index, shift.delta, shift.count) for shift in shifts] == [
        (0, 2, 2, 2), (4, 5, 2, 2),
    ]
