"""Validation and atomic persistence for generated image bytes.

Copied from heige-image/scripts/image_output.py and namespaced for
naked-eye posters. Keeps the same safety guarantees: bounded size,
PNG magic check, chunk validation, CRC verification, atomic writes.
"""

from __future__ import annotations

import base64
import binascii
import ipaddress
import io
import os
import struct
import sys
import tempfile
import unicodedata
import zlib
from pathlib import Path
from urllib.parse import urljoin, urlsplit


MAX_IMAGE_BYTES = 20 * 1024 * 1024
_PNG_MAGIC = b"\x89PNG\r\n\x1a\n"
_ALLOWED_CONTENT_TYPES = {"image/png"}
_PNG_CHANNELS = {0: 1, 2: 3, 3: 1, 4: 2, 6: 4}
_PNG_BIT_DEPTHS = {
    0: {1, 2, 4, 8, 16},
    2: {8, 16},
    3: {1, 2, 4, 8},
    4: {8, 16},
    6: {8, 16},
}
_MAX_PIXELS = 32_000_000
_MAX_DECOMPRESSED_BYTES = 128 * 1024 * 1024


class ImageResponseError(ValueError):
    """The remote response is not a supported, bounded image."""


class OutputPathError(ValueError):
    """The requested output path is unsafe."""


