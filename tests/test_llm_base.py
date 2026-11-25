"""Офлайн-тесты общей логики LLMClient: повторы, подсказка модели, кэш, счётчики."""

from __future__ import annotations

import pytest
from pydantic import BaseModel

from validator.llm.base import (
    LLMClient,
    LLMError,
    LLMPaymentError,
    Message,
    RawResponse,
    TransientLLMError,
)


class Answer(BaseModel):
    value: int


class FakeClient(LLMClient):
    provider = "fake"

    def __init__(self, script, **kwargs):
        super().__init__("fake-model", base_delay=0, **kwargs)
        self.script = list(script)
        self.seen: list[list[Message]] = []

    def _request(self, system, messages, schema):
        self.seen.append(list(messages))
        item = self.script.pop(0)
        if isinstance(item, Exception):
            raise item
        return RawResponse(text=item, model="fake-model", prompt_tokens=10, completion_tokens=5)


def test_valid_first_try(tmp_path):
    c = FakeClient(['{"value": 1}'], cache_dir=tmp_path)
    assert c.generate_json("s", "u", Answer) == {"value": 1}
    assert c.stats.calls == 1 and c.stats.retries == 0 and c.stats.total_tokens == 15


def test_retry_on_bad_json_sends_feedback(tmp_path):
    c = FakeClient(["not json", '```json\n{"value": 2}\n```'], cache_dir=tmp_path)
    assert c.generate_json("s", "u", Answer) == {"value": 2}
    second = c.seen[1]
    assert second[1].role == "assistant" and second[1].content == "not json"
    assert "невалидный JSON" in second[2].content
    assert c.stats.retries == 1


def test_retry_on_schema_mismatch(tmp_path):
    c = FakeClient(['{"value": "abc"}', '{"value": 3}'], cache_dir=tmp_path)
    assert c.generate_json("s", "u", Answer) == {"value": 3}
    assert "value" in c.seen[1][2].content


def test_retry_on_transient_then_success(tmp_path):
    c = FakeClient([TransientLLMError("429"), '{"value": 4}'], cache_dir=tmp_path)
    assert c.generate_json("s", "u", Answer) == {"value": 4}
    assert c.stats.calls == 2


def test_gives_up_after_three(tmp_path):
    c = FakeClient(["x", "y", "z", '{"value": 5}'], cache_dir=tmp_path)
    with pytest.raises(LLMError):
        c.generate_json("s", "u", Answer)
    assert c.stats.calls == 3


def test_payment_error_not_retried(tmp_path):
    c = FakeClient([LLMPaymentError("402")], cache_dir=tmp_path)
    with pytest.raises(LLMPaymentError):
        c.generate_json("s", "u", Answer)
    assert c.stats.calls == 1


def test_cache_hit(tmp_path):
    c1 = FakeClient(['{"value": 6}'], cache_dir=tmp_path)
    c1.generate_json("s", "u", Answer)
    c2 = FakeClient([], cache_dir=tmp_path)
    assert c2.generate_json("s", "u", Answer) == {"value": 6}
    assert c2.stats.calls == 0 and c2.stats.cache_hits == 1
    # другой промпт — другой ключ
    c3 = FakeClient(['{"value": 7}'], cache_dir=tmp_path)
    assert c3.generate_json("s", "u2", Answer) == {"value": 7}
