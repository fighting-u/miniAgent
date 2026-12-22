"""QQ 好友私聊的附件下载、资源上传和平台回执校验。"""

import asyncio
import json
import logging
import mimetypes
from datetime import date
from pathlib import Path
from typing import TYPE_CHECKING, Any
from uuid import uuid4

import httpx

from src.channels.base import Attachment
from src.common.attachment import (
    INCOMING_DIR, MAX_FILE_BYTES, MAX_FILES, MAX_TOTAL_BYTES, encode_attachment, inspect_attachment, safe_filename,
)

if TYPE_CHECKING:
    from botpy.http import BotHttp


# 下载地址可能带有临时凭据，诊断日志不记录完整 URL、用户信息或查询参数。
logger = logging.getLogger(__name__)

# QQ 媒体和文件分发域名，前导点用于限制子域边界，每次重定向都重新检查。
MEDIA_DOMAINS = (".nt.qq.com", ".nt.qq.com.cn", ".qpic.cn", ".file.qq.com", ".weiyun.com")

# 仅精确匹配这两个下载主机。好友私聊的普通文件使用 grouptalk.c2c.qq.com。
MEDIA_HOSTS = ("qqbot.ugcimg.cn", "grouptalk.c2c.qq.com")

# 单个文件从请求到收完所有字节的最长秒数，包含重定向。
DOWNLOAD_TIMEOUT = 30

# 允许 QQ 将下载请求转到其他受信媒体节点的最大次数。
MAX_REDIRECTS = 3


class QQAttachmentError(ValueError):
    """供用户查看的附件接收错误，禁止包含地址、凭据和底层异常原文。"""


async def _download(client: httpx.AsyncClient, url: str, path: Path, remaining: int) -> int:
    """检查每个下载目标，将响应流写入本次附件独占的文件。

    Args:
        client (httpx.AsyncClient): 不携带机器人鉴权信息的下载客户端。
        url (str): QQ 附件字段中的地址，可能省略协议。
        path (Path): 本次下载的本地文件路径。
        remaining (int): 这条消息还能接收的字节数。

    Returns:
        int: 实际写入的文件字节数。
    """
    target = httpx.URL(url if "://" in url else "https://" + url.lstrip("/"))
    for redirect_count in range(MAX_REDIRECTS + 1):
        # 第 0 次检查 QQ 下发的原始地址，之后逐跳检查重定向目标。
        reasons: list[str] = []
        if target.scheme != "https":
            reasons.append("协议不是 HTTPS")
        if target.port not in (None, 443):
            reasons.append("端口非 443")
        if target.userinfo:
            reasons.append("地址包含用户凭据")
        if target.host not in MEDIA_HOSTS and not target.host.endswith(MEDIA_DOMAINS):
            reasons.append("域名不在白名单")

        if reasons:
            port = target.port
            if port is None:
                port = {"https": 443, "http": 80}.get(target.scheme)
            logger.warning(
                "QQ 附件下载地址被拒绝：scheme=%s host=%s port=%s redirects=%d reason=%s",
                target.scheme, target.host, port, redirect_count, "、".join(reasons),
            )
            raise QQAttachmentError("下载地址不属于受信任的 QQ 媒体服务")

        async with client.stream("GET", target, follow_redirects=False) as response:
            if response.next_request is not None:
                target = response.next_request.url
                continue
            if response.status_code != 200:
                raise QQAttachmentError(f"下载失败，HTTP 状态码 {response.status_code}")
            if response.headers.get("content-encoding", "identity").lower() != "identity":
                raise QQAttachmentError("下载响应使用了不支持的内容编码")

            # 以收到的字节数为准，防止缺失或错误的 Content-Length 绕过限制。
            size = 0
            with path.open("xb") as output:
                async for chunk in response.aiter_raw():
                    size += len(chunk)
                    if size > MAX_FILE_BYTES:
                        raise QQAttachmentError(f"单个文件超过 {MAX_FILE_BYTES // 1024 ** 2} MiB")
                    if size > remaining:
                        raise QQAttachmentError(f"本条消息的附件合计超过 {MAX_TOTAL_BYTES // 1024 ** 2} MiB")
                    output.write(chunk)
            return size
    raise QQAttachmentError("下载地址重定向次数过多")


async def _accept_download(temporary: Path, path: Path) -> Attachment:
    """在线程中检查文件，校验通过后再将临时文件改为原名。

    Args:
        temporary (Path): 已经接收完毕的临时文件。
        path (Path): 独立收件目录内清理过文件名的最终路径。

    Returns:
        Attachment: 模型和工具可以使用的本地文件引用。
    """
    inspection = asyncio.create_task(asyncio.to_thread(inspect_attachment, temporary))
    try:
        checked = await asyncio.shield(inspection)
    except asyncio.CancelledError:
        # 取消协程无法终止正在解码图片的线程。等它释放文件，Windows 才能清理残片。
        await asyncio.gather(inspection, return_exceptions=True)
        raise

    temporary.rename(path)
    return Attachment(path=path, name=path.name, mime_type=checked.mime_type)


