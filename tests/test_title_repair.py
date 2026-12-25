"""AI 目录标题修正：请求构造、回复解析、合并规则（页码必须由软件保留）。"""

from __future__ import annotations

import json

import httpx
import pytest

from pdf_book_tool.domain.provider_settings import ProviderSettings
from pdf_book_tool.domain.toc import TocCandidate
from pdf_book_tool.services.ocr import title_repair


def _candidates() -> tuple[TocCandidate, ...]:
    return (
        TocCandidate(title="第一章　导论 ⋯⋯", level=1, page=3, confidence=None, source="text-layer"),
        TocCandidate(title="一、问题的提出 ......", level=2, page=5, confidence=None, source="text-layer"),
    )


def _settings() -> ProviderSettings:
    return ProviderSettings(
        api_base_url="https://api.example.com/v1",
        model="qwen-vl-max",
        secret_reference="ref-1",
    )


def _reply(items: list[dict]) -> str:
    return json.dumps({"items": items}, ensure_ascii=False)


def test_the_payload_carries_titles_but_no_page_numbers() -> None:
    payload = title_repair.build_repair_payload(_candidates(), model="qwen-vl-max")
    text = json.dumps(payload, ensure_ascii=False)

    assert "第一章　导论" in text
    assert '"page"' not in text, "页码不应发送给 AI"
    assert payload["model"] == "qwen-vl-max"
    assert payload["temperature"] == 0


def test_reply_parsing_accepts_fences_and_surrounding_prose() -> None:
    fenced = '```json\n' + _reply([{"title": "第一章　绪论", "level": 1}]) + "\n```"
    prose = "好的，结果如下：" + _reply([{"title": "第一章　绪论", "level": 1}]) + " 希望有帮助"

    assert title_repair.parse_repair_reply(fenced, expected=1)[0]["title"] == "第一章　绪论"
    assert title_repair.parse_repair_reply(prose, expected=1)[0]["title"] == "第一章　绪论"


def test_surrounding_prose_that_is_not_json_is_reported() -> None:
    with pytest.raises(title_repair.TitleRepairError):
        title_repair.parse_repair_reply("抱歉，我无法完成。", expected=1)


def test_a_mismatched_item_count_is_rejected() -> None:
    with pytest.raises(title_repair.TitleRepairError, match="不一致"):
        title_repair.parse_repair_reply(_reply([{"title": "只有一条", "level": 1}]), expected=2)


def test_merge_keeps_our_page_numbers_and_marks_rewritten_rows_unreviewed() -> None:
    candidates = tuple(
        TocCandidate(**{**vars(item), "reviewed": True}) for item in _candidates()
    )

    merged, notes = title_repair.merge_repair(
        candidates,
        [
            {"title": "第一章　绪论", "level": 1},
            {"title": "一、问题的提出", "level": "不是数字"},
        ],
    )

    assert [item.page for item in merged] == [3, 5], "页码必须原样保留"
    assert merged[0].title == "第一章　绪论" and merged[0].reviewed is False
    assert merged[1].level == 2, "非法层级应回退为原值"
    assert "2 条标题" in notes and "页码未改动" in notes


def test_identical_replies_keep_rows_reviewed() -> None:
    candidates = tuple(TocCandidate(**{**vars(item), "reviewed": True}) for item in _candidates())

    merged, notes = title_repair.merge_repair(
        candidates,
        [{"title": item.title, "level": item.level} for item in candidates],
    )

    assert all(item.reviewed for item in merged)
    assert "没有改动" in notes


def test_an_empty_title_falls_back_to_the_original() -> None:
    merged, notes = title_repair.merge_repair(
        _candidates(), [{"title": "   ", "level": 1}, {"title": "一、问题的提出", "level": 2}]
    )

    assert merged[0].title == "第一章　导论 ⋯⋯"
    assert "1 条标题为空" in notes


def test_repair_titles_posts_and_merges_through_a_stub_transport() -> None:
    seen: dict[str, object] = {}

    def handler(request: httpx.Request) -> httpx.Response:
        seen["url"] = str(request.url)
        seen["auth"] = request.headers.get("authorization")
        seen["body"] = json.loads(request.content.decode("utf-8"))
        reply = _reply(
            [
                {"title": "第一章　绪论", "level": 1},
                {"title": "一、问题的提出", "level": 2},
            ]
        )
        return httpx.Response(200, json={"choices": [{"message": {"content": reply}}]})

    with httpx.Client(transport=httpx.MockTransport(handler)) as client:
        outcome = title_repair.repair_titles(
            _candidates(), settings=_settings(), api_key="secret-key", client=client
        )

    assert seen["url"] == "https://api.example.com/v1/chat/completions"
    assert seen["auth"] == "Bearer secret-key"
    assert [item.title for item in outcome.candidates] == ["第一章　绪论", "一、问题的提出"]
    assert [item.page for item in outcome.candidates] == [3, 5]
    assert "页码未改动" in outcome.notes


