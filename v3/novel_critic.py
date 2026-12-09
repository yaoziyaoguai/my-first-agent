"""中文长篇小说『毒舌责编』审校器与连载节奏体检引擎（零幻觉确定性扫描）。

针对中文大模型写小说最致命的三大顽疾做逐行定位与量化诊断：
1. AI 塑料味与网文烂俗套话（五官乱飞、空气凝固、『不是…而是…』高频轰炸、章末喊口号升华）；
2. 叙事节奏失衡（字数缩水偷工减料、对白占比过高沦为干瘪剧本或过低沦为枯燥设定说明书、
   超过 350 字不换行的手机阅读灾难黑块、直白情绪标签密度过高）；
3. 视角认知泄密（POV Leak）：扫描正文是否意外出现了当前限知视角角色 `unknown_secrets` 中的秘密词条。
"""

from __future__ import annotations

import re
from dataclasses import dataclass

_AI_CLICHE_RULES: tuple[tuple[str, re.Pattern[str], str], ...] = (
    (
        "五官套话",
        re.compile(
            r"嘴角勾起一抹|嘴角微微上扬|眼中闪过一丝|眼神中透露出|瞳孔骤然一缩|"
            r"瞳孔猛地一缩|倒吸一口凉气|不易察觉的(?:弧度|笑意|寒芒|冷笑)"
        ),
        "删掉套路化五官微表情，改写为角色手头具体的器物动作或反常停顿",
    ),
    (
        "气氛套话",
        re.compile(
            r"空气仿佛在这一刻凝固|时间仿佛静止|死一般的寂静|一股无形的(?:威压|压力|气场)|"
            r"气氛顿时变得微妙|在这一刻显得格外"
        ),
        "用具体的环境声响（如灯芯爆响、茶水变凉、脚步停驻）替代抽象的『空气凝固』",
    ),
    (
        "直白情绪标签(Tell)",
        re.compile(
            r"感到无比(?:愤怒|悲伤|震惊|恐惧|绝望)|一股莫名的情绪涌上心头|"
            r"心中掀起了惊涛骇浪|内心五味杂陈|百感交集"
        ),
        "避免直接替读者命名情绪，通过生理反应、失手动作或克制的对白留白呈现",
    ),
    (
        "章末强行升华",
        re.compile(
            r"命运的齿轮开始转动|一切才刚刚开始|一场席卷.{1,12}的风暴即将|"
            r"他不知道的是.{0,20}彻底改变|新的篇章即将拉开序幕"
        ),
        "砍掉预告片式旁白升华，让章节直接停在最后一个具体动作、物件或半句对话上",
    ),
)

_NOT_BUT_PATTERN = re.compile(r"不是[^，。！？\n]{1,28}，而是")
_DIALOGUE_SPAN_RE = re.compile(r"[“「『][^”」』\n]*[”」』]")
_CJK_OR_WORD_RE = re.compile(r"[\u4e00-\u9fff]|[A-Za-z0-9]+")


@dataclass(frozen=True, slots=True)
class CritiqueIssue:
    severity: str  # "WARN" | "ERROR"
    category: str
    line: int
    excerpt: str
    suggestion: str


@dataclass(frozen=True, slots=True)
class ChapterAuditReport:
    path: str
    char_count: int
    paragraph_count: int
    dialogue_ratio: float
    long_paragraphs: tuple[int, ...]
    issues: tuple[CritiqueIssue, ...]

    def format_report(self, *, min_chars: int = 2500, max_chars: int = 4200) -> str:
        status_icon = "✅" if not any(i.severity == "ERROR" for i in self.issues) else "⚠️"
        dlg_pct = f"{self.dialogue_ratio * 100:.1f}%"
        lines = [
            f"{status_icon} 章节审校报告：`{self.path}`",
            f"- 有效字数：**{self.char_count}** 字（目标区间 {min_chars}–{max_chars} 字）",
            f"- 段落总数：{self.paragraph_count} 段 · 对白占比：**{dlg_pct}**",
        ]
        if self.char_count < min_chars:
            lines.append(
                f"- ❌ **字数不足预警**：当前仅 {self.char_count} 字，低于单章下限 {min_chars} 字，"
                "存在场景跳帧或梗概化嫌疑，请展开核心冲突场景的动作与对白细节。"
            )
        elif self.char_count > max_chars * 1.25:
            lines.append(
                f"- 💡 字数偏长（{self.char_count} > {max_chars}），注意检查中段是否有重复铺垫。"
            )

        if self.dialogue_ratio < 0.10 and self.char_count > 800:
            lines.append(
                "- 💡 **对白偏少（<10%）**：偏重叙述说明，建议将部分背景转化为人物交锋对白。"
            )
        elif self.dialogue_ratio > 0.72:
            lines.append(
                "- 💡 **对白过密（>72%）**：易产生悬浮剧本感，建议穿插动作、空间走位与停顿。"
            )

        if self.long_paragraphs:
            joined = ", ".join(f"第{ln}行" for ln in self.long_paragraphs[:6])
            lines.append(
                f"- 💡 **大黑块段落**（单段 >320 字）：{joined}，建议按动作转换切分段落。"
            )

        if not self.issues:
            lines.append("- ✨ 未检出明显 AI 套话、陈词滥调或视角泄密。")
        else:
            lines.append(f"\n### 检出 {len(self.issues)} 处待打磨问题")
            for item in self.issues[:25]:
                badge = "❌" if item.severity == "ERROR" else "🔸"
                lines.append(
                    f"- {badge} [{item.category}] 第 {item.line} 行：`{item.excerpt}`\n"
                    f"  → 建议：{item.suggestion}"
                )
            if len(self.issues) > 25:
                lines.append(f"- ... 另有 {len(self.issues) - 25} 处同类问题已省略")

        return "\n".join(lines)


