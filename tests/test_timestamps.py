"""Stage 1 Early C.2：可验证来源视频时间戳跳转链接单元测试与端到端集成测试。"""
from __future__ import annotations

import time

import pytest

from peaktome.ai.notes import LongVideoConfig, build_ai_block, generate_note
from peaktome.ai.timestamps import (
    build_platform_timestamp_url,
    build_timestamp_source_index,
    format_display_timestamp,
    is_verified_timestamp,
    linkify_verified_timestamps,
    normalize_timestamps,
    parse_display_timestamp,
    parse_srt_time_to_seconds,
)
from peaktome.knowledge.obsidian import write_note_safely
from peaktome.models import Platform, VideoRecord

SAMPLE_SRT = """1
00:00:10,000 --> 00:00:15,500
开场介绍 RAG 架构。

2
00:01:25,200 --> 00:01:30,800
这里演示递归分块参数设置。

3
01:02:05,000 --> 01:02:10,000
长视频一小时后的总结与压测结论。
"""

YT_ID = "dQw4w9WgXcQ"
BV_ID = "BV1xx411c7mD"
AV_ID = "av170001"
DY_ID = "7000000000000000002"


# ---- 1. 有效来源时间戳（YouTube / Bilibili，含 MM:SS、HH:MM:SS、#序号）----

def test_verified_youtube_and_bilibili_timestamp_links():
    md = (
        "核心要点：开场见 [00:10]，参数演示见 [01:25 #2]，"
        "区间内秒数 [01:28]，一小时后结论见 [01:02:05 #3] 与 [1:02:09]。"
    )
    yt_out = linkify_verified_timestamps(
        md,
        platform=Platform.YOUTUBE,
        platform_id=YT_ID,
        transcript_text=SAMPLE_SRT,
        video_duration=4000,
    )
    assert f"[00:10](https://www.youtube.com/watch?v={YT_ID}&t=10s)" in yt_out
    assert f"[01:25](https://www.youtube.com/watch?v={YT_ID}&t=85s)" in yt_out
    assert f"[01:28](https://www.youtube.com/watch?v={YT_ID}&t=88s)" in yt_out
    assert f"[01:02:05](https://www.youtube.com/watch?v={YT_ID}&t=3725s)" in yt_out
    assert f"[01:02:09](https://www.youtube.com/watch?v={YT_ID}&t=3729s)" in yt_out

    # Bilibili BV 与分 P 保留
    bv_out = linkify_verified_timestamps(
        "参考 [01:25 #2]",
        platform=Platform.BILIBILI,
        platform_id=BV_ID,
        transcript_text=SAMPLE_SRT,
        source_url=f"https://www.bilibili.com/video/{BV_ID}?p=3",
    )
    assert bv_out == f"参考 [01:25](https://www.bilibili.com/video/{BV_ID}?p=3&t=85)"

    # Bilibili av 号（不带分 P）
    av_out = linkify_verified_timestamps(
        "参考 [00:12]",
        platform=Platform.BILIBILI,
        platform_id=AV_ID,
        transcript_text=SAMPLE_SRT,
    )
    assert av_out == f"参考 [00:12](https://www.bilibili.com/video/{AV_ID}?t=12)"


# ---- 2. 无来源时间戳 / LLM 编造时间戳（绝不仅凭 timestamp <= duration 放行）----

def test_unverified_and_hallucinated_timestamps_remain_plain_text():
    # (a) 纯文本逐字稿（无 SRT 时间轴），即使 video_duration=600 也绝不能生成链接
    plain_transcript = "这是一段没有时间轴的纯文本逐字稿，讲了 RAG 原理。"
    md = "关键位置 [00:10] 和 [01:25 #2]"
    out_plain = linkify_verified_timestamps(
        md,
        platform=Platform.YOUTUBE,
        platform_id=YT_ID,
        transcript_text=plain_transcript,
        video_duration=600,
    )
    assert out_plain == md

    # (b) 空逐字稿同样保留纯文本
    assert (
        linkify_verified_timestamps(
            md,
            platform=Platform.YOUTUBE,
            platform_id=YT_ID,
            transcript_text="",
            video_duration=600,
        )
        == md
    )

    # (c) 有 SRT 字幕，但 LLM 编造了字幕空白区间内的时间戳（[05:00] <= duration 4000 但不在任何字幕块内）
    #     以及错误的字幕序号（#999 不存在，#1 与 01:25 不匹配）
    hallucinated = "空白编造 [05:00]，不存在序号 [01:25 #999]，序号时间错配 [01:25 #1]，合法 [01:25 #2]"
    out = linkify_verified_timestamps(
        hallucinated,
        platform=Platform.YOUTUBE,
        platform_id=YT_ID,
        transcript_text=SAMPLE_SRT,
        video_duration=4000,
    )
    assert "[05:00](" not in out and "[05:00]" in out
    assert "[01:25 #999](" not in out and "[01:25 #999]" in out
    assert "[01:25 #1](" not in out and "[01:25 #1]" in out
    assert f"[01:25](https://www.youtube.com/watch?v={YT_ID}&t=85s)" in out


