"""保留原图，并向所选技能对应的 Markdown 文件追加一条记录。"""

import argparse
import logging
import shutil
from datetime import datetime, timedelta, timezone
from pathlib import Path

from PIL import Image


# 根据脚本位置定位项目根目录，避免不同会话的工作目录影响存档位置。
PROJECT_ROOT: Path = Path(__file__).resolve().parents[2]

# 就业资料保存目录，默认位于项目根目录下。要迁移资料时，将此处改为新目录的绝对路径。
EMPLOYMENT_DIR: Path = PROJECT_ROOT / "就业信息"

# 金融记录和行情原图的保存目录，可独立修改为其他绝对路径。
FINANCE_DIR: Path = PROJECT_ROOT / "金融记录"

# 记录时间和图片文件名统一使用北京时间，不受运行机器所在时区影响。
BEIJING_TIME: timezone = timezone(timedelta(hours=8))


def image_suffix(path: Path) -> str:
    """
    根据图片内容确定归档后缀，避免附件原名缺少后缀或与实际格式不符。

    Args:
        path (Path): 收到的原图路径。

    Returns:
        str: 带前导点的图片扩展名，如 .jpg。
    """
    with Image.open(path) as image:
        if image.format not in ("JPEG", "PNG", "GIF", "WEBP"):
            raise ValueError(f"不支持的图片格式：{path.name}")
        return ".jpg" if image.format == "JPEG" else f".{image.format.lower()}"


def copy_images(images: list[Path], recorded_at: datetime, record_dir: Path) -> list[str]:
    """
    按收到的顺序复制原图，保留原始文件内容。

    Args:
        images (list[Path]): 本条记录的图片路径。
        recorded_at (datetime): 本条记录的北京时间。
        record_dir (Path): 当前记录文件所在目录，原图保存在其 images 子目录。

    Returns:
        list[str]: 相对于记录文件的 Markdown 图片引用。
    """
    # 先检查所有原图，避免后面的附件缺失时只复制了前几张。
    sources = [(path, image_suffix(path)) for path in images]
    image_dir = record_dir / "images"
    image_dir.mkdir(exist_ok=True)

    links: list[str] = []
    index = 0
    for path, suffix in sources:
        # 同一秒可能收到多条消息，独占创建文件，已有的图片继续保留。
        while True:
            index += 1
            target = image_dir / f"{recorded_at:%Y%m%d-%H%M%S}-{index:02d}{suffix}"
            try:
                with path.open("rb") as source, target.open("xb") as output:
                    shutil.copyfileobj(source, output)
                break
            except FileExistsError:
                logging.warning("图片 %s 已存在，尝试下一个序号", target.name)

        links.append(f"![](images/{target.name})")
    return links


def append_record(record_file: Path, text: str, images: list[Path]) -> None:
    """
    将时间、文字和原图引用作为一条记录追加到文件末尾。

    Args:
        record_file (Path): 当前技能对应的固定 Markdown 文件。
        text (str): 用户提供的文字或整理后的摘要。
        images (list[Path]): 按消息顺序排列的原图路径。
    """
    text = text.strip()
    if not text and not images:
        raise ValueError("请提供文字或至少一张图片。")

    recorded_at = datetime.now(BEIJING_TIME)
    record_file.parent.mkdir(parents=True, exist_ok=True)
    sections = ["---", f"## {recorded_at:%Y-%m-%d %H:%M:%S}"]
    if text:
        sections.append(text)
    if images:
        sections.extend(copy_images(images, recorded_at, record_file.parent))

    # 原图全部保存后再一次性追加正文，不读取或重写已有记录。
    with record_file.open("a", encoding="utf-8", newline="\n") as output:
        output.write("\n" + "\n\n".join(sections) + "\n")


def main() -> None:
    """解析单条记录的文字和图片参数，向调用方报告保存结果。"""
    parser = argparse.ArgumentParser(description=__doc__)

    # 每次必须明确选择一个固定文件，避免未指定技能时写错记录。
    target = parser.add_mutually_exclusive_group(required=True)
    target.add_argument("--employment", dest="record_file", action="store_const", const=EMPLOYMENT_DIR / "就业信息.md")
    target.add_argument("--finance", dest="record_file", action="store_const", const=FINANCE_DIR / "金融记录.md")

    parser.add_argument("--text", default="", help="记录正文，支持多行文字")
    parser.add_argument("--image", type=Path, action="append", default=[], help="原图路径，可多次传入")
    args = parser.parse_args()

    try:
        append_record(args.record_file, args.text, args.image)
    except (OSError, ValueError) as error:
        parser.exit(1, f"追加{args.record_file.stem}失败：{error}\n")
    print(f"已记录至 {args.record_file}，附图 {len(args.image)} 张。")


if __name__ == "__main__":
    main()
