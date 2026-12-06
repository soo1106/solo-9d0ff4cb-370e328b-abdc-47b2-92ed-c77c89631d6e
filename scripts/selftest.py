#!/usr/bin/env python3
"""端到端自测：撞名恢复 + 恢复失败整批回滚 + Flask 网页/HTTP + CLI。

用法（仓库根目录）：
    python scripts/selftest.py
    # 或使用项目虚拟环境：
    /tmp/ci-venv/bin/python -I scripts/selftest.py

退出码 0 表示全部通过。脚本只在系统临时目录和 samples/packages 下操作，
不触碰 data/demo_target 演示目录。
"""
from __future__ import annotations

import io
import json
import os
import shutil
import sys
import tempfile
import threading
import traceback
from contextlib import redirect_stdout
from pathlib import Path

REPO = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(REPO))

from app.engine import (  # noqa: E402
    ApplyError,
    PlanError,
    ReportCommitError,
    RestoreError,
    ci_key,
    commit_restore,
    restore_tar,
)
from app.seed import list_tree, seed_demo  # noqa: E402
from app.tararchive import ArchiveError, normalize_archive_path, resolve_link_target  # noqa: E402
from samples.make_samples import TarBuilder, build_all  # noqa: E402

PACKAGES = REPO / "samples" / "packages"
CASE_TAR = PACKAGES / "case-collision.tar"
CROSS_TAR = PACKAGES / "crossdir-links.tar"
BAD_TAR = PACKAGES / "bad-link.tar"

PASS = 0
FAIL = 0
FAILURES: list[str] = []


def check(cond: bool, msg: str) -> None:
    global PASS, FAIL
    if cond:
        PASS += 1
        print(f"  ✅ {msg}")
    else:
        FAIL += 1
        FAILURES.append(msg)
        print(f"  ❌ {msg}")


def section(name: str) -> None:
    print(f"\n=== {name} ===")


def run_test(name: str, fn) -> None:
    print(f"\n--- {name} ---")
    try:
        fn()
    except Exception:  # noqa: BLE001
        global FAIL
        FAIL += 1
        FAILURES.append(f"{name} 抛出异常")
        print(f"  💥 {name} 抛出异常：")
        traceback.print_exc()


def ensure_packages() -> None:
    if not all(p.exists() for p in (CASE_TAR, CROSS_TAR, BAD_TAR)):
        print("样包缺失，重新生成 ...")
        build_all()


def read_tar_entries(tar: Path):
    from app.tararchive import read_tar

    return {e.path: e for e in read_tar(tar)}


# ---------------------------------------------------------------------------
# 测试 1：核心撞名 + 目录合用 + 跨目录链接（引擎层）
# ---------------------------------------------------------------------------

