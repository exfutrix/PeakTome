from peaktome.ai.moc import synthesize_moc
from peaktome.ai.notes import generate_note
from peaktome.models import Platform, VideoRecord
from peaktome.providers.openai_compat import OpenAICompatProvider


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
    import peaktome.providers.openai_compat as oc
    from peaktome.providers.base import (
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
    src = Path(__file__).resolve().parent.parent / "src" / "peaktome" / "pipeline.py"
    text = src.read_text(encoding="utf-8")
    assert "from openai" not in text
    assert "import openai" not in text
    assert "ProviderAuthError" in text
    assert "ProviderRateLimitError" in text


def test_provider_granular_exception_classification_and_sdk_retries(monkeypatch):
    import pytest
    import peaktome.providers.openai_compat as oc
    from peaktome.providers.base import (
        ProviderBadRequestError,
        ProviderSchemaError,
        ProviderTransientError,
    )

    class _FakeStatus(Exception):
        def __init__(self, msg, status_code):
            super().__init__(msg)
            self.status_code = status_code

    class _FakeConn(Exception):
        pass

    monkeypatch.setattr(oc, "APIStatusError", _FakeStatus)
    monkeypatch.setattr(oc, "APIConnectionError", _FakeConn)

    p = oc.OpenAICompatProvider(base_url="https://x", api_key="k", model="m")
    assert p.sdk_max_retries == 0
    assert p._client.max_retries == 0

    class _Completions:
        def __init__(self, exc=None, content=""):
            self.exc = exc
            self.content = content

        def create(self, **kw):
            if self.exc is not None:
                raise self.exc

            class _Msg:
                def __init__(self, c):
                    self.content = c

            class _Choice:
                def __init__(self, c):
                    self.message = _Msg(c)

            class _Resp:
                def __init__(self, c):
                    self.choices = [_Choice(c)]

            return _Resp(self.content)

    class _Chat:
        def __init__(self, exc=None, content=""):
            self.completions = _Completions(exc=exc, content=content)

    class _Client:
        def __init__(self, exc=None, content=""):
            self.chat = _Chat(exc=exc, content=content)

    p._client = _Client(exc=_FakeStatus("bad request", 400))
    with pytest.raises(ProviderBadRequestError):
        p.chat([{"role": "user", "content": "hi"}])

    p._client = _Client(exc=_FakeStatus("server error", 503))
    with pytest.raises(ProviderTransientError):
        p.chat([{"role": "user", "content": "hi"}])

    p._client = _Client(exc=_FakeConn("conn reset"))
    with pytest.raises(ProviderTransientError):
        p.chat([{"role": "user", "content": "hi"}])

    # structured_json 返回非 dict JSON（如数组）必须抛 ProviderSchemaError
    p._client = _Client(content="[1, 2, 3]")
    with pytest.raises(ProviderSchemaError):
        p.structured_json([{"role": "user", "content": "hi"}])


# ---- Stage 1 Early B：Provider <think> 安全解析与 fail-closed 边界测试 ----

def _make_provider_with_content(content: str | None):
    import peaktome.providers.openai_compat as oc

    class _Msg:
        def __init__(self, c):
            self.content = c

    class _Choice:
        def __init__(self, c):
            self.message = _Msg(c)

    class _Resp:
        def __init__(self, c):
            self.choices = [_Choice(c)]

    class _Completions:
        def __init__(self, c):
            self._c = c

        def create(self, **kw):
            return _Resp(self._c)

    class _Chat:
        def __init__(self, c):
            self.completions = _Completions(c)

    class _Client:
        def __init__(self, c):
            self.chat = _Chat(c)

    p = oc.OpenAICompatProvider(base_url="https://x", api_key="k", model="m")
    p._client = _Client(content)
    return p


def test_strip_leading_think_block_valid_markdown_and_json():
    from peaktome.providers import strip_leading_think_block

    # 1. 标准前导 <think> + JSON（含前导空白与换行）
    raw_json = '  \n<think>\n先分析字幕，草稿 {"draft": 1}\n</think>\n\n{"category": "AI与大模型", "tags": ["RAG"]}'
    assert strip_leading_think_block(raw_json) == '{"category": "AI与大模型", "tags": ["RAG"]}'

    # 2. 前导 UTF-8 BOM + 大小写不敏感 <THINK> + Markdown（保留首行代码缩进）
    raw_md = "\ufeff<THINK>思考步骤</THINK>\n\n    def f():\n        return 1\n"
    assert strip_leading_think_block(raw_md) == "    def f():\n        return 1\n"

    # 3. 同一行紧跟正文
    assert strip_leading_think_block("<think>ok</think> # 标题") == "# 标题"

    # 4. 前导 <think> 清理后，正文中合法讨论 <think> / </think> 的内容完整保留
    raw_meta = "<think>内部推理</think>\n# 推理模型笔记\n\nDeepSeek-R1 使用 `<think>...</think>` 标记思考过程。"
    cleaned = strip_leading_think_block(raw_meta)
    assert cleaned == "# 推理模型笔记\n\nDeepSeek-R1 使用 `<think>...</think>` 标记思考过程。"


def test_strip_leading_think_block_preserves_body_think_mentions():
    from peaktome.providers import strip_leading_think_block

    # 正文 Markdown 中出现 <think>...</think> 或未闭合 <think> 绝不能全局删除或误杀
    md_with_think = "# 提示词工程\n\n推理模型会输出 <think>思维链</think>，若截断可能只剩 <think>。"
    assert strip_leading_think_block(md_with_think) == md_with_think

    # JSON 字符串值中包含 <think> 绝不能被误删
    json_with_think = '{"structured_notes": "讲解 <think>思考过程</think> 与 </think> 解析"}'
    assert strip_leading_think_block(json_with_think) == json_with_think

    # 非 <think> 标签（如 <thinking> / <thinker>）不被误判为畸形 <think>
    other_tag = "<thinking>保留内容</thinking>"
    assert strip_leading_think_block(other_tag) == other_tag

    # 空字符串与纯空白兼容原样返回
    assert strip_leading_think_block("") == ""
    assert strip_leading_think_block("   ") == "   "


def test_strip_leading_think_block_fail_closed_cases():
    import pytest
    from peaktome.providers import ProviderSchemaError, strip_leading_think_block

    bad_inputs = [
        # 未闭合前导 <think>（即使内部包含 JSON 也必须 fail-closed）
        '<think>正在分析 {"category": "AI与大模型"}',
        "  \n<think>推理被截断，没有结束标签",
        # 闭合标签畸形导致未闭合
        "<think>推理内容</think >\n正文",
        "<think>推理内容</thinking>\n正文",
        # 起始标签畸形
        '<think id="1">推理</think>\n正文',
        "<think >推理</think>\n正文",
        "<think/>正文",
        "<think",
        # 前导孤立闭合标签
        "</think>\n正文",
        "</think >\n正文",
        # 块内嵌套 <think> 或畸形闭合标签（歧义）
        "<think>外层 <think>内层</think> 剩余</think>\n正文",
        "<think>外层 </think > 剩余</think>\n正文",
        # 紧随闭合标签后的重复 <think> 或孤立 </think>
        "<think>第一段</think>\n<think>第二段</think>\n正文",
        "<think>第一段</think>\n</think>\n正文",
        # 仅含推理块、无有效正文
        "<think>只有思考没有答案</think>",
        "<think>只有思考没有答案</think>   \r\n\t ",
    ]
    for raw in bad_inputs:
        with pytest.raises(ProviderSchemaError):
            strip_leading_think_block(raw)


def test_provider_chat_and_structured_json_with_think_blocks():
    import pytest
    from peaktome.providers.base import ProviderSchemaError

    # 1. chat() 清理合法前导 <think> 并保留正文中的 <think> 说明
    p = _make_provider_with_content("<think>分析主题</think>\n## 专题指南\n\n文中提到 <think> 标签。")
    out = p.chat([{"role": "user", "content": "hi"}])
    assert out == "## 专题指南\n\n文中提到 <think> 标签。"

    # 2. structured_json() 清理前导 <think>（即使思考中包含伪 JSON，也只解析正文真实 JSON）
    p_json = _make_provider_with_content(
        '<think>草稿 {"category": "错误分类"}</think>\n'
        '{"category": "AI与大模型", "tags": ["RAG"], "structured_notes": "说明 <think> 标签"}'
    )
    parsed = p_json.structured_json([{"role": "user", "content": "hi"}])
    assert parsed["category"] == "AI与大模型"
    assert "<think>" in parsed["structured_notes"]

    # 3. 未闭合 <think> 内含完整 JSON：必须在进入 json_repair 前直接 fail-closed，绝不伪造输出
    p_unclosed = _make_provider_with_content('<think>未闭合 {"category": "AI与大模型", "tags": ["RAG"]}')
    with pytest.raises(ProviderSchemaError):
        p_unclosed.chat([{"role": "user", "content": "hi"}])
    with pytest.raises(ProviderSchemaError):
        p_unclosed.structured_json([{"role": "user", "content": "hi"}])

    # 4. 空响应 / None 内容：chat 兼容返回 ""，structured_json fail-closed
    p_empty = _make_provider_with_content(None)
    assert p_empty.chat([{"role": "user", "content": "hi"}]) == ""
    with pytest.raises(ProviderSchemaError):
        p_empty.structured_json([{"role": "user", "content": "hi"}])

    # 5. 与 generate_note / synthesize_moc 集成验证
    p_note = _make_provider_with_content(
        '<think>梳理要点</think>\n'
        '{"category":"AI与大模型","tags":["RAG"],"one_line_takeaway":"s",'
        '"core_points":["p"],"actionable_steps_or_code":"c",'
        '"structured_notes":"正文提及 <think> 标签","further_study":["q"]}'
    )
    item = VideoRecord(platform=Platform.YOUTUBE, platform_id="think01", title="T")
    note_res = generate_note(item, "transcript", p_note)
    assert note_res["category"] == "AI与大模型"
    assert "正文提及 <think> 标签" in note_res["ai_block"]
    assert "梳理要点" not in note_res["ai_block"]

    p_moc = _make_provider_with_content("<think>整合思路</think>\n# RAG 学习指南\n\n保留 <think> 说明")
    moc_text = synthesize_moc("RAG", [("n1", "body")], p_moc)
    assert moc_text == "# RAG 学习指南\n\n保留 <think> 说明"

    # 6. generate_note 面对未闭合 <think> 必须 fail-closed（绝不利用内部伪 JSON 生成笔记）
    from peaktome.ai.notes import LongVideoConfig
    p_bad_note = _make_provider_with_content(
        '<think>截断草稿 {"category":"AI与大模型","tags":["RAG"],"one_line_takeaway":"fake"}'
    )
    with pytest.raises(ProviderSchemaError):
        generate_note(item, "transcript", p_bad_note, long_video_cfg=LongVideoConfig(chunk_retries=0))


def test_provider_chat_empty_choices_and_invalid_message_raise_schema_error():
    import pytest
    import peaktome.providers.openai_compat as oc
    from peaktome.providers.base import ProviderSchemaError

    def _make_provider(resp_obj):
        class _Completions:
            def create(self, **kw):
                return resp_obj

        class _Chat:
            completions = _Completions()

        class _Client:
            chat = _Chat()

        p = oc.OpenAICompatProvider(base_url="https://x", api_key="k", model="m")
        p._client = _Client()
        return p

    class _EmptyChoicesResp:
        choices = []

    class _NoneChoicesResp:
        choices = None

    class _NoMessageChoice:
        message = None

    class _NoMessageResp:
        choices = [_NoMessageChoice()]

    class _NonStrMsg:
        content = ["not", "a", "string"]

    class _NonStrChoice:
        message = _NonStrMsg()

    class _NonStrResp:
        choices = [_NonStrChoice()]

    for resp in (_EmptyChoicesResp(), _NoneChoicesResp(), _NoMessageResp(), _NonStrResp()):
        p = _make_provider(resp)
        with pytest.raises(ProviderSchemaError):
            p.chat([{"role": "user", "content": "hi"}])