# ---- 3. 超出视频时长的时间戳 ----

def test_timestamps_exceeding_video_duration_are_not_linked():
    # 字幕包含 01:02:05 (3725s)，但视频实际已知时长仅 120 秒 -> 3725s 必须拒绝链接
    md = "前半段 [01:25 #2]，超长异常 [01:02:05 #3]"
    out = linkify_verified_timestamps(
        md,
        platform=Platform.YOUTUBE,
        platform_id=YT_ID,
        transcript_text=SAMPLE_SRT,
        video_duration=120,
    )
    assert f"[01:25](https://www.youtube.com/watch?v={YT_ID}&t=85s)" in out
    assert "[01:02:05 #3](" not in out
    assert "[01:02:05 #3]" in out


# ---- 4. 不支持的平台与错误/缺失视频 ID ----

@pytest.mark.parametrize(
    "platform,platform_id",
    [
        # Douyin：无已验证公开时间戳深链规范 -> 必须保留纯文本
        (Platform.DOUYIN, DY_ID),
        ("douyin", DY_ID),
        # 未知平台与 MOC
        ("moc", "moc_rag"),
        ("vimeo", "123456789"),
        ("", YT_ID),
        # 错误或缺失 YouTube ID（非 11 位或含非法字符）
        (Platform.YOUTUBE, ""),
        (Platform.YOUTUBE, "short"),
        (Platform.YOUTUBE, "too_long_youtube_id_123"),
        (Platform.YOUTUBE, "bad/id?x=11"),
        # 错误或缺失 Bilibili ID（非 BV+10 位或 av+数字）
        (Platform.BILIBILI, ""),
        (Platform.BILIBILI, "BV123"),
        (Platform.BILIBILI, "BV1xx411c7mD_extra"),
        (Platform.BILIBILI, "av_bad"),
        (Platform.BILIBILI, "../escape"),
    ],
)
def test_unsupported_platforms_and_invalid_video_ids_stay_plain_text(platform, platform_id):
    assert build_platform_timestamp_url(platform, platform_id, 85) is None
    md = "关键点 [01:25 #2] 与 [00:10]"
    assert (
        linkify_verified_timestamps(
            md,
            platform=platform,
            platform_id=platform_id,
            transcript_text=SAMPLE_SRT,
            video_duration=4000,
        )
        == md
    )


# ---- 5. 保护已有 Markdown 链接、双链、图片、引用链接与 HTML 注释 ----

def test_existing_markdown_links_and_special_constructs_are_not_corrupted():
    md = "\n".join(
        [
            f"已有链接1：[01:25](https://www.youtube.com/watch?v={YT_ID}&t=85s)",
            "已有链接2：[[01:25]](https://example.com/custom)",
            "带文字链接：[点击跳转 [01:25 #2]](https://example.com/jump)",
            "图片说明：![截图 [01:25]](assets/frame.png)",
            "引用链接：[01:25][ts-ref] 与 [参考 [00:10]][ts-ref]",
            "Obsidian 双链：[[RAG 笔记 [01:25]]] 与 ![[嵌入 [00:10]]]",
            "HTML 注释：<!-- [01:25] 注释内不处理 -->",
            "自动链接：<https://example.com/v?t=[01:25]>",
            r"转义括号：\[01:25\]",
            "[01:25]: https://example.com/ref-def",
            "正常可链：末尾 [01:25 #2]",
        ]
    )
    out = linkify_verified_timestamps(
        md,
        platform=Platform.YOUTUBE,
        platform_id=YT_ID,
        transcript_text=SAMPLE_SRT,
        video_duration=4000,
    )
    lines = out.splitlines()
    # 前 10 行全部原样保留，零改动
    assert lines[:10] == md.splitlines()[:10]
    # 仅最后一行正常时间戳被转换
    assert lines[10] == f"正常可链：末尾 [01:25](https://www.youtube.com/watch?v={YT_ID}&t=85s)"


