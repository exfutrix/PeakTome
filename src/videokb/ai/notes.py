"""单视频结构化笔记生成。"""
from __future__ import annotations

from videokb.models import VideoRecord
from .prompts import SINGLE_VIDEO_SYSTEM_PROMPT

CATEGORY_DIRS = {
    "AI与大模型": "01-AI与大模型",
    "AI工具与Agent": "02-AI工具与Agent",
    "Python与开发": "03-Python与开发",
    "职业与行业分析": "04-职业与行业分析",
    "其他学习资料": "00-Inbox-待复核",
}


def build_user_prompt(item: VideoRecord, transcript_text: str) -> str:
    return (
        f"视频标题：{item.title}\n"
        f"作者：{item.author}\n"
        f"来源平台：{item.platform.value}\n"
        f"来源类型：{item.source_type.value}（收藏夹：{item.collection_name}）\n"
        f"原链接：{item.url}\n\n"
        f"带时间戳逐字稿：\n{transcript_text}"
    )


def build_ai_block(data: dict, *, needs_visual: bool = False) -> str:
    visual_notice = (
        "\n> [!warning] 低口播密度提示：本视频口播文字较少，可能包含代码/PPT 画面，建议补充关键帧截图。\n"
        if needs_visual else ""
    )
    core_points_md = "\n".join(f"- {p}" for p in data.get("core_points", []))
    further_md = "\n".join(f"- [ ] {q}" for q in data.get("further_study", []))
    return f"""{visual_notice}
## 一句话结论
{data.get("one_line_takeaway", "")}

## 核心观点与知识点
{core_points_md}

## 工具、代码与实操参数
{data.get("actionable_steps_or_code", "本视频未涉及具体实操步骤或代码")}

## 结构化学习笔记
{data.get("structured_notes", "")}

## 值得进一步研究的问题
{further_md}
"""


def generate_note(item: VideoRecord, transcript_text: str, provider, category_dirs: dict[str, str] | None = None) -> dict:
    """调用 LLM 生成结构化笔记，返回 {category, folder, tags, ai_block}。"""
    dirs = category_dirs or CATEGORY_DIRS
    data = provider.structured_json(
        [
            {"role": "system", "content": SINGLE_VIDEO_SYSTEM_PROMPT},
            {"role": "user", "content": build_user_prompt(item, transcript_text[:24000])},
        ],
        temperature=0.2,
    )
    category = data.get("category", "其他学习资料")
    tags = list(dict.fromkeys(
        ["视频知识库", item.platform.value, category]
        + [str(t).lstrip("#") for t in data.get("tags", [])]
    ))
    return {
        "category": category,
        "folder": dirs.get(category, "00-Inbox-待复核"),
        "tags": tags,
        "ai_block": build_ai_block(data, needs_visual=item.needs_visual),
    }
