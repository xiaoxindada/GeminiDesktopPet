"""从对话内容里找出可以直接显示的本机图片。"""

from __future__ import annotations

import re
from typing import Optional
from urllib.parse import unquote

_SUFFIX = r"\.(?:png|jpe?g|webp|gif|bmp)"
# 只接受带盘符的绝对路径。对话内容不可信：网络地址会暴露访问行为，
# \\server\share 形式还会让系统自动向对方发送登录凭据，两者都不能去读取。
_LOCAL_PATH = re.compile(
    r'(?:file:/{1,3})?([A-Za-z]:[\\/](?![\\/])[^\x00-\x1f"<>|?*:]+' + _SUFFIX + ")",
    re.IGNORECASE,
)
_MARKDOWN_IMAGE = re.compile(
    # 代码块与行内代码里的图片语法只是文字示例，优先整段匹配并原样保留。
    r"(?P<code>^[ \t]*(?P<fence>`{3,}|~{3,}).*?(?:^[ \t]*(?P=fence)|\Z)|`[^`\n]+`)"
    r"|!\[[^\]\n]*\]\((?:<(?P<angle>[^<>\n]+)>|(?P<plain>[^<>\n]+?" + _SUFFIX + r"))"
    r"(?:[ \t]+\"[^\"\n]*\")?\)"
    # 回复逐字写入时末尾可能只有半截图片语法，先不显示，写完后再出图。
    r"|(?P<partial>!\[[^\]\n]*\]\([^)\n`]*\Z)",
    re.IGNORECASE | re.MULTILINE | re.DOTALL,
)


def local_image_path(target: str) -> Optional[str]:
    """把路径或 file: 地址转成本机图片路径；不是本机图片时返回 None。"""
    target = target.strip()
    if target[:5].lower() == "file:":
        target = unquote(target)
    match = _LOCAL_PATH.fullmatch(target)
    return match.group(1) if match else None


def split_local_images(text: str) -> tuple[str, tuple[str, ...]]:
    """拆出正文里的本机图片，返回（去掉图片语法的正文，图片路径）；其他图片地址保留原文。"""
    if "![" not in text:
        return text, ()
    images: list[str] = []

    def take(match: re.Match[str]) -> str:
        if match["code"] is not None:
            return match[0]
        if match["partial"] is not None:
            return ""
        path = local_image_path(match["angle"] or match["plain"])
        if path is None:
            return match[0]
        images.append(path)
        return ""

    cleaned = _MARKDOWN_IMAGE.sub(take, text)
    if cleaned == text:
        return text, ()
    # 图片通常独占一行，移除后收拢多出来的空行。
    return re.sub(r"\n{3,}", "\n\n", cleaned).strip(), tuple(dict.fromkeys(images))
