#!/usr/bin/env python3
"""来位(laiwei)预约平台客户端 —— 复刻小程序的请求签名，直接调用 RPC 接口。

签名算法（从 wxad4c1e7a062bf605 小程序包逆向，模块 719）：
  1. o = 当前毫秒时间戳字符串，左侧补 0 到 16 位
  2. 对 o 的每个字符 c: v = (hexval(c) + 10) % 16，拼成 16 字符串 s
  3. N = s 反转;  g = N[:8], I = N[8:]
  4. f = 16 位随机 hex（nonce）
  5. m = g + f[:8] + I + f[8:]          （32 字符掩码）
  6. D = f + "\n" + o + "\n" + method + "\n" + path + "\n" + body_string
  7. A = MD5(D) 十六进制大写（32 字符）
  8. y = 逐位交错 m 与 A → 64 字符
  9. 对 y 每位 v = hexval(c)，偶数位 +7、奇数位 +3，再 %16 → 最终摘要

关键结论：整个算法不含任何密钥，纯确定性函数，可以完全离线复刻。
"""
from __future__ import annotations

import hashlib
import random
import time

HEX = "0123456789ABCDEF"
HEXVAL = {c: i for i, c in enumerate(HEX)}
HEXCHR = {i: c for i, c in enumerate(HEX)}


def _rand_hex(n: int) -> str:
    return "".join(random.choice(HEX) for _ in range(n))


def make_digest(method: str, path: str, body_string: str) -> tuple[str, str]:
    """返回 (Content-Digest 值, 使用的毫秒时间戳字符串)。"""
    ts = str(int(time.time() * 1000))
    padded = ts.zfill(16)

    s = "".join(HEXCHR[(HEXVAL[c] + 10) % 16] for c in padded)
    rev = s[::-1]
    g, rest = rev[:8], rev[8:]

    nonce = _rand_hex(16)
    mask = g + nonce[:8] + rest + nonce[8:]          # 32 字符

    raw = f"{nonce}\n{ts}\n{method}\n{path}\n{body_string}"
    md5_hex = hashlib.md5(raw.encode("utf-8")).hexdigest().upper()

    interleaved = ""
    for i in range(len(md5_hex)):
        if i < len(mask):
            interleaved += mask[i]
        interleaved += md5_hex[i]

    out = ""
    for i, ch in enumerate(interleaved):
        v = HEXVAL[ch] + (7 if i % 2 == 0 else 3)
        out += HEXCHR[v % 16]
    return out, ts


if __name__ == "__main__":
    d, ts = make_digest("POST", "/laiwei.v1.BookingVacancyService/QueryStoreBookingVacancy", "{}")
    print("timestamp   =", ts)
    print("Content-Digest = laiwei-v1=" + d)
    print("长度 =", len(d))
