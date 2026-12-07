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
