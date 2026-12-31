"""从 logs/ 检索可能漏付的订单。

针对：中标后等卖家报运费，后来被当成已付款回填、但日志里没有点支付。
同步日志后可命令行跑，也可走管理页 /api/suspect-orders。
"""
from __future__ import annotations

import csv
import io
import os
import re
from collections import defaultdict
from datetime import datetime
from typing import Iterable

LINE_RE = re.compile(
    r"^\[(?P<t>\d{2}:\d{2}:\d{2})\] \[(?P<lv>[A-Z]+)\] (?P<msg>.*)$"
)
OID_START = re.compile(
    r"开始处理订单 (?P<a>\d+)"
    r"|已触发后台购买: (?P<b>\d+)"
    r"|待运费队列 \d+ 笔，本轮检查 (?P<c>\d+)"
    r"|待运费队列检查失败 (?P<d>\d+)"
    r"|已写入待运费队列: (?P<e>\d+)"
    r"|待运费队列: (?P<f>\d+)"
    r"|待运费队列 (?P<g>\d+) 没有商品ID"
    r"|订单 (?P<h>\d+) / 商品"
)
PID_RE = re.compile(
    r"商品 (?:Id:)?(?P<p1>[a-zA-Z]\d{7,})"
    r"|auction/(?P<p2>[a-zA-Z]\d{7,})"
    r"|auctionId=(?P<p3>[a-zA-Z]\d{7,})"
    r"|已写入待运费队列: \d+\s*/\s*(?P<p4>[a-zA-Z]\d{7,})"
)
ACC_RE = re.compile(r"账号: (?P<a>ad|ym)\b")
USER_RE = re.compile(r"用户: (?P<u>[^\s,)]+)")
SUMMARY_RE = re.compile(r"\[(\d+)\] Success \((PURCHASED|WAIT_SHIPPING_CONTACT|WAIT_SHIPPING)\)")

KANTAN_MARKERS = (
    "发现可点的「Yahoo!かんたん決済で支払う」",
    "Yahoo!かんたん決済で支払う」，进入支付",
    "改为打开支付页",
)
# 真正提交支付。かんたん決済只打开支付页，不算已购买。
REAL_BUY_MARKERS = (
    "正在点击 (REAL BUY)",
    "发现支付按钮",
    "发现店铺二次确认弹窗",
    "发现个人确认页「上記に同意",
    "已点击二次确认「購入を確定する」",
)
PAID_HINT = "雅虎已付款（お支払い完成 / 発送連絡待ち）"
INFO_TAB_MARKERS = (
    "情報 Tab 已在",
    "按已处理交易读取运费",
)
QBT_SHORTCUT = "QBT 已有运费"
QBT_SHORTCUT_FILL = "按已付款回填"
WAIT_MARKERS = (
    "已在送料連絡待ち",
    "回填「等待商家确认运费」",
    "卖家尚未回传运费",
    "已写入待运费队列",
)
STORE_OPEN = (
    "已结束店铺拍品",
    "打开店铺取引ナビ",
    "店铺 /order/status",
    "尝试店铺取引ナビ",
)
STORE_PROC = "店铺取引ナビ：发现「"
BACKFILL_CONFIRM = (
    "回填：已填写运费",
    "回填：找到 '确定' 按钮",
    "并点确定",
    "已回填运费",
)


def _oid_from_msg(msg: str) -> str:
    m = OID_START.search(msg)
    if not m:
        return ""
    for g in m.groups():
        if g:
            return g
    return ""


def _pid_from_msg(msg: str) -> str:
    m = PID_RE.search(msg)
    if not m:
        return ""
    for g in m.groups():
        if g:
            return g
    return ""


def _iter_log_files(logs_dir: str, date_from: str = "", date_to: str = "") -> Iterable[str]:
    if not os.path.isdir(logs_dir):
        return
    names = [n for n in os.listdir(logs_dir) if n.endswith(".log")]
    names.sort()
    for name in names:
        day = name[:-4]
        if date_from and day < date_from:
            continue
        if date_to and day > date_to:
            continue
        yield os.path.join(logs_dir, name)


