#!/usr/bin/env python3
"""图片头部解析（纯标准库，零第三方依赖）：从文件头提取宽高与格式。

供注册表 v2 条目的 width/height/format 元数据与迁移工具使用；
无法解析（非图片 / 文件损坏 / 缺读权限）一律返回 None，调用方按可选字段处理。
"""

import os
import struct

# JPEG SOF（帧开始）标记：SOF0-SOF15，排除 DHT(C4)/JPG(C8)/DAC(CC)
_JPEG_SOF_MARKERS = {
    0xC0,
    0xC1,
    0xC2,
    0xC3,
    0xC5,
    0xC6,
    0xC7,
    0xC9,
    0xCA,
    0xCB,
    0xCD,
    0xCE,
    0xCF,
}


def _jpeg_dimensions(head: bytes) -> dict | None:
    """JPEG：沿段表扫描到第一个 SOF 段读出宽高（部分图片 SOF 不在头部 64 字节内时返回 None）"""
    pos = 2  # 跳过 SOI (FFD8)
    while pos + 9 <= len(head):
        if head[pos] != 0xFF:
            return None
        marker = head[pos + 1]
        if marker == 0xD8 or 0xD0 <= marker <= 0xD7:  # SOI / RSTn：无长度
            pos += 2
            continue
        if marker in (0x01, 0xD9):  # TEM / EOI
            pos += 2
            continue
        if pos + 4 > len(head):
            return None
        seg_len = struct.unpack(">H", head[pos + 2 : pos + 4])[0]
        if seg_len < 2:
            return None
        if marker in _JPEG_SOF_MARKERS and seg_len >= 7:
            height, width = struct.unpack(">HH", head[pos + 5 : pos + 9])
            return {"width": width, "height": height, "format": "jpeg"}
        pos += 2 + seg_len
    return None


def _webp_dimensions(head: bytes) -> dict | None:
    """WebP：RIFF/WEBP 容器，按 VP8 / VP8L / VP8X 三种位流分别解析"""
    chunk = head[12:16]
    if (
        chunk == b"VP8 " and len(head) >= 30
    ):  # 有损：帧头后 2 字节宽 + 2 字节高（14 位有效）
        width = struct.unpack("<H", head[26:28])[0] & 0x3FFF
        height = struct.unpack("<H", head[28:30])[0] & 0x3FFF
        return {"width": width, "height": height, "format": "webp"}
    if (
        chunk == b"VP8L" and len(head) >= 25
    ):  # 无损：签名 0x2F 后 4 字节内各 14 位宽高（均 -1）
        bits = struct.unpack("<I", head[21:25])[0]
        width = (bits & 0x3FFF) + 1
        height = ((bits >> 14) & 0x3FFF) + 1
        return {"width": width, "height": height, "format": "webp"}
    if chunk == b"VP8X" and len(head) >= 30:  # 扩展：24 位宽高（均 -1）
        width = int.from_bytes(head[24:27], "little") + 1
        height = int.from_bytes(head[27:30], "little") + 1
        return {"width": width, "height": height, "format": "webp"}
    return None


_BMP_DIB_SIZES = frozenset({12, 40, 52, 56, 64, 108, 124})
_FORMAT_SNIFF_BYTES = 138  # BMP 文件头 14 + 最大 DIB 头（BITMAPV5HEADER）124