# ---- 6. 保护围栏代码块与行内代码 ----

def test_code_blocks_and_inline_code_are_untouched():
    md = "\n".join(
        [
            "行内代码 `[01:25]` 和双反引号 ``[01:25 #2]`` 不变，外面 [01:25] 变链接。",
            "```python",
            '# 代码块内 [01:25] 与 [01:25 #2] 必须原样保留',
            'label = "[00:10]"',
            "```",
            "~~~bash",
            'echo "[01:25] [01:02:05 #3]"',
            "~~~",
            "代码块外部 [00:10] 正常转换。",
        ]
    )
    out = linkify_verified_timestamps(
        md,
        platform=Platform.YOUTUBE,
        platform_id=YT_ID,
        transcript_text=SAMPLE_SRT,
        video_duration=4000,
    )
    assert "`[01:25]`" in out
    assert "``[01:25 #2]``" in out
    assert f"外面 [01:25](https://www.youtube.com/watch?v={YT_ID}&t=85s) 变链接。" in out
    assert '# 代码块内 [01:25] 与 [01:25 #2] 必须原样保留' in out
    assert 'label = "[00:10]"' in out
    assert 'echo "[01:25] [01:02:05 #3]"' in out
    assert f"代码块外部 [00:10](https://www.youtube.com/watch?v={YT_ID}&t=10s) 正常转换。" in out


# ---- 7. 重复执行完全幂等 ----

def test_linkify_is_strictly_idempotent():
    md = (
        "## 结构化学习笔记\n"
        "- 要点一 [00:10 #1]\n"
        "- 要点二 [01:25] 与 `[01:25]`\n"
        "- 编造时间 [09:59]\n"
    )
    once = linkify_verified_timestamps(
        md,
        platform=Platform.YOUTUBE,
        platform_id=YT_ID,
        transcript_text=SAMPLE_SRT,
        video_duration=4000,
    )
    twice = linkify_verified_timestamps(
        once,
        platform=Platform.YOUTUBE,
        platform_id=YT_ID,
        transcript_text=SAMPLE_SRT,
        video_duration=4000,
    )
    thrice = linkify_verified_timestamps(
        twice,
        platform=Platform.YOUTUBE,
        platform_id=YT_ID,
        transcript_text=SAMPLE_SRT,
        video_duration=4000,
    )
    assert once != md
    assert twice == once
    assert thrice == once


# ---- 8. 端到端集成：generate_note + write_note_safely 保护手工笔记与原始 SRT 字节不变 ----

