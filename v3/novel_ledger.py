"""长篇连载防吃书账本（Story Continuity, POV Epistemic & Foreshadowing Ledger）与作品脚手架。

核心解决百万字长篇小说的三大崩塌问题：
1. 物理与人际状态吃书：精确追踪每个角色当前所在地点、伤势/状态、持有关键道具、关系变化；
2. 限知视角泄密（POV Leak）：显式区分角色的 `known_facts` 与 `unknown_secrets`，写限知视角章节前
   自动生成认知禁区提示，并供审稿器做交叉泄密扫描；
3. 伏笔烂尾（Chekhov's Gun）：记录每条伏笔钩子的埋设章节、最近推进章节与状态，超期未推进自动预警。
"""

from __future__ import annotations

import json
from dataclasses import asdict, dataclass, field
from pathlib import Path
from typing import Any

from v3.fs import SafeWorkspace


@dataclass(slots=True)
class BookMeta:
    title: str
    genre: str = "长篇小说"
    default_pov: str = "第三人称限知"
    target_min_chars: int = 2500
    target_max_chars: int = 4200
    style_bans: list[str] = field(
        default_factory=lambda: [
            "禁止使用『嘴角勾起一抹弧度』『眼中闪过一丝不易察觉』等网文套话",
            "禁止在章末强行升华点题（如『命运的齿轮开始转动』『一切才刚刚开始』）",
            "坚持动作、器物与潜台词叙事（Show, don't tell），减少直白情绪标签",
        ]
    )


@dataclass(slots=True)
class TimelineEntry:
    chapter: int
    title: str
    story_time: str
    location: str
    pov: str
    summary: str


@dataclass(slots=True)
class CharacterState:
    name: str
    role: str = ""
    location: str = "未知"
    physical_status: str = "正常"
    inventory: list[str] = field(default_factory=list)
    relationships: dict[str, str] = field(default_factory=dict)
    known_facts: list[str] = field(default_factory=list)
    unknown_secrets: list[str] = field(default_factory=list)
    voice_notes: str = ""


@dataclass(slots=True)
class PlotThread:
    thread_id: str
    title: str
    status: str = "planted"  # "planted" | "progressed" | "paid_off" | "dropped"
    planted_chapter: int = 1
    last_touched_chapter: int = 1
    payoff_chapter: int | None = None
    notes: str = ""


