from videokb.ai.moc import synthesize_moc
from videokb.ai.notes import generate_note
from videokb.models import Platform, VideoRecord
from videokb.providers.openai_compat import OpenAICompatProvider


class _FakeCompletions:
    def __init__(self):
        self.models = []

    def create(self, **kwargs):
        self.models.append(kwargs.get("model"))

        class _Msg:
            def __init__(self, c):
                self.content = c

        class _Choice:
            def __init__(self, c):
                self.message = _Msg(c)

        class _Resp:
            def __init__(self, c):
                self.choices = [_Choice(c)]

        return _Resp('{"category":"AI与大模型","tags":["RAG"],"one_line_takeaway":"s","core_points":["p"],"actionable_steps_or_code":"c","structured_notes":"n","further_study":["q"]}')


class _FakeChat:
    def __init__(self):
        self.completions = _FakeCompletions()


class _FakeClient:
    def __init__(self):
        self.chat = _FakeChat()


def test_note_uses_note_model_and_moc_uses_moc_model():
    p = OpenAICompatProvider(base_url="https://x", api_key="fake-key", model="model-a", moc_model="model-b")
    fake = _FakeClient()
    p._client = fake

    item = VideoRecord(platform=Platform.YOUTUBE, platform_id="abc", title="T")
    generate_note(item, "transcript", p)
    synthesize_moc("RAG", [("a", "x")], p)

    assert fake.chat.completions.models[0] == "model-a"
    assert fake.chat.completions.models[1] == "model-b"


def test_provider_exception_mapping(monkeypatch):
    import pytest
    import videokb.providers.openai_compat as oc
    from videokb.providers.base import (
        ProviderAuthError,
        ProviderRateLimitError,
        ProviderRequestError,
        ProviderTimeoutError,
    )

    class _FakeAuth(Exception):
        pass

    class _FakeRateLimit(Exception):
        pass

    class _FakeTimeout(Exception):
        pass

    class _FakeConn(Exception):
        pass

    class _FakeStatus(Exception):
        def __init__(self, msg, status_code):
            super().__init__(msg)
            self.status_code = status_code

    monkeypatch.setattr(oc, "AuthenticationError", _FakeAuth)
    monkeypatch.setattr(oc, "RateLimitError", _FakeRateLimit)
    monkeypatch.setattr(oc, "APITimeoutError", _FakeTimeout)
    monkeypatch.setattr(oc, "APIConnectionError", _FakeConn)
    monkeypatch.setattr(oc, "APIStatusError", _FakeStatus)

    p = oc.OpenAICompatProvider(base_url="https://x", api_key="k", model="m")

    class _Completions:
        def __init__(self, exc):
            self.exc = exc
        def create(self, **kw):
            raise self.exc

    class _Chat:
        def __init__(self, exc):
            self.completions = _Completions(exc)

    class _Client:
        def __init__(self, exc):
            self.chat = _Chat(exc)

    p._client = _Client(_FakeRateLimit())
    with pytest.raises(ProviderRateLimitError):
        p.chat([{"role": "user", "content": "hi"}])

    p._client = _Client(_FakeAuth())
    with pytest.raises(ProviderAuthError):
        p.chat([{"role": "user", "content": "hi"}])

    p._client = _Client(_FakeStatus("quota", 402))
    with pytest.raises(ProviderAuthError):
        p.chat([{"role": "user", "content": "hi"}])

    p._client = _Client(_FakeTimeout())
    with pytest.raises(ProviderTimeoutError):
        p.chat([{"role": "user", "content": "hi"}])

    p._client = _Client(_FakeStatus("server", 500))
    with pytest.raises(ProviderRequestError):
        p.chat([{"role": "user", "content": "hi"}])

    p._client = _Client(RuntimeError("boom"))
    with pytest.raises(ProviderRequestError):
        p.chat([{"role": "user", "content": "hi"}])


def test_pipeline_does_not_import_openai():
    from pathlib import Path
    src = Path(__file__).resolve().parent.parent / "src" / "videokb" / "pipeline.py"
    text = src.read_text(encoding="utf-8")
    assert "from openai" not in text
    assert "import openai" not in text
    assert "ProviderAuthError" in text
    assert "ProviderRateLimitError" in text