def test_end_to_end_note_generation_preserves_srt_bytes_and_manual_edits(tmp_path):
    srt_file = tmp_path / f"{YT_ID}.srt"
    srt_file.write_text(SAMPLE_SRT, encoding="utf-8")
    before_srt_bytes = srt_file.read_bytes()
    before_srt_mtime = srt_file.stat().st_mtime_ns
    time.sleep(0.03)

    class _MockProvider:
        name = "mock"
        model = "mock-v1"

        def structured_json(self, messages, *, temperature=0.2):
            return {
                "category": "AI与大模型",
                "tags": ["RAG", "Super Agent"],
                "core_conclusion": "核心结论见 [00:10]",
                "structured_notes": (
                    "## 分块实战\n\n"
                    "参数设置 [01:25 #2]，编造时间 [08:00]。\n\n"
                    "```python\n# [01:25] 代码内不变\nprint('ok')\n```\n\n"
                    "长视频结尾 [01:02:05 #3]。"
                ),
                "timeline": ["[00:10 #1] 开场", "[01:25 #2] 参数演示"],
                "uncertainties": [],
                "further_study": ["为什么选该参数 [01:28]？"],
            }

    item = VideoRecord(
        platform=Platform.YOUTUBE,
        platform_id=YT_ID,
        title="RAG 深度实战",
        url=f"https://www.youtube.com/watch?v={YT_ID}",
        duration=4000,
    )
    transcript_text = srt_file.read_text(encoding="utf-8")
    result = generate_note(
        item,
        transcript_text,
        _MockProvider(),
        long_video_cfg=LongVideoConfig(direct_max_chars=12000),
    )

    ai_block = result["ai_block"]
    assert f"[00:10](https://www.youtube.com/watch?v={YT_ID}&t=10s)" in ai_block
    assert f"[01:25](https://www.youtube.com/watch?v={YT_ID}&t=85s)" in ai_block
    assert f"[01:02:05](https://www.youtube.com/watch?v={YT_ID}&t=3725s)" in ai_block
    assert f"[01:28](https://www.youtube.com/watch?v={YT_ID}&t=88s)" in ai_block
    # 编造时间戳与代码块内时间戳绝不被链接化
    assert "[08:00](" not in ai_block and "[08:00]" in ai_block
    assert "# [01:25] 代码内不变" in ai_block

    # 原始 SRT 字节与 mtime 100% 不变
    assert srt_file.read_bytes() == before_srt_bytes
    assert srt_file.stat().st_mtime_ns == before_srt_mtime

    # 写入 Obsidian 笔记后，人工批注区的纯文本时间戳 [01:25] 与 manual_lock 均受完整保护
    vault_dir = tmp_path / "vault"
    note_path = vault_dir / "rag.md"
    fm = {
        "platform": item.platform.value,
        "platform_id": item.platform_id,
        "title": item.title,
        "source_url": item.url,
        "tags": result["tags"],
    }
    assert write_note_safely(note_path, fm, ai_block, vault_dir=vault_dir) == "created"
    manual_addition = "\n我的手工记录：我在 [01:25] 处有额外思考，不要改动这里。\n"
    note_path.write_text(note_path.read_text(encoding="utf-8") + manual_addition, encoding="utf-8")

    # 开启 allow_update_ai_zone 刷新 AI 区块：人工批注区原封不动
    assert write_note_safely(note_path, fm, ai_block, allow_update_ai_zone=True, vault_dir=vault_dir) == "updated_ai_zone"
    final_md = note_path.read_text(encoding="utf-8")
    assert "我的手工记录：我在 [01:25] 处有额外思考，不要改动这里。" in final_md

    # 加锁后（manual_lock: true）拒绝任何覆盖
    locked_md = final_md.replace("manual_lock: false", "manual_lock: true")
    note_path.write_text(locked_md, encoding="utf-8")
    assert write_note_safely(note_path, fm, "新内容", allow_update_ai_zone=True, vault_dir=vault_dir) == "skipped_locked"
    assert note_path.read_text(encoding="utf-8") == locked_md


# ---- 9. 边界解析辅助函数验证 ----

def test_timestamp_parsers_and_malformed_cues():
    assert parse_srt_time_to_seconds("00:01:25,999") == 85
    assert parse_srt_time_to_seconds("01:25.100") == 85
    assert parse_srt_time_to_seconds("00:01:65,000") is None
    assert parse_srt_time_to_seconds("01:75:00,000") is None

    assert parse_display_timestamp("01:25") == 85
    assert parse_display_timestamp("1:02:05") == 3725
    assert parse_display_timestamp("01:60") is None
    assert parse_display_timestamp("01:60:00") is None

    # 倒置时间区间字幕块（end < start）必须被忽略，不能作为有效来源
    bad_srt = "1\n00:02:00,000 --> 00:01:00,000\n异常倒置块\n"
    idx = build_timestamp_source_index(bad_srt)
    assert idx.has_verified_cues is False
    assert is_verified_timestamp(90, idx) is False

    # 无 item/transcript_text 直接调用 build_ai_block 保持向后兼容，不生成链接
    raw_block = build_ai_block({"structured_notes": "参考 [01:25]"})
    assert "[01:25](" not in raw_block and "[01:25]" in raw_block


# ---- 10. Goal 2 子批次 A：残缺时间戳修复、连续堆叠收敛与统一格式 ----

