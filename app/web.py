"""Flask 恢复页。

路由：
- GET  /                 上传页 + 当前演示目录内容
- POST /restore          上传 TAR 并执行整批还原，渲染结果/失败页
- GET  /reports/<rid>   回看已持久化的还原报告
- POST /demo/seed        写入演示用旧文件（幂等）
- POST /demo/reset       清空演示目录（本地演示用）
- GET  /healthz         健康检查
"""
from __future__ import annotations

import contextlib
import dataclasses
import json
import os
import uuid
from pathlib import Path

from flask import (
    Flask,
    abort,
    flash,
    jsonify,
    redirect,
    render_template,
    request,
    url_for,
)
from werkzeug.exceptions import RequestEntityTooLarge

from .config import Settings
from .engine import (
    RestoreError,
    RestoreReport,
    commit_restore,
    failure_report,
    restore_lock,
)
from .seed import list_tree, reset_demo, seed_demo


def _safe_upload_name(original: str) -> str:
    """保留扩展名，主体用随机串，避免原始文件名带来的路径问题。"""
    suffix = ""
    lower = original.lower()
    for ext in (".tar.gz", ".tgz", ".tar"):
        if lower.endswith(ext):
            suffix = ext
            break
    return f"{uuid.uuid4().hex}{suffix}"


def write_report(settings: Settings, report: RestoreReport) -> Path:
    """原子写入 JSON 报告并回读校验，返回最终路径。

    流程：同目录临时文件（O_EXCL 随机名）→ 写满 + flush + fsync →
    ``os.replace`` 原子改名 → 重新读取并按 :class:`RestoreReport` 重建
    （与 ``GET /reports/<id>`` 同一加载口径）。

    任何一步失败都清理临时文件；若改名后回读失败则删除最终文件，
    因此报告目录里绝不会留下半份 / 不可回看的报告。
    """
    report_dir = settings.report_dir
    report_dir.mkdir(parents=True, exist_ok=True)
    final = report_dir / f"{report.id}.json"
    payload = json.dumps(report.to_json(), ensure_ascii=False, indent=2).encode("utf-8")
    tmp = report_dir / f".{report.id}.json.tmp-{os.getpid()}-{uuid.uuid4().hex[:8]}"
    replaced = False
    try:
        fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o644)
        try:
            with os.fdopen(fd, "wb") as fh:
                fh.write(payload)
                fh.flush()
                os.fsync(fh.fileno())
        except BaseException:
            with contextlib.suppress(OSError):
                tmp.unlink()
            raise

        os.replace(tmp, final)
        replaced = True

        # 尽力 fsync 目录，保证改名持久化（失败不影响内容正确性）
        with contextlib.suppress(OSError):
            dir_fd = os.open(report_dir, os.O_RDONLY)
            try:
                os.fsync(dir_fd)
            finally:
                os.close(dir_fd)

        # 整份报告必须能被重新解析为报告对象，才算“可以回看”
        data = json.loads(final.read_text(encoding="utf-8"))
        known = {f.name for f in dataclasses.fields(RestoreReport)}
        RestoreReport(**{k: v for k, v in data.items() if k in known})
    except BaseException:
        if replaced:
            with contextlib.suppress(OSError):
                final.unlink()
        else:
            with contextlib.suppress(OSError):
                tmp.unlink()
        raise
    return final


def _load_report(settings: Settings, rid: str) -> RestoreReport:
    if not rid or not all(c.isalnum() for c in rid):
        abort(404)
    path = settings.report_dir / f"{rid}.json"
    if not path.is_file():
        abort(404)
    data = json.loads(path.read_text(encoding="utf-8"))
    known = {f.name for f in dataclasses.fields(RestoreReport)}
    return RestoreReport(**{k: v for k, v in data.items() if k in known})


def _recent_reports(settings: Settings, limit: int = 6) -> list[dict]:
    if not settings.report_dir.exists():
        return []
    items = []
    for p in sorted(settings.report_dir.glob("*.json"), key=lambda p: p.stat().st_mtime,
                    reverse=True)[:limit]:
        try:
            data = json.loads(p.read_text(encoding="utf-8"))
            items.append(
                {
                    "id": data["id"],
                    "created_at": data["created_at"],
                    "tar_name": data["tar_name"],
                    "status": data["status"],
                    "total_entries": data.get("total_entries", 0),
                }
            )
        except (json.JSONDecodeError, KeyError, OSError):
            continue
    return items


