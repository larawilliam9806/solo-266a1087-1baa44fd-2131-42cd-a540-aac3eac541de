-- 演示数据：
--   1/2/4 月数据落在各自月分区；
--   3 月没有分区，补报先落默认分区 qc_records_default；
--   其中 SN-03-1004 与示例备份同号但结果不同，用于验证“同号保留库内值”。
INSERT INTO qc_records (serial_no, inspected_at, result) VALUES
  ('SN-01-1001', '2026-01-05T02:00:00Z', '合格'),
  ('SN-01-1002', '2026-01-18T09:30:00Z', '不合格'),
  ('SN-02-2001', '2026-02-03T11:10:00Z', '合格'),
  ('SN-02-2002', '2026-02-22T14:00:00Z', '复检合格'),
  ('SN-04-4001', '2026-04-08T08:00:00Z', '合格');

-- 缺失月份 2026-03 的产线补报（落在默认分区）
INSERT INTO qc_records (serial_no, inspected_at, result) VALUES
  ('SN-03-1001', '2026-03-02T01:00:00Z', '合格'),
  ('SN-03-1002', '2026-03-10T07:45:00Z', '不合格'),
  ('SN-03-1003', '2026-03-21T19:20:00Z', '合格'),
  ('SN-03-1004', '2026-03-28T12:00:00Z', '库内值-待复检');

INSERT INTO qc_report_log (serial_no, inspected_at, result, source_partition) VALUES
  ('SN-03-1001', '2026-03-02T01:00:00Z', '合格', 'qc_records_default'),
  ('SN-03-1002', '2026-03-10T07:45:00Z', '不合格', 'qc_records_default'),
  ('SN-03-1003', '2026-03-21T19:20:00Z', '合格', 'qc_records_default'),
  ('SN-03-1004', '2026-03-28T12:00:00Z', '库内值-待复检', 'qc_records_default');
