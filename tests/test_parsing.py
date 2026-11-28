"""parsing.py 的离线单元测试，仅依赖标准库。

直接按文件路径加载 recovery/parsing.py，避免触发 recovery/__init__ 对 Flask 的导入。
运行：python3 -m unittest discover -s tests -v
"""
import importlib.util
import pathlib
import sys
import unittest
from datetime import timezone

PARSING = pathlib.Path(__file__).resolve().parents[1] / "app" / "recovery" / "parsing.py"
spec = importlib.util.spec_from_file_location("recovery_parsing", PARSING)
parsing = importlib.util.module_from_spec(spec)
sys.modules["recovery_parsing"] = parsing
spec.loader.exec_module(parsing)


class MonthBoundsTests(unittest.TestCase):
    def test_normal_month(self):
        start, end, nxt = parsing.month_bounds("2026-03")
        self.assertEqual(start.isoformat(), "2026-03-01T00:00:00+00:00")
        self.assertEqual(end.isoformat(), "2026-04-01T00:00:00+00:00")
        self.assertEqual(nxt, "2026-04")

    def test_december_rollover(self):
        start, end, nxt = parsing.month_bounds("2026-12")
        self.assertEqual(end.isoformat(), "2027-01-01T00:00:00+00:00")
        self.assertEqual(nxt, "2027-01")

    def test_bad_month(self):
        for bad in ("2026", "2026-13", "abcd-03", ""):
            with self.assertRaises(ValueError):
                parsing.month_bounds(bad)


class TimestampTests(unittest.TestCase):
    def test_z_suffix(self):
        dt = parsing.parse_utc_timestamp("2026-03-10T07:45:00Z")
        self.assertEqual(dt.tzinfo, timezone.utc)
        self.assertEqual(dt.hour, 7)

    def test_offset_normalized_to_utc(self):
        dt = parsing.parse_utc_timestamp("2026-03-10T08:45:00+01:00")
        self.assertEqual(dt.isoformat(), "2026-03-10T07:45:00+00:00")

    def test_naive_assumed_utc(self):
        dt = parsing.parse_utc_timestamp("2026-03-10 07:45:00")
        self.assertEqual(dt.tzinfo, timezone.utc)

    def test_garbage(self):
        with self.assertRaises(ValueError):
            parsing.parse_utc_timestamp("not-a-time")


HEADER_CN = "流水号,UTC时间,质检结果\n"
HEADER_EN = "serial_no,inspected_at,result\n"
GOOD_ROWS = (
    "SN-03-1001,2026-03-02T01:00:00Z,合格\n"
    "SN-03-1002,2026-03-10T07:45:00Z,不合格\n"
)


class ParseBackupTests(unittest.TestCase):
    def test_chinese_header_ok(self):
        parsed = parsing.parse_backup((HEADER_CN + GOOD_ROWS).encode(), "2026-03")
        self.assertEqual(len(parsed.rows), 2)
        self.assertEqual(parsed.rows[0].serial_no, "SN-03-1001")
        self.assertEqual(parsed.rows[1].result, "不合格")

    def test_english_header_and_reordered_columns(self):
        csv_text = "result,serial_no,inspected_at\n合格,SN-03-1001,2026-03-02T01:00:00Z\n"
        parsed = parsing.parse_backup(csv_text.encode(), "2026-03")
        self.assertEqual(parsed.rows[0].serial_no, "SN-03-1001")
        self.assertEqual(parsed.rows[0].result, "合格")

    def test_utf8_bom(self):
        data = ("﻿" + HEADER_CN + GOOD_ROWS).encode("utf-8")
        parsed = parsing.parse_backup(data, "2026-03")
        self.assertEqual(len(parsed.rows), 2)

    def test_gbk_encoding(self):
        data = (HEADER_CN + "SN-03-1001,2026-03-02T01:00:00Z,合格\n").encode("gbk")
        parsed = parsing.parse_backup(data, "2026-03")
        self.assertEqual(parsed.rows[0].result, "合格")

    def test_missing_column_rejected(self):
        with self.assertRaises(ValueError) as ctx:
            parsing.parse_backup(b"serial_no,result\nSN-1,ok\n", "2026-03")
        self.assertIn("缺少必需列", str(ctx.exception))

    def test_duplicate_serial_rejected_with_line_no(self):
        data = (HEADER_CN +
                "SN-1,2026-03-02T01:00:00Z,合格\n"
                "SN-1,2026-03-03T01:00:00Z,不合格\n").encode()
        with self.assertRaises(ValueError) as ctx:
            parsing.parse_backup(data, "2026-03")
        self.assertIn("第 3 行", str(ctx.exception))

    def test_wrong_month_rejected(self):
        data = (HEADER_EN + "SN-1,2026-02-02T01:00:00Z,合格\n").encode()
        with self.assertRaises(ValueError) as ctx:
            parsing.parse_backup(data, "2026-03")
        self.assertIn("不属于目标月份", str(ctx.exception))

    def test_empty_result_rejected(self):
        data = (HEADER_EN + "SN-1,2026-03-02T01:00:00Z,\n").encode()
        with self.assertRaises(ValueError):
            parsing.parse_backup(data, "2026-03")

    def test_empty_file_and_no_rows(self):
        with self.assertRaises(ValueError):
            parsing.parse_backup(b"", "2026-03")
        with self.assertRaises(ValueError):
            parsing.parse_backup(HEADER_EN.encode(), "2026-03")

    def test_blank_lines_tolerated(self):
        data = (HEADER_CN + GOOD_ROWS + "\n\n").encode()
        parsed = parsing.parse_backup(data, "2026-03")
        self.assertEqual(len(parsed.rows), 2)

    def test_bad_encoding_rejected(self):
        with self.assertRaises(ValueError):
            parsing.parse_backup(b"\xff\xfe\x00bad", "2026-03")


if __name__ == "__main__":
    unittest.main()
