"""PostgreSQL 访问层：分区判定、备份暂存、分区挂接与迁移。

分区模型（见 db/init/001_schema.sql）：
  qc_records            按 inspected_at RANGE 分区的父表
  qc_records_default    默认分区；缺失月份的补报先落在这里
  qc_records_YYYY_MM    月分区

挂接流程（单事务 + 父表 ACCESS EXCLUSIVE 短停写）：
  1. 建无数据的候选月分区（LIKE 父表 INCLUDING DEFAULTS + CHECK）；
  2. 把默认分区中属于该月的数据先迁入候选分区；
  3. 暂存表（备份行）插重时 DO NOTHING —— 同号保留库内值；
  4. DETACH 默认分区 -> ATTACH 候选分区 -> 清空暂存、标记完成。
失败整体回滚，默认分区继续承担该月读写，任务可重试。
"""
from __future__ import annotations

import os
from contextlib import contextmanager
from datetime import datetime, timezone
from typing import Any, Iterator

import psycopg2
import psycopg2.extras
from psycopg2 import sql
from psycopg2.errors import UniqueViolation

from .parsing import ParsedBackup, month_bounds

TABLE = "qc_records"
DEFAULT_PART = "qc_records_default"
STAGING = "qc_recovery_staging"
JOBS = "qc_recovery_jobs"
REPORT_LOG = "qc_report_log"


def dsn() -> str:
    return os.environ.get(
        "DATABASE_URL",
        "postgresql://qc:qc@db:5432/qc",
    )


@contextmanager
def get_conn() -> Iterator[Any]:
    conn = psycopg2.connect(dsn())
    try:
        yield conn
        conn.commit()
    except Exception:
        conn.rollback()
        raise
    finally:
        conn.close()


def _part_name(month: str) -> str:
    return "qc_records_" + month.replace("-", "_")


def month_partition_exists(conn, month: str) -> bool:
    row = conn.execute(
        """
        SELECT 1
        FROM pg_class c
        JOIN pg_inherits i ON i.inhrelid = c.oid
        JOIN pg_class p ON p.oid = i.inhparent
        WHERE p.relname = %s AND c.relname = %s
        LIMIT 1
        """,
        (TABLE, _part_name(month)),
    )
    return conn.fetchone() is not None


def list_partitions(conn) -> list[dict]:
    return conn.execute(
        """
        SELECT c.relname AS name,
               pg_get_expr(c.relpartbound, c.oid) AS bound,
               pg_stat_get_live_tuples(c.oid) AS approx_rows
        FROM pg_class c
        JOIN pg_inherits i ON i.inhrelid = c.oid
        JOIN pg_class p ON p.oid = i.inhparent
        WHERE p.relname = %s
        ORDER BY c.relname
        """,
        (TABLE,),
    ).fetchall()


def create_job(conn, month: str, filename: str) -> str:
    row = conn.execute(
        f"INSERT INTO {JOBS} (target_month, source_filename, status) "
        "VALUES (%s, %s, 'uploaded') RETURNING id",
        (month, filename),
    ).fetchone()
    return row["id"]


def get_job(conn, job_id: str) -> dict | None:
    return conn.execute(f"SELECT * FROM {JOBS} WHERE id = %s", (job_id,)).fetchone()


def list_jobs(conn, limit: int = 50) -> list[dict]:
    return conn.execute(
        f"SELECT * FROM {JOBS} ORDER BY created_at DESC LIMIT %s", (limit,)
    ).fetchall()


def find_open_job(conn, month: str) -> dict | None:
    """该月是否已有未终态（未挂接）的恢复任务。"""
    return conn.execute(
        f"SELECT * FROM {JOBS} WHERE target_month = %s AND status <> 'attached' "
        "ORDER BY created_at DESC LIMIT 1",
        (month,),
    ).fetchone()


def stage_backup(conn, job_id: str, parsed: ParsedBackup) -> int:
    """把校验过的备份行写入暂存表；文件级唯一性已在解析层保证。"""
    payload = [
        (job_id, r.serial_no, r.inspected_at, r.result) for r in parsed.rows
    ]
    psycopg2.extras.execute_values(
        conn,
        f"INSERT INTO {STAGING} (job_id, serial_no, inspected_at, result) VALUES %s",
        payload,
        page_size=1000,
    )
    return len(payload)