def test_case_collision_engine() -> None:
    with tempfile.TemporaryDirectory(prefix="ci-selftest-") as td:
        root = Path(td) / "demo-target"
        created_seed = seed_demo(root)
        check(len(created_seed) == 4, f"种子写入 4 个旧文件（实际 {len(created_seed)}）")

        report = restore_tar(CASE_TAR, root, tar_name=CASE_TAR.name)
        check(report.status == "committed", "case-collision 还原提交成功")
        check(report.total_entries == 14, f"归档条目数 14（实际 {report.total_entries}）")
        check(report.counts["relocated"] == 2,
              f"两个大小写文件撞名改位（实际 {report.counts['relocated']}）")
        check(report.counts["merged"] == 3,
              f"三个目录合用（Docs/data/docs，实际 {report.counts['merged']}）")
        check(report.counts["links_rewritten"] == 3,
              f"三个符号链接全部重写（实际 {report.counts['links_rewritten']}）")

        rows = {r["archive_path"]: r for r in report.rows}

        # --- 关键映射 ---
        check(rows["docs/notes.txt"]["actual_rel"] == "Docs/notes.txt",
              "docs/notes.txt 跟随目录合用落到 Docs/notes.txt")
        check(rows["Docs/guide.txt"]["actual_rel"] == "Docs/guide.txt",
              "Docs/guide.txt 保持在 Docs/ 下")
        check(rows["data/config.json"]["actual_rel"] == "DATA/config.json",
              "data/config.json 合入目标已有大写 DATA/")
        check(rows["Report.txt"]["disposition"] == "relocate",
              "Report.txt 与旧 REPORT.TXT 撞名 → relocate")
        check(rows["report.txt"]["disposition"] == "relocate",
              "report.txt 同样撞名 → relocate")
        rep_actual = rows["Report.txt"]["actual_rel"]
        low_actual = rows["report.txt"]["actual_rel"]
        check(rep_actual.startswith("Report.restored-") and rep_actual.endswith(".txt"),
              f"Report.txt 改位路径形态正确：{rep_actual}")
        check(low_actual.startswith("report.restored-") and low_actual.endswith(".txt"),
              f"report.txt 改位路径形态正确：{low_actual}")
        check(ci_key(rep_actual) != ci_key(low_actual),
              "两个改位路径的 CI 键不同，不会互相覆盖")

        # --- 磁盘上三类大小写变体全部存在且内容正确 ---
        entries = read_tar_entries(CASE_TAR)
        legacy_markers = {
            "REPORT.TXT": "LEGACY-MARKER: REPORT.TXT",
            "Docs/old-note.txt": "LEGACY-MARKER: Docs/old-note.txt",
            "DATA/legacy.txt": "LEGACY-MARKER: DATA/legacy.txt",
            "OLD-README.md": "LEGACY-MARKER: OLD-README.md",
        }
        for rel, marker in legacy_markers.items():
            p = root / rel
            check(p.is_file() and marker in p.read_text(encoding="utf-8"),
                  f"目标旧文件原样保留：{rel}")

        for ap, row in rows.items():
            p = root / row["actual_rel"]
            if row["kind"] == "file":
                check(p.is_file() and not p.is_symlink(),
                      f"落盘普通文件存在：{row['actual_rel']}")
                check(p.read_bytes() == entries[ap].data,
                      f"内容与归档一致：{ap} -> {row['actual_rel']}")
            elif row["kind"] == "dir":
                check(p.is_dir() and not p.is_symlink(),
                      f"落盘目录存在：{row['actual_rel']}")
            elif row["kind"] == "symlink":
                check(p.is_symlink(), f"落盘符号链接存在：{row['actual_rel']}")
                check(os.readlink(p) == row["new_link_target"],
                      f"链接串已重写：{ap} -> {row['new_link_target']}")
                check(os.path.exists(p),
                      f"链接可跟随到真实目标：{row['actual_rel']}")

        # --- 三个跨目录链接的具体指向 ---
        check(os.readlink(root / "links/to_notes") == "../Docs/notes.txt",
              "links/to_notes 旧目标 ../docs/notes.txt 被改写为 ../Docs/notes.txt")
        check(os.readlink(root / "links/to_guide") == "../Docs/guide.txt",
              "links/to_guide 指向 Docs/guide.txt")
        check(os.readlink(root / "bin/show_config") == "../DATA/config.json",
              "bin/show_config 跟随 data→DATA 合并改写为 ../DATA/config.json")
        check((root / "links/to_notes").read_text(encoding="utf-8").startswith(
            "ARCHIVE-CONTENT: docs/notes.txt"),
            "通过重写后的链接能读到原归档文件内容")
        check(json.loads((root / "bin/show_config").read_text())["expect_actual"]
              == "DATA/config.json",
              "通过 show_config 链接读到 config.json 内容")

        # --- 所有文件/链接的实际路径在 CI 命名空间内互不相同（不互相盖） ---
        content_rows = [r for r in report.rows if r["kind"] in ("file", "symlink")]
        keys = [ci_key(r["actual_rel"]) for r in content_rows]
        check(len(keys) == len(set(keys)), "本批所有文件/链接实际落盘路径 CI 唯一")
        # 目录行允许重复指向同一实际目录，但仅限“同名目录合用”处置
        actual_to_rows: dict[str, list[dict]] = {}
        for r in report.rows:
            actual_to_rows.setdefault(r["actual_rel"], []).append(r)
        shared_ok = all(
            all(r["kind"] == "dir" and r["disposition"] == "merge-dir" for r in rs)
            for rs in actual_to_rows.values() if len(rs) > 1
        )
        check(shared_ok, "同一实际目录只可能由多个合用的目录条目共享")
        check(actual_to_rows["Docs"] and {r["archive_path"] for r in actual_to_rows["Docs"]}
              == {"Docs", "docs"}, "Docs/ 实际目录由归档 Docs 与 docs 合用")

        # --- 重复还原：已有结果也进入判重索引，旧产物不被覆盖 ---
        report2 = restore_tar(CASE_TAR, root, tar_name=CASE_TAR.name)
        rows2 = {r["archive_path"]: r for r in report2.rows}
        check(report2.status == "committed", "第二次还原同样成功（幂等追加）")
        check((root / rep_actual).read_bytes() == entries["Report.txt"].data,
              "第一次还原的改位文件在第二次还原后内容不变")
        check(rows2["Report.txt"]["actual_rel"] != rep_actual,
              "第二次的 Report.txt 因第一批产物占位而再次改位")
        check((root / "REPORT.TXT").read_text(encoding="utf-8").find(
            "LEGACY-MARKER: REPORT.TXT") >= 0,
              "重复还原后种子 REPORT.TXT 仍未被覆盖")
        print(f"  ℹ️ 第二次 Report.txt 实际落盘：{rows2['Report.txt']['actual_rel']}")


