#!/usr/bin/env python3
"""扫描 logs/，找出可能漏付却被回填成已购买的订单。

用法（在 source 目录）：
  python tools/scan_unpaid_suspects.py
  python tools/scan_unpaid_suspects.py --date-from 2026-11-19 --date-to 2026-12-01 --severity high
  python tools/scan_unpaid_suspects.py --csv suspects.csv
"""
from __future__ import annotations

import argparse
import json
import os
import sys

HERE = os.path.dirname(os.path.abspath(__file__))
ROOT = os.path.dirname(HERE)
if ROOT not in sys.path:
    sys.path.insert(0, ROOT)

from bot_engine.suspect_scan import default_logs_dir, scan_logs, suspects_to_csv


def main() -> int:
    parser = argparse.ArgumentParser(description="检索可能漏付的订单")
    parser.add_argument("--logs", default="", help="日志目录，默认 source/logs")
    parser.add_argument("--date-from", dest="date_from", default="", help="起始日期 YYYY-MM-DD")
    parser.add_argument("--date-to", dest="date_to", default="", help="结束日期 YYYY-MM-DD")
    parser.add_argument("--csv", dest="csv_path", default="", help="写出 CSV 路径")
    parser.add_argument("--json", dest="json_path", default="", help="写出 JSON 路径")
    parser.add_argument("--oid", default="", help="只看某个订单号")
    parser.add_argument(
        "--severity",
        default="",
        help="只看 high 或 medium，默认全部",
    )
    args = parser.parse_args()

    logs_dir = args.logs or default_logs_dir()
    if not os.path.isdir(logs_dir):
        print(f"找不到日志目录: {logs_dir}")
        print("请先把日志同步到 source/logs/ 再跑。")
        return 1

    result = scan_logs(logs_dir, args.date_from, args.date_to, args.severity)
    suspects = result["suspects"]
    if args.oid:
        suspects = [s for s in suspects if s["oid"] == args.oid]
        result["suspects"] = suspects

    filt = result.get("severity") or "全部"
    print(
        f"扫描 {result['scanned_files']} 个日志，见到 {result['order_seen']} 个订单号；"
        f"嫌疑合计 高 {result['high']} / 中 {result['medium']}，本次列出 {len(suspects)} 笔（筛选 {filt}）"
    )
    if not suspects:
        print("没有命中。若刚同步日志，确认 logs/ 下有 YYYY-MM-DD.log。")
        return 0

    print(
        f"{'级别':<6} {'订单':<10} {'拍品':<14} {'账号':<4} {'用户':<12} {'回填时间':<20} 原因"
    )
    for row in suspects:
        print(
            f"{row['severity']:<6} {row['oid']:<10} {(row['pid'] or '-'):<14} "
            f"{(row['account'] or '-'):<4} {(row['user'] or '-'):<12} "
            f"{(row['paid_hint_at'] or row['backfill_at'] or '-'):<20} {row['reason']}"
        )

    if args.csv_path:
        with open(args.csv_path, "w", encoding="utf-8-sig", newline="") as fh:
            fh.write(suspects_to_csv(result))
        print(f"已写出 {args.csv_path}")
    if args.json_path:
        with open(args.json_path, "w", encoding="utf-8") as fh:
            json.dump(result, fh, ensure_ascii=False, indent=2)
        print(f"已写出 {args.json_path}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