async def download_attachments(files: list[dict[str, Any]]) -> list[Attachment]:
    """依次下载并检查整条消息的附件，任一失败时保留已验收的原件。

    Args:
        files (list[dict[str, Any]]): QQ 网关原始 attachments 列表，仅在渠道内部使用。

    Returns:
        list[Attachment]: 与网关顺序一致的本地附件列表。

    Raises:
        QQAttachmentError: 附件下载或检查失败，错误信息可展示给用户。
    """
    if not isinstance(files, list) or len(files) > MAX_FILES:
        raise QQAttachmentError(f"附件列表无效或超过每条 {MAX_FILES} 个的限制")

    day = INCOMING_DIR / date.today().isoformat()
    if not day.resolve().is_relative_to(INCOMING_DIR):
        raise QQAttachmentError("附件保存目录无效")
    attachments: list[Attachment] = []
    remaining = MAX_TOTAL_BYTES

    # 独立客户端不使用 SDK 的鉴权头，也不继承代理或跨用户的 Cookie。
    async with httpx.AsyncClient(trust_env=False, headers={"Accept-Encoding": "identity"}) as client:
        for index, item in enumerate(files, 1):
            if not isinstance(item, dict) or not isinstance(item.get("url"), str) or not item["url"]:
                raise QQAttachmentError(f"第 {index} 个附件缺少下载地址")

            # 缺省文件名只用声明类型补后缀，能否当作图片由实际内容决定。
            name = item.get("filename")
            if not isinstance(name, str) or not name.strip():
                extension = mimetypes.guess_extension(str(item.get("content_type"))) or ""
                name = f"附件{index}{extension}"
            directory = day / uuid4().hex
            path = directory / safe_filename(name)
            if path.resolve().parent != directory:
                raise QQAttachmentError(f"第 {index} 个附件的文件名无效")

            # 独立目录中只写临时文件。保留扩展名供类型识别，验收完成后再换成用户可见的文件名。
            directory.mkdir(parents=True)
            temporary = directory / f".part{path.suffix}"
            try:
                size = await asyncio.wait_for(_download(client, item["url"], temporary, remaining), DOWNLOAD_TIMEOUT)
                attachment = await _accept_download(temporary, path)
            except (Exception, asyncio.CancelledError) as error:
                # 停止通道时取消下载同样要清理残片，已经交付的文件不在此处删除。
                try:
                    temporary.unlink(missing_ok=True)
                    directory.rmdir()
                except OSError:
                    logger.warning("QQ 下载残片清理失败：index=%s", index)
                if isinstance(error, asyncio.CancelledError):
                    raise
                logger.warning("QQ 附件接收失败：index=%s error=%s", index, type(error).__name__)
                if isinstance(error, QQAttachmentError):
                    reason = str(error)
                elif isinstance(error, (asyncio.TimeoutError, httpx.TimeoutException)):
                    reason = "下载超时"
                else:
                    reason = "下载或文件检查失败"
                raise QQAttachmentError(f"第 {index} 个附件「{path.name}」{reason}") from None

            remaining -= size
            attachments.append(attachment)
    return attachments


def response_field(result: object, field: str) -> str:
    """取出 QQ 确认上传或发消息成功所需的回执，拒绝无内容和错误回包。

    Args:
        result (object): BotHttp 返回的字典，或响应类型带字符集时返回的 JSON 字符串。
        field (str): 上传时检查 file_info，发送时检查消息 id。

    Returns:
        str: 非空的回执字段。缺失时抛出异常，由分发器报告未确认。
    """
    if isinstance(result, str):
        result = json.loads(result)
    value = result.get(field) if isinstance(result, dict) else None
    if not isinstance(value, str) or not value.strip():
        raise RuntimeError(f"QQ 回执缺少 {field}")
    return value


async def upload_attachment(http: "BotHttp", target: str, attachment: Attachment) -> str:
    """复用网关登录的鉴权客户端向当前好友上传本地文件，暂不发消息。

    Args:
        http (BotHttp): 当前 QQ 实例已登录的 HTTP 客户端。
        target (str): 经过原请求目标校验的 QQ 用户 openid。
        attachment (Attachment): 已通过工具路径与文件检查的本地附件。

    Returns:
        str: 仅供本次发送使用的 QQ 媒体凭据 file_info。
    """
    from botpy.http import Route

    # qq-botpy 1.2.1 的 post_c2c_file 只有 url 参数，本地文件直接使用同一路由。
    payload: dict[str, Any] = {
        "file_type": 1 if attachment.is_image else 4,
        "file_data": await asyncio.to_thread(encode_attachment, attachment),
        "srv_send_msg": False,
    }
    if not attachment.is_image:
        payload["file_name"] = safe_filename(attachment.name)
    route = Route("POST", "/v2/users/{openid}/files", openid=target)
    result = await http.request(route, json=payload)
    return response_field(result, "file_info")