def count_effective_chars(text: str) -> int:
    """统计中文有效字数（汉字按 1 字，英文单词按 1 词，忽略 Markdown 标题符号与空白）。"""

    cleaned_lines = [
        ln for ln in text.splitlines() if not ln.lstrip().startswith("#")
    ]
    body = "\n".join(cleaned_lines)
    return len(_CJK_OR_WORD_RE.findall(body))


def audit_chapter_text(
    path: str,
    text: str,
    *,
    pov_character: str | None = None,
    unknown_secrets: list[str] | None = None,
) -> ChapterAuditReport:
    raw_lines = text.splitlines()
    char_count = count_effective_chars(text)

    paragraphs: list[tuple[int, str]] = []
    for idx, ln in enumerate(raw_lines, start=1):
        stripped = ln.strip()
        if stripped and not stripped.startswith("#"):
            paragraphs.append((idx, stripped))

    total_raw_chars = sum(len(p) for _, p in paragraphs) or 1
    dialogue_chars = sum(
        sum(len(m.group(0)) for m in _DIALOGUE_SPAN_RE.finditer(p))
        for _, p in paragraphs
    )
    dialogue_ratio = min(1.0, dialogue_chars / total_raw_chars)
    long_paragraphs = tuple(ln for ln, p in paragraphs if len(p) > 320)

    issues: list[CritiqueIssue] = []
    not_but_lines: list[tuple[int, str]] = []

    for idx, ln in enumerate(raw_lines, start=1):
        stripped = ln.strip()
        if not stripped or stripped.startswith("#"):
            continue
        for category, pattern, suggestion in _AI_CLICHE_RULES:
            for match in pattern.finditer(stripped):
                snippet = _window_excerpt(stripped, match.start(), match.end())
                issues.append(
                    CritiqueIssue(
                        severity="WARN",
                        category=category,
                        line=idx,
                        excerpt=snippet,
                        suggestion=suggestion,
                    )
                )
        for nb in _NOT_BUT_PATTERN.finditer(stripped):
            not_but_lines.append((idx, _window_excerpt(stripped, nb.start(), nb.end())))

    # 单章允许 1 次自然使用的「不是…而是…」，出现 >=2 次即为典型 AI 排比腔
    if len(not_but_lines) >= 2:
        for ln, snippet in not_but_lines:
            issues.append(
                CritiqueIssue(
                    severity="WARN",
                    category="高频AI句式(不是…而是…)",
                    line=ln,
                    excerpt=snippet,
                    suggestion=(
                        f"本章出现 {len(not_but_lines)} 处『不是…而是…』套路，请直接陈述事实本体"
                    ),
                )
            )

    # 视角认知泄密检测（支持完整短语或以「：/:」分隔的秘密核心词条）
    if pov_character and unknown_secrets:
        for secret in unknown_secrets:
            probes = _extract_secret_probes(secret)
            for idx, ln in enumerate(raw_lines, start=1):
                for probe in probes:
                    if probe in ln:
                        pos = ln.index(probe)
                        issues.append(
                            CritiqueIssue(
                                severity="ERROR",
                                category=f"POV视角泄密({pov_character})",
                                line=idx,
                                excerpt=_window_excerpt(ln, pos, pos + len(probe)),
                                suggestion=(
                                    f"根据防吃书账本，POV 角色『{pov_character}』此时尚不知晓秘密"
                                    f"『{secret}』，请移除上帝视角信息或改写为外部可观察的模糊迹象"
                                ),
                            )
                        )
                        break

    return ChapterAuditReport(
        path=path,
        char_count=char_count,
        paragraph_count=len(paragraphs),
        dialogue_ratio=dialogue_ratio,
        long_paragraphs=long_paragraphs,
        issues=tuple(issues),
    )


def _window_excerpt(line: str, start: int, end: int, pad: int = 14) -> str:
    left = max(0, start - pad)
    right = min(len(line), end + pad)
    prefix = "…" if left > 0 else ""
    suffix = "…" if right < len(line) else ""
    return f"{prefix}{line[left:right]}{suffix}"


def _extract_secret_probes(secret: str) -> list[str]:
    probes: list[str] = []
    cleaned = secret.strip()
    if len(cleaned) >= 4:
        probes.append(cleaned)
    for part in re.split(r"[：:，,；;（）()]", cleaned):
        token = part.strip()
        if len(token) >= 4 and token not in probes:
            probes.append(token)
    return probes
