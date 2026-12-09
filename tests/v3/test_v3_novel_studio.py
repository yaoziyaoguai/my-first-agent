"""First Novel Studio（路线 A：长篇小说与类型连载工作台）全链路验收测试。

验证四大长篇文学核心能力：
1. 防吃书账本（`StoryLedger`）：时间线、人物物理状态/持有物、限知视角认知禁区（`unknown_secrets`）
   以及超期未推进伏笔（`stale_threads`）自动告警；
2. 『毒舌责编』审校器（`audit_chapter_text`）：精准定位五官套话、空气凝固、高频『不是…而是…』、
   章末强行升华，以及限知视角角色的秘密泄密（`ERROR` 级告警）；
3. 端到端连载创作闭环（`NovelStudioEngine`）：
   查章前简报 → 落笔初稿（自动 Git 影子快照 `snap-1`）→ 审校捉套话 →
   `polish_manuscript` 外科手术修句 → `update_story_ledger` 结算章节与伏笔 →
   `export_epub` 打包标准 EPUB 3 电子书 → 一键 `/undo` 毫秒级回退初稿前状态。
"""

from __future__ import annotations

import asyncio
import zipfile
from io import StringIO
from pathlib import Path

from rich.console import Console

from v3.fs import SafeWorkspace
from v3.novel_cli import run_novel_cli
from v3.novel_critic import audit_chapter_text
from v3.novel_engine import NovelStudioEngine
from v3.novel_ledger import StoryLedger, init_novel_workspace
from v3.provider import ScriptedAsyncProvider
from v3.snapshots import GitShadowSnapshots
from v3.types import LLMResponse, ToolCall
from v3.wal import SessionWAL


def test_novel_ledger_briefing_pov_redlines_and_stale_foreshadowing(tmp_path: Path) -> None:
    """验证百万字防吃书账本：认知边界转换（未知→已知）与超期伏笔自动预警。"""

    book_dir = tmp_path / "mist_harbor"
    created = init_novel_workspace(book_dir, title="雾港残卷", genre="古典悬疑奇幻")
    assert "book.json" in created
    assert "style/voice_anchor.md" in created

    ws = SafeWorkspace(book_dir)
    ledger = StoryLedger(ws)
    ledger.apply_update(
        timeline_entry={
            "chapter": 1,
            "title": "黑水檐铃",
            "story_time": "天启三年冬·腊月十四申时",
            "location": "临安雾港·旧漕司",
            "pov": "沈渡",
            "summary": "沈渡查验旧漕司凶案门槛泥印，发现凶手惯用左手短刀，并拾得半枚青铜鱼符。",
        },
        character_updates=[
            {
                "name": "沈渡",
                "role": "旧漕司巡检",
                "location": "临安雾港",
                "physical_status": "左肋旧伤复发，不可久战",
                "inventory": ["油纸伞", "半枚青铜鱼符"],
                "add_known_facts": ["凶手惯用左手短刀"],
                "unknown_secrets": ["幕后主使：漕运使顾长渊私吞了三十万石军粮"],
                "voice_notes": "句短少修饰，习惯先问器物尺寸与时辰，不讲场面客套话",
            }
        ],
        thread_updates=[
            {
                "thread_id": "T001",
                "title": "半枚青铜鱼符的另一半下落",
                "status": "planted",
                "chapter": 1,
                "notes": "鱼符内侧刻有工部火漆暗记",
            }
        ],
    )

    # 第 2 章动笔前简报必须包含左肋旧伤、鱼符持有物，以及严禁泄露顾长渊私吞军粮的红线
    brief_ch2 = ledger.compile_chapter_briefing(target_chapter=2, pov_character="沈渡")
    assert "左肋旧伤复发" in brief_ch2
    assert "半枚青铜鱼符" in brief_ch2
    assert "严禁在 沈渡 的视角、心理或对白中泄露" in brief_ch2
    assert "顾长渊私吞了三十万石军粮" in brief_ch2

    # 假设写到第 16 章仍未触及 T001，简报必须自动标出「长期未推进」预警
    stale = ledger.stale_threads(current_chapter=16, threshold=12)
    assert [t.thread_id for t in stale] == ["T001"]
    brief_ch16 = ledger.compile_chapter_briefing(target_chapter=16, pov_character="沈渡")
    assert "长期未推进" in brief_ch16

    # 当沈渡在第 16 章终于查明真相后，加入 add_known_facts 会自动将该条从 unknown_secrets 移除
    ledger.apply_update(
        character_updates=[
            {
                "name": "沈渡",
                "add_known_facts": ["幕后主使：漕运使顾长渊私吞了三十万石军粮"],
            }
        ],
        thread_updates=[{"thread_id": "T001", "status": "paid_off", "chapter": 16}],
    )
    secret_item = "幕后主使：漕运使顾长渊私吞了三十万石军粮"
    assert secret_item not in ledger.characters["沈渡"].unknown_secrets
    assert ledger.threads["T001"].payoff_chapter == 16


