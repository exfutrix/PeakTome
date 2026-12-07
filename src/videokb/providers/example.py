"""最小示例 Provider：社区开发者照此模板接入新的 AI 供应商。"""
from .base import AIProvider, register_provider


@register_provider
class ExampleProvider(AIProvider):
    name = "example_provider"

    def chat(self, messages, *, temperature=0.2, response_format=None, model=None) -> str:
        raise NotImplementedError("示例 Provider，未实现实际调用。")

    def structured_json(self, messages, *, temperature=0.2) -> dict:
        raise NotImplementedError("示例 Provider，未实现实际调用。")
