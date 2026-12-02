#!/usr/bin/env python3
"""来位哨兵 · GitHub Actions 版

只做一件事：每轮发 1 次请求，问「这家店有没有开放任何可订日期」。

    POST /grpc/public/laiwei.v1.PublicService/QueryStoreEarliestBookingDate
    body {"storeIdIn": ["<门店ID>"]}

返回值：
    {}                                        → 一天都没开放
    {"dateMap": {"<门店ID>": "2026-12-08"}}   → 已开放，最早可订 12-08

相比原来的逐天轮询（30 天 = 30 次请求/轮），这里 1 次请求就够，
请求量降 96.7%。这也是为什么它可以跑在共享 IP 池上而不触发风控。

状态机
------
    closed --(有 dateMap)--> open   ：发邮件（唯一会发信的分支）
    open   --(仍有 dateMap)--> open ：静默更新日期，不重复发信
    open   --({})----------> closed ：静默，不发信

注意：「开放日期」会随自然时间往后滑动（今天过去，最早可订日顺延），
所以我用布尔 open/closed 做去重，而不是比较日期字符串 —— 否则每天都会误报一次。

网络失败时**绝不修改 state.json**，否则恢复后会把已经存在的空位整批误报成新增。
"""
from __future__ import annotations

import argparse
import json
import logging
import os
import re
import sys
import uuid
from datetime import datetime, timezone
from pathlib import Path
from zoneinfo import ZoneInfo

import requests

from laiwei_client import make_digest

# --------------------------------------------------------------------------- #
# 目标
# --------------------------------------------------------------------------- #
STORE_ID = os.environ.get("STORE_ID", "197793152453579020")
STORE_NAME = os.environ.get("STORE_NAME", "HAN 本店")
STORE_URL = (
    "https://laiwei.tech/app/pages/sub-user/store-detail/index?storeId=" + STORE_ID
)

API_HOST = "https://api.laiwei.tech"
RPC_PREFIX = "/grpc/public/laiwei.v1.PublicService"
METHOD = "QueryStoreEarliestBookingDate"

# --------------------------------------------------------------------------- #
# 指纹（2026-11-25 平台改版后的网页通道，小程序通道已恒 403）
# --------------------------------------------------------------------------- #
CLIENT_PLATFORM = "WECHAT_WEBSITE_APP"
CLIENT_PLATFORM_ID = "APP"
CLIENT_PATH = f"/app/pages/sub-user/store-detail/index?storeId={STORE_ID}"
WEB_REFERER = "https://laiwei.tech/"
CLIENT_VERSION_FALLBACK = "202611240626-531959c"
SITE_ENTRY = "https://laiwei.tech" + CLIENT_PATH

WECHAT_UA = (
    "Mozilla/5.0 (iPhone; CPU iPhone OS 17_0 like Mac OS X) "
    "AppleWebKit/605.1.15 (KHTML, like Gecko) Mobile/15E148 "
    "MicroMessenger/8.0.50(0x1800323c) NetType/WIFI Language/zh_CN"
)

STATE_PATH = Path(__file__).resolve().parent / "state.json"
RUNTIME_PATH = Path(__file__).resolve().parent / ".runtime.json"

BJ = ZoneInfo("Asia/Shanghai")

log = logging.getLogger("sentinel")

# GitHub runner 每次都是全新环境：用随机 UUID 让「设备」也一起变，
# 配合每次都不同的出口 IP，整体看起来像不同用户在刷新页面。
_DEVICE_ID = os.environ.get("DEVICE_ID") or str(uuid.uuid4())
_VERSION: str | None = None


# --------------------------------------------------------------------------- #
# HTTP
# --------------------------------------------------------------------------- #
def _session() -> requests.Session:
    s = requests.Session()
    proxy = os.environ.get("SENTINEL_PROXY", "").strip()
    if proxy:                       # 出口被顶掉时，可临时挂一个代理救急
        s.proxies = {"http": proxy, "https": proxy}
        s.trust_env = False
    else:
        s.trust_env = True          # runner 上没有代理，保持默认即可
    return s


def _fetch_version(s: requests.Session) -> str:
    """从线上 H5 的 app.<hash>.js 里抠当前 X-Client-Version。

    服务端不强校验，但一个越来越旧的版本号本身是显眼的破绽。
    取不到就用常量兜底，不影响监控。
    """
    try:
        r = s.get(SITE_ENTRY, headers={"User-Agent": WECHAT_UA}, timeout=8)
        r.raise_for_status()
        m = re.search(r'src="(/app/js/app\.[0-9a-f]+\.js)"', r.text)
        if not m:
            return CLIENT_VERSION_FALLBACK
        r2 = s.get(
            "https://laiwei.tech" + m.group(1),
            headers={"User-Agent": WECHAT_UA},
            timeout=10,
        )
        r2.raise_for_status()
        m2 = re.search(r'X-Client-Version":"([0-9]{12}-[0-9a-f]{6,9})"', r2.text)
        return m2.group(1) if m2 else CLIENT_VERSION_FALLBACK
    except Exception as exc:
        log.debug("取版本号失败，用兜底值：%s", exc)
        return CLIENT_VERSION_FALLBACK


