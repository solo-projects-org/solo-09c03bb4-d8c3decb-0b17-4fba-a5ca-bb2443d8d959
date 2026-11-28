"""Flask application factory and HTTP routes."""

from __future__ import annotations

import hmac
import io
import os
import secrets
import sqlite3

from flask import (
    Flask,
    flash,
    redirect,
    render_template,
    request,
    send_file,
    session,
    url_for,
)
from werkzeug.exceptions import RequestEntityTooLarge

from . import handover, ledger, reports
from .db import close_db, get_db, init_db
from .reconcile import (
    AnalysisLimitError,
    LedgerIntegrityError,
    analyze,
    format_intervals,
)
from .util import ConflictError, ValidationError

# Uploaded reports are capped at 4 MiB by our own parser; give the request
# body a little headroom so our message wins over Flask's generic 413.
MAX_CONTENT_LENGTH = 6 * 1024 * 1024


def _env_int(name: str, default: int) -> int:
    raw = os.environ.get(name)
    if raw is None or raw == "":
        return default
    try:
        value = int(raw)
    except ValueError as exc:
        raise RuntimeError(f"环境变量 {name} 必须是整数，收到 {raw!r}") from exc
    if value < 0:
        raise RuntimeError(f"环境变量 {name} 不能为负数")
    return value


