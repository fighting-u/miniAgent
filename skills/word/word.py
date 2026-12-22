"""读取、按段定位修改和预览 .docx。读写只处理文档数据，预览才调用桌面 Word。"""

import argparse
import shutil
import subprocess
from io import BytesIO
from pathlib import Path
from tempfile import TemporaryDirectory
from typing import Iterator
from xml.dom.minidom import Document, Element, Text, parseString
from xml.parsers.expat import ExpatError
from zipfile import BadZipFile, ZipFile


# Word 正文部件及其 XML 命名空间。按 URI 定位节点，不依赖文档使用的前缀。
BODY_PART = "word/document.xml"
WORD_NS = "http://schemas.openxmlformats.org/wordprocessingml/2006/main"

# XML 构造 DOM 的内存开销远高于文件大小，正文和整个包分别限额。
MAX_XML_BYTES = 8 * 1024 * 1024
MAX_PACKAGE_BYTES = 100 * 1024 * 1024


def load_xml(package: ZipFile, name: str) -> Document:
    """
    在构造 DOM 前限制单个 XML 部件的大小并拒绝 DTD。

    Args:
        package (ZipFile): Word 文档包。
        name (str): 需要解析的部件名。

    Returns:
        Document: 保留原命名空间声明及兼容性前缀的 XML 文档。
    """
    if package.getinfo(name).file_size > MAX_XML_BYTES:
        raise ValueError(f"文档部件 {name} 超过 8 MiB。")
    xml = package.read(name)
    if b"<!DOCTYPE" in xml.replace(b"\0", b""):
        raise ValueError("不支持带文档类型声明的部件。")
    return parseString(xml)


def load_document(package: ZipFile) -> Document:
    """
    检查文件包并解析正文，不将任何部件解压到文件系统。

    Args:
        package (ZipFile): 已打开的 Word 文件包。

    Returns:
        Document: 含段落和表格的正文 XML。
    """
    names = package.namelist()
    if BODY_PART not in names or len(set(names)) != len(names):
        raise ValueError("文档缺少正文或包含重名部件，请提供有效的 .docx。")
    if sum(part.file_size for part in package.infolist()) > MAX_PACKAGE_BYTES:
        raise ValueError("文档解压后超过 100 MiB。")
    return load_xml(package, BODY_PART)


def children(parent: Element, name: str) -> Iterator[Element]:
    """
    只遍历指定的直接子元素，避免嵌套表格的段落计入外层单元格。

    Args:
        parent (Element): 查找范围的父节点。
        name (str): 不带命名空间前缀的 Word 元素名。

    Returns:
        Iterator[Element]: 按文档顺序返回匹配元素。
    """
    for node in parent.childNodes:
        if isinstance(node, Element) and node.namespaceURI == WORD_NS and node.localName == name:
            yield node


def paragraphs(document: Document) -> dict[str, Element]:
    """
    为正文段落和表格内段落生成从 1 开始的定位符，空段也占号。

    Args:
        document (Document): 文档正文。

    Returns:
        dict[str, Element]: 例如 P3 表示正文第三段，T1.R2.C3.P1 表示第一个表格第二行第三格首段。
    """
    body = next(children(document.documentElement, "body"), None)
    if body is None:
        raise ValueError("未识别到标准 Word 正文。")

    # 段落和表格分别编号，但输出时仍按文档顺序排列，保留表格与前后标题的关系。
    result: dict[str, Element] = {}
    paragraph_number = 0
    table_number = 0
    for block in body.childNodes:
        if not isinstance(block, Element) or block.namespaceURI != WORD_NS:
            continue
        if block.localName == "p":
            paragraph_number += 1
            result[f"P{paragraph_number}"] = block
            continue
        if block.localName != "tbl":
            continue

        table_number += 1
        for r, row in enumerate(children(block, "tr"), 1):
            for c, cell in enumerate(children(row, "tc"), 1):
                for i, paragraph in enumerate(children(cell, "p"), 1):
                    result[f"T{table_number}.R{r}.C{c}.P{i}"] = paragraph
    return result