def test_format_display_timestamp():
    assert format_display_timestamp(0) == "00:00"
    assert format_display_timestamp(85) == "01:25"
    assert format_display_timestamp(3599) == "59:59"
    assert format_display_timestamp(3600) == "01:00:00"
    assert format_display_timestamp(3725) == "01:02:05"


def test_malformed_and_stacked_timestamps_collapse_and_linkify():
    md = "\n".join(
        [
            "- 连续堆叠（紧邻）：结论见 [00:00:10 #1][00:01:25 #2][01:02:05 #3]",
            "- 连续堆叠（分隔符）：见 [00:01:25 #2]、[01:02:05 #3], [00:00:10 #1]",
            "- 区间字幕序号：机制说明 [00:01:25 #2-#3]",
            "- 漏方括号残缺：门卫过滤 00:01:25 #2",
            "- 漏右方括号残缺：总结 [00:00:10 #1。",
            "- 漏左方括号残缺：结论 01:02:05 #3]",
            "- 首个编造+次个合法：回退选择 [00:01:25 #999][00:01:25 #2]",
            "- 普通时钟不误伤：会议定在 10:30 开始，区间 [00:00 - 01:30] 保留。",
        ]
    )
    out = linkify_verified_timestamps(
        md,
        platform=Platform.BILIBILI,
        platform_id=BV_ID,
        transcript_text=SAMPLE_SRT,
        video_duration=4000,
    )
    lines = out.splitlines()
    assert lines[0] == f"- 连续堆叠（紧邻）：结论见 [00:10](https://www.bilibili.com/video/{BV_ID}?t=10)"
    assert lines[1] == f"- 连续堆叠（分隔符）：见 [01:25](https://www.bilibili.com/video/{BV_ID}?t=85)"
    assert lines[2] == f"- 区间字幕序号：机制说明 [01:25](https://www.bilibili.com/video/{BV_ID}?t=85)"
    assert lines[3] == f"- 漏方括号残缺：门卫过滤 [01:25](https://www.bilibili.com/video/{BV_ID}?t=85)"
    assert lines[4] == f"- 漏右方括号残缺：总结 [00:10](https://www.bilibili.com/video/{BV_ID}?t=10)。"
    assert lines[5] == f"- 漏左方括号残缺：结论 [01:02:05](https://www.bilibili.com/video/{BV_ID}?t=3725)"
    assert lines[6] == f"- 首个编造+次个合法：回退选择 [01:25](https://www.bilibili.com/video/{BV_ID}?t=85)"
    assert lines[7] == "- 普通时钟不误伤：会议定在 10:30 开始，区间 [00:00 - 01:30] 保留。"

    # 幂等性验证
    assert (
        linkify_verified_timestamps(
            out,
            platform=Platform.BILIBILI,
            platform_id=BV_ID,
            transcript_text=SAMPLE_SRT,
            video_duration=4000,
        )
        == out
    )


def test_normalize_timestamps_without_links_and_douyin_fallback():
    md = (
        "- 堆叠 [00:08:34 #269][00:08:36 #270][00:08:38 #271]\n"
        "- 残缺 00:06:00 #190 与超1小时 [1:02:05 #3]\n"
        "- 代码保护 `[00:08:34 #269][00:08:36 #270]`\n"
        "```\n00:06:00 #190\n```\n"
    )
    cleaned = normalize_timestamps(md)
    assert "- 堆叠 [08:34]\n" in cleaned
    assert "- 残缺 [06:00] 与超1小时 [01:02:05]\n" in cleaned
    assert "`[00:08:34 #269][00:08:36 #270]`" in cleaned
    assert "```\n00:06:00 #190\n```" in cleaned
    assert "](" not in cleaned
    # 幂等
    assert normalize_timestamps(cleaned) == cleaned

    # Douyin 平台通过 build_ai_block 也应完成时间戳清洗且不生成链接
    dy_item = VideoRecord(platform=Platform.DOUYIN, platform_id=DY_ID, title="抖音测试")
    block = build_ai_block(
        {"structured_notes": "结论见 [00:08:34 #269][00:08:36 #270]，另见 00:06:00 #190"},
        item=dy_item,
        transcript_text=SAMPLE_SRT,
    )
    assert "[08:34]" in block
    assert "[06:00]" in block
    assert "#269" not in block
    assert "#190" not in block
    assert "](" not in block