def _headers(ts: str, digest: str, version: str) -> dict:
    return {
        "content-type": "application/json",
        "User-Agent": WECHAT_UA,
        "Referer": WEB_REFERER,
        "Accept-Encoding": "gzip, deflate",
        "X-Client-Platform": CLIENT_PLATFORM,
        "X-Client-Platform-Id": CLIENT_PLATFORM_ID,
        "X-Client-Device-Id": _DEVICE_ID,
        "X-Client-Path": CLIENT_PATH,
        "X-Client-Version": version,
        "X-Client-Timestamp": ts,
        "Content-Digest": "laiwei-v1=" + digest,
    }


def query(timeout: int = 20) -> dict:
    """问一次「有没有开放任何日期」。失败抛异常，绝不给假结果。"""
    global _VERSION
    path = f"{RPC_PREFIX}/{METHOD}"
    body = {"storeIdIn": [STORE_ID]}
    body_str = json.dumps(body, separators=(",", ":"), ensure_ascii=False)

    s = _session()
    try:
        if _VERSION is None:
            _VERSION = _fetch_version(s)

        r = None
        for attempt in (0, 1):
            digest, ts = make_digest("POST", path, body_str)
            r = s.post(
                API_HOST + path,
                data=body_str.encode(),
                headers=_headers(ts, digest, _VERSION),
                timeout=timeout,
            )
            if r.status_code not in (401, 403):
                break
            if attempt == 0:
                # 403 多半是「客户端指纹过期」。刷一次版本号再试，不要立刻判定被封。
                log.warning("403（%s），刷新版本号后重试一次", r.text[:120])
                _VERSION = None
                _VERSION = _fetch_version(s)

        assert r is not None
        if r.status_code == 429:
            # Retry-After 在这套接口里是个异常大的哨兵值（8.3 亿秒），绝不能照它睡
            raise RuntimeError(f"429 限流，Retry-After={r.headers.get('Retry-After')}")
        if r.status_code != 200:
            raise RuntimeError(f"HTTP {r.status_code}: {r.text[:200]}")

        try:
            return r.json() or {}
        except ValueError as exc:
            raise RuntimeError(f"返回不是 JSON：{r.text[:200]}") from exc
    finally:
        s.close()


# --------------------------------------------------------------------------- #
# 状态
# --------------------------------------------------------------------------- #
def load_state() -> dict:
    try:
        st = json.loads(STATE_PATH.read_text("utf-8"))
        if not isinstance(st, dict):
            raise ValueError("state 不是对象")
        return st
    except Exception:
        return {"open": False, "date": None, "last_alert_at": None,
                "last_heartbeat_day": None}


def save_state(st: dict) -> None:
    STATE_PATH.write_text(
        json.dumps(st, ensure_ascii=False, indent=2, sort_keys=True) + "\n", "utf-8"
    )


def bump_runtime() -> None:
    """仅本地统计，不提交（避免每 5 分钟一次 commit 把仓库撑爆）。"""
    try:
        rt = json.loads(RUNTIME_PATH.read_text("utf-8"))
    except Exception:
        rt = {"checks": 0}
    rt["checks"] = int(rt.get("checks", 0)) + 1
    rt["last_check_at"] = datetime.now(BJ).isoformat(timespec="seconds")
    try:
        RUNTIME_PATH.write_text(json.dumps(rt, ensure_ascii=False), "utf-8")
    except OSError:
        pass


# --------------------------------------------------------------------------- #
# 邮件
# --------------------------------------------------------------------------- #
def _cn_date(iso: str) -> str:
    """2026-12-08 → 12月8日（周二）"""
    try:
        d = datetime.strptime(iso, "%Y-%m-%d")
        wd = "一二三四五六日"[d.weekday()]
        return f"{d.month}月{d.day}日（周{wd}）"
    except Exception:
        return iso


