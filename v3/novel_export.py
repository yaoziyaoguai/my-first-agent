"""零外部依赖原生 EPUB 3 电子书编译引擎（`chapters/*.md` → 标准 `.epub` 样书）。

让创作者随时一条 `/epub` 命令即可在 15ms 内打包生成排版考究的中文电子书（首行缩进两字符、
舒适行距、完整目录导航），直接发送到 Apple Books / 微信读书 / Kindle 检验真实阅读质感。
"""

from __future__ import annotations

import html
import re
import uuid
import zipfile
from dataclasses import dataclass
from datetime import UTC, datetime

from v3.fs import SafeWorkspace

_CHINESE_BOOK_CSS = """\
body {
  font-family: "Songti SC", "STSong", "Noto Serif CJK SC", serif;
  line-height: 1.85;
  margin: 1.2em 1em;
  color: #1f1f1f;
}
h1 {
  font-size: 1.45em;
  margin: 1.4em 0 1.1em;
  text-align: center;
  font-weight: 600;
}
p {
  text-indent: 2em;
  margin: 0.45em 0;
  text-align: justify;
}
hr {
  border: none;
  text-align: center;
  margin: 1.5em 0;
}
"""


@dataclass(frozen=True, slots=True)
class ExportedBook:
    output_path: str
    chapter_count: int
    total_chars: int


def _parse_markdown_chapter(stem: str, raw_md: str) -> tuple[str, str]:
    title = stem
    paragraphs: list[str] = []
    for raw_line in raw_md.splitlines():
        stripped = raw_line.strip()
        if not stripped:
            continue
        if stripped.startswith("#"):
            heading = stripped.lstrip("#").strip()
            if heading and title == stem:
                title = heading
            continue
        if stripped in {"---", "***", "* * *"}:
            paragraphs.append("<hr/>")
            continue
        escaped = html.escape(stripped)
        escaped = re.sub(r"\*\*(.+?)\*\*", r"<strong>\1</strong>", escaped)
        escaped = re.sub(r"\*(.+?)\*", r"<em>\1</em>", escaped)
        paragraphs.append(f"<p>{escaped}</p>")
    body_html = "\n".join(paragraphs) or "<p>（本章暂无正文）</p>"
    return title, body_html


