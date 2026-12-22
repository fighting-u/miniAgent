"""本地附件的命名、格式识别和校验。渠道自行处理下载、上传和平台凭据。"""

import base64
import mimetypes
import re
from pathlib import Path

from PIL import Image

from src.channels.base import Attachment
from src.config import PROJECT_ROOT


# 收件时还没有绑定会话，发件时再按会话 ID 组织交付目录。
INCOMING_DIR = PROJECT_ROOT / "attachments" / "incoming"
OUTGOING_DIR = PROJECT_ROOT / "attachments" / "outgoing"

# 首版采用单次上传，限制单个文件、每批总字节数和数量，避免图片编码后占用过多内存。
MAX_FILE_BYTES = 5 * 1024 * 1024
MAX_TOTAL_BYTES = 15 * 1024 * 1024
MAX_FILES = 5

# 压缩后的文件很小也可能解码成大图，单独限制像素总数。
MAX_IMAGE_PIXELS = 16_000_000


def safe_filename(name: str) -> str:
    """仅保留文件名，清除路径、控制字符和 Windows 禁用字符。

    Args:
        name (str): 渠道提供的原始文件名，可能为空或包含目录。

    Returns:
        str: 可放入独立收件目录的文件名，缺失时使用“附件”。
    """
    filename = name.replace("\\", "/").rsplit("/", 1)[-1]
    filename = re.sub(r'[<>:"/\\|?*\x00-\x1f\x7f-\x9f]', "_", filename).strip(" .")
    if not filename:
        return "附件"

    # 设备名带扩展名时仍然是保留名，例如 CON.txt。
    if re.fullmatch(r"CON|PRN|AUX|NUL|CONIN[$]|CONOUT[$]|(?:COM|LPT)[1-9¹²³]", filename.split(".", 1)[0].rstrip(), re.I):
        filename = "_" + filename
    return filename


def image_mime_type(data: bytes) -> str | None:
    """根据文件头识别支持的图片格式。

    Args:
        data (bytes): 文件开头的至少 12 字节，或完整图片数据。

    Returns:
        str | None: 已识别的图片 MIME 类型，其他格式返回 None。
    """
    if data.startswith(b"\x89PNG\r\n\x1a\n"):
        return "image/png"
    if data.startswith(b"\xff\xd8\xff"):
        return "image/jpeg"
    if data.startswith((b"GIF87a", b"GIF89a")):
        return "image/gif"
    if data.startswith(b"RIFF") and data[8:12] == b"WEBP":
        return "image/webp"
    return None


def inspect_attachment(path: Path) -> Attachment:
    """校验已落盘的收件或待交付文件，按实际内容区分图片和普通文件。

    Args:
        path (Path): 由调用方解析好的本地绝对路径。

    Returns:
        Attachment: 只保留文件引用，图片数据在真正构造消息时读取。

    Raises:
        OSError: 文件不可读或图片损坏。
        ValueError: 文件类型、大小或解码尺寸不符合限制。
    """
    if not path.is_file():
        raise ValueError("文件不存在或不是普通文件")
    if not 0 < path.stat().st_size <= MAX_FILE_BYTES:
        raise ValueError(f"文件为空或超过 {MAX_FILE_BYTES // 1024 ** 2} MiB")

    with path.open("rb") as source:
        mime_type = image_mime_type(source.read(12))
        if mime_type:
            try:
                with Image.open(source) as image:
                    if image.width * image.height > MAX_IMAGE_PIXELS:
                        raise ValueError(f"图片超过 {MAX_IMAGE_PIXELS} 像素")
                    image.load()
            except Image.DecompressionBombError as error:
                raise ValueError("图片解码尺寸过大") from error
        else:
            # 文件名可以由用户任意指定，不能仅凭 .png 后缀把文件送入视觉模型。
            mime_type = mimetypes.guess_type(path.name)[0]
            if not mime_type or mime_type.startswith("image/"):
                mime_type = "application/octet-stream"

    return Attachment(path=path, name=path.name, mime_type=mime_type)


def encode_attachment(attachment: Attachment) -> str:
    """在实际使用时限量读取文件，为模型输入和渠道上传生成纯 Base64 数据。

    Args:
        attachment (Attachment): 收件或外发检查通过的本地附件。

    Returns:
        str: 不带 Data URL 前缀的 Base64 文本。

    Raises:
        OSError: 等待期间文件已被移走或不可读。
        ValueError: 文件路径已被重定向，或文件大小超出允许范围。
    """
    path = attachment.path
    if path.resolve() != path or not path.is_file():
        raise ValueError("附件已移走或路径已改变")

    # 收件后可能排队，批量发送时也可能等了较久，不能依赖第一次检查时的大小。
    with path.open("rb") as source:
        data = source.read(MAX_FILE_BYTES + 1)
    if not data or len(data) > MAX_FILE_BYTES:
        raise ValueError("附件为空或超过大小限制")
    return base64.b64encode(data).decode("ascii")