def create_app(config_overrides: dict | None = None) -> Flask:
    settings = Settings(config_overrides)
    settings.ensure_dirs()

    app = Flask(__name__)
    app.config["SECRET_KEY"] = settings.secret_key
    app.config["MAX_CONTENT_LENGTH"] = settings.max_upload_bytes

    @app.errorhandler(RequestEntityTooLarge)
    def too_large(_err):
        return render_template(
            "error.html",
            report=None,
            message=f"上传文件超过大小上限 {settings.max_upload_bytes // 1024 // 1024} MB",
            settings=settings,
        ), 413

    @app.get("/healthz")
    def healthz():
        return jsonify(ok=True, target_root=str(settings.restore_root))

    @app.get("/")
    def index():
        tree = list_tree(settings.restore_root)
        seeded = any(e.rel == "REPORT.TXT" for e in tree)
        return render_template(
            "index.html",
            settings=settings,
            tree=tree,
            seeded=seeded,
            recent_reports=_recent_reports(settings),
        )

    @app.post("/demo/seed")
    def demo_seed():
        # 与还原共用同一把目标盘锁，避免种子写入与批处理交错
        with restore_lock(settings.restore_root):
            created = seed_demo(settings.restore_root)
        if created:
            flash(f"已写入 {len(created)} 个演示旧文件：{', '.join(created)}", "ok")
        else:
            flash("演示旧文件均已存在，未改动目标盘任何内容。", "ok")
        return redirect(url_for("index"))

    @app.post("/demo/reset")
    def demo_reset():
        with restore_lock(settings.restore_root):
            removed = reset_demo(settings.restore_root)
        flash(f"演示目录已清空，删除顶层条目 {len(removed)} 个。", "warn")
        return redirect(url_for("index"))

    @app.get("/reports/<rid>")
    def report_view(rid: str):
        report = _load_report(settings, rid)
        if report.status != "committed":
            return render_template("error.html", report=report, settings=settings), 422
        return render_template("result.html", report=report, settings=settings,
                               tree=None)

    @app.post("/restore")
    def restore():
        upload = request.files.get("tar")
        if upload is None or not upload.filename:
            return render_template(
                "error.html",
                report=None,
                message="没有收到上传的 TAR 文件（表单字段名应为 tar）。",
                settings=settings,
            ), 422

        original_name = Path(upload.filename).name
        lower_name = original_name.lower()
        if not lower_name.endswith((".tar", ".tgz", ".tar.gz")):
            return render_template(
                "error.html",
                report=None,
                message=f"仅支持 .tar / .tar.gz / .tgz 归档，收到的文件名：{original_name}",
                settings=settings,
            ), 422

        spool_name = _safe_upload_name(original_name)
        spool_path = settings.upload_dir / spool_name
        upload.save(spool_path)

        try:
            # 完整事务在引擎锁内完成：写入校验 → 报告原子落盘+回读 →
            # 报告失败则补偿回滚本批。只有整份报告可回看才会返回 committed。
            report = commit_restore(
                spool_path,
                settings.restore_root,
                tar_name=original_name,
                save_report=lambda r: write_report(settings, r),
            )
        except RestoreError as exc:
            report = failure_report(original_name, settings.restore_root, exc)
            # 失败报告也走原子写入；若报告目录本身不可写（stage=report 的典型
            # 情形），best-effort 标记 persisted=False，页面不给出失效链接。
            try:
                write_report(settings, report)
                report.persisted = True
            except Exception as save_exc:  # noqa: BLE001 - 失败报告持久化不应掩盖主异常
                report.persisted = False
                app.logger.warning("failure report not persisted: %s", save_exc)
            app.logger.warning("restore failed: %s: %s", exc.stage, exc)
            return render_template("error.html", report=report, settings=settings), 422
        except Exception as exc:  # noqa: BLE001 - 页面需要展示失败而不是 500 白页
            app.logger.exception("unexpected restore error")
            return render_template(
                "error.html",
                report=None,
                message=f"还原过程发生未预期错误：{type(exc).__name__}: {exc}",
                settings=settings,
            ), 500
        finally:
            # 上传暂存文件无需保留；报告里已记录归档名与全部映射
            with contextlib.suppress(OSError):
                spool_path.unlink()

        # 走到这里说明文件校验通过且报告已原子写入并回读成功
        return render_template("result.html", report=report, settings=settings,
                                tree=list_tree(settings.restore_root))

    return app