# ---------------------------------------------------------------------------
# 测试 2：干净目标上的跨目录链接包
# ---------------------------------------------------------------------------

def test_crossdir_links() -> None:
    with tempfile.TemporaryDirectory(prefix="ci-cross-") as td:
        root = Path(td) / "target"
        report = restore_tar(CROSS_TAR, root)
        check(report.status == "committed", "crossdir-links 还原成功")
        check(report.counts["links_rewritten"] == 4, "4 个链接全部重写")
        expected = {
            "pages/link_logo": "../assets/logo.dat",
            "pages/link_style": "../assets/style.css",
            "deep/links/doc_link": "../nested/doc.txt",
            "root_logo_link": "assets/logo.dat",
        }
        for link_rel, want in expected.items():
            p = root / link_rel
            check(p.is_symlink() and os.readlink(p) == want,
                  f"{link_rel} -> {want}（实际 {os.readlink(p) if p.is_symlink() else '非链接'}）")
            check(os.path.exists(p), f"{link_rel} 跟随成功")
        check((root / "pages/link_logo").read_bytes().startswith(b"\x89PNG"),
              "跨目录链接读到 logo 二进制内容")


# ---------------------------------------------------------------------------
# 测试 3：坏链接 → 规划失败，整批不生效
# ---------------------------------------------------------------------------

def test_bad_link_atomic() -> None:
    with tempfile.TemporaryDirectory(prefix="ci-bad-") as td:
        root = Path(td) / "target"
        seed_demo(root)
        before = sorted(p.relative_to(root).as_posix()
                        for p in root.rglob("*") if p != root)
        try:
            restore_tar(BAD_TAR, root)
            check(False, "bad-link 应当抛出 PlanError")
        except PlanError as exc:
            check(exc.stage == "plan", f"失败阶段为 plan（实际 {exc.stage}）")
            check("符号链接" in str(exc) and "普通文件" in str(exc),
                  f"错误信息指明链接目标不明：{str(exc)[:80]}")
        except RestoreError as exc:  # noqa: BLE001
            check(False, f"期望 PlanError，实际 {type(exc).__name__}: {exc}")

        after = sorted(p.relative_to(root).as_posix()
                      for p in root.rglob("*") if p != root)
        check(before == after, "失败后目标目录内容与还原前完全一致（整批未生效）")
        check(not (root / "ok.txt").exists(), "包内 ok.txt 没有落盘")
        check(not (root / "links").exists(), "包内 links/ 目录没有落盘")


# ---------------------------------------------------------------------------
# 测试 4：写入中途失败 → 日志回滚，本批内容全部清除
# ---------------------------------------------------------------------------

def test_write_failure_rollback() -> None:
    with tempfile.TemporaryDirectory(prefix="ci-writefail-") as td:
        tar_path = Path(td) / "fault.tar"
        b = TarBuilder()
        b.file("a.txt", "A" * 200)
        b.dir("dir")
        b.file("dir/b.txt", "B" * 200)
        b.file("dir/c.txt", "C" * 200)
        b.write(tar_path)

        root = Path(td) / "target"

        def fault(pe) -> None:
            if pe.archive_path == "dir/c.txt":
                raise RuntimeError("injected disk write failure")

        try:
            restore_tar(tar_path, root, fault=fault)
            check(False, "注入写入失败后应当抛出 ApplyError")
        except ApplyError as exc:
            check(exc.stage == "apply", f"失败阶段为 apply（实际 {exc.stage}）")
            check("injected disk write failure" in str(exc),
                  f"异常包含注入原因：{str(exc)[:100]}")
        except RestoreError as exc:  # noqa: BLE001
            check(False, f"期望 ApplyError，实际 {type(exc).__name__}: {exc}")

        leftovers = [p.relative_to(root).as_posix() for p in root.rglob("*")]
        check(leftovers == [], f"回滚后无任何本批残留（残留：{leftovers}）")
        check(not (root / "a.txt").exists(), "先写入的 a.txt 已被回滚删除")
        check(not (root / "dir").exists(), "新建的 dir/ 已在文件删除后空目录回滚")


# ---------------------------------------------------------------------------
# 测试 5：真实权限写入失败（非 root 时）
# ---------------------------------------------------------------------------