def test_http_errors_surface_the_status_and_body() -> None:
    def handler(_request: httpx.Request) -> httpx.Response:
        return httpx.Response(401, text="invalid api key")

    with httpx.Client(transport=httpx.MockTransport(handler)) as client:
        with pytest.raises(title_repair.TitleRepairError, match="401"):
            title_repair.repair_titles(
                _candidates(), settings=_settings(), api_key="bad", client=client
            )


def test_a_socks_proxy_without_socksio_gives_an_actionable_hint() -> None:
    """本机常见 ALL_PROXY=socks5://…；httpx 缺 socksio 时抛 ImportError。"""

    class _Boom:
        def post(self, *_args, **_kwargs):  # noqa: ANN202
            raise ImportError("Using SOCKS proxy, but the 'socksio' package is not installed.")

    with pytest.raises(title_repair.TitleRepairError, match="socksio"):
        title_repair.repair_titles(
            _candidates(), settings=_settings(), api_key="key", client=_Boom()  # type: ignore[arg-type]
        )


def test_ping_reports_success_and_explains_failures() -> None:
    def ok(_request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, json={"choices": [{"message": {"content": "pong"}}]})

    with httpx.Client(transport=httpx.MockTransport(ok)) as client:
        message = title_repair.ping_endpoint(
            settings=_settings(), api_key="key", client=client
        )
    assert "连接成功" in message and "qwen-vl-max" in message

    def bad_key(_request: httpx.Request) -> httpx.Response:
        return httpx.Response(401, text='{"error":"invalid api key"}')

    with httpx.Client(transport=httpx.MockTransport(bad_key)) as client:
        with pytest.raises(title_repair.TitleRepairError, match="密钥被拒绝"):
            title_repair.ping_endpoint(settings=_settings(), api_key="bad", client=client)

    def not_found(_request: httpx.Request) -> httpx.Response:
        return httpx.Response(404, text="Not Found")

    with httpx.Client(transport=httpx.MockTransport(not_found)) as client:
        with pytest.raises(title_repair.TitleRepairError, match="/v1"):
            title_repair.ping_endpoint(settings=_settings(), api_key="key", client=client)