def _flush_session(orders: dict, session: dict):
    oid = session.get("oid") or ""
    if not oid:
        return
    rec = orders[oid]
    rec["oid"] = oid
    if session.get("pid"):
        rec["pid"] = session["pid"]
    if session.get("account"):
        rec["account"] = session["account"]
    if session.get("user"):
        rec["user"] = session["user"]
    stamp = session.get("stamp") or ""
    if session.get("wait"):
        rec["wait"] = True
        rec["wait_at"] = rec.get("wait_at") or stamp
    if session.get("qbt_shortcut"):
        rec["qbt_shortcut"] = True
        rec["qbt_at"] = stamp
    if session.get("kantan"):
        rec["kantan"] = True
    if session.get("real_buy"):
        rec["real_buy"] = True
    if session.get("paid_hint"):
        rec["paid_hint"] = True
        rec["paid_hint_at"] = stamp
    if session.get("info_tab"):
        rec["info_tab"] = True
        rec["info_tab_at"] = stamp
    if session.get("backfill"):
        rec["backfill"] = True
        rec["backfill_at"] = stamp
    if session.get("from_wait_queue"):
        rec["from_wait_queue"] = True
    if session.get("store_open"):
        rec["store_open"] = True
    if session.get("store_proc"):
        rec["store_proc"] = True
    # かんたん不算已购买。抓到运费/情報 Tab 就回填确定，才是漏付嫌疑。
    leak_session = (
        session.get("backfill")
        and not session.get("real_buy")
        and (
            session.get("paid_hint")
            or session.get("info_tab")
            or session.get("qbt_shortcut")
        )
    )
    if leak_session:
        rec["unpaid_backfill_sessions"].append(stamp)
        if session.get("from_wait_queue") or session.get("wait"):
            rec["wait_then_unpaid_backfill"] = True
        if session.get("info_tab"):
            rec["info_tab_unpaid_backfill"] = True
        if (
            session.get("store_open")
            and not session.get("store_proc")
            and not session.get("info_tab")
        ):
            rec["store_unpaid_backfill"] = True