def test_permission_failure() -> None:
    if os.geteuid() == 0:
        print("  ⏭️  以 root 运行，chmod 只读无法阻止写入，跳过权限用例")
        return
    with tempfile.TemporaryDirectory(prefix="ci-perm-") as td:
        root = Path(td) / "ro-target"
        root.mkdir()
        os.chmod(root, 0o555)
        try:
            try:
                restore_tar(CROSS_TAR, root)
                check(False, "只读目标应当写入失败")
            except ApplyError as exc:
                check("Permission denied" in str(exc) or "权限" in str(exc) or
                      "拒绝写入" in str(exc),
                      f"只读目录写入被拒绝并回滚：{str(exc)[:100]}")
            except RestoreError as exc:  # noqa: BLE001
                check(False, f"期望 ApplyError，实际 {type(exc).__name__}: {exc}")
            leftovers = [p.relative_to(root).as_posix() for p in root.rglob("*")]
            check(leftovers == [], f"权限失败后无残留（{leftovers}）")
        finally:
            os.chmod(root, 0o755)


# ---------------------------------------------------------------------------
# 测试 6：报告提交失败 → 补偿回滚；同名归档交错判重 + 链接指向本批
# ---------------------------------------------------------------------------

def build_same_name_tar(tar_path: Path, batch: str) -> tuple[Path, bytes]:
    """构造两个测试批次共用的小包：顶层同名文件 Shared.txt + 指向它的相对链接。"""
    content = (
        f"ARCHIVE-CONTENT: Shared.txt from {batch}\n"
        f"BATCH-MARKER: {batch}\n"
    ).encode("utf-8")
    b = TarBuilder()
    b.file("Shared.txt", content)
    b.dir("links")
    b.symlink("links/to_shared", "../Shared.txt")
    b.write(tar_path)
    return tar_path, content


def json_report_saver(report_dir: Path):
    """与网页 write_report 同口径的标准库报告持久化（原子写 + 回读解析）。"""

    def saver(report) -> None:
        report_dir.mkdir(parents=True, exist_ok=True)
        payload = json.dumps(report.to_json(), ensure_ascii=False, indent=2).encode("utf-8")
        final = report_dir / f"{report.id}.json"
        tmp = report_dir / f".{report.id}.json.tmp"
        with open(tmp, "wb") as fh:
            fh.write(payload)
            fh.flush()
            os.fsync(fh.fileno())
        os.replace(tmp, final)
        json.loads(final.read_text(encoding="utf-8"))

    return saver


def failing_report_saver(report) -> None:
    raise OSError("injected report write failure (simulated report dir unwritable)")