def attach_month(conn, job_id: str) -> dict:
    """单事务挂接月分区并迁移数据，返回统计信息。

    调用方应在独立连接/请求中执行；本函数不自行 commit，由 get_conn 统一提交。
    """
    job = conn.execute(f"SELECT * FROM {JOBS} WHERE id = %s FOR UPDATE", (job_id,)).fetchone()
    if job is None:
        raise LookupError("恢复任务不存在")
    if job["status"] == "attached":
        raise RuntimeError("该任务已挂接完成，无需重复操作")
    month = job["target_month"]
    start, end, _ = month_bounds(month)

    if month_partition_exists(conn, month):
        raise RuntimeError(f"{month} 月分区已存在，无法重复挂接")

    part = _part_name(month)
    check_name = f"{part}_month_check"

    def _ts_literal(dt):
        # 显式 UTC ISO 字面量，避免 timestamptz 受会话 TimeZone 影响
        return sql.SQL("TIMESTAMPTZ {}").format(sql.Literal(dt.astimezone(timezone.utc).isoformat()))

    lo, hi = _ts_literal(start), _ts_literal(end)
    staging_count = conn.execute(
        f"SELECT count(*) AS n FROM {STAGING} WHERE job_id = %s", (job_id,)
    ).fetchone()["n"]
    if staging_count == 0:
        raise RuntimeError("暂存表中没有该任务的备份行，无法挂接")

    # 短暂停写：锁住父表，期间任何针对 qc_records 的读写都等待本事务结束
    conn.execute(f"LOCK TABLE {TABLE} IN ACCESS EXCLUSIVE MODE")

    # 1) 候选空分区：继承默认/存储参数与 NOT NULL，但不继承其它约束
    conn.execute(
        sql.SQL("CREATE TABLE {} (LIKE {} INCLUDING DEFAULTS INCLUDING STORAGE)").format(
            sql.Identifier(part), sql.Identifier(TABLE)
        )
    )
    # 手动 ATTACH 要求分区具备与父表匹配的主键/唯一索引，同时供 ON CONFLICT 推断
    conn.execute(
        sql.SQL("ALTER TABLE {} ADD PRIMARY KEY (serial_no, inspected_at)").format(
            sql.Identifier(part)
        )
    )
    conn.execute(
        sql.SQL("ALTER TABLE {} ADD CONSTRAINT {} CHECK (inspected_at >= {} AND inspected_at < {})").format(
            sql.Identifier(part),
            sql.Identifier(check_name),
            lo,
            hi,
        )
    )

    # 2) 默认分区中该月已入库的流水（补报）先迁入候选分区
    moved = conn.execute(
        sql.SQL(
            "INSERT INTO {part} (serial_no, inspected_at, result, created_at) "
            "SELECT serial_no, inspected_at, result, created_at "
            "FROM {default} WHERE inspected_at >= %s AND inspected_at < %s "
            "RETURNING serial_no"
        ).format(part=sql.Identifier(part), default=sql.Identifier(DEFAULT_PART)),
        (start, end),
    ).fetchall()
    moved_serials = {r["serial_no"] for r in moved}

    # 3) 备份行进候选分区；同号保留库内值（默认分区迁过来的行优先，冲突行跳过）
    inserted = conn.execute(
        sql.SQL(
            "INSERT INTO {part} (serial_no, inspected_at, result, created_at) "
            "SELECT serial_no, inspected_at, result, now() "
            "FROM {staging} WHERE job_id = %s "
            "ON CONFLICT (serial_no, inspected_at) DO NOTHING "
            "RETURNING serial_no"
        ).format(part=sql.Identifier(part), staging=sql.Identifier(STAGING)),
        (job_id,),
    ).fetchall()
    inserted_serials = {r["serial_no"] for r in inserted}
    # 同号且保留库内值：暂存行的流水号在候选分区中已存在（来自默认分区迁移）
    duplicate_kept = conn.execute(
        sql.SQL(
            "SELECT count(*) AS n FROM {staging} s WHERE s.job_id = %s "
            "AND EXISTS (SELECT 1 FROM {part} p WHERE p.serial_no = s.serial_no)"
        ).format(staging=sql.Identifier(STAGING), part=sql.Identifier(part)),
        (job_id,),
    ).fetchone()["n"]
    backup_skipped = staging_count - len(inserted_serials)
    if backup_skipped != duplicate_kept:
        # 暂存行要么插入要么同号跳过，两者不一致说明逻辑异常，宁可失败回滚
        raise RuntimeError(
            f"挂接校验异常：跳过 {backup_skipped} 行，但同号命中仅 {duplicate_kept} 行"
        )

    # 默认分区中该月行已全部迁走（冲突行也已在候选分区），删除残留的同号行
    conn.execute(
        sql.SQL("DELETE FROM {default} WHERE inspected_at >= %s AND inspected_at < %s").format(
            default=sql.Identifier(DEFAULT_PART)
        ),
        (start, end),
    )

    # 4) 切换分区结构；默认分区已无该月数据，ATTACH 校验通过。
    #    全程在同一事务内，任何失败都由外层 ROLLBACK 整体还原，默认分区继续可用。
    conn.execute(
        sql.SQL("ALTER TABLE {parent} DETACH PARTITION {default}").format(
            parent=sql.Identifier(TABLE), default=sql.Identifier(DEFAULT_PART)
        )
    )
    conn.execute(
        sql.SQL("ALTER TABLE {parent} ATTACH PARTITION {part} FOR VALUES FROM ({lo}) TO ({hi})").format(
            parent=sql.Identifier(TABLE),
            part=sql.Identifier(part),
            lo=lo,
            hi=hi,
        )
    )
    conn.execute(
        sql.SQL("ALTER TABLE {parent} ATTACH PARTITION {default} DEFAULT").format(
            parent=sql.Identifier(TABLE), default=sql.Identifier(DEFAULT_PART)
        )
    )

    conn.execute(f"DELETE FROM {STAGING} WHERE job_id = %s", (job_id,))
    conn.execute(
        f"UPDATE {JOBS} SET status = 'attached', attached_at = now(), "
        "rows_in_backup = %s, rows_migrated_from_default = %s, "
        "rows_inserted_from_backup = %s, duplicate_serials_kept_db = %s, "
        "error = NULL WHERE id = %s",
        (
            staging_count,
            len(moved_serials),
            len(inserted_serials),
            duplicate_kept,
            job_id,
        ),
    )
    return {
        "partition": part,
        "rows_in_backup": staging_count,
        "rows_migrated_from_default": len(moved_serials),
        "rows_inserted_from_backup": len(inserted_serials),
        "duplicate_serials_kept_db": duplicate_kept,
    }