def send_mail(target_date: str, checked_at: datetime, *, test: bool = False) -> None:
    import smtplib
    from email.message import EmailMessage

    user = os.environ.get("SMTP_USER", "").strip()
    pwd = os.environ.get("SMTP_PASS", "").strip()
    to_raw = os.environ.get("MAIL_TO", "").strip()
    if not (user and pwd and to_raw):
        raise RuntimeError("缺少 SMTP_USER / SMTP_PASS / MAIL_TO 环境变量")
    to_addrs = [x.strip() for x in to_raw.replace(";", ",").split(",") if x.strip()]

    pretty = _cn_date(target_date)
    subject = (
        f"【测试】{STORE_NAME} 哨兵邮件通道正常"
        if test
        else f"【{STORE_NAME}放号】{pretty} 已开放预约"
    )

    body = f"""{STORE_NAME} 已开放预约

最早可订日期：{target_date}　{pretty}
门店链接：{STORE_URL}

检测时间：{checked_at.strftime('%Y-%m-%d %H:%M:%S')}（北京时间）
检测方式：QueryStoreEarliestBookingDate × 1 次

——
来位哨兵 · GitHub Actions
"""
    if test:
        body = "这是一封测试邮件，说明 GitHub Actions 能正常连上 QQ 邮箱 SMTP。\n\n" + body

    msg = EmailMessage()
    msg["Subject"] = subject
    msg["From"] = user
    msg["To"] = ", ".join(to_addrs)
    msg.set_content(body)

    with smtplib.SMTP_SSL("smtp.qq.com", 465, timeout=25) as smtp:
        smtp.login(user, pwd)
        smtp.send_message(msg)
    log.info("邮件已发送 → %s", ", ".join(to_addrs))


# --------------------------------------------------------------------------- #
# 主流程
# --------------------------------------------------------------------------- #
def cmd_status() -> int:
    resp = query()
    date_map = resp.get("dateMap") or {}
    target = date_map.get(STORE_ID)
    st = load_state()
    print(json.dumps({
        "store": STORE_NAME,
        "store_id": STORE_ID,
        "raw": resp,
        "earliest": target,
        "open_now": bool(target),
        "state": st,
    }, ensure_ascii=False, indent=2))
    return 0


def cmd_run(dry_run: bool) -> int:
    resp = query()
    checked_at = datetime.now(BJ)          # 以「查到结果的那一刻」为准，不是发起请求时
    date_map = resp.get("dateMap") or {}
    target = (date_map.get(STORE_ID) or "").strip() or None

    st = load_state()
    was_open = bool(st.get("open"))
    prev_date = st.get("date")

    alert = False
    if target:
        if not was_open:
            alert = True
            st["open"] = True
            st["date"] = target
            st["last_alert_at"] = checked_at.isoformat(timespec="seconds")
            log.info("★ 放号：%s（此前未开放）", target)
        else:
            st["date"] = target
            log.info("仍开放，最早可订 %s（此前 %s），不重复发信", target, prev_date)
    else:
        if was_open:
            log.info("又关闭了（此前最早可订 %s），静默处理", prev_date)
        else:
            log.info("未开放（返回空），一切正常")
        st["open"] = False
        st["date"] = None

    # 每天至少改一次 state.json，保证仓库有活动 —— 否则公开仓库 60 天无提交后
    # GitHub 会自动停掉 schedule。
    today = checked_at.strftime("%Y-%m-%d")
    if st.get("last_heartbeat_day") != today:
        st["last_heartbeat_day"] = today

    save_state(st)
    bump_runtime()

    if alert:
        if dry_run:
            log.info("[dry-run] 本应发送邮件：%s", target)
        else:
            send_mail(target, checked_at)
    return 0


def main() -> int:
    # runner 的系统时间是 UTC，日志统一按北京时间打印，跟 state.json 里的时间戳对齐
    class _BJFormatter(logging.Formatter):
        def formatTime(self, record, datefmt=None):      # noqa: N802
            return datetime.fromtimestamp(record.created, BJ).strftime(
                datefmt or "%Y-%m-%d %H:%M:%S"
            )

    handler = logging.StreamHandler(sys.stdout)
    handler.setFormatter(_BJFormatter("%(asctime)s %(levelname)s %(message)s"))
    logging.basicConfig(level=logging.INFO, handlers=[handler], force=True)

    ap = argparse.ArgumentParser(description="来位哨兵（GitHub Actions 版）")
    ap.add_argument("--status", action="store_true", help="只查询并打印，不改状态、不发信")
    ap.add_argument("--test-mail", action="store_true", help="发一封测试邮件")
    ap.add_argument("--dry-run", action="store_true", help="照常判定，但不真的发邮件")
    args = ap.parse_args()

    try:
        if args.status:
            return cmd_status()
        if args.test_mail:
            send_mail("2026-12-08", datetime.now(BJ), test=True)
            return 0
        return cmd_run(args.dry_run)
    except Exception as exc:
        log.error("检查失败：%s: %s", type(exc).__name__, exc)
        return 1


if __name__ == "__main__":
    sys.exit(main())