def test_report_commit_failure_interleave() -> None:
    with tempfile.TemporaryDirectory(prefix="ci-reporttx-") as td:
        td = Path(td)
        root = td / "target"
        rdir = td / "reports"
        rdir.mkdir()
        tar_a, content_a = build_same_name_tar(td / "same-a.tar", "BATCH-A")
        tar_b, content_b = build_same_name_tar(td / "same-b.tar", "BATCH-B")
        ok_saver = json_report_saver(rdir)

        # --- A：文件已恢复并校验通过，但报告提交失败 → 事务补偿回滚 ---
        try:
            commit_restore(tar_a, root, tar_name="same-a.tar",
                           save_report=failing_report_saver)
            check(False, "报告写入失败时 commit_restore 应抛 ReportCommitError")
        except ReportCommitError as exc:
            check(exc.stage == "report", f"失败阶段为 report（实际 {exc.stage}）")
            check("报告" in str(exc) and "撤销" in str(exc),
                  f"ReportCommitError 说明报告原因与撤销动作：{str(exc)[:140]}")
        except RestoreError as exc:  # noqa: BLE001
            check(False, f"期望 ReportCommitError，实际 {type(exc).__name__}: {exc}")

        leftovers = (
            sorted(p.relative_to(root).as_posix() for p in root.rglob("*") if p != root)
            if root.exists() else []
        )
        check(leftovers == [], f"A 补偿回滚后目标盘零残留（实际 {leftovers}）")
        check(not (root / "Shared.txt").exists(), "A 的 Shared.txt 已撤销")
        check(not (root / "links" / "to_shared").exists(), "A 的链接已撤销")
        check(os.listdir(rdir) == [],
              f"报告目录无 JSON / 临时文件残留（实际 {os.listdir(rdir)}）")

        # --- B：A 已撤销，B 只按盘上实际剩余路径判重 → 原名直接落盘 ---
        rep_b = commit_restore(tar_b, root, tar_name="same-b.tar", save_report=ok_saver)
        check(rep_b.status == "committed", "前批撤销后 B 批正常提交")
        rows_b = {r["archive_path"]: r for r in rep_b.rows}
        check(rows_b["Shared.txt"]["actual_rel"] == "Shared.txt",
              "前批撤销后无占位：B 的 Shared.txt 按原名直接落盘（未改位）")
        check(rows_b["Shared.txt"]["disposition"] == "create",
              f"B 的 Shared.txt 处置为直接落盘（实际 {rows_b['Shared.txt']['disposition']}）")
        check(rows_b["links/to_shared"]["new_link_target"] == "../Shared.txt",
              f"B 的相对链接仍指向本批 Shared.txt：{rows_b['links/to_shared']['new_link_target']}")
        check((root / "Shared.txt").read_bytes() == content_b, "盘上 Shared.txt 内容属于 B 批")
        check(os.readlink(root / "links/to_shared") == "../Shared.txt", "B 盘上链接串为 ../Shared.txt")
        check((root / "links/to_shared").read_bytes() == content_b,
              "经 B 的链接读到 B 自己的文件内容（不是 A 的）")
        rb_json = rdir / f"{rep_b.id}.json"
        check(rb_json.is_file(), "B 的完整报告 JSON 已落盘")
        loaded = json.loads(rb_json.read_text(encoding="utf-8"))
        check(loaded["status"] == "committed" and len(loaded["rows"]) == 3,
              "B 的报告 JSON 可完整回读（3 行映射）")

        # --- 并发交错 1：A 报告失败 / B 报告成功，两批同时上传 ---
        root2 = td / "target2"
        rdir2 = td / "reports2"
        rdir2.mkdir()
        ok_saver2 = json_report_saver(rdir2)
        outcomes: dict[str, tuple[str, object]] = {}
        barrier = threading.Barrier(2)

        def worker(tag: str, tar: Path, saver) -> None:
            barrier.wait(timeout=30)
            try:
                outcomes[tag] = ("ok", commit_restore(
                    tar, root2, tar_name=tar.name, save_report=saver))
            except RestoreError as exc:  # noqa: BLE001
                outcomes[tag] = ("fail", exc)

        t_a = threading.Thread(target=worker, args=("A", tar_a, failing_report_saver))
        t_b = threading.Thread(target=worker, args=("B", tar_b, ok_saver2))
        t_a.start()
        t_b.start()
        t_a.join(60)
        t_b.join(60)
        check(not t_a.is_alive() and not t_b.is_alive(), "并发两批均在超时内结束")
        check(outcomes.get("A", ("", None))[0] == "fail", "并发中 A（报告注入失败）受控失败")
        check(isinstance(outcomes.get("A", ("", None))[1], ReportCommitError),
              "A 的失败类型为 ReportCommitError（已补偿回滚）")
        check(outcomes.get("B", ("", None))[0] == "ok", "并发中 B 提交成功")
        rep_b2 = outcomes["B"][1]
        disk = sorted(p.relative_to(root2).as_posix()
                      for p in root2.rglob("*") if p != root2)
        expected_b = sorted(r["actual_rel"] for r in rep_b2.rows)  # type: ignore[union-attr]
        check(disk == expected_b,
              f"并发失败批零残留、磁盘只留成功批路径：disk={disk} expected={expected_b}")
        rows_b2 = {r["archive_path"]: r for r in rep_b2.rows}  # type: ignore[union-attr]
        b_file = root2 / rows_b2["Shared.txt"]["actual_rel"]
        check(b_file.read_bytes() == content_b, "并发交错后同名文件是成功批 B 的内容")
        b_link = root2 / rows_b2["links/to_shared"]["actual_rel"]
        check(b_link.is_symlink()
              and os.readlink(b_link) == rows_b2["links/to_shared"]["new_link_target"],
              "并发交错后 B 的链接串与其报告一致")
        check(b_link.read_bytes() == content_b, "并发交错后链接跟随到 B 自己的文件")
        leaked = []
        for p in root2.rglob("*"):
            if p.is_file() and not p.is_symlink():
                try:
                    if b"BATCH-A" in p.read_bytes():
                        leaked.append(p.relative_to(root2).as_posix())
                except OSError:
                    pass
        check(not leaked, f"失败批 A 的内容无任何残留（{leaked}）")
        check(sorted(os.listdir(rdir2)) == [f"{rep_b2.id}.json"],  # type: ignore[union-attr]
              f"报告目录只有成功批 B 的一份完整报告（{os.listdir(rdir2)}）")

        # --- 并发交错 2：两个同名归档同时上传且都成功 → 后批改位，链接各指本批 ---
        tar_c, content_c = build_same_name_tar(td / "same-c.tar", "BATCH-C")
        tar_d, content_d = build_same_name_tar(td / "same-d.tar", "BATCH-D")
        root3 = td / "target3"
        rdir3 = td / "reports3"
        rdir3.mkdir()
        saver3 = json_report_saver(rdir3)
        out3: dict[str, RestoreReport] = {}
        barrier3 = threading.Barrier(2)

        def worker_ok(tag: str, tar: Path) -> None:
            barrier3.wait(timeout=30)
            out3[tag] = commit_restore(tar, root3, tar_name=tar.name, save_report=saver3)

        tc = threading.Thread(target=worker_ok, args=("C", tar_c))
        td_th = threading.Thread(target=worker_ok, args=("D", tar_d))
        tc.start()
        td_th.start()
        tc.join(60)
        td_th.join(60)
        check(not tc.is_alive() and not td_th.is_alive(), "两个同名批次并发均完成")
        check(set(out3) == {"C", "D"}, "两个并发同名批次都提交成功")
        rep_c, rep_d = out3["C"], out3["D"]
        rc = {r["archive_path"]: r for r in rep_c.rows}
        rd = {r["archive_path"]: r for r in rep_d.rows}
        ac = rc["Shared.txt"]["actual_rel"]
        ad = rd["Shared.txt"]["actual_rel"]
        check(ci_key(ac) != ci_key(ad), f"两批同名文件落盘路径 CI 唯一：{ac} / {ad}")
        check({ac, ad} == {"Shared.txt", "Shared.restored-1.txt"},
              f"先处理批占原名、后处理批改位 restored-1（实际 {ac} / {ad}）")
        for tag, rows, content in (("C", rc, content_c), ("D", rd, content_d)):
            file_actual = rows["Shared.txt"]["actual_rel"]
            link_row = rows["links/to_shared"]
            link_actual = link_row["actual_rel"]
            link_dir = link_actual.rsplit("/", 1)[0] if "/" in link_actual else ""
            want_link = os.path.relpath(file_actual, start=link_dir).replace(os.sep, "/")
            check(link_row["new_link_target"] == want_link,
                  f"{tag} 批链接重写指向本批文件：{link_row['new_link_target']} == {want_link}")
            check(os.readlink(root3 / link_actual) == link_row["new_link_target"],
                  f"{tag} 批盘上链接串与报告一致：{link_actual}")
            check((root3 / link_actual).read_bytes() == content,
                  f"{tag} 批链接跟随读到本批内容（未指向前一批）")
            check((root3 / file_actual).read_bytes() == content,
                  f"{tag} 批落盘文件内容属于本批")
        check(len(list(rdir3.glob("*.json"))) == 2, "并发两批各留一份完整报告")