def create_app(config: dict | None = None) -> Flask:
    app = Flask(__name__)
    app.config.from_mapping(
        SECRET_KEY=os.environ.get("SECRET_KEY", "dev-only-change-me"),
        DATABASE_PATH=os.environ.get("DATABASE_PATH", "/data/refunds.sqlite3"),
        MAX_BATCHES_SCANNED=_env_int("MAX_BATCHES_SCANNED", 2000),
        MAX_CONTENT_LENGTH=MAX_CONTENT_LENGTH,
        CSRF_ENABLED=True,
    )
    if config:
        app.config.update(config)

    if app.config["SECRET_KEY"] == "dev-only-change-me":
        app.logger.warning(
            "SECRET_KEY 仍是开发默认值；生产环境请通过环境变量设置随机密钥。"
        )

    app.teardown_appcontext(close_db)
    with app.app_context():
        init_db()

    def csrf_token() -> str:
        token = session.get("csrf_token")
        if not token:
            token = secrets.token_urlsafe(32)
            session["csrf_token"] = token
        return token

    app.jinja_env.globals["csrf_token"] = csrf_token

    @app.before_request
    def verify_csrf():
        if not app.config["CSRF_ENABLED"]:
            return None
        if request.method not in ("POST", "PUT", "PATCH", "DELETE"):
            return None
        expected = session.get("csrf_token")
        supplied = request.form.get("csrf_token", "")
        if (
            not expected
            or not supplied
            or not hmac.compare_digest(expected, supplied)
        ):
            flash("表单已过期或来源不合法，请刷新页面后重试", "error")
            return redirect(url_for("index"))
        return None

    @app.after_request
    def security_headers(response):
        response.headers.setdefault("X-Content-Type-Options", "nosniff")
        response.headers.setdefault("X-Frame-Options", "DENY")
        response.headers.setdefault("Referrer-Policy", "same-origin")
        return response

    @app.errorhandler(RequestEntityTooLarge)
    def too_large(_exc):
        flash("上传文件过大（请求体上限 6 MiB）", "error")
        return redirect(url_for("audit_page"))

    @app.template_filter("intervals")
    def intervals_filter(values):
        return format_intervals([tuple(pair) for pair in values])

    @app.template_filter("cents")
    def cents_filter(value: int) -> str:
        sign = "-" if value < 0 else ""
        whole, frac = divmod(abs(int(value)), 100)
        return f"{sign}{whole:,}.{frac:02d}"

    @app.get("/healthz")
    def healthz():
        get_db().execute("SELECT 1").fetchone()
        return {"status": "ok"}

    @app.get("/")
    def index():
        conn = get_db()
        return render_template(
            "index.html",
            watermark=ledger.posted_watermark(conn),
            next_seq=ledger.next_seq(conn),
            batches=ledger.list_batches(conn, limit=30),
            active=ledger.active_batch(conn),
            runs=reports.list_runs(conn, limit=10),
            opening=handover.active_opening(conn),
            posted=ledger.list_posted_batches(conn),
        )

    # ------------------------------------------------------------------ ledger
    @app.post("/batches")
    def create_batch():
        conn = get_db()
        note = request.form.get("note", "")
        biz_date = request.form.get("biz_date", "")
        store_rows = request.form.getlist("store")
        amount_rows = request.form.getlist("amount")
        try:
            batch = ledger.create_batch(
                conn, list(zip(store_rows, amount_rows)), note, biz_date
            )
        except ValidationError as exc:
            flash(str(exc), "error")
        except ConflictError as exc:
            flash(str(exc), "error")
        except sqlite3.Error:
            app.logger.exception("create_batch failed")
            flash("数据库错误，批次未创建", "error")
        else:
            flash(f"批次 #{batch.id} 已暂存（补账中），复核后入账", "success")
        return redirect(url_for("index"))

    @app.post("/batches/<int:batch_id>/commit")
    def commit_batch(batch_id: int):
        conn = get_db()
        try:
            batch = ledger.commit_batch(conn, batch_id)
        except (ValidationError, ConflictError) as exc:
            flash(str(exc), "error")
        except sqlite3.Error:
            app.logger.exception("commit_batch failed")
            flash("数据库错误，入账未生效", "error")
        else:
            flash(f"批次 #{batch.id} 已入账为第 {batch.seq} 批", "success")
        return redirect(url_for("index"))

    @app.post("/batches/<int:batch_id>/fail")
    def fail_batch(batch_id: int):
        conn = get_db()
        try:
            batch = ledger.fail_batch(conn, batch_id, request.form.get("reason", ""))
        except (ValidationError, ConflictError) as exc:
            flash(str(exc), "error")
        except sqlite3.Error:
            app.logger.exception("fail_batch failed")
            flash("数据库错误，状态未变更", "error")
        else:
            flash(f"批次 #{batch.id} 已标记失败；批号未消耗", "success")
        return redirect(url_for("index"))

    # --------------------------------------------------------------- handover
    @app.post("/handover")
    def run_handover():
        """核准新期初：两张旧账余额表推回期初，一致才启用新版本。"""
        conn = get_db()
        try:
            seq_a, seq_b = handover.parse_handover_seqs(
                conn, request.form.get("seq_a", ""), request.form.get("seq_b", "")
            )
            upload_a = request.files.get("table_a")
            upload_b = request.files.get("table_b")
            if upload_a is None or not upload_a.filename:
                raise ValidationError("请上传先批号对应的全店累计净退款表")
            if upload_b is None or not upload_b.filename:
                raise ValidationError("请上传后批号对应的全店累计净退款表")
            table_a = handover.parse_balance_csv(upload_a.read())
            table_b = handover.parse_balance_csv(upload_b.read())
            evaluation = handover.evaluate_handover(
                conn, seq_a, seq_b, table_a, table_b
            )
        except ValidationError as exc:
            flash(str(exc), "error")
            return redirect(url_for("index"))
        except LedgerIntegrityError as exc:
            app.logger.error("ledger integrity error: %s", exc)
            flash(f"账本一致性异常：{exc}", "error")
            return redirect(url_for("index"))

        if not evaluation.consistent:
            # 推算不一致：列出门店与两边推算值，原期初继续有效。
            app.logger.info(
                "handover %s->%s rejected: %d mismatched stores",
                seq_a, seq_b, len(evaluation.mismatches),
            )
            return render_template(
                "handover_mismatch.html",
                seq_a=seq_a,
                seq_b=seq_b,
                file_a=upload_a.filename[:200],
                file_b=upload_b.filename[:200],
                mismatches=evaluation.mismatches[: handover.MAX_MISMATCH_ROWS],
                mismatch_total=len(evaluation.mismatches),
                opening=handover.active_opening(conn),
            )

        try:
            opening = handover.create_opening(
                conn, seq_a, seq_b, evaluation.opening_a
            )
        except sqlite3.Error:
            app.logger.exception("run_handover failed")
            flash("数据库错误，新期初未启用", "error")
            return redirect(url_for("index"))
        flash(
            f"两张交割表推算一致：期初版本 #{opening.id} 已启用"
            f"（交割批号 {seq_a}→{seq_b}，非零门店 {len(opening.balances)} 个）",
            "success",
        )
        return redirect(url_for("index"))

    # ------------------------------------------------------------------- audit
    @app.get("/audit")
    def audit_page():
        conn = get_db()
        return render_template(
            "audit.html",
            watermark=ledger.posted_watermark(conn),
            active=ledger.active_batch(conn),
            opening=handover.active_opening(conn),
        )

    @app.post("/audit")
    def run_audit():
        conn = get_db()
        upload = request.files.get("report")
        # 核查快照：开始取数时固定水位与期初版本，之后的入账/交割不影响本次。
        watermark = ledger.posted_watermark(conn)
        opening = handover.active_opening(conn)
        try:
            if upload is None or not upload.filename:
                raise ValidationError("请选择日报 CSV 文件")
            parsed = reports.parse_report_csv(upload.read())
            result = analyze(
                conn,
                parsed.pages,
                watermark,
                opening=opening.balances_dict if opening else None,
                max_batches=app.config["MAX_BATCHES_SCANNED"],
            )
            run_id = reports.save_run(
                conn,
                watermark=watermark,
                filename=upload.filename[:200],
                parsed=parsed,
                result=result,
                opening=opening,
            )
        except ValidationError as exc:
            flash(str(exc), "error")
            return redirect(url_for("audit_page"))
        except AnalysisLimitError as exc:
            flash(str(exc), "error")
            return redirect(url_for("audit_page"))
        except LedgerIntegrityError as exc:
            app.logger.error("ledger integrity error: %s", exc)
            flash(f"账本一致性异常：{exc}", "error")
            return redirect(url_for("audit_page"))
        except ValueError as exc:  # defensive: analyze() invariants
            app.logger.warning("audit rejected: %s", exc)
            flash(f"核查输入不合法：{exc}", "error")
            return redirect(url_for("audit_page"))
        except sqlite3.Error:
            app.logger.exception("run_audit failed")
            flash("数据库错误，核查未保存", "error")
            return redirect(url_for("audit_page"))
        return redirect(url_for("audit_run", run_id=run_id))

    @app.get("/audit/<int:run_id>")
    def audit_run(run_id: int):
        conn = get_db()
        run = reports.load_run(conn, run_id)
        if run is None:
            flash("核查记录不存在", "error")
            return redirect(url_for("audit_page"))
        observations = conn.execute(
            "SELECT page_no, store_code, amount_cents FROM audit_observations "
            "WHERE run_id = ? ORDER BY page_no, store_code",
            (run_id,),
        ).fetchall()
        by_page: dict[int, list[dict]] = {}
        for row in observations:
            by_page.setdefault(int(row["page_no"]), []).append(
                {"store": row["store_code"], "amount": int(row["amount_cents"])}
            )
        return render_template(
            "audit_run.html",
            run=run,
            observations=by_page,
            current_watermark=ledger.posted_watermark(conn),
            current_opening=handover.active_opening(conn),
            active=ledger.active_batch(conn),
        )

    @app.get("/audit/<int:run_id>/export.json")
    def export_run(run_id: int):
        conn = get_db()
        row = conn.execute(
            "SELECT pages_json FROM audit_runs WHERE id = ?", (run_id,)
        ).fetchone()
        if row is None:
            flash("核查记录不存在", "error")
            return redirect(url_for("audit_page"))
        payload = io.BytesIO(row["pages_json"].encode("utf-8"))
        return send_file(
            payload,
            mimetype="application/json",
            as_attachment=True,
            download_name=f"audit-{run_id}.json",
        )

    return app
