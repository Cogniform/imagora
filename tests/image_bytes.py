"""测试用最小合法位图字节：只用于上传/图片路由的单测，绝不写用户真实目录。

PNG_1X1 是一张真实的 1x1 透明 PNG（文件头 + IHDR/IDAT/IEND 完整可解码）。
`png_bytes(tag)` 追加区分内容用尾巴——魔数校验只看文件头，不同 tag 用来验证
按内容 sha1 去重 / 不同图不互相覆盖。
"""

import base64
import struct

PNG_1X1 = base64.b64decode(
    "iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAQAAAC1HAwCAAAAC0lEQVR42mNk+A8AAQUBAScY42YAAAAASUVORK5CYII="
)

JPEG_HEAD = (
    b"\xff\xd8\xff\xe0" + b"\x00\x10JFIF\x00\x01\x01\x00\x00\x01\x00\x01\x00\x00"
)


def png_bytes(tag: bytes = b"") -> bytes:
    """合法 PNG 文件头 + 唯一尾巴（内容不同但仍是位图）。"""
    return PNG_1X1 + tag


def jpeg_bytes(tag: bytes = b"") -> bytes:
    """JPEG 魔数头 + 尾巴。"""
    return JPEG_HEAD + tag


def bmp_bytes(tag: bytes = b"") -> bytes:
    """真实可解析的最小 1x1 24-bit BMP（14 字节文件头 + 40 字节 DIB + 4 字节像素）。"""
    dib = struct.pack("<IiiHHIIiiII", 40, 1, 1, 1, 24, 0, 4, 0, 0, 0, 0)
    pixels = b"\x00\x00\xff\x00"
    off_bits = 14 + len(dib)
    file_size = off_bits + len(pixels) + len(tag)
    header = b"BM" + struct.pack("<IHHI", file_size, 0, 0, off_bits)
    return header + dib + pixels + tag


BMP_1X1 = bmp_bytes()