# ---------------------------------------------------------------------------
# 测试 7：路径安全单元检查
# ---------------------------------------------------------------------------

def test_path_safety_units() -> None:
    for bad in ("/etc/passwd", "../x", "a/../../b", "a/\x00b"):
        try:
            normalize_archive_path(bad)
            check(False, f"危险归档路径应被拒绝：{bad!r}")
        except ArchiveError:
            check(True, f"危险归档路径被拒绝：{bad!r}")
    check(normalize_archive_path("./a/./b/") == "a/b", "规范化 ./ 与空段")
    try:
        resolve_link_target("links", "../../etc/passwd")
        check(False, "逃逸链接目标应被拒绝")
    except ArchiveError:
        check(True, "resolve_link_target 拒绝 ../ 逃逸")
    check(resolve_link_target("links", "../docs/notes.txt") == "docs/notes.txt",
          "相对链接词法解析正确")


# ---------------------------------------------------------------------------
# 测试 8：Flask 网页端到端（test client）
# ---------------------------------------------------------------------------

def test_flask_http() -> None:
    try:
        from app.web import create_app
    except ImportError as exc:
        print(f"  ⏭️  未安装 Flask（{exc}），跳过 HTTP 用例")
        return

    with tempfile.TemporaryDirectory(prefix="ci-http-") as td:
        td = Path(td)
        root = td / "web-target"
        data_dir = td / "data"
        app = create_app({
            "DATA_DIR": str(data_dir),
            "RESTORE_ROOT": str(root),
            "SECRET_KEY": "selftest-secret",
        })
        app.testing = True
        client = app.test_client()

        resp = client.get("/healthz")
        check(resp.status_code == 200 and resp.get_json()["ok"] is True,
              "GET /healthz 200")

        resp = client.get("/")
        check(resp.status_code == 200 and "上传 TAR".encode() in resp.data,
              "GET / 渲染上传页")

        # 先种旧文件
        resp = client.post("/demo/seed")
        check(resp.status_code == 302, "POST /demo/seed 重定向")
        resp = client.get("/")
        check("REPORT.TXT".encode() in resp.data, "首页显示种子旧文件 REPORT.TXT")

        # 上传核心样包
        with open(CASE_TAR, "rb") as fh:
            resp = client.post(
                "/restore",
                data={"tar": (fh, "case-collision.tar")},
                content_type="multipart/form-data",
            )
        text = resp.get_data(as_text=True)
        check(resp.status_code == 200, f"POST /restore 成功返回结果页（状态 {resp.status_code}）")
        check("备份路径" in text and "实际落盘路径" in text,
              "结果页包含“备份路径 → 实际落盘路径”表")
        for needle in ("Docs/notes.txt", "DATA/config.json",
                       "Report.restored-1.txt", "report.restored-2.txt",
                       "../Docs/notes.txt", "../DATA/config.json",
                       "撞名改位", "同名目录合用", "链接已重指"):
            check(needle in text, f"结果页包含关键映射/处置：{needle}")

        # 报告持久化 + 回看
        report_files = list((data_dir / "reports").glob("*.json"))
        check(len(report_files) == 1, "成功报告已持久化为 JSON")
        rid = report_files[0].stem
        resp = client.get(f"/reports/{rid}")
        check(resp.status_code == 200 and "Docs/notes.txt" in resp.get_data(as_text=True),
              "GET /reports/<id> 可回看报告")

        # 坏链接上传 → 422 错误页，目标不变
        before = sorted(p.relative_to(root).as_posix() for p in root.rglob("*"))
        with open(BAD_TAR, "rb") as fh:
            resp = client.post(
                "/restore",
                data={"tar": (fh, "bad-link.tar")},
                content_type="multipart/form-data",
            )
        text = resp.get_data(as_text=True)
        check(resp.status_code == 422, f"坏链接返回 422（实际 {resp.status_code}）")
        check("整批未生效" in text and "符号链接" in text,
              "错误页说明整批未生效与链接原因")
        after = sorted(p.relative_to(root).as_posix() for p in root.rglob("*"))
        check(before == after, "HTTP 失败批次没有改动目标目录")
        bad_reports = list((data_dir / "reports").glob("*.json"))
        check(len(bad_reports) == 2, "失败报告也已持久化（共 2 份）")
        bad_rid = sorted(bad_reports, key=lambda p: p.stat().st_mtime)[-1].stem
        resp = client.get(f"/reports/{bad_rid}")
        check(resp.status_code == 422 and "整批未生效" in resp.get_data(as_text=True),
              "失败报告回看渲染错误页")

        # 非 TAR 文件
        bad_upload = td / "notes.txt"
        bad_upload.write_text("not a tar", encoding="utf-8")
        with open(bad_upload, "rb") as fh:
            resp = client.post(
                "/restore",
                data={"tar": (fh, "notes.txt")},
                content_type="multipart/form-data",
            )
        check(resp.status_code == 422 and "仅支持" in resp.get_data(as_text=True),
              "非 TAR 上传被拒绝（422）")

        # 缺少文件字段
        resp = client.post("/restore", data={}, content_type="multipart/form-data")
        check(resp.status_code == 422, "缺少上传字段返回 422")

        # 重置演示目录
        resp = client.post("/demo/reset")
        check(resp.status_code == 302, "POST /demo/reset 重定向")
        check(list(root.iterdir()) == [], "重置后目标目录为空")


