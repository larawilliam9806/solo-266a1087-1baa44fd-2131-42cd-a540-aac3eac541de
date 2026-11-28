"""Flask 恢复页：按月查流水/补报、上传备份、挂接月分区。"""
from __future__ import annotations

import os
from functools import wraps

import psycopg2
import psycopg2.extras
from flask import Flask, abort, flash, redirect, render_template, request, url_for

from . import db
from .parsing import MONTH_RE, parse_backup, parse_utc_timestamp


def create_app() -> Flask:
    app = Flask(__name__)
    app.config["SECRET_KEY"] = os.environ.get("SECRET_KEY", "dev-only-change-me")
    app.config["MAX_CONTENT_LENGTH"] = 64 * 1024 * 1024  # 备份上限 64MB

    def dict_cursor(conn):
        return conn.cursor(cursor_factory=psycopg2.extras.RealDictCursor)

    def with_cursor(fn):
        @wraps(fn)
        def wrapper(*args, **kwargs):
            with db.get_conn() as conn:
                cur = dict_cursor(conn)
                try:
                    return fn(cur, *args, **kwargs)
                finally:
                    cur.close()

        return wrapper

    def valid_month(value: str | None) -> str:
        if not value or not MONTH_RE.match(value):
            abort(400, "月份参数格式应为 YYYY-MM")
        return value

    # ---------- 总览 ----------
    @app.route("/")
    @with_cursor
    def index(cur):
        partitions = db.list_partitions(cur)
        months = db.count_records_by_month(cur)
        jobs = db.list_jobs(cur, limit=10)
        return render_template(
            "index.html", partitions=partitions, months=months, jobs=jobs
        )

    # ---------- 按月查流水 ----------
    @app.route("/records")
    @with_cursor
    def records(cur):
        month = valid_month(request.args.get("month"))
        rows = db.list_records(cur, month)
        exists = db.month_partition_exists(cur, month)
        return render_template(
            "records.html", month=month, rows=rows, partition_exists=exists
        )

    # ---------- 补报记录 ----------
    @app.route("/reports")
    @with_cursor
    def reports(cur):
        month = request.args.get("month")
        if month:
            valid_month(month)
        rows = db.list_reports(cur, month)
        return render_template("reports.html", month=month, rows=rows)

    @app.route("/reports/new", methods=["POST"])
    @with_cursor
    def new_report(cur):
        month = valid_month(request.form.get("month"))
        serial = (request.form.get("serial_no") or "").strip()
        result = (request.form.get("result") or "").strip()
        raw_time = (request.form.get("inspected_at") or "").strip()
        if not serial or not result or not raw_time:
            flash("流水号、UTC 时间、质检结果均为必填", "error")
            return redirect(url_for("reports", month=month))
        try:
            ts = parse_utc_timestamp(raw_time)
            if not ts.strftime("%Y-%m") == month:
                raise ValueError(f"时间 {ts.isoformat()} 不属于 {month}")
            saved = db.insert_report(cur, serial, ts, result)
        except (ValueError, db.DuplicateSerialError) as exc:
            flash(str(exc), "error")
            return redirect(url_for("reports", month=month))
        flash(
            f"补报已写入 {saved['source_partition']}：{saved['serial_no']}", "ok"
        )
        return redirect(url_for("reports", month=month))

    # ---------- 备份上传（暂存，挂接前不可见） ----------
    @app.route("/jobs", methods=["GET"])
    @with_cursor
    def jobs(cur):
        rows = db.list_jobs(cur)
        return render_template("jobs.html", jobs=rows)

    @app.route("/jobs", methods=["POST"])
    @with_cursor
    def upload_job(cur):
        month = valid_month(request.form.get("month"))
        upload = request.files.get("backup")
        if upload is None or not upload.filename:
            flash("请选择备份 CSV 文件", "error")
            return redirect(url_for("jobs"))
        if db.month_partition_exists(cur, month):
            flash(f"{month} 月分区已存在，无需恢复", "error")
            return redirect(url_for("jobs"))
        open_job = db.find_open_job(cur, month)
        if open_job:
            flash(
                f"{month} 已有未挂接的恢复任务 {open_job['id'][:8]}，请先挂接或放弃后再上传",
                "error",
            )
            return redirect(url_for("jobs"))

        data = upload.read()
        try:
            parsed = parse_backup(data, month)
        except ValueError as exc:
            flash(f"备份校验失败，未写入任何数据：{exc}", "error")
            return redirect(url_for("jobs"))

        job_id = db.create_job(cur, month, upload.filename)
        staged = db.stage_backup(cur, job_id, parsed)
        cur.execute(
            "UPDATE qc_recovery_jobs SET rows_in_backup = %s WHERE id = %s",
            (staged, job_id),
        )
        flash(
            f"备份已暂存 {staged} 行（任务 {job_id[:8]}…）。挂接成功前这些行在流水查询中不可见，"
            "该月补报仍会正常写入默认分区。",
            "ok",
        )
        return redirect(url_for("job_detail", job_id=job_id))

    @app.route("/jobs/<job_id>")
    @with_cursor
    def job_detail(cur, job_id):
        job = db.get_job(cur, job_id)
        if job is None:
            abort(404)
        if job["status"] != "attached":
            cur.execute(
                "SELECT count(*) AS n FROM qc_recovery_staging WHERE job_id = %s",
                (job_id,),
            )
            staged = cur.fetchone()["n"]
        else:
            staged = 0
        return render_template("job_detail.html", job=job, staged_rows=staged)

    @app.route("/jobs/<job_id>/attach", methods=["POST"])
    def attach(job_id):
        try:
            with db.get_conn() as conn:
                cur = dict_cursor(conn)
                try:
                    stats = db.attach_month(cur, job_id)
                finally:
                    cur.close()
        except LookupError:
            abort(404)
        except Exception as exc:  # 事务已回滚；默认分区继续提供读写，允许重试
            with db.get_conn() as conn:
                cur = dict_cursor(conn)
                # 并发场景下任务可能已被另一请求挂接成功，不得覆盖成功状态
                cur.execute(
                    "UPDATE qc_recovery_jobs SET status = 'failed', error = %s "
                    "WHERE id = %s AND status <> 'attached'",
                    (str(exc), job_id),
                )
                cur.close()
            flash(f"挂接失败，已回滚，默认分区继续承担该月读写，可重试：{exc}", "error")
            return redirect(url_for("job_detail", job_id=job_id))
        flash(
            "挂接成功：新分区 {partition}，备份入库 {inserted} 行，默认分区迁入 {migrated} 行，"
            "同号保留库内值 {dup} 个。原入口已切换到新分区。".format(
                partition=stats["partition"],
                inserted=stats["rows_inserted_from_backup"],
                migrated=stats["rows_migrated_from_default"],
                dup=stats["duplicate_serials_kept_db"],
            ),
            "ok",
        )
        return redirect(url_for("job_detail", job_id=job_id))

    @app.route("/jobs/<job_id>/abandon", methods=["POST"])
    @with_cursor
    def abandon(cur, job_id):
        job = db.get_job(cur, job_id)
        if job is None:
            abort(404)
        if job["status"] == "attached":
            flash("已挂接的任务不能放弃", "error")
            return redirect(url_for("job_detail", job_id=job_id))
        cur.execute("DELETE FROM qc_recovery_staging WHERE job_id = %s", (job_id,))
        cur.execute("DELETE FROM qc_recovery_jobs WHERE id = %s", (job_id,))
        flash(f"任务 {job_id[:8]} 已放弃，暂存行已清理，可重新上传 {job['target_month']} 备份", "ok")
        return redirect(url_for("jobs"))

    @app.route("/healthz")
    def healthz():
        try:
            with db.get_conn() as conn:
                cur = conn.cursor()
                cur.execute("SELECT 1")
                cur.close()
            return {"status": "ok"}, 200
        except Exception as exc:  # pragma: no cover
            return {"status": "error", "detail": str(exc)}, 503

    @app.errorhandler(400)
    def bad_request(err):
        return render_template("error.html", code=400, message=err.description), 400

    @app.errorhandler(404)
    def not_found(err):
        return render_template("error.html", code=404, message="页面或任务不存在"), 404

    @app.template_filter("dt")
    def fmt_dt(value):
        if value is None:
            return ""
        try:
            return value.strftime("%Y-%m-%d %H:%M:%S UTC")
        except AttributeError:
            return str(value)

    return app