def text_parts(paragraph: Element) -> Iterator[tuple[Element, str]]:
    """
    按顺序保留文字与原节点的对应关系，换行和制表符分隔两侧文字。

    Args:
        paragraph (Element): 一个 Word 段落。

    Returns:
        Iterator[tuple[Element, str]]: 文字所在节点及其可见内容。
    """
    for node in paragraph.getElementsByTagNameNS(WORD_NS, "*"):
        if node.localName == "t" and isinstance(node.firstChild, Text):
            yield node, node.firstChild.data
        elif node.localName in ("br", "cr"):
            yield node, "\n"
        elif node.localName == "tab" and node.parentNode.localName == "r":
            yield node, "\t"


def replace_text(paragraph: Element, old: str, new: str) -> str:
    """
    精确修改一处文字。跨多个格式片段时，新文字继承首个命中片段的格式。

    Args:
        paragraph (Element): 目标段落。
        old (str): 段落内唯一出现的原文。
        new (str): 替换后的单行文字，空字符串表示删除。

    Returns:
        str: 修改后的预期段落全文，供另存后核对。
    """
    parts = list(text_parts(paragraph))
    text = "".join(value for _, value in parts)
    start = text.find(old)
    if not old or start == -1 or start != text.rfind(old):
        raise ValueError("原文为空、未找到或出现多次，请核对定位符并给出唯一原文。")
    if any(ord(char) < 32 for char in old + new):
        raise ValueError("请分段修改，不支持在替换参数中使用换行或制表符。")

    # 只改命中范围内的文字，保留图片、书签、段落样式和命中范围外的格式。
    end = start + len(old)
    offset = 0
    for node, value in parts:
        if offset < end and offset + len(value) > start:
            prefix = value[:max(0, start - offset)]
            suffix = value[end - offset:]
            node.firstChild.data = prefix + (new if offset <= start else "") + suffix
            node.setAttribute("xml:space", "preserve")
        offset += len(value)
    return text[:start] + new + text[end:]


def save_copy(package: ZipFile, document: Document, changes: list[list[str]], output: Path) -> None:
    """
    按顺序应用修改，重新打开生成的文件包校验每个修改过的段落，确认后才写入新文件。

    Args:
        package (ZipFile): 原文件包，除正文外的部件按原字节复制。
        document (Document): 解析后的正文。
        changes (list[list[str]]): 每项依次是定位符、原文和新文字。
        output (Path): 新的 .docx 路径，禁止覆盖已有文件。

    Returns:
        None: 成功后输出交付路径。
    """
    if output.suffix.lower() != ".docx":
        raise ValueError("请指定新的 .docx 文件名。")
    index = paragraphs(document)
    expected: dict[str, str] = {}
    for location, old, new in changes:
        if location not in index:
            raise ValueError(f"未找到段落 {location}。")
        expected[location] = replace_text(index[location], old, new)

    buffer = BytesIO()
    with ZipFile(buffer, "w") as copy:
        for part in package.infolist():
            data = document.toxml(encoding="utf-8") if part.filename == BODY_PART else package.read(part)
            copy.writestr(part, data)

    with ZipFile(buffer) as copy, load_document(copy) as reopened:
        saved = paragraphs(reopened)
        for location, text in expected.items():
            if "".join(value for _, value in text_parts(saved[location])) != text:
                raise ValueError(f"另存后 {location} 的内容与预期不符。")

    output.parent.mkdir(parents=True, exist_ok=True)
    with output.open("xb") as file:
        file.write(buffer.getbuffer())
    print(f"已回读核对 {len(expected)} 个段落，另存至 {output.resolve()}")