def export_novel_epub(
    workspace: SafeWorkspace,
    *,
    title: str,
    author: str = "Author",
    output_rel_path: str | None = None,
) -> ExportedBook:
    chapters_dir = workspace.root / "chapters"
    if not chapters_dir.is_dir():
        raise ValueError("chapters/ directory does not exist")

    chapter_files = sorted(p for p in chapters_dir.glob("*.md") if p.is_file())
    if not chapter_files:
        raise ValueError("no Markdown chapters found under chapters/")

    safe_slug = re.sub(r"[^\w\u4e00-\u9fff-]+", "_", title).strip("_") or "manuscript"
    rel_out = output_rel_path or f"exports/{safe_slug}.epub"
    out_parts = workspace.normalize_relative(rel_out)
    out_path = workspace.root.joinpath(*out_parts)
    out_path.parent.mkdir(parents=True, exist_ok=True)

    book_uuid = f"urn:uuid:{uuid.uuid4()}"
    modified_ts = datetime.now(UTC).strftime("%Y-%m-%dT%H:%M:%SZ")
    rendered_chapters: list[tuple[str, str, str]] = []
    total_chars = 0

    for idx, ch_path in enumerate(chapter_files, start=1):
        rel_ch = ch_path.relative_to(workspace.root).as_posix()
        raw_text = ch_path.read_text(encoding="utf-8", errors="replace")
        total_chars += len(re.findall(r"[\u4e00-\u9fff]|[A-Za-z0-9]+", raw_text))
        ch_title, body_html = _parse_markdown_chapter(ch_path.stem, raw_text)
        xhtml_name = f"ch_{idx:04d}.xhtml"
        xhtml_doc = (
            '<?xml version="1.0" encoding="UTF-8"?>\n'
            '<!DOCTYPE html>\n'
            '<html xmlns="http://www.w3.org/1999/xhtml" xml:lang="zh-CN">\n'
            "<head>\n"
            f"  <title>{html.escape(ch_title)}</title>\n"
            '  <link rel="stylesheet" type="text/css" href="style.css"/>\n'
            "</head>\n"
            "<body>\n"
            f"  <!-- source: {html.escape(rel_ch)} -->\n"
            f"  <h1>{html.escape(ch_title)}</h1>\n"
            f"{body_html}\n"
            "</body>\n"
            "</html>\n"
        )
        rendered_chapters.append((xhtml_name, ch_title, xhtml_doc))

    nav_items = "\n".join(
        f'      <li><a href="{fname}">{html.escape(ctitle)}</a></li>'
        for fname, ctitle, _ in rendered_chapters
    )
    nav_xhtml = (
        '<?xml version="1.0" encoding="UTF-8"?>\n'
        '<!DOCTYPE html>\n'
        '<html xmlns="http://www.w3.org/1999/xhtml" '
        'xmlns:epub="http://www.idpf.org/2007/ops" xml:lang="zh-CN">\n'
        "<head>\n"
        f"  <title>{html.escape(title)} · 目录</title>\n"
        '  <link rel="stylesheet" type="text/css" href="style.css"/>\n'
        "</head>\n"
        "<body>\n"
        f"  <h1>{html.escape(title)}</h1>\n"
        '  <nav epub:type="toc" id="toc">\n'
        "    <ol>\n"
        f"{nav_items}\n"
        "    </ol>\n"
        "  </nav>\n"
        "</body>\n"
        "</html>\n"
    )

    manifest_items = [
        '    <item id="css" href="style.css" media-type="text/css"/>',
        '    <item id="nav" href="nav.xhtml" media-type="application/xhtml+xml" properties="nav"/>',
    ]
    spine_items: list[str] = []
    for idx, (fname, _, _) in enumerate(rendered_chapters, start=1):
        item_id = f"ch{idx:04d}"
        manifest_items.append(
            f'    <item id="{item_id}" href="{fname}" media-type="application/xhtml+xml"/>'
        )
        spine_items.append(f'    <itemref idref="{item_id}"/>')

    content_opf = (
        '<?xml version="1.0" encoding="UTF-8"?>\n'
        '<package xmlns="http://www.idpf.org/2007/opf" version="3.0" unique-identifier="pub-id">\n'
        '  <metadata xmlns:dc="http://purl.org/dc/elements/1.1/">\n'
        f'    <dc:identifier id="pub-id">{book_uuid}</dc:identifier>\n'
        f"    <dc:title>{html.escape(title)}</dc:title>\n"
        f"    <dc:creator>{html.escape(author)}</dc:creator>\n"
        "    <dc:language>zh-CN</dc:language>\n"
        f'    <meta property="dcterms:modified">{modified_ts}</meta>\n'
        "  </metadata>\n"
        "  <manifest>\n"
        + "\n".join(manifest_items)
        + "\n  </manifest>\n"
        "  <spine>\n"
        + "\n".join(spine_items)
        + "\n  </spine>\n"
        "</package>\n"
    )

    container_xml = (
        '<?xml version="1.0" encoding="UTF-8"?>\n'
        '<container version="1.0" xmlns="urn:oasis:names:tc:opendocument:xmlns:container">\n'
        "  <rootfiles>\n"
        '    <rootfile full-path="OEBPS/content.opf" '
        'media-type="application/oebps-package+xml"/>\n'
        "  </rootfiles>\n"
        "</container>\n"
    )

    with zipfile.ZipFile(out_path, "w") as zf:
        # EPUB 规范要求首个条目必须是无压缩的 mimetype
        zf.writestr("mimetype", "application/epub+zip", compress_type=zipfile.ZIP_STORED)
        zf.writestr("META-INF/container.xml", container_xml, compress_type=zipfile.ZIP_DEFLATED)
        zf.writestr("OEBPS/style.css", _CHINESE_BOOK_CSS, compress_type=zipfile.ZIP_DEFLATED)
        zf.writestr("OEBPS/nav.xhtml", nav_xhtml, compress_type=zipfile.ZIP_DEFLATED)
        zf.writestr("OEBPS/content.opf", content_opf, compress_type=zipfile.ZIP_DEFLATED)
        for fname, _, doc in rendered_chapters:
            zf.writestr(f"OEBPS/{fname}", doc, compress_type=zipfile.ZIP_DEFLATED)

    return ExportedBook(
        output_path="/".join(out_parts),
        chapter_count=len(rendered_chapters),
        total_chars=total_chars,
    )