def test_novel_critic_catches_ai_plastic_tells_and_pov_epistemic_leak() -> None:
    """验证毒舌责编审校器精准抓出中文 AI 套话与 POV 限知视角泄密。"""

    bad_draft = (
        "# 第二章 夜审\n\n"
        "堂下烛火摇晃，空气仿佛在这一刻凝固了。\n"
        "沈渡看着眼前的账房先生，嘴角勾起一抹不易察觉的冷笑。\n"
        "这不是一次普通的盘问，而是一场生与死的博弈；他要找的不是账册，而是人心。\n"
        "沈渡盯着那盏残灯，全然不知漕运使顾长渊私吞了三十万石军粮的密账就藏在隔壁暗格。\n"
        "他转身走入夜雨，命运的齿轮开始转动，一切才刚刚开始。\n"
    )
    report = audit_chapter_text(
        "chapters/ch0002.md",
        bad_draft,
        pov_character="沈渡",
        unknown_secrets=["幕后主使：漕运使顾长渊私吞了三十万石军粮"],
    )
    categories = {issue.category for issue in report.issues}
    assert "气氛套话" in categories
    assert "五官套话" in categories
    assert "高频AI句式(不是…而是…)" in categories
    assert "章末强行升华" in categories
    assert "POV视角泄密(沈渡)" in categories
    assert any(issue.severity == "ERROR" for issue in report.issues)