class StoryLedger:
    """持久化在 `ledger/story_ledger.json` 的全书连续性状态机。"""

    LEDGER_REL_PATH = "ledger/story_ledger.json"
    BOOK_META_REL_PATH = "book.json"

    def __init__(self, workspace: SafeWorkspace) -> None:
        self.workspace = workspace
        self.timeline: list[TimelineEntry] = []
        self.characters: dict[str, CharacterState] = {}
        self.threads: dict[str, PlotThread] = {}
        self._load_if_exists()

    def load_book_meta(self) -> BookMeta:
        meta_file = self.workspace.root / self.BOOK_META_REL_PATH
        if not meta_file.is_file():
            return BookMeta(title=self.workspace.root.name)
        raw = json.loads(meta_file.read_text(encoding="utf-8"))
        return BookMeta(
            title=str(raw.get("title", self.workspace.root.name)),
            genre=str(raw.get("genre", "长篇小说")),
            default_pov=str(raw.get("default_pov", "第三人称限知")),
            target_min_chars=int(raw.get("target_min_chars", 2500)),
            target_max_chars=int(raw.get("target_max_chars", 4200)),
            style_bans=list(raw.get("style_bans") or ()),
        )

    def _load_if_exists(self) -> None:
        ledger_file = self.workspace.root / self.LEDGER_REL_PATH
        if not ledger_file.is_file():
            return
        raw = json.loads(ledger_file.read_text(encoding="utf-8"))
        self.timeline = [TimelineEntry(**item) for item in raw.get("timeline", ())]
        self.characters = {
            name: CharacterState(**cdata)
            for name, cdata in (raw.get("characters") or {}).items()
        }
        self.threads = {
            tid: PlotThread(**tdata) for tid, tdata in (raw.get("threads") or {}).items()
        }

    def save(self) -> None:
        ordered_timeline = sorted(self.timeline, key=lambda item: item.chapter)
        payload = {
            "timeline": [asdict(item) for item in ordered_timeline],
            "characters": {
                name: asdict(self.characters[name]) for name in sorted(self.characters)
            },
            "threads": {tid: asdict(self.threads[tid]) for tid in sorted(self.threads)},
        }
        content = json.dumps(payload, ensure_ascii=False, indent=2) + "\n"
        self.workspace.write_file(self.LEDGER_REL_PATH, content)

    @property
    def latest_chapter(self) -> int:
        return max((item.chapter for item in self.timeline), default=0)

    def stale_threads(self, *, current_chapter: int, threshold: int = 12) -> list[PlotThread]:
        """找出长期悬置未推进的伏笔钩子，防止长篇写到中后期遗忘前期埋线。"""

        out: list[PlotThread] = []
        for thread in self.threads.values():
            if thread.status in {"planted", "progressed"} and (
                current_chapter - thread.last_touched_chapter >= threshold
            ):
                out.append(thread)
        return sorted(out, key=lambda t: t.last_touched_chapter)

    def apply_update(
        self,
        *,
        timeline_entry: dict[str, Any] | None = None,
        character_updates: list[dict[str, Any]] | None = None,
        thread_updates: list[dict[str, Any]] | None = None,
    ) -> str:
        notes: list[str] = []
        if timeline_entry is not None:
            ch_num = int(timeline_entry["chapter"])
            entry = TimelineEntry(
                chapter=ch_num,
                title=str(timeline_entry.get("title", f"第{ch_num}章")),
                story_time=str(timeline_entry.get("story_time", "未注明")),
                location=str(timeline_entry.get("location", "未注明")),
                pov=str(timeline_entry.get("pov", "")),
                summary=str(timeline_entry["summary"]),
            )
            self.timeline = [t for t in self.timeline if t.chapter != ch_num]
            self.timeline.append(entry)
            self.timeline.sort(key=lambda t: t.chapter)
            notes.append(f"timeline ch.{ch_num}")

        for cup in character_updates or ():
            name = str(cup["name"]).strip()
            if not name:
                raise ValueError("character_updates item requires non-empty 'name'")
            existing = self.characters.get(name) or CharacterState(name=name)
            if "role" in cup:
                existing.role = str(cup["role"])
            if "location" in cup:
                existing.location = str(cup["location"])
            if "physical_status" in cup:
                existing.physical_status = str(cup["physical_status"])
            if "inventory" in cup:
                existing.inventory = [str(x) for x in cup["inventory"]]
            if "relationships" in cup and isinstance(cup["relationships"], dict):
                existing.relationships.update(
                    {str(k): str(v) for k, v in cup["relationships"].items()}
                )
            if "add_known_facts" in cup:
                for fact in cup["add_known_facts"]:
                    s_fact = str(fact)
                    if s_fact not in existing.known_facts:
                        existing.known_facts.append(s_fact)
                    if s_fact in existing.unknown_secrets:
                        existing.unknown_secrets.remove(s_fact)
            if "unknown_secrets" in cup:
                existing.unknown_secrets = [str(x) for x in cup["unknown_secrets"]]
            if "voice_notes" in cup:
                existing.voice_notes = str(cup["voice_notes"])
            self.characters[name] = existing
            notes.append(f"character:{name}")

        for tup in thread_updates or ():
            tid = str(tup["thread_id"]).strip()
            if not tid:
                raise ValueError("thread_updates item requires 'thread_id'")
            status = str(tup.get("status", "planted"))
            if status not in {"planted", "progressed", "paid_off", "dropped"}:
                raise ValueError(f"invalid thread status: {status!r}")
            chapter_ref = int(tup.get("chapter", max(1, self.latest_chapter)))
            existing_t = self.threads.get(tid)
            if existing_t is None:
                existing_t = PlotThread(
                    thread_id=tid,
                    title=str(tup.get("title", tid)),
                    status=status,
                    planted_chapter=chapter_ref,
                    last_touched_chapter=chapter_ref,
                    payoff_chapter=chapter_ref if status == "paid_off" else None,
                    notes=str(tup.get("notes", "")),
                )
            else:
                if "title" in tup:
                    existing_t.title = str(tup["title"])
                existing_t.status = status
                existing_t.last_touched_chapter = max(existing_t.last_touched_chapter, chapter_ref)
                if status == "paid_off":
                    existing_t.payoff_chapter = chapter_ref
                if "notes" in tup:
                    existing_t.notes = str(tup["notes"])
            self.threads[tid] = existing_t
            notes.append(f"thread:{tid}({status})")

        self.save()
        return "Ledger updated: " + (", ".join(notes) if notes else "no-op")

    def compile_chapter_briefing(
        self,
        *,
        target_chapter: int,
        pov_character: str | None = None,
        active_characters: list[str] | None = None,
    ) -> str:
        """在不塞入前几十万字原文的前提下，组装 ~1,500 字高密度章前防吃书简报。"""

        meta = self.load_book_meta()
        lines = [
            f"# 第 {target_chapter} 章 · 动笔前连续性简报（《{meta.title}》）",
            f"- 类型：{meta.genre} · 叙事视角：{pov_character or meta.default_pov} · "
            f"目标字数：{meta.target_min_chars}–{meta.target_max_chars} 字",
        ]

        recent = [t for t in self.timeline if t.chapter < target_chapter][-3:]
        if recent:
            lines.append("\n## 前情紧接（最近章节时间线）")
            for item in recent:
                lines.append(
                    f"- 第{item.chapter}章《{item.title}》[{item.story_time} @ {item.location} | "
                    f"POV:{item.pov or '默认'}]：{item.summary}"
                )
        else:
            lines.append("\n## 前情紧接\n- 当前为开篇章节，尚无前文时间线记录。")

        # 汇聚本章需要关注的角色
        names: list[str] = []
        if pov_character and pov_character in self.characters:
            names.append(pov_character)
        for cname in active_characters or ():
            if cname in self.characters and cname not in names:
                names.append(cname)
        if not names:
            names = list(self.characters.keys())[:6]

        if names:
            lines.append("\n## 出场人物实时状态与腔调约束")
            for cname in names:
                c = self.characters[cname]
                inv = "、".join(c.inventory) if c.inventory else "无特殊携带物"
                rels = (
                    "；".join(f"{k}:{v}" for k, v in c.relationships.items())
                    if c.relationships
                    else "未记录"
                )
                lines.append(
                    f"- **{c.name}**（{c.role or '角色'}）：位置=`{c.location}` · "
                    f"状态=`{c.physical_status}` · 持有物=`{inv}` · 关系=`{rels}`"
                )
                if c.voice_notes:
                    lines.append(f"  - 语言腔调/口癖：{c.voice_notes}")
                if c.known_facts:
                    lines.append(f"  - 当前已知情报：{'；'.join(c.known_facts[-5:])}")

        if pov_character and pov_character in self.characters:
            pov_state = self.characters[pov_character]
            if pov_state.unknown_secrets:
                lines.append(
                    f"\n## ⚠️ 视角认知红线（本章 POV `{pov_character}` 绝对不知情，严禁泄密！）"
                )
                for secret in pov_state.unknown_secrets:
                    lines.append(f"- ❌ 严禁在 {pov_character} 的视角、心理或对白中泄露：{secret}")

        open_threads = [
            t for t in self.threads.values() if t.status in {"planted", "progressed"}
        ]
        if open_threads:
            lines.append("\n## 活跃伏笔与悬念钩子")
            stale_ids = {
                t.thread_id for t in self.stale_threads(current_chapter=target_chapter)
            }
            for t in sorted(open_threads, key=lambda item: item.planted_chapter):
                flag = " ⚠️[长期未推进，建议回声或推进]" if t.thread_id in stale_ids else ""
                lines.append(
                    f"- `{t.thread_id}` {t.title}（第{t.planted_chapter}章埋，最近第"
                    f"{t.last_touched_chapter}章触及）{flag}：{t.notes}"
                )

        anchor_path = self.workspace.root / "style" / "voice_anchor.md"
        if anchor_path.is_file():
            excerpt = anchor_path.read_text(encoding="utf-8", errors="replace").strip()[:900]
            if excerpt:
                lines.append(f"\n## 文风锚点样段（请严格贴合此叙事冷暖度与句法节奏）\n{excerpt}")

        if meta.style_bans:
            lines.append("\n## 文风红线")
            for ban in meta.style_bans:
                lines.append(f"- {ban}")

        return "\n".join(lines)