def test_connection_hints_name_the_endpoint_and_proxy(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("ALL_PROXY", "socks5://127.0.0.1:7890")
    monkeypatch.delenv("HTTPS_PROXY", raising=False)

    hint = title_repair.connection_hint("https://api.example.com/v1/chat/completions")

    assert "api.example.com" in hint
    assert "ALL_PROXY=socks5://127.0.0.1:7890" in hint

    monkeypatch.delenv("ALL_PROXY", raising=False)
    monkeypatch.delenv("HTTP_PROXY", raising=False)
    monkeypatch.delenv("HTTPS_PROXY", raising=False)
    hint_without_proxy = title_repair.connection_hint("https://api.example.com/v1")
    assert "未设置代理环境变量" in hint_without_proxy


def _reply_with(items: list[dict]) -> httpx.Response:
    return httpx.Response(
        200, json={"choices": [{"message": {"content": _reply(items)}}]}
    )


def _payload_items(request: httpx.Request) -> list[dict]:
    body = json.loads(request.content.decode("utf-8"))
    content = body["messages"][1]["content"]
    return json.loads(content.split("输入条目：", 1)[1].strip())


def test_a_large_list_is_sent_in_batches_and_merged() -> None:
    candidates = tuple(
        TocCandidate(
            title=f"原始{index + 1}",
            level=1,
            page=index + 1,
            confidence=None,
            source="text-layer",
        )
        for index in range(73)  # 真书规模
    )
    batches: list[int] = []

    def handler(request: httpx.Request) -> httpx.Response:
        items = _payload_items(request)
        batches.append(len(items))
        return _reply_with(
            [{"title": f"修正后{item['index'] + 1}", "level": 1} for item in items]
        )

    with httpx.Client(transport=httpx.MockTransport(handler)) as client:
        outcome = title_repair.repair_titles(
            candidates, settings=_settings(), api_key="key", client=client
        )

    assert batches == [40, 33], f"73 条应分成 40+33 两批，实际 {batches}"
    assert len(outcome.candidates) == 73
    # 两批各自按位置合并：批 1 → 修正后1..40，批 2 → 修正后1..33（批内序号）
    assert [item.title for item in outcome.candidates] == [
        *(f"修正后{index}" for index in range(1, 41)),
        *(f"修正后{index}" for index in range(1, 34)),
    ]
    assert [item.page for item in outcome.candidates] == list(range(1, 74))
    assert "分 2 批完成" in outcome.notes


def test_progress_is_reported_for_every_batch() -> None:
    candidates = tuple(
        TocCandidate(title=f"第{index}条", level=1, page=index + 1, confidence=None, source="t")
        for index in range(60)
    )

    def handler(request: httpx.Request) -> httpx.Response:
        items = _payload_items(request)
        return _reply_with([{"title": item["title"], "level": 1} for item in items])

    seen: list[str] = []
    with httpx.Client(transport=httpx.MockTransport(handler)) as client:
        title_repair.repair_titles(
            candidates,
            settings=_settings(),
            api_key="key",
            client=client,
            on_progress=seen.append,
        )

    assert any("第 1/2 批" in line and "1-40" in line for line in seen), seen
    assert any("第 2/2 批" in line and "41-60" in line for line in seen), seen


def test_a_read_timeout_is_retried_once_then_explained() -> None:
    attempts = {"count": 0}

    def handler(request: httpx.Request) -> httpx.Response:
        attempts["count"] += 1
        raise httpx.ReadTimeout("The read operation timed out", request=request)

    with httpx.Client(transport=httpx.MockTransport(handler)) as client:
        with pytest.raises(title_repair.TitleRepairError, match="超时"):
            title_repair.repair_titles(
                _candidates(),
                settings=_settings(),
                api_key="key",
                client=client,
                timeout_seconds=1,
                chunk_size=100,
            )

    assert attempts["count"] == 2, "读超时应自动重试一次"
    # 提示里要给出可操作的下一步
    with httpx.Client(transport=httpx.MockTransport(handler)) as client:
        with pytest.raises(title_repair.TitleRepairError, match="更快的模型"):
            title_repair.repair_titles(
                _candidates(), settings=_settings(), api_key="key", client=client, timeout_seconds=1
            )


def test_a_batch_that_recovers_after_one_timeout_succeeds() -> None:
    attempts = {"count": 0}

    def handler(request: httpx.Request) -> httpx.Response:
        attempts["count"] += 1
        if attempts["count"] == 1:
            raise httpx.ReadTimeout("timeout", request=request)
        return _reply_with(
            [
                {"title": "第一章　绪论", "level": 1},
                {"title": "一、问题的提出", "level": 2},
            ]
        )

    with httpx.Client(transport=httpx.MockTransport(handler)) as client:
        outcome = title_repair.repair_titles(
            _candidates(), settings=_settings(), api_key="key", client=client
        )

    assert [item.title for item in outcome.candidates] == ["第一章　绪论", "一、问题的提出"]
    assert attempts["count"] == 2


def test_the_output_budget_is_capped() -> None:
    small = title_repair.build_repair_payload(_candidates(), model="m")
    assert small["max_tokens"] == title_repair._output_budget(2)

    huge = tuple(
        TocCandidate(title=f"标题{index}", level=1, page=index + 1, confidence=None, source="t")
        for index in range(500)
    )
    assert title_repair.build_repair_payload(huge, model="m")["max_tokens"] == (
        title_repair.MAXIMUM_OUTPUT_TOKENS
    )


def test_thinking_is_disabled_by_default() -> None:
    payload = title_repair.build_repair_payload(_candidates(), model="qwen-flash")

    assert payload["enable_thinking"] is False


def test_a_rejected_thinking_field_is_dropped_and_the_run_continues() -> None:
    """有的端点不认 enable_thinking：应自动去掉该字段重试，后续批次也不再带。"""

    candidates = tuple(
        TocCandidate(title=f"第{index}条", level=1, page=index + 1, confidence=None, source="t")
        for index in range(3)
    )
    seen: list[bool] = []

    def handler(request: httpx.Request) -> httpx.Response:
        body = json.loads(request.content.decode("utf-8"))
        seen.append("enable_thinking" in body)
        if "enable_thinking" in body:
            return httpx.Response(
                400, text='{"error":{"message":"unknown parameter: enable_thinking"}}'
            )
        items = _payload_items(request)
        return _reply_with(
            [{"title": f"改{index + 1}", "level": 1} for index in range(len(items))]
        )

    with httpx.Client(transport=httpx.MockTransport(handler)) as client:
        outcome = title_repair.repair_titles(
            candidates, settings=_settings(), api_key="key", client=client, chunk_size=2
        )

    assert seen[0] is True, "第一次应带 enable_thinking"
    assert all(flag is False for flag in seen[1:]), "被拒后不应再带该字段"
    assert len(outcome.candidates) == 3
    assert [item.page for item in outcome.candidates] == [1, 2, 3]


def test_a_400_about_the_model_still_fails_with_the_detail() -> None:
    def handler(_request: httpx.Request) -> httpx.Response:
        return httpx.Response(400, text='{"error":{"message":"model not found"}}')

    with httpx.Client(transport=httpx.MockTransport(handler)) as client:
        with pytest.raises(title_repair.TitleRepairError, match="model not found"):
            title_repair.repair_titles(
                _candidates(), settings=_settings(), api_key="key", client=client
            )


def test_a_missing_key_or_endpoint_is_reported_before_any_call() -> None:
    with pytest.raises(title_repair.TitleRepairError, match="密钥"):
        title_repair.repair_titles(_candidates(), settings=_settings(), api_key="")
    with pytest.raises(title_repair.TitleRepairError, match="条目"):
        title_repair.repair_titles((), settings=_settings(), api_key="key")