def preview(package: ZipFile, page: int, output: Path) -> None:
    """
    调用只读 Word 导出单页 PDF，再用 Poppler 转成 PNG，临时文件随操作结束清理。

    Args:
        package (ZipFile): 已检查过的 .docx 文件包。
        page (int): 要预览的页码，从 1 开始。
        output (Path): 新的 PNG 文件路径。

    Returns:
        None: 成功后输出图片路径。缺少渲染工具时明确报错，不生成替代图片。
    """
    if page < 1 or output.suffix.lower() != ".png":
        raise ValueError("预览需要正整数页码和新的 .png 输出路径。")
    converter = shutil.which("pdftoppm")
    if not converter:
        raise FileNotFoundError("未找到 Poppler 的 pdftoppm，无法生成预览。")

    # 跳过含宏、嵌入对象或外部资源的文档。普通超链接可以保留，预览时不跟随。
    for name in package.namelist():
        part = name.lower()
        if part.endswith("vbaproject.bin") or part.startswith(("word/activex/", "word/embeddings/")):
            raise ValueError("文档包含宏或嵌入对象，已跳过预览。")
        if part.endswith(".rels"):
            with load_xml(package, name) as links:
                for link in links.getElementsByTagNameNS("*", "Relationship"):
                    external = link.getAttribute("TargetMode").lower() == "external"
                    if external and not link.getAttribute("Type").endswith("/hyperlink"):
                        raise ValueError("文档引用外部资源，已跳过预览。")

    output.parent.mkdir(parents=True, exist_ok=True)
    with TemporaryDirectory(dir=output.parent) as folder:
        prefix = Path(folder).resolve() / "page"
        pdf = prefix.with_suffix(".pdf")
        script = Path(__file__).with_name("export_page.ps1")
        subprocess.run(["powershell.exe", "-NoProfile", "-NonInteractive", "-File", script,
                        Path(package.filename).resolve(), pdf, str(page)], check=True)
        subprocess.run([converter, "-png", "-singlefile", "-scale-to", "1800", pdf, prefix], check=True)
        image = prefix.with_suffix(".png").read_bytes()
        with output.open("xb") as file:
            file.write(image)
    print(f"第 {page} 页预览已保存至 {output.resolve()}")


def main() -> None:
    """
    解析命令行参数，读取指定文档并执行一次操作。

    Returns:
        None: 读取时输出段落定位符和文字，编辑或预览时输出已生成的文件路径。
    """
    parser = argparse.ArgumentParser(description=__doc__)
    commands = parser.add_subparsers(dest="action", required=True)
    read = commands.add_parser("read", help="读取正文和表格，可按关键词筛选")
    read.add_argument("source", type=Path)
    read.add_argument("--find", default="")
    edit = commands.add_parser("edit", help="按定位符修改并另存")
    edit.add_argument("source", type=Path)
    edit.add_argument("output", type=Path)
    edit.add_argument("--replace", nargs=3, action="append", required=True, metavar=("定位符", "原文", "新文字"))
    render = commands.add_parser("preview", help="通过 Word 和 Poppler 渲染一页")
    render.add_argument("source", type=Path)
    render.add_argument("output", type=Path)
    render.add_argument("--page", type=int, required=True)

    args = parser.parse_args()
    if args.source.suffix.lower() != ".docx":
        parser.error("仅支持 .docx 文件。")
    try:
        with ZipFile(args.source) as package, load_document(package) as document:
            if args.action == "read":
                for location, paragraph in paragraphs(document).items():
                    text = "".join(value for _, value in text_parts(paragraph))
                    if text and args.find in text:
                        print(f"{location}\t{text}")
            elif args.action == "edit":
                save_copy(package, document, args.replace, args.output)
            else:
                preview(package, args.page, args.output)
    except (OSError, BadZipFile, ExpatError, ValueError, subprocess.CalledProcessError) as error:
        parser.exit(1, f"Word 处理失败：{error}\n")


if __name__ == "__main__":
    main()
