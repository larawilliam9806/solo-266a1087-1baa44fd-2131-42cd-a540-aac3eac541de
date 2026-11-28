-- 质检流水：按 inspected_at（UTC）做 RANGE 分区。
-- 缺失月份没有专属分区时，补报数据落在默认分区 qc_records_default。
CREATE TABLE qc_records (
    serial_no     text        NOT NULL,
    inspected_at  timestamptz NOT NULL,
    result        text        NOT NULL,
    created_at    timestamptz NOT NULL DEFAULT now(),
    PRIMARY KEY (serial_no, inspected_at)
) PARTITION BY RANGE (inspected_at);

COMMENT ON TABLE qc_records IS '质检流水父表，按月 RANGE 分区';

-- 已有月分区（演示：1 月、2 月、4 月；3 月缺失 -> 落默认分区）
CREATE TABLE qc_records_2026_01 PARTITION OF qc_records
    FOR VALUES FROM ('2026-01-01T00:00:00Z') TO ('2026-02-01T00:00:00Z');
CREATE TABLE qc_records_2026_02 PARTITION OF qc_records
    FOR VALUES FROM ('2026-02-01T00:00:00Z') TO ('2026-03-01T00:00:00Z');
CREATE TABLE qc_records_2026_04 PARTITION OF qc_records
    FOR VALUES FROM ('2026-04-01T00:00:00Z') TO ('2026-05-01T00:00:00Z');

-- 默认分区：承载缺失月份（本演示为 2026-03）的补报
CREATE TABLE qc_records_default PARTITION OF qc_records DEFAULT;

-- 备份恢复任务
CREATE TABLE qc_recovery_jobs (
    id                          uuid PRIMARY KEY DEFAULT gen_random_uuid(),
    target_month                char(7)     NOT NULL,
    source_filename             text        NOT NULL,
    status                      text        NOT NULL DEFAULT 'uploaded'
        CHECK (status IN ('uploaded', 'attached', 'failed')),
    rows_in_backup              integer,
    rows_migrated_from_default  integer,
    rows_inserted_from_backup   integer,
    duplicate_serials_kept_db   integer,
    error                       text,
    created_at                  timestamptz NOT NULL DEFAULT now(),
    attached_at                 timestamptz
);

COMMENT ON TABLE qc_recovery_jobs IS '备份上传与月分区挂接任务';

-- 备份暂存表：挂接成功前对流水查询不可见
CREATE TABLE qc_recovery_staging (
    job_id        uuid        NOT NULL REFERENCES qc_recovery_jobs(id),
    serial_no     text        NOT NULL,
    inspected_at  timestamptz NOT NULL,
    result        text        NOT NULL,
    staged_at     timestamptz NOT NULL DEFAULT now()
);

-- 同一任务内流水号唯一（文件级唯一性的数据库兜底）
CREATE UNIQUE INDEX uq_staging_job_serial
    ON qc_recovery_staging (job_id, serial_no);

COMMENT ON TABLE qc_recovery_staging IS '备份行暂存区，挂接成功前对业务查询不可见';

-- 补报审计日志
CREATE TABLE qc_report_log (
    id                bigserial PRIMARY KEY,
    serial_no         text        NOT NULL,
    inspected_at      timestamptz NOT NULL,
    result            text        NOT NULL,
    source_partition  text        NOT NULL,
    created_at        timestamptz NOT NULL DEFAULT now()
);

COMMENT ON TABLE qc_report_log IS '网页补报审计，记录写入时落在哪个分区';

CREATE INDEX idx_qc_records_inspected ON qc_records (inspected_at);
CREATE INDEX idx_report_log_month ON qc_report_log (inspected_at);
