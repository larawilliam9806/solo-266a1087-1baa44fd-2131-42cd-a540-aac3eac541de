"""备份 CSV 的解析与校验（只依赖标准库，便于离线单测）。

备份文件约定三列：
    serial_no  流水号（非空，月内唯一）
    inspected_at  质检时间（UTC）
    result  质检结果

表头允许中英文别名，顺序任意，允许带 BOM。
"""
from __future__ import annotations

import csv
import io
import re
from dataclasses import dataclass
from datetime import datetime, timezone
from typing import Iterable

MONTH_RE = re.compile(r"^(\d{4})-(\d{2})$")

HEADER_ALIASES = {
    "serial_no": {"serial_no", "serial", "流水号", "编号", "id"},
    "inspected_at": {
        "inspected_at",
        "inspected_utc",
        "utc_time",
        "time",
        "utc时间",
        "质检时间",
        "时间",
    },
    "result": {"result", "qc_result", "质检结果", "结果"},
}


@dataclass(frozen=True)
class BackupRow:
    serial_no: str
    inspected_at: datetime
    result: str


@dataclass
class ParsedBackup:
    month: str  # YYYY-MM，按首行/整月一致性校验后的目标月
    rows: list[BackupRow]


def month_bounds(month: str) -> tuple[datetime, datetime, str]:
    """返回目标月的 [start, end) UTC 区间和下一月字符串。"""
    m = MONTH_RE.match(month)
    if not m:
        raise ValueError(f"月份格式应为 YYYY-MM：{month!r}")
    year, mon = int(m.group(1)), int(m.group(2))
    if not 1 <= mon <= 12:
        raise ValueError(f"非法月份：{month!r}")
    start = datetime(year, mon, 1, tzinfo=timezone.utc)
    if mon == 12:
        end = datetime(year + 1, 1, 1, tzinfo=timezone.utc)
        next_month = f"{year + 1}-01"
    else:
        end = datetime(year, mon + 1, 1, tzinfo=timezone.utc)
        next_month = f"{year:04d}-{mon + 1:02d}"
    return start, end, next_month


def parse_utc_timestamp(raw: str) -> datetime:
    """解析 UTC 时间字符串，统一为 aware UTC datetime。"""
    text = (raw or "").strip()
    if not text:
        raise ValueError("时间为空")
    candidate = text.replace("Z", "+00:00") if text.endswith("Z") else text
    try:
        dt = datetime.fromisoformat(candidate)
    except ValueError as exc:
        raise ValueError(f"无法解析 UTC 时间：{raw!r}") from exc
    if dt.tzinfo is None:
        # 备份列约定就是 UTC；裸时间戳按 UTC 解释
        dt = dt.replace(tzinfo=timezone.utc)
    return dt.astimezone(timezone.utc)


def _normalize_header(name: str) -> str:
    return (name or "").strip().lstrip("﻿").lower().replace(" ", "_")


def _map_headers(fieldnames: Iterable[str]) -> dict[str, int]:
    mapping: dict[str, int] = {}
    for idx, name in enumerate(fieldnames or []):
        key = _normalize_header(name)
        for canonical, aliases in HEADER_ALIASES.items():
            if key in aliases and canonical not in mapping:
                mapping[canonical] = idx
    missing = [c for c in ("serial_no", "inspected_at", "result") if c not in mapping]
    if missing:
        raise ValueError(f"备份缺少必需列：{', '.join(missing)}（需要：流水号、UTC时间、质检结果）")
    return mapping


def decode_bytes(data: bytes) -> str:
    """备份可能是 UTF-8（含 BOM）或 GBK。"""
    for enc in ("utf-8-sig", "utf-8", "gbk"):
        try:
            return data.decode(enc)
        except UnicodeDecodeError:
            continue
    raise ValueError("文件编码无法识别，请使用 UTF-8 或 GBK")


def parse_backup(data: bytes, expected_month: str, max_rows: int = 1_000_000) -> ParsedBackup:
    """解析并全量校验备份 CSV。

    校验失败即抛 ValueError（首条错误带行号），不产生任何半成品。
    规则：
      * 表头必须能映射到三列；
      * 每行流水号非空、时间可解析且属于 expected_month、结果非空；
      * 流水号在文件内唯一；
      * 至少一行。
    """
    start, end, _ = month_bounds(expected_month)
    text = decode_bytes(data)
    reader = csv.reader(io.StringIO(text))
    try:
        header = next(reader)
    except StopIteration:
        raise ValueError("备份文件为空")

    col = _map_headers(header)
    rows: list[BackupRow] = []
    seen: set[str] = set()

    for line_no, raw_row in enumerate(reader, start=2):
        if not raw_row or all((c or "").strip() == "" for c in raw_row):
            continue  # 容忍空行
        if len(raw_row) <= max(col.values()):
            raise ValueError(f"第 {line_no} 行列数不足，无法对应表头")
        serial = raw_row[col["serial_no"]].strip()
        if not serial:
            raise ValueError(f"第 {line_no} 行流水号为空")
        if serial in seen:
            raise ValueError(f"第 {line_no} 行流水号重复：{serial}")
        try:
            inspected_at = parse_utc_timestamp(raw_row[col["inspected_at"]])
        except ValueError as exc:
            raise ValueError(f"第 {line_no} 行：{exc}") from exc
        if not (start <= inspected_at < end):
            raise ValueError(
                f"第 {line_no} 行时间 {inspected_at.isoformat()} 不属于目标月份 {expected_month}"
            )
        result = raw_row[col["result"]].strip()
        if not result:
            raise ValueError(f"第 {line_no} 行质检结果为空")
        seen.add(serial)
        rows.append(BackupRow(serial_no=serial, inspected_at=inspected_at, result=result))
        if len(rows) > max_rows:
            raise ValueError(f"备份行数超过上限 {max_rows}，请拆分文件")

    if not rows:
        raise ValueError("备份中没有任何有效数据行")
    return ParsedBackup(month=expected_month, rows=rows)