# ---------------------------------------------------------------------------
# 测试 9：网页层报告写失败 → 422 说明 + 补偿撤销；修复后同名批正常恢复
# ---------------------------------------------------------------------------

def test_report_failure_http() -> None:
    try:
        from app.web import create_app
    except ImportError as exc:
        print(f"  ⏭️  未安装 Flask（{exc}），跳过报告写失败 HTTP 用例")
        return

    with tempfile.TemporaryDirectory(prefix="ci-reporthttp-") as td:
        td = Path(td)
        data_dir = td / "data"
        root = data_dir / "demo_target"
        rdir = data_dir / "reports"
        udir = data_dir / "uploads"
        rdir.mkdir(parents=True)
        udir.mkdir(parents=True)
        root.mkdir(parents=True)

        app = create_app({
            "DATA_DIR": str(data_dir),
            "RESTORE_ROOT": str(root),
            "REPORT_DIR": str(rdir),
            "UPLOAD_DIR": str(udir),
            "SECRET_KEY": "selftest-report-tx",
        })
        app.testing = True
        client = app.test_client()

        tar_a, content_a = build_same_name_tar(td / "http-a.tar", "HTTP-A")
        tar_b, content_b = build_same_name_tar(td / "http-b.tar", "HTTP-B")

        # 把报告路径变成一个普通文件：报告目录“写不进去”，且对 root / 非 root
        # 都能稳定触发（mkdir(exist_ok=True) 遇到文件报 FileExistsError）。
        shutil.rmtree(rdir)
        rdir.write_text("not a report directory\n", encoding="utf-8")

        with open(tar_a, "rb") as fh:
            resp = client.post(
                "/restore",
                data={"tar": (fh, "http-a.tar")},
                content_type="multipart/form-data",
            )
        text = resp.get_data(as_text=True)
        check(resp.status_code == 422, f"报告提交失败返回受控 422（实际 {resp.status_code}）")
        check("报告提交阶段" in text, "错误页标明失败阶段为“报告提交阶段”")
        check("撤销" in text and "半份" in text,
              "错误页说明已撤销本批新建内容且不留半份报告")
        check("查看失败报告" not in text,
              "报告目录不可写时页面不给出失效的报告回看链接")
        check("Internal Server Error" not in text and "Traceback" not in text,
              "报告失败被页面受控渲染，而不是 500 白页")
        check(not (root / "Shared.txt").exists(), "HTTP 失败批的 Shared.txt 已撤销")
        check(not (root / "links").exists(), "HTTP 失败批的 links/ 目录已撤销")
        check(list(root.iterdir()) == [], "目标盘无本批残留（原有内容场景见引擎交错用例）")

        # 报告目录恢复后，B 批经同一个原恢复页上传 → 成功且按撤销后的真实路径判重
        rdir.unlink()
        rdir.mkdir()
        with open(tar_b, "rb") as fh:
            resp = client.post(
                "/restore",
                data={"tar": (fh, "http-b.tar")},
                content_type="multipart/form-data",
            )
        text = resp.get_data(as_text=True)
        check(resp.status_code == 200, f"报告目录恢复后上传返回成功页（实际 {resp.status_code}）")
        check("还原完成，整批已提交" in text and "回读重建成功" in text,
              "成功页只在报告原子写入并回读通过后显示")
        check("直接落盘" in text and "../Shared.txt" in text,
              "B 批 Shared.txt 直接落盘、链接指向本批 ../Shared.txt")
        check((root / "Shared.txt").read_bytes() == content_b, "HTTP B 批落盘内容正确")
        check(os.readlink(root / "links" / "to_shared") == "../Shared.txt",
              "HTTP B 批链接串正确")

        reports = list(rdir.glob("*.json"))
        check(len(reports) == 1, f"报告目录恰有 B 的一份完整成功报告（实际 {len(reports)}）")
        rid = reports[0].stem
        resp = client.get(f"/reports/{rid}")
        check(resp.status_code == 200 and "http-b.tar" in resp.get_data(as_text=True),
              "成功报告可经 /reports/<id> 完整回看")
        check(list(udir.glob("*")) == [], "上传暂存文件处理后已清理")