def test_novel_studio_end_to_end_write_audit_polish_epub_and_undo(tmp_path: Path) -> None:
    """端到端走通：init → 简报 → 初稿 → 审校 → 外科润色 → 记账 → EPUB → /undo。"""

    book_dir = tmp_path / "book_e2e"
    buf_init = StringIO()
    rc = asyncio.run(
        run_novel_cli(
            ["init", str(book_dir), "--title", "夜航船", "--genre", "江湖悬疑"],
            console=Console(file=buf_init, force_terminal=False, width=100),
        )
    )
    assert rc == 0
    assert "《夜航船》手稿工程已就绪" in buf_init.getvalue()

    ws = SafeWorkspace(book_dir)
    ledger = StoryLedger(ws)
    state_dir = tmp_path / "novel_state"
    snapshots = GitShadowSnapshots(book_dir, state_dir=state_dir)
    wal = SessionWAL(state_dir / "novel_sessions" / "n1.jsonl", session_id="n1")

    raw_chapter_1 = (
        "# 第一章 渡口残灯\n\n"
        "江雾漫过石阶时，渡口那盏气死风灯刚好烧尽了最后一寸灯芯。\n\n"
        "陆离蹲在缆桩旁，用刀鞘拨开湿冷的芦苇，露出一只缠着铜丝的樟木匣。"
        "“船家，这匣子泡了不止三日。”他头也没抬，声音压在江风里。\n\n"
        "老艄公攥紧竹篙，嘴角勾起一抹不易察觉的弧度：“客官看走眼了，昨夜才退的潮。”\n\n"
        "陆离没有接话，只把拇指按在铜丝断口上——切口发亮，是京营制式火剪刚剪断的新茬。\n"
    )

    provider = ScriptedAsyncProvider(
        # 1) 先查第 1 章动笔前防吃书简报
        LLMResponse(
            content="",
            tool_calls=(ToolCall("n1", "get_chapter_briefing", {"target_chapter": 1}),),
        ),
        # 2) 落笔第 1 章初稿（其中老艄公那句故意含有一处 AI 套话）
        LLMResponse(
            content="",
            tool_calls=(
                ToolCall(
                    "n2",
                    "write_manuscript",
                    {"path": "chapters/ch0001.md", "content": raw_chapter_1},
                ),
            ),
        ),
        # 3) 调『毒舌责编』审校第 1 章
        LLMResponse(
            content="",
            tool_calls=(ToolCall("n3", "audit_chapter", {"path": "chapters/ch0001.md"}),),
        ),
        # 4) 根据审校报告，用 polish_manuscript 外科手术只替换那半句五官套话，不动其余段落！
        LLMResponse(
            content="",
            tool_calls=(
                ToolCall(
                    "n4",
                    "polish_manuscript",
                    {
                        "path": "chapters/ch0001.md",
                        "old_text": "嘴角勾起一抹不易察觉的弧度",
                        "new_text": "指节在竹篙青皮上死死扣出两道白印",
                    },
                ),
                ToolCall(
                    "n5",
                    "update_story_ledger",
                    {
                        "timeline_entry": {
                            "chapter": 1,
                            "title": "渡口残灯",
                            "story_time": "秋分夜亥时",
                            "location": "白沙渡口",
                            "pov": "陆离",
                            "summary": (
                                "陆离在白沙渡口发现缠有京营火剪新茬铜丝的樟木匣，老艄公言辞反常。"
                            ),
                        },
                        "character_updates": [
                            {
                                "name": "陆离",
                                "location": "白沙渡口",
                                "inventory": ["樟木匣"],
                            }
                        ],
                        "thread_updates": [
                            {
                                "thread_id": "T001",
                                "title": "京营制式火剪剪断的樟木匣来源",
                                "status": "planted",
                                "chapter": 1,
                            }
                        ],
                    },
                ),
                ToolCall("n6", "export_epub", {"author": "王锦坤"}),
            ),
        ),
        # 5) 完稿汇报
        LLMResponse(content="第一章《渡口残灯》已完成初稿、去套话打磨、账本入账与 EPUB 样书导出。"),
    )

    engine = NovelStudioEngine(
        workspace=ws,
        ledger=ledger,
        snapshots=snapshots,
        wal=wal,
        provider=provider,
    )
    turn_res = asyncio.run(engine.run_turn("写第一章《渡口残灯》，自检打磨后入账并导出 EPUB"))
    wal.close()

    assert turn_res.snapshot_id == "snap-1"
    final_prose = (book_dir / "chapters" / "ch0001.md").read_text(encoding="utf-8")
    assert "嘴角勾起一抹不易察觉的弧度" not in final_prose
    assert "指节在竹篙青皮上死死扣出两道白印" in final_prose
    assert "京营制式火剪刚剪断的新茬" in final_prose

    # 二次审校确认五官套话已清零
    recheck = audit_chapter_text("chapters/ch0001.md", final_prose)
    assert recheck.issues == ()

    # 验证 EPUB 3 打包结构合规且包含打磨后的正文与中文排版样式
    epub_file = book_dir / "exports" / "夜航船.epub"
    assert epub_file.is_file()
    with zipfile.ZipFile(epub_file, "r") as zf:
        names = zf.namelist()
        assert names[0] == "mimetype"
        assert zf.read("mimetype") == b"application/epub+zip"
        assert "OEBPS/content.opf" in names
        assert "OEBPS/nav.xhtml" in names
        ch_xhtml = zf.read("OEBPS/ch_0001.xhtml").decode("utf-8")
        assert "<h1>第一章 渡口残灯</h1>" in ch_xhtml
        assert "指节在竹篙青皮上死死扣出两道白印" in ch_xhtml

    # 验证平行试稿不满意时一键 /undo 退回动笔前的干净工程
    restored, removed = snapshots.restore("snap-1")
    assert restored.snapshot_id == "snap-1"
    assert "chapters/ch0001.md" in removed
    assert not (book_dir / "chapters" / "ch0001.md").exists()