def _valid_bmp_header(head: bytes, total_size: int | None = None) -> bool:
    """严格校验 BMP 文件头 + DIB 头，拒绝只在开头写 'BM' 的文本/伪图片。

    校验：14 字节文件头（bfSize、两个保留字段必须为 0、bfOffBits）、DIB 头长度
    合理且在文件内、像素偏移落在文件内、宽高/平面数/位深/压缩方式合法；
    给了 total_size（读真实文件/上传完整字节）时要求 bfSize 与文件大小一致。
    """
    if len(head) < 26 or not head.startswith(b"BM"):
        return False
    bf_size, reserved1, reserved2, off_bits = struct.unpack_from("<IHHI", head, 2)
    if reserved1 != 0 or reserved2 != 0:
        return False
    dib_size = struct.unpack_from("<I", head, 14)[0]
    if dib_size not in _BMP_DIB_SIZES:
        return False
    header_end = 14 + dib_size
    if len(head) < header_end or bf_size < header_end:
        return False
    if off_bits < header_end or off_bits >= bf_size:
        return False
    if total_size is not None and bf_size != total_size:
        return False
    if dib_size == 12:  # BITMAPCOREHEADER：uint16 宽高/平面/位深
        width, height, planes, bpp = struct.unpack_from("<HHHH", head, 18)
    else:  # BITMAPINFOHEADER 及扩展：int32 宽高 + uint16 平面/位深
        width, height, planes, bpp = struct.unpack_from("<iiHH", head, 18)
    if width <= 0 or height == 0 or planes != 1:
        return False
    if bpp not in (1, 4, 8, 16, 24, 32):
        return False
    if dib_size >= 40:
        compression = struct.unpack_from("<I", head, 30)[0]
        if compression not in (0, 1, 2, 3, 4, 5, 6, 11, 12, 13):
            return False
    return True


def detect_format_bytes(head: bytes, total_size: int | None = None) -> str:
    """按文件头字节判定格式，返回 'png' / 'jpeg' / 'gif' / 'webp' / 'bmp'；认不出返回 ''。

    BMP 需要校验完整文件头 + DIB 头（至少 26 字节，按 DIB 长度最多 138 字节），
    并可用 total_size（完整文件的字节数）核对 bfSize；其它格式只看魔数。
    """
    if head.startswith(b"\x89PNG\r\n\x1a\n"):
        return "png"
    if head.startswith(b"\xff\xd8\xff"):
        return "jpeg"
    if head.startswith((b"GIF87a", b"GIF89a")):
        return "gif"
    if head.startswith(b"RIFF") and head[8:12] == b"WEBP":
        return "webp"
    if head.startswith(b"BM"):
        return "bmp" if _valid_bmp_header(head, total_size) else ""
    return ""


def detect_format(path: str) -> str:
    """只按文件头判定格式，返回 'png' / 'jpeg' / 'gif' / 'webp' / 'bmp'；认不出返回 ''。

    与 `image_dimensions()` 的分工：那个要宽高，只读前 64 字节 —— **JPEG 的 APP0/EXIF
    段经常长于 64 字节**，SOF 落在窗口外时它返回 None（尺寸未知）。但"这是不是 JPEG"
    在头两个字节就定了，不该跟着一起失败。

    实测（2026-11-16，Images 2.6 / chatgpt2api）：静态图回的是 JPEG（`ff d8 ff e0`），
    而调用方按 `.png` 落盘 —— 落盘名与实际字节不符，`/api/image` 会发出错的
    Content-Type。这个函数就是给落盘前校正扩展名用的。
    """
    try:
        with open(path, "rb") as f:
            head = f.read(_FORMAT_SNIFF_BYTES)
            total_size = os.fstat(f.fileno()).st_size
    except OSError:
        return ""
    return detect_format_bytes(head, total_size=total_size)


def image_dimensions(path: str) -> dict | None:
    """返回 {width, height, format}（format 为小写扩展名）；无法解析返回 None。

    只读文件头 64 字节，零依赖、廉价；所有解析失败路径都收敛到 None（不抛异常）。
    """
    try:
        with open(path, "rb") as f:
            head = f.read(64)
    except OSError:
        return None
    if head.startswith(b"\x89PNG\r\n\x1a\n") and len(head) >= 24:
        width, height = struct.unpack(">II", head[16:24])
        return {"width": width, "height": height, "format": "png"}
    if head.startswith(b"\xff\xd8"):
        return _jpeg_dimensions(head)
    if head.startswith((b"GIF87a", b"GIF89a")):
        width, height = struct.unpack("<HH", head[6:10])
        return {"width": width, "height": height, "format": "gif"}
    if head.startswith(b"RIFF") and head[8:12] == b"WEBP":
        return _webp_dimensions(head)
    if head.startswith(b"BM") and len(head) >= 26:
        width, height = struct.unpack("<ii", head[18:26])
        return {"width": width, "height": height, "format": "bmp"}
    return None
