-- 事务回滚式自检：在真实分区结构上完整演练一次“缺失月挂接”，
-- 结束时 ROLLBACK，不污染演示数据。
-- 用法：docker compose exec -T db psql -U qc -d qc -v ON_ERROR_STOP=1 -f /selftest/selftest.sql
\set ON_ERROR_STOP on
BEGIN;

DO $$
DECLARE
    v_month char(7) := '2026-03';
    v_part text := 'qc_records_2026_03';
    v_check text := 'qc_records_2026_03_month_check';
    v_default_count int;
    v_migrated int;
    v_inserted int;
    v_kept_value text;
    v_part_of_default text;
BEGIN
    -- 前置：3 月没有专属分区，数据在默认分区
    SELECT count(*) INTO v_default_count
    FROM qc_records_default
    WHERE inspected_at >= '2026-03-01' AND inspected_at < '2026-04-01';
    IF v_default_count <> 4 THEN
        RAISE EXCEPTION '前置条件失败：默认分区 3 月行数=%，期望 4', v_default_count;
    END IF;

    -- 模拟暂存备份（含与库内同号的 SN-03-1004，备份值不同）
    CREATE TEMP TABLE tmp_staging (LIKE qc_records INCLUDING DEFAULTS) ON COMMIT DROP;
    INSERT INTO tmp_staging (serial_no, inspected_at, result) VALUES
      ('SN-03-1004', '2026-03-28T12:00:00Z', '备份值-复检合格'),
      ('SN-03-1005', '2026-03-05T03:15:00Z', '合格'),
      ('SN-03-1006', '2026-03-09T22:40:00Z', '不合格');

    LOCK TABLE qc_records IN ACCESS EXCLUSIVE MODE;

    EXECUTE format('CREATE TABLE %I (LIKE qc_records INCLUDING DEFAULTS INCLUDING STORAGE)', v_part);
    EXECUTE format('ALTER TABLE %I ADD PRIMARY KEY (serial_no, inspected_at)', v_part);
    EXECUTE format('ALTER TABLE %I ADD CONSTRAINT %I CHECK (inspected_at >= %L AND inspected_at < %L)',
                   v_part, v_check, '2026-03-01T00:00:00Z', '2026-04-01T00:00:00Z');

    -- 默认分区该月数据先迁入
    EXECUTE format(
        'INSERT INTO %I (serial_no, inspected_at, result, created_at) '
        'SELECT serial_no, inspected_at, result, created_at FROM qc_records_default '
        'WHERE inspected_at >= %L AND inspected_at < %L',
        v_part, '2026-03-01T00:00:00Z', '2026-04-01T00:00:00Z');
    GET DIAGNOSTICS v_migrated = ROW_COUNT;
    IF v_migrated <> 4 THEN
        RAISE EXCEPTION '迁移行数=%，期望 4', v_migrated;
    END IF;

    -- 备份并入，同号 DO NOTHING，库内值保留
    EXECUTE format(
        'INSERT INTO %I (serial_no, inspected_at, result, created_at) '
        'SELECT serial_no, inspected_at, result, now() FROM tmp_staging '
        'ON CONFLICT (serial_no, inspected_at) DO NOTHING', v_part);
    GET DIAGNOSTICS v_inserted = ROW_COUNT;
    IF v_inserted <> 2 THEN
        RAISE EXCEPTION '备份插入行数=%，期望 2（同号 1 行被跳过）', v_inserted;
    END IF;

    EXECUTE format('SELECT result FROM %I WHERE serial_no = %L', v_part, 'SN-03-1004')
        INTO v_kept_value;
    IF v_kept_value <> '库内值-待复检' THEN
        RAISE EXCEPTION '同号保留失败：实际值=%', v_kept_value;
    END IF;

    EXECUTE 'DELETE FROM qc_records_default WHERE inspected_at >= $1 AND inspected_at < $2'
        USING '2026-03-01T00:00:00Z', '2026-04-01T00:00:00Z';

    ALTER TABLE qc_records DETACH PARTITION qc_records_default;
    EXECUTE format('ALTER TABLE qc_records ATTACH PARTITION %I FOR VALUES FROM (%L) TO (%L)',
                   v_part, '2026-03-01T00:00:00Z', '2026-04-01T00:00:00Z');
    ALTER TABLE qc_records ATTACH PARTITION qc_records_default DEFAULT;

    -- 挂接后：父表查询 3 月共 6 行，来源是新分区；补报新行也进新分区
    IF (SELECT count(*) FROM qc_records
        WHERE inspected_at >= '2026-03-01' AND inspected_at < '2026-04-01') <> 6 THEN
        RAISE EXCEPTION '挂接后父表 3 月行数不为 6';
    END IF;

    SELECT pg.relname INTO v_part_of_default
    FROM qc_records r JOIN pg_class pg ON pg.oid = r.tableoid
    WHERE r.serial_no = 'SN-03-1001';
    IF v_part_of_default <> v_part THEN
        RAISE EXCEPTION '原入口未切换到新分区，实际=%', v_part_of_default;
    END IF;

    INSERT INTO qc_records (serial_no, inspected_at, result)
    VALUES ('SN-03-9999', '2026-03-31T23:59:00Z', '挂接后补报');
    SELECT pg.relname INTO v_part_of_default
    FROM qc_records r JOIN pg_class pg ON pg.oid = r.tableoid
    WHERE r.serial_no = 'SN-03-9999';
    IF v_part_of_default <> v_part THEN
        RAISE EXCEPTION '挂接后补报未写入新分区，实际=%', v_part_of_default;
    END IF;

    RAISE NOTICE 'SELFTEST OK: 迁移 4 行、备份插入 2 行、同号保留库内值、原入口已切换到 %', v_part;
END $$;

ROLLBACK;