# ---------------------------------------------------------------------------
# 测试 10：CLI 入口
# ---------------------------------------------------------------------------

def test_cli() -> None:
    from app.cli import main

    with tempfile.TemporaryDirectory(prefix="ci-cli-") as td:
        root = Path(td) / "target"
        buf = io.StringIO()
        with redirect_stdout(buf):
            rc = main(["restore", "--tar", str(CROSS_TAR),
                       "--target", str(root), "--json"])
        out = buf.getvalue()
        check(rc == 0, f"CLI restore 退出码 0（实际 {rc}）")
        data = json.loads(out)
        check(data["status"] == "committed" and data["total_entries"] == 13,
              "CLI --json 输出合法报告且条目数正确")
        check((root / "pages/link_logo").is_symlink(), "CLI 还原结果落盘")

        buf2 = io.StringIO()
        with redirect_stdout(buf2):
            rc2 = main(["seed", "--target", str(root)])
        check(rc2 == 0 and "REPORT.TXT" in buf2.getvalue(), "CLI seed 可运行")


def main_run() -> int:
    ensure_packages()
    tests = [
        ("路径安全单元", test_path_safety_units),
        ("撞名恢复+目录合用+链接重写（引擎）", test_case_collision_engine),
        ("跨目录链接包（引擎）", test_crossdir_links),
        ("坏链接整批失败（引擎）", test_bad_link_atomic),
        ("写入失败注入回滚（引擎）", test_write_failure_rollback),
        ("只读目录真实权限失败", test_permission_failure),
        ("报告提交失败补偿回滚+同名交错判重（引擎/线程）",
         test_report_commit_failure_interleave),
        ("Flask 网页端到端", test_flask_http),
        ("报告写失败网页事务（HTTP）", test_report_failure_http),
        ("CLI 入口", test_cli),
    ]
    for name, fn in tests:
        run_test(name, fn)

    print("\n" + "=" * 64)
    print(f"自测结果：通过 {PASS} 项，失败 {FAIL} 项")
    if FAILURES:
        print("失败项：")
        for f in FAILURES:
            print(f"  - {f}")
        return 1
    print("🎉 全部自测通过")
    return 0


if __name__ == "__main__":
    raise SystemExit(main_run())
