"""Txt 配置。"""

from ._helpers import _get_list

__all__ = [
    "TXT_ENCODING_CANDIDATES",
]

# ============ TXT 纯文本 ============
# 编码候选：逐个尝试，全部失败才报错。
# 不允许追加 latin-1：它几乎不会抛 UnicodeDecodeError，会把乱码伪装成"解码成功"。
TXT_ENCODING_CANDIDATES: list[str] = _get_list(
    "TXT_ENCODING_CANDIDATES",
    ["utf-8-sig", "utf-8", "gb18030", "gb2312", "gbk", "big5"],
)