# ---------- 业务查询与补报 ----------

def list_records(conn, month: str, limit: int = 500) -> list[dict]:
    start, end, _ = month_bounds(month)
    return conn.execute(
        f"""
        SELECT r.serial_no, r.inspected_at, r.result, r.created_at,
               pc.relname AS source_partition
        FROM {TABLE} r
        JOIN pg_class pc ON pc.oid = r.tableoid
        WHERE r.inspected_at >= %s AND r.inspected_at < %s
        ORDER BY r.inspected_at, r.serial_no
        LIMIT %s
        """,
        (start, end, limit),
    ).fetchall()


def count_records_by_month(conn) -> list[dict]:
    return conn.execute(
        f"""
        SELECT to_char(date_trunc('month', inspected_at), 'YYYY-MM') AS month,
               count(*) AS rows,
               min(pc.relname) AS sample_partition
        FROM {TABLE} r
        JOIN pg_class pc ON pc.oid = r.tableoid
        GROUP BY 1
        ORDER BY 1
        """
    ).fetchall()


def list_reports(conn, month: str | None = None, limit: int = 200) -> list[dict]:
    if month:
        start, end, _ = month_bounds(month)
        return conn.execute(
            f"""
            SELECT *
            FROM {REPORT_LOG}
            WHERE inspected_at >= %s AND inspected_at < %s
            ORDER BY created_at DESC
            LIMIT %s
            """,
            (start, end, limit),
        ).fetchall()
    return conn.execute(
        f"SELECT * FROM {REPORT_LOG} ORDER BY created_at DESC LIMIT %s",
        (limit,),
    ).fetchall()


def insert_report(conn, serial_no: str, inspected_at: datetime, result: str) -> dict:
    """补报写入。月分区存在则进月分区，否则进默认分区；同号冲突报错给页面。"""
    try:
        row = conn.execute(
            f"""
            INSERT INTO {TABLE} (serial_no, inspected_at, result)
            VALUES (%s, %s, %s)
            RETURNING serial_no, inspected_at, result, created_at, tableoid
            """,
            (serial_no, inspected_at, result),
        ).fetchone()
    except UniqueViolation as exc:
        raise DuplicateSerialError(
            f"流水号 {serial_no} 已存在，同号补报被拒绝（库内值保留）"
        ) from exc
    part = conn.execute(
        "SELECT relname FROM pg_class WHERE oid = %s", (row["tableoid"],)
    ).fetchone()["relname"]
    conn.execute(
        f"INSERT INTO {REPORT_LOG} (serial_no, inspected_at, result, source_partition) "
        "VALUES (%s, %s, %s, %s)",
        (serial_no, inspected_at, result, part),
    )
    return {
        "serial_no": row["serial_no"],
        "inspected_at": row["inspected_at"],
        "result": row["result"],
        "created_at": row["created_at"],
        "source_partition": part,
    }


class DuplicateSerialError(Exception):
    pass