def _validate_png(data: bytes) -> None:
    if not data.startswith(_PNG_MAGIC):
        raise ImageResponseError("响应内容不是有效的 PNG 图片")

    offset = len(_PNG_MAGIC)
    first = True
    width = height = bit_depth = color_type = None
    idat_parts = []
    saw_iend = False
    saw_palette = False
    idat_ended = False
    while offset < len(data):
        if offset + 12 > len(data):
            raise ImageResponseError("PNG chunk 被截断")
        length = struct.unpack(">I", data[offset:offset + 4])[0]
        kind = data[offset + 4:offset + 8]
        end = offset + 12 + length
        if end > len(data):
            raise ImageResponseError("PNG chunk 数据被截断")
        payload = data[offset + 8:offset + 8 + length]
        expected_crc = struct.unpack(">I", data[offset + 8 + length:end])[0]
        if zlib.crc32(kind + payload) != expected_crc:
            raise ImageResponseError("PNG chunk CRC 校验失败")
        if first and kind != b"IHDR":
            raise ImageResponseError("PNG 第一个 chunk 必须是 IHDR")
        first = False

        if kind == b"IHDR":
            if length != 13 or width is not None:
                raise ImageResponseError("PNG IHDR 无效")
            width, height, bit_depth, color_type, compression, filtering, interlace = struct.unpack(
                ">IIBBBBB", payload
            )
            if not width or not height or width * height > _MAX_PIXELS:
                raise ImageResponseError("PNG 尺寸无效或过大")
            if color_type not in _PNG_BIT_DEPTHS or bit_depth not in _PNG_BIT_DEPTHS[color_type]:
                raise ImageResponseError("PNG 颜色类型或位深无效")
            if compression != 0 or filtering != 0 or interlace != 0:
                raise ImageResponseError("PNG 仅支持标准非隔行编码")
        elif kind == b"PLTE":
            if saw_palette or idat_parts or color_type in {0, 4}:
                raise ImageResponseError("PNG PLTE 顺序或颜色类型无效")
            if not length or length % 3 or length > 768:
                raise ImageResponseError("PNG PLTE 长度无效")
            if color_type == 3 and length // 3 > 2 ** bit_depth:
                raise ImageResponseError("PNG 调色板超出位深范围")
            saw_palette = True
        elif kind == b"acTL":
            raise ImageResponseError("PNG 输出不支持动画")
        elif kind == b"IDAT":
            if idat_ended or (color_type == 3 and not saw_palette):
                raise ImageResponseError("PNG IDAT 不连续或缺少调色板")
            if width is None:
                raise ImageResponseError("PNG IDAT 位于 IHDR 之前")
            idat_parts.append(payload)
        elif kind == b"IEND":
            if length != 0 or not idat_parts:
                raise ImageResponseError("PNG IEND 无效或缺少 IDAT")
            if end != len(data):
                raise ImageResponseError("PNG IEND 后存在多余数据")
            saw_iend = True
            break
        elif kind[:1].isupper() and kind not in {b"PLTE"}:
            raise ImageResponseError(f"PNG 包含未知关键 chunk: {kind!r}")
        if idat_parts and kind != b"IDAT":
            idat_ended = True
        offset = end

    if not saw_iend:
        raise ImageResponseError("PNG 缺少 IEND")

    expected_size = ((width * _PNG_CHANNELS[color_type] * bit_depth + 7) // 8 + 1) * height
    if expected_size > _MAX_DECOMPRESSED_BYTES:
        raise ImageResponseError("PNG 解压后数据过大")
    decoder = zlib.decompressobj()
    try:
        decoded = decoder.decompress(b"".join(idat_parts), expected_size + 1)
    except zlib.error as exc:
        raise ImageResponseError(f"PNG IDAT 压缩流无效: {exc}") from exc
    if not decoder.eof or decoder.unused_data or decoder.unconsumed_tail:
        raise ImageResponseError("PNG IDAT 压缩流被截断或包含多余数据")
    if len(decoded) != expected_size:
        raise ImageResponseError("PNG 像素数据长度与 IHDR 不一致")
    row_size = expected_size // height
    if any(decoded[offset] > 4 for offset in range(0, expected_size, row_size)):
        raise ImageResponseError("PNG 扫描行过滤器无效")


def _image_decoder():
    # Lazy import keeps a missing dependency a useful preflight error. Never
    # toggle Pillow's process-wide settings: batches may decode concurrently.
    try:
        from PIL import Image, ImageFile
    except ImportError as exc:
        raise ImageResponseError("需要 Pillow 图片解码器，请执行: python -m pip install -r requirements.txt") from exc
    if ImageFile.LOAD_TRUNCATED_IMAGES:
        raise ImageResponseError("图片解码器必须关闭 LOAD_TRUNCATED_IMAGES")
    return Image


def _decode_png(data: bytes) -> None:
    Image = _image_decoder()
    try:
        with Image.open(io.BytesIO(data), formats=["PNG"]) as decoded:
            # Structural, dimension and decompressed-byte limits were checked
            # before allocation. load(), unlike verify(), decodes every pixel.
            decoded.load()
    except (OSError, ValueError, SyntaxError, Image.DecompressionBombError) as exc:
        raise ImageResponseError("PNG 像素数据无法完整解码") from exc


def validate_image_bytes(
    data: bytes,
    *,
    content_type: str | None = None,
    max_bytes: int = MAX_IMAGE_BYTES,
) -> bytes:
    """Return a complete PNG payload or raise a user-facing validation error."""
    if not data:
        raise ImageResponseError("图片响应为空")
    if len(data) > max_bytes:
        raise ImageResponseError(f"图片响应过大，最大允许 {max_bytes} 字节")

    normalized_type = None
    if content_type is not None:
        normalized_type = content_type.split(";", 1)[0].strip().lower()
        if normalized_type not in _ALLOWED_CONTENT_TYPES:
            raise ImageResponseError(f"不支持的图片 Content-Type: {content_type}")

    _validate_png(data)
    _decode_png(data)
    return data


def validate_image_response(response, *, max_bytes: int = MAX_IMAGE_BYTES) -> bytes:
    """Read and validate a streamed HTTP PNG response with a hard byte limit."""
    content_type = response.headers.get("Content-Type")
    if not content_type:
        raise ImageResponseError("图片响应缺少 Content-Type")
    normalized_type = content_type.split(";", 1)[0].strip().lower()
    if normalized_type not in _ALLOWED_CONTENT_TYPES:
        raise ImageResponseError(f"不支持的图片 Content-Type: {content_type}")
    content_length = response.headers.get("Content-Length")
    if content_length:
        try:
            parsed_length = int(content_length)
        except ValueError as exc:
            raise ImageResponseError("图片响应的 Content-Length 无效") from exc
        if parsed_length < 0:
            raise ImageResponseError("图片响应的 Content-Length 无效")
        if parsed_length > max_bytes:
            raise ImageResponseError(f"图片响应过大，最大允许 {max_bytes} 字节")
    payload = bytearray()
    for chunk in response.iter_bytes():
        if len(payload) + len(chunk) > max_bytes:
            raise ImageResponseError(f"图片响应过大，最大允许 {max_bytes} 字节")
        payload.extend(chunk)
    return validate_image_bytes(
        bytes(payload),
        content_type=content_type,
        max_bytes=max_bytes,
    )


def validate_download_url(url: str) -> None:
    """Require a structurally valid public HTTPS URL without echoing its contents."""
    try:
        parts = urlsplit(url)
        host = parts.hostname
        # urllib validates the port when this property is accessed.
        port = parts.port
    except ValueError as exc:
        raise ImageResponseError("图片下载地址格式无效") from exc
    if parts.scheme != "https":
        raise ImageResponseError("图片下载地址必须使用 https")
    if not host or port == 0:
        raise ImageResponseError("图片下载地址格式无效")
    if host.rstrip(".").lower() == "localhost":
        raise ImageResponseError("图片下载地址指向本机地址，已拒绝")
    try:
        ip = ipaddress.ip_address(host)
    except ValueError:
        return
    check_ip = getattr(ip, "ipv4_mapped", None) or ip
    if (
        check_ip.is_private or check_ip.is_loopback or check_ip.is_link_local
        or check_ip.is_reserved or check_ip.is_multicast or check_ip.is_unspecified
    ):
        raise ImageResponseError("图片下载地址指向内网地址，已拒绝")


def decode_base64_image(b64_data: str, *, max_bytes: int = MAX_IMAGE_BYTES) -> bytes:
    """Bound and validate a base64-encoded PNG before full allocation."""
    max_encoded_len = ((max_bytes + 2) // 3) * 4
    if len(b64_data) > max_encoded_len:
        raise ImageResponseError(f"图片响应过大，最大允许 {max_bytes} 字节")
    try:
        raw = base64.b64decode(b64_data, validate=True)
    except (binascii.Error, ValueError) as exc:
        raise ImageResponseError(f"base64 数据无效: {exc}") from exc
    return validate_image_bytes(raw, max_bytes=max_bytes)


def download_image_bytes(
    url: str,
    *,
    timeout: float = 60,
    max_redirects: int = 5,
    max_bytes: int = MAX_IMAGE_BYTES,
    client_factory=None,
) -> bytes:
    """Download a PNG while validating every redirect hop before sending requests."""
    if client_factory is None:
        import httpx

        def client_factory():
            return httpx.Client(timeout=timeout, follow_redirects=False)

    current_url = url
    with client_factory() as client:
        for _ in range(max_redirects + 1):
            validate_download_url(current_url)
            with client.stream("GET", current_url, follow_redirects=False) as img_resp:
                if img_resp.is_redirect:
                    location = img_resp.headers.get("Location")
                    if not location:
                        raise ImageResponseError("图片下载重定向缺少 Location")
                    current_url = urljoin(current_url, location.strip())
                    continue
                img_resp.raise_for_status()
                return validate_image_response(img_resp, max_bytes=max_bytes)
    raise ImageResponseError(f"图片下载重定向超过上限 ({max_redirects})")


def validate_output_path(output_path: str | Path) -> Path:
    """Validate and prepare a PNG destination before any paid request."""
    try:
        _image_decoder()  # Fail before a provider request if decoding is unavailable.
    except ImageResponseError as exc:
        raise OutputPathError(str(exc)) from exc
    requested = Path(output_path).expanduser()
    if requested.suffix.lower() != ".png":
        raise OutputPathError(f"输出文件必须使用 .png 扩展名: {requested}")
    if requested.is_symlink():
        raise OutputPathError(f"输出路径不能是符号链接: {requested}")

    absolute_parent = Path(os.path.abspath(requested.parent))
    resolved_parent = absolute_parent.resolve(strict=False)
    if resolved_parent != absolute_parent:
        allowed_system_alias = False
        aliases = ("/tmp", "/var/tmp")
        if sys.platform == "darwin":
            aliases += ("/var/folders",)
        for alias_name in aliases:
            alias = Path(alias_name)
            try:
                relative = absolute_parent.relative_to(alias)
                canonical_alias = alias.resolve(strict=True)
            except (OSError, ValueError):
                continue
            if canonical_alias != alias and resolved_parent == canonical_alias / relative:
                allowed_system_alias = True
                break
        if not allowed_system_alias:
            raise OutputPathError(f"输出父目录不能包含符号链接: {requested.parent}")
    absolute_parent.mkdir(parents=True, exist_ok=True)
    real_parent = absolute_parent.resolve(strict=True)
    if real_parent != resolved_parent:
        raise OutputPathError(f"输出父目录不能包含符号链接: {requested.parent}")
    if not real_parent.is_dir():
        raise OutputPathError(f"输出父目录不是目录: {real_parent}")

    output = real_parent / requested.name
    if output.is_symlink():
        raise OutputPathError(f"输出路径不能是符号链接: {output}")
    if output.exists() and not output.is_file():
        raise OutputPathError(f"输出路径不是普通文件: {output}")
    if not os.access(real_parent, os.W_OK | os.X_OK):
        raise OutputPathError(f"输出父目录不可写: {real_parent}")
    return output


def validate_reference_image(data: bytes) -> None:
    """Decode the reference before submitting other paid jobs in the batch."""
    Image = _image_decoder()
    try:
        with Image.open(io.BytesIO(data), formats=["JPEG", "PNG", "WEBP", "GIF"]) as image:
            if image.width * image.height > _MAX_PIXELS:
                raise ImageResponseError("参考图像素数超出限制")
            image.load()
    except (OSError, ValueError, SyntaxError, Image.DecompressionBombError) as exc:
        raise ImageResponseError(f"参考图无法解码: {exc}") from exc


def validate_request(prompt, aspect_ratio, allowed_ratios) -> None:
    if not isinstance(prompt, str) or not prompt.strip():
        raise ValueError("prompt 必须是非空字符串")
    if aspect_ratio not in allowed_ratios:
        raise ValueError(f"aspect_ratio 非法: {aspect_ratio!r}")


# A billable POST can succeed upstream even when a gateway loses the result.
RETRYABLE_STATUS_CODES = {429, 503}


def unknown_outcome(reason: str, response=None) -> dict:
    result = {
        "success": False,
        "outcome_unknown": True,
        "error": f"结果待确认（{reason}）。请求可能已被受理，已停止自动重发，请先核对服务端记录。",
    }
    if response is not None and response.headers.get("x-request-id"):
        result["request_id"] = response.headers["x-request-id"]
    return result


def preflight_batch_outputs(tasks: list) -> list:
    """Validate the entire batch before starting any provider request.

    Return copies with canonical destinations so relative and symlink-parent
    aliases cannot race to overwrite another task's output.
    """
    prepared = []
    seen = set()
    directory_rules = {}
    for index, task in enumerate(tasks):
        if not isinstance(task, dict) or not task.get("output"):
            raise OutputPathError(f"任务 #{index + 1} 缺少 output")
        output = validate_output_path(task["output"])
        stat = output.parent.stat()
        directory = (stat.st_dev, stat.st_ino)
        if directory not in directory_rules:
            # Filename equivalence belongs to the destination filesystem, not the OS.
            with tempfile.NamedTemporaryFile(prefix=".heige-é-", dir=output.parent) as probe:
                probe_path = Path(probe.name)
                directory_rules[directory] = (
                    probe_path.with_name(probe_path.name.swapcase()).exists(),
                    probe_path.with_name(unicodedata.normalize("NFD", probe_path.name)).exists(),
                )
        ignore_case, normalize_unicode = directory_rules[directory]
        name = output.name.casefold() if ignore_case else output.name
        if normalize_unicode:
            name = unicodedata.normalize("NFC", name)
        key = (directory, name)
        if key in seen:
            raise OutputPathError(f"批量输出路径重复: {output}")
        seen.add(key)
        prepared.append({**task, "output": str(output)})
    return prepared


def atomic_write_image(output_path: str | Path, data: bytes) -> Path:
    """Atomically write validated image data without following an output symlink."""
    validate_image_bytes(data)
    output = validate_output_path(output_path)
    real_parent = output.parent

    temp_path: Path | None = None
    try:
        with tempfile.NamedTemporaryFile(
            mode="wb",
            prefix=".HeiGe-poster-lab-",
            dir=real_parent,
            delete=False,
        ) as temp_file:
            temp_path = Path(temp_file.name)
            temp_file.write(data)
            temp_file.flush()
            os.fsync(temp_file.fileno())

        if output.is_symlink():
            raise OutputPathError(f"输出路径不能是符号链接: {output}")
        os.replace(temp_path, output)
        temp_path = None
        return output
    finally:
        if temp_path is not None:
            temp_path.unlink(missing_ok=True)