def scan_logs(
    logs_dir: str,
    date_from: str = "",
    date_to: str = "",
    severity: str = "",
) -> dict:
    orders = defaultdict(
        lambda: {
            "oid": "",
            "pid": "",
            "account": "",
            "user": "",
            "wait": False,
            "wait_at": "",
            "qbt_shortcut": False,
            "qbt_at": "",
            "kantan": False,
            "real_buy": False,
            "paid_hint": False,
            "paid_hint_at": "",
            "info_tab": False,
            "info_tab_at": "",
            "backfill": False,
            "backfill_at": "",
            "from_wait_queue": False,
            "store_open": False,
            "store_proc": False,
            "wait_then_unpaid_backfill": False,
            "info_tab_unpaid_backfill": False,
            "store_unpaid_backfill": False,
            "unpaid_backfill_sessions": [],
            "summary": [],
            "evidence": [],
        }
    )
    session = {}

    def new_session(oid: str, stamp: str, msg: str):
        nonlocal session
        _flush_session(orders, session)
        session = {
            "oid": oid,
            "stamp": stamp,
            "pid": _pid_from_msg(msg),
            "account": "",
            "user": "",
            "wait": False,
            "qbt_shortcut": False,
            "kantan": False,
            "real_buy": False,
            "paid_hint": False,
            "info_tab": False,
            "backfill": False,
            "from_wait_queue": "待运费队列" in msg and "本轮检查" in msg,
            "store_open": False,
            "store_proc": False,
        }
        am = ACC_RE.search(msg)
        if am:
            session["account"] = am.group("a")
        um = USER_RE.search(msg)
        if um:
            session["user"] = um.group("u")

    for path in _iter_log_files(logs_dir, date_from, date_to):
        day = os.path.basename(path)[:-4]
        with open(path, "r", encoding="utf-8", errors="replace") as fh:
                for raw in fh:
                    line = raw.rstrip("\n")
                    parsed = LINE_RE.match(line)
                    if parsed:
                        stamp = f"{day} {parsed.group('t')}"
                        msg = parsed.group("msg")
                    else:
                        stamp = day
                        msg = line.strip()
                    for oid, status in SUMMARY_RE.findall(msg):
                        orders[oid]["summary"].append(f"{stamp} {status}")
                        if status.startswith("WAIT_SHIPPING"):
                            orders[oid]["wait"] = True
                            orders[oid]["wait_at"] = orders[oid].get("wait_at") or stamp
                    oid = _oid_from_msg(msg)
                    if oid and (
                        msg.startswith("开始处理订单")
                        or msg.startswith("已触发后台购买")
                        or "本轮检查" in msg
                    ):
                        new_session(oid, stamp, msg)
                    elif oid and not session.get("oid"):
                        new_session(oid, stamp, msg)
                    elif oid and session.get("oid") and oid != session["oid"]:
                        if msg.startswith("已写入待运费队列") or msg.startswith("待运费队列:"):
                            rec = orders[oid]
                            rec["oid"] = oid
                            rec["wait"] = True
                            rec["wait_at"] = rec.get("wait_at") or stamp
                            pid = _pid_from_msg(msg)
                            if pid:
                                rec["pid"] = pid
                            continue
                        new_session(oid, stamp, msg)
                    if not session.get("oid"):
                        continue
                    rec_msg = msg
                    pid = _pid_from_msg(rec_msg)
                    if pid:
                        session["pid"] = pid
                    am = ACC_RE.search(rec_msg)
                    if am:
                        session["account"] = am.group("a")
                    um = USER_RE.search(rec_msg)
                    if um:
                        session["user"] = um.group("u")
                    if any(x in rec_msg for x in WAIT_MARKERS):
                        session["wait"] = True
                    if QBT_SHORTCUT in rec_msg and QBT_SHORTCUT_FILL in rec_msg:
                        session["qbt_shortcut"] = True
                        orders[session["oid"]]["evidence"].append(f"{stamp} {rec_msg[:120]}")
                    if any(x in rec_msg for x in KANTAN_MARKERS):
                        session["kantan"] = True
                    if any(x in rec_msg for x in REAL_BUY_MARKERS):
                        session["real_buy"] = True
                    if PAID_HINT in rec_msg:
                        session["paid_hint"] = True
                        orders[session["oid"]]["evidence"].append(f"{stamp} {rec_msg[:160]}")
                    if any(x in rec_msg for x in INFO_TAB_MARKERS):
                        session["info_tab"] = True
                        session["paid_hint"] = True
                        orders[session["oid"]]["evidence"].append(f"{stamp} {rec_msg[:160]}")
                    if any(x in rec_msg for x in STORE_OPEN):
                        session["store_open"] = True
                    if STORE_PROC in rec_msg:
                        session["store_proc"] = True
                    if any(x in rec_msg for x in BACKFILL_CONFIRM):
                        session["backfill"] = True
                    if "本轮检查" in rec_msg:
                        session["from_wait_queue"] = True
    _flush_session(orders, session)

    suspects = []
    for oid, rec in orders.items():
        rec["oid"] = oid
        purchased = any(" PURCHASED" in s or s.endswith("PURCHASED") for s in rec["summary"])
        rec["purchased"] = purchased
        reasons = []
        level = ""
        if rec["qbt_shortcut"] and not rec["real_buy"]:
            level = "high"
            reasons.append("待运费复查：没有購入手続き但 QBT 已有运费，按已付款回填")
        if rec["info_tab_unpaid_backfill"] and not rec["real_buy"]:
            level = "high"
            reasons.append("情報 Tab / 读到运费后当已付款回填 QBT，日志无確認する")
        if rec["wait_then_unpaid_backfill"] and not rec["real_buy"]:
            level = "high"
            if rec.get("kantan"):
                reasons.append("待运费单点了かんたん決済但没有確認する，仍回填完成")
            else:
                reasons.append("待运费单被判已付款并回填，日志无確認する")
        if rec["store_unpaid_backfill"] and not rec["real_buy"] and not rec.get("info_tab"):
            if not level:
                level = "medium"
            reasons.append("店铺取引ナビ未点購入手続き即回填已付款（可能真已付，也可能漏付）")
        if (
            rec["wait"]
            and purchased
            and not rec["real_buy"]
            and rec["paid_hint"]
        ):
            if not level:
                level = "medium"
            if "待运费单" not in "".join(reasons):
                reasons.append("先 WAIT_SHIPPING 后 PURCHASED，全程无支付点击")
        if rec.get("kantan") and not rec["real_buy"] and rec["backfill"] and purchased:
            if not level:
                level = "high"
            if "かんたん" not in "".join(reasons):
                reasons.append("点了かんたん決済但没有確認する，QBT 已点确定")
        if not reasons:
            continue
        evidence = rec["evidence"][-4:]
        suspects.append(
            {
                "oid": oid,
                "pid": rec.get("pid") or "",
                "account": rec.get("account") or "",
                "user": rec.get("user") or "",
                "severity": level,
                "reason": "；".join(dict.fromkeys(reasons)),
                "wait_at": rec.get("wait_at") or "",
                "paid_hint_at": rec.get("paid_hint_at") or rec.get("qbt_at") or "",
                "backfill_at": rec.get("backfill_at") or "",
                "purchased": purchased,
                "had_real_buy": bool(rec["real_buy"]),
                "had_kantan": bool(rec["kantan"]),
                "had_info_tab": bool(rec.get("info_tab")),
                "qbt_shortcut": bool(rec["qbt_shortcut"]),
                "evidence": evidence,
            }
        )

    rank = {"high": 0, "medium": 1, "low": 2}
    suspects.sort(key=lambda x: (rank.get(x["severity"], 9), x.get("paid_hint_at") or "", x["oid"]))
    high_n = sum(1 for s in suspects if s["severity"] == "high")
    medium_n = sum(1 for s in suspects if s["severity"] == "medium")
    want = (severity or "").strip().lower()
    if want in {"high", "medium"}:
        suspects = [s for s in suspects if s["severity"] == want]
    return {
        "logs_dir": os.path.abspath(logs_dir),
        "date_from": date_from,
        "date_to": date_to,
        "severity": want,
        "scanned_files": sum(1 for _ in _iter_log_files(logs_dir, date_from, date_to)),
        "order_seen": len(orders),
        "suspects": suspects,
        "high": high_n,
        "medium": medium_n,
        "generated_at": datetime.now().strftime("%Y-%m-%d %H:%M:%S"),
    }


def suspects_to_csv(result: dict) -> str:
    buf = io.StringIO()
    fields = [
        "severity",
        "oid",
        "pid",
        "account",
        "user",
        "reason",
        "wait_at",
        "paid_hint_at",
        "backfill_at",
        "purchased",
        "had_real_buy",
        "had_kantan",
        "had_info_tab",
        "qbt_shortcut",
        "evidence",
    ]
    writer = csv.DictWriter(buf, fieldnames=fields, extrasaction="ignore")
    writer.writeheader()
    for row in result.get("suspects") or []:
        out = dict(row)
        out["evidence"] = " | ".join(row.get("evidence") or [])
        writer.writerow(out)
    return buf.getvalue()


def default_logs_dir() -> str:
    here = os.path.dirname(os.path.abspath(__file__))
    return os.path.join(os.path.dirname(here), "logs")
