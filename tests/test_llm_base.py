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


def test_transient_errors_have_own_budget(tmp_path):
    # 429 пять раз подряд — всё ещё успех (бюджет временных ошибок больше, чем невалидных ответов)
    script = [TransientLLMError("429")] * 5 + ['{"value": 6}']
    c = FakeClient(script, cache_dir=tmp_path)
    assert c.generate_json("s", "u", Answer) == {"value": 6}
    assert c.stats.calls == 6 and c.stats.retries == 5


def test_transient_gives_up(tmp_path):
    c = FakeClient([TransientLLMError("503")] * 10, cache_dir=tmp_path, max_transient_attempts=4)
    with pytest.raises(LLMError):
        c.generate_json("s", "u", Answer)
    assert c.stats.calls == 4


def test_retry_after_is_honoured(tmp_path, monkeypatch):
    slept = []
    monkeypatch.setattr("validator.llm.base.time.sleep", lambda s: slept.append(s))
    c = FakeClient([TransientLLMError("429", retry_after=7.0), '{"value": 1}'], cache_dir=tmp_path)
    c.base_delay = 2.0
    c.generate_json("s", "u", Answer)
    assert 7.0 <= slept[0] <= 7.0 * 1.25


def test_map_parallel_keeps_order_and_limits_concurrency(tmp_path):
    import threading
    import time

    active, peak = [0], [0]
    lock = threading.Lock()

    class Slow(LLMClient):
        provider = "fake"

        def _request(self, system, messages, schema):
            with lock:
                active[0] += 1
                peak[0] = max(peak[0], active[0])
            time.sleep(0.05)
            with lock:
                active[0] -= 1
            return RawResponse(text='{"value": %s}' % messages[0].content, model="m")

    c = Slow("m", cache_dir=tmp_path, use_cache=False, base_delay=0, max_concurrency=3)
    out = c.map(lambda i: c.generate_json("s", str(i), Answer)["value"], list(range(10)))
    assert out == list(range(10))
    assert peak[0] == 3 and c.stats.calls == 10
