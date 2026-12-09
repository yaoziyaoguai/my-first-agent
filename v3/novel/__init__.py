"""First Novel Studio 子包入口（支持 `python -m v3.novel`）。"""

from __future__ import annotations

from v3.novel_cli import main, run_novel_cli
from v3.novel_critic import ChapterAuditReport, CritiqueIssue, audit_chapter_text
from v3.novel_engine import NOVEL_TOOLS, NovelStudioEngine
from v3.novel_export import ExportedBook, export_novel_epub
from v3.novel_ledger import BookMeta, CharacterState, PlotThread, StoryLedger, init_novel_workspace

__all__ = [
    "NOVEL_TOOLS",
    "BookMeta",
    "ChapterAuditReport",
    "CharacterState",
    "CritiqueIssue",
    "ExportedBook",
    "NovelStudioEngine",
    "PlotThread",
    "StoryLedger",
    "audit_chapter_text",
    "export_novel_epub",
    "init_novel_workspace",
    "main",
    "run_novel_cli",
]
