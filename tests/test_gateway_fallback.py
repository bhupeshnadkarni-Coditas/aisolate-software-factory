"""The model gateway when a paid key runs dry: a 402 sends the call to the next provider at once and the
dry provider is not tried again this run. Fake clients, zero tokens."""
import json
from types import SimpleNamespace

from factory.llm import Gateway


class Dry(Exception):
    status_code = 402


class FakeClient:
    def __init__(self, name, log, fail=None):
        self.name, self.log, self.fail = name, log, fail
        self.chat = SimpleNamespace(completions=SimpleNamespace(create=self.create))

    def create(self, **kw):
        self.log.append(self.name)
        if self.fail:
            raise self.fail("Payment required: insufficient credits")
        return SimpleNamespace(choices=[SimpleNamespace(message=SimpleNamespace(content="ok from " + self.name))],
                               usage=SimpleNamespace(prompt_tokens=10, completion_tokens=2))


def test_a_dry_key_is_skipped_for_the_rest_of_the_run(tmp_path, monkeypatch):
    cfg = {"providers": [{"name": "paid", "base_url": "http://p", "api_keys": ["k"]},
                         {"name": "free", "base_url": "http://f", "api_keys": ["k"]}],
           "models": {"default": {"paid": "m-paid", "free": "m-free"}}, "roles": {"coder": "default"},
           "budgets": {"llm_timeout_s": 5, "llm_retries": 2, "llm_wait_s": 0, "provider_cooldown_s": 300},
           "quota": {}}
    monkeypatch.setattr("factory.llm.OpenAI", lambda **kw: None)
    gw = Gateway(cfg, tmp_path / "calls.jsonl")
    calls = []
    gw.clients = {"paid": [FakeClient("paid", calls, fail=Dry)], "free": [FakeClient("free", calls)]}
    gw.quota.path = tmp_path / "q.json"
    assert gw.chat("coder", [{"role": "user", "content": "x"}]) == "ok from free"
    assert calls == ["paid", "free"]                      # one try on the dry key, no retries, straight on
    assert gw.chat("coder", [{"role": "user", "content": "y"}]) == "ok from free"
    assert calls == ["paid", "free", "free"]              # the dry provider is not touched again
    events = [json.loads(l).get("event", "") for l in (tmp_path / "calls.jsonl").read_text().splitlines()]
    assert any("credit exhausted" in e for e in events)