def init_novel_workspace(
    root: Path,
    *,
    title: str,
    genre: str = "长篇悬疑奇幻",
    default_pov: str = "第三人称限知",
) -> list[str]:
    """一键初始化标准本地长篇小说手稿工程。"""

    root.mkdir(parents=True, exist_ok=True)
    ws = SafeWorkspace(root)
    created: list[str] = []

    for sub in ("world", "characters", "outline", "chapters", "style", "ledger", "exports"):
        (root / sub).mkdir(parents=True, exist_ok=True)

    meta = BookMeta(title=title, genre=genre, default_pov=default_pov)
    if not (root / "book.json").exists():
        ws.write_file("book.json", json.dumps(asdict(meta), ensure_ascii=False, indent=2) + "\n")
        created.append("book.json")

    templates = {
        "style/voice_anchor.md": (
            f"# 《{title}》文风与叙事锚点\n\n"
            "## 核心叙事准则\n"
            "1. 用器物、动作、环境冷暖和人物潜台词承载情绪，克制直白形容词堆砌。\n"
            "2. 对白要有身份摩擦与信息差，不同角色句长、用词习惯必须可辨认。\n"
            "3. 每章结尾留在具体的悬念动作、反常细节或未说完的半句话上，绝不喊口号升华。\n\n"
            "## 黄金文风样段（可替换为你最满意的个人原稿片段）\n"
            "雨是从申时末开始密的。檐角铜铃锈死了半边，风吹过来并不响，只往青石阶上滴黑水。\n"
            "沈渡把湿透的油纸伞靠在门槛外，没有急着进屋，先低头看了眼门槛内侧那道新鲜的泥印——"
            "鞋底窄，前掌重，不是挑夫，是个习惯把重心压在刀柄上的人。\n"
        ),
        "world/world_bible.md": (
            f"# 《{title}》世界观与设定总纲\n\n"
            "- **时代与空间基底**：（在此记录地理格局、核心势力、时代风貌）\n"
            "- **底层规则/代价体系**：（任何特殊能力、权谋或技术都应写明限制与代价，防战力崩坏）\n"
            "- **专有名词与禁忌表**：\n"
        ),
        "outline/master_outline.md": (
            f"# 《{title}》全书主线与分卷大纲\n\n"
            "## 核心戏剧命题（Logline）\n"
            "- 主角是谁、核心执念是什么、面临什么不可调和的外部压力与内部代价？\n\n"
            "## 第一卷：起势（第 1–30 章）\n"
            "- 卷末大高潮与局势翻转点：\n"
            "- 本卷核心伏笔清单：\n"
        ),
    }
    for rel, body in templates.items():
        if not (root / rel).exists():
            ws.write_file(rel, body)
            created.append(rel)

    if not (root / StoryLedger.LEDGER_REL_PATH).exists():
        ledger = StoryLedger(ws)
        ledger.save()
        created.append(StoryLedger.LEDGER_REL_PATH)

    return created
