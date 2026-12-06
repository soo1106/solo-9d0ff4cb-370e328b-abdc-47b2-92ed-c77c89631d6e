# 完工报告：大小写不敏感共享盘的 Linux TAR 恢复台

> 对应需求：用 Flask 做恢复页，上传 TAR 还原到本地演示目录，由应用按不区分
> 大小写判重；支持目录 / 普通文件 / 指向归档内普通文件的相对符号链接；同名
> 目录合用，其他撞名另找位置；大小写不同的归档文件全部保留、目标旧文件照留；
> 链接跟随目标新路径；网页列出备份路径与实际落盘路径；链接目标不明或写入失败
> 整批不生效；Docker Compose 启动并附带撞名与跨目录链接样包；自测撞名恢复与
> 恢复失败。

## 一、实现内容

### 1. 核心引擎 `app/engine.py`（纯标准库，569 行）

- **CI 判重索引**：以相对 POSIX 路径的 `casefold()` 为判重键。规划前
  `scan_target()` 递归扫描演示目录现有内容（符号链接按链接本身登记、不跟随），
  建立 `CI键 -> 实际路径/类型/来源(target|batch)` 索引。
- **两阶段还原**：
  1. `build_plan()` 纯规划、零写入：补齐缺失祖先目录节点，按
     `(路径深度, 路径字典序)` 排序（祖先先行、结果与 TAR 成员顺序无关、可复现），
     逐条计算实际路径与处置；
  2. `apply_plan()` 带操作日志写入并 `_verify()` 逐文件比对字节、逐链接比对
     `readlink`；失败逆序回滚。
- **撞名规则**：
  - CI 未命中 → 按归档原路径（保留原大小写）直接落盘；
  - CI 命中且双方都是目录 → `merge-dir`，映射到已存在目录的实际路径，子项前缀
    用“父条目实际路径 + 自身原名”重拼（`docs/notes.txt` → `Docs/notes.txt`）；
  - 其余撞名（文件撞文件/目录、链接撞任意条目、目录撞非目录）→ `relocate`，
    在同一父目录找 `<主干>.restored-<n><扩展名>`，n 从 1 递增且 CI 键必须空闲；
    候选编号同时避开目标旧文件与本批已规划条目（同批大小写变体互相占位）。
- **链接重写**：规划第二遍对每个符号链接用
  `resolve_link_target(链接所在归档目录, linkname)` 词法解析（拒绝绝对路径、
  盘符、NUL、`..` 逃逸），目标必须是归档内 `kind=file` 条目；新链接串为
  `os.path.relpath(目标实际路径, 链接实际所在目录)`。例如
  `links/to_notes -> ../docs/notes.txt` 在 `docs` 合入已有 `Docs/` 后改写为
  `../Docs/notes.txt`；`bin/show_config -> ../data/config.json` 在 `data`
  合入已有大写 `DATA/` 后改写为 `../DATA/config.json`。
- **事务与回滚**：文件走“同目录临时文件 + fsync + `os.rename`”原子落盘并带
  防覆盖闸门；符号链接 `os.symlink`；日志记录 `dir/file/symlink` 与相对路径，
  失败时逆序删除链接/文件、对新建目录 `rmdir`（仅空目录）。回滚本身出错升级为
  `RollbackError`。`PlanError`（规划失败，未写盘）与 `ApplyError`（写入失败，
  已回滚）区分阶段；顶层 `restore_tar()` 统一抛出 `RestoreError` 子类。
- **并发**：同一目标目录用 `fcntl.flock` 锁文件
  （`<target父目录>/.<target名>.restore.lock`，在演示盘之外）串行化，
  gunicorn 多 worker / 并发上传不会交错。

### 2. TAR 安全读取 `app/tararchive.py`

- `tarfile.open(mode="r:*")` 支持 `.tar/.tar.gz/.tgz`；不使用 `extractall`，
  内容读入内存。
- 拒绝绝对路径、`..` 逃逸、NUL、Windows 盘符、超长组件；类型白名单仅
  目录 / 普通文件 / 符号链接；硬链接、字符/块设备、FIFO 直接报错；
  单文件 32 MiB、总量 128 MiB、成员 10000 上限；同路径重复成员以后者为准。

### 3. Flask 网页 `app/web.py` + 模板 + `app/static/styles.css`

- `GET /`：上传表单（点击/拖拽、文件名预览、提交禁用）、演示目标盘当前目录树、
  演示旧文件种子/清空按钮（POST + flash + PRG）、最近报告列表、规则说明。
- `POST /restore`：校验字段与扩展名 → 随机名暂存 `data/uploads/` → 调用引擎 →
  成功渲染 `result.html`（8 张统计卡 + **备份路径/类型/处置/实际落盘路径/
  链接新旧指向/撞名对象/说明** 主表 + 还原后目录树），失败渲染 `error.html`
  （422，标明 plan/apply/rollback 阶段与原因）；报告以 JSON 持久化到
  `data/reports/<id>.json`。
- `GET /reports/<id>` 回看报告（失败报告渲染错误页，422）；`GET /healthz`
  返回目标路径；上传超 256 MiB 返回 413 页面。
- 配置全部走环境变量（`app/config.py`），默认目标 `<仓库>/data/demo_target`。
- 另有 `app/cli.py`（`seed/reset/restore [--json] [--tree]`）与
  `app/wsgi.py`（gunicorn 入口 `app.wsgi:application`）。

### 4. 部署与样包

- `Dockerfile`（`python:3.11-slim` + 固定 `Flask==3.0.3`/`gunicorn==23.0.0`，
  构建时生成样包，EXPOSE 8000）、`docker-compose.yml`（`web` 服务带端口映射、
  环境变量、`./data:/app/data` bind mount、healthcheck；`selftest` 一次性
  profile 服务 `docker compose run --rm selftest`）、`docker-entrypoint.sh`
  （启动前幂等种子 4 个旧文件再 `exec gunicorn`）、`.dockerignore`、
  `.gitignore`、`requirements.txt`、`Makefile`、中文 `README.md`。
- `samples/make_samples.py` 确定性生成（固定 mtime/uid）三个样包，已随仓库
  附带生成好的 `.tar`：
  - `case-collision.tar`（14 条）：`Report.txt`/`report.txt` 两个大小写变体 +
    目标种子 `REPORT.TXT` 三方撞名；归档内 `Docs/` 与 `docs/` 大小写同名目录，
    且目标已有 `Docs/` 与大写 `DATA/`；3 条跨目录相对链接
    （`links/to_guide -> ../Docs/guide.txt`、
    `links/to_notes -> ../docs/notes.txt`、
    `bin/show_config -> ../data/config.json`）。
  - `crossdir-links.tar`（13 条）：`pages/`、`deep/links/`、根链接指向
    `assets/`、`deep/nested/` 普通文件的 4 条跨目录链接（含二进制内容校验）。
  - `bad-link.tar`：`links/broken_missing -> ../does-not-exist.txt`（目标
    缺失）、`/etc/passwd` 绝对链接、`../../../../etc/hostname` 逃逸链接，
    用于验证规划失败、整批不生效。
- 种子旧文件 `app/seed.py:LEGACY_FILES`：`REPORT.TXT`、`Docs/old-note.txt`、
  `DATA/legacy.txt`、`OLD-README.md`，内容带 `LEGACY-MARKER` 便于断言。

### 5. 自测 `scripts/selftest.py`（498 行，116 项断言）

8 个测试组：路径安全单元；撞名恢复+目录合用+链接重写（引擎，含内容/旧文件/
链接跟随/CI 唯一性/二次重复还原）；跨目录链接包；坏链接原子失败（前后目录
快照比对）；注入写入故障的回滚（在 `dir/c.txt` 前抛错，断言零残留）；
非 root 下对只读目录的真实 `EACCES` 失败；Flask test-client 全路由
（healthz/首页/种子/上传成功/结果关键映射/报告回看/坏链接 422 且目标不变/
失败报告持久化/非 TAR/缺字段/重置）；CLI `--json` 与 seed。

## 二、实测结果（本环境真实执行）

> 本沙箱**没有 docker / docker-compose / podman 二进制，也没有
> `/var/run/docker.sock`，进程 `CapEff=0`**，因此无法在此实际 `docker compose
> up`。为验证应用本身，我用 PyPI 引导的隔离虚拟环境
> `/tmp/ci-venv`（Python 3.11.2 + Flask 3.0.3 + gunicorn 23.0.0，与
> `requirements.txt` / Dockerfile 同版本）完成了以下全部实测；Docker 侧仅做
> 了 YAML 解析、脚本语法与入口逻辑的等价验证（见“未完成项”）。

### 1. 自动化自测

命令：`/tmp/ci-venv/bin/python -I scripts/selftest.py`（退出码 0，最终一次
完整日志 `/tmp/final-selftest.log`）：

```
--- 路径安全单元 ---
--- 撞名恢复+目录合用+链接重写（引擎） ---
--- 跨目录链接包（引擎） ---
--- 坏链接整批失败（引擎） ---
--- 写入失败注入回滚（引擎） ---
--- 只读目录真实权限失败 ---
--- Flask 网页端到端 ---
--- CLI 入口 ---
================================================================
自测结果：通过 116 项，失败 0 项
🎉 全部自测通过
```

其中关键断言实测通过，例如：

- 种子 4 个旧文件后还原 `case-collision.tar`：
  `条目 14（文件 6 / 目录 5 / 符号链接 3）；直接落盘 9，目录合用 3，
  撞名改位 2，链接重写 3；耗时 16 ms`。
- 实际映射（CLI 表格原文）：

  | 备份路径 | 处置 | 实际落盘 / 新链接 |
  | --- | --- | --- |
  | `Docs` | 同名目录合用 | `Docs`（命中目标已有目录） |
  | `data` | 同名目录合用 | `DATA`（目标已有大写目录） |
  | `docs` | 同名目录合用 | `Docs` |
  | `Report.txt` | 撞名改位 | `Report.restored-1.txt` |
  | `report.txt` | 撞名改位 | `report.restored-2.txt` |
  | `Docs/guide.txt` | 直接落盘 | `Docs/guide.txt` |
  | `docs/notes.txt` | 直接落盘 | `Docs/notes.txt` |
  | `data/config.json` | 直接落盘 | `DATA/config.json` |
  | `links/to_guide` | 链接已重指 | `links/to_guide -> ../Docs/guide.txt` |
  | `links/to_notes` | 链接已重指 | `links/to_notes -> ../Docs/notes.txt` |
  | `bin/show_config` | 链接已重指 | `bin/show_config -> ../DATA/config.json` |

- 落盘后 `readlink` 与跟随验证：三条链接 `os.path.exists` 均为 True，
  `realpath` 分别解析到 `Docs/notes.txt`、`Docs/guide.txt`、
  `DATA/config.json`；经链接读到的内容与归档字节一致（含 JSON 中
  `expect_actual=DATA/config.json`）。
- 目标旧文件 `REPORT.TXT` / `Docs/old-note.txt` / `DATA/legacy.txt` /
  `OLD-README.md` 内容中的 `LEGACY-MARKER` 全部仍在；磁盘上三方大小写变体
  同时存在：`REPORT.TXT`、`Report.restored-1.txt`、`report.restored-2.txt`。
- 对同一目标第二次上传同一包：第一批产物进入 CI 索引，第二次的两个文件
  分别改位到 `Report.restored-3.txt`、`report.restored-4.txt`，第一次产物
  与种子文件内容不变（自测与 HTTP 各复现一次）。
- `bad-link.tar` CLI：退出码 2，输出
  `还原失败（阶段=plan，整批未生效）：符号链接 'links/broken_missing' 的目标
  '../does-not-exist.txt' 解析为归档内路径 'does-not-exist.txt'，但它不是归档
  中的普通文件`；失败后目标目录 `find` 只剩 4 个种子条目，`ok.txt`、`links/`
  均不存在。
- 注入故障（在 `dir/c.txt` 写入前抛 `RuntimeError`）：抛出 `ApplyError`
  （stage=apply），回滚后 `root.rglob("*") == []`，先写的 `a.txt` 与
  `dir/b.txt`、新建 `dir/` 全部清除。
- 只读目录（`chmod 0555`，非 root）：真实 `PermissionError` 被包装为
  `ApplyError: 创建目录失败 .../assets: [Errno 13] ...`，无残留；root 下该用例
  自动跳过。
- Flask test-client：`/healthz` 200；`GET /` 200 含上传表单；种子后首页含
  `REPORT.TXT`；上传主样包 200 且 HTML 含全部关键映射/处置文案；报告 JSON
  落盘并可经 `/reports/<id>` 回看；坏链接上传 422 且前后目标文件快照一致；
  失败报告也持久化、回看渲染错误页；非 TAR 与缺字段均 422；重置后目录为空。

### 2. 真实 HTTP + gunicorn（与 Docker CMD 同款命令）

在 `/workspace` 下用 `/tmp/ci-venv/bin/gunicorn -w 2 -b 127.0.0.1:8000
app.wsgi:application` 启动（日志 `/tmp/gunicorn-error.log` 显示 2 worker
正常 Booting），`curl` 实测：

```
GET  /healthz                              -> 200
GET  /                                      -> 200, 8077 bytes（含样包名与两个面板）
POST /restore (case-collision.tar, multipart) -> 200, 17674 bytes
       结果页含：Docs/notes.txt、DATA/config.json、Report.restored-1.txt、
       report.restored-2.txt、../Docs/notes.txt、../DATA/config.json、
       “撞名改位”“同名目录合用”“链接已重指”“还原完成，整批已提交”
POST /restore (bad-link.tar)                 -> 422, 2839 bytes
       页面含“还原失败，整批未生效”及 broken_missing 的完整原因（HTML 转义正确）
GET  /static/styles.css                     -> 200, 11842 bytes
GET  /reports/<committed-id>                -> 200
第二次 POST 同一主样包                       -> 200，新映射 Report.restored-3 /
       report.restored-4（跨 worker flock + 磁盘扫描索引生效）
```

实测后宿主机 `data/demo_target` 的落盘树与上文映射表完全一致
（`DATA/{config.json,legacy.txt}`、`Docs/{guide,notes,old-note}.txt`、
`Report.restored-1.txt`、`report.restored-2.txt`、`bin/show_config`、
`links/{to_guide,to_notes}` 等），`data/reports/` 留下成功/失败两份 JSON。
**交付前已停止该服务器并清空 `data/demo_target`、`data/reports`、
`data/uploads` 运行期内容（保留 `.gitkeep`），恢复到干净交付状态。**

### 3. 部署相关静态/等价验证

- `docker-compose.yml` 经 PyYAML 解析成功：服务 `web`（端口 `8000:8000`）、
  `selftest`（profiles `['test']`），healthcheck 命令结构正确。
- `docker-entrypoint.sh` 通过 `bash -n` 语法检查；用临时 `python` 软链模拟
  镜像内 `python` 环境执行 `RESTORE_ROOT=/tmp/ep-demo docker-entrypoint.sh
  python -c ...`：入口先写入 4 个种子文件，再 `exec` 业务命令并输出
  `ENTRYPOINT_EXEC_OK True True`，退出码 0。
- 全部 Python 模块在 venv 与系统 Python 下 `compileall` 通过；
  `import app.web/app.cli/app.engine/app.seed/app.tararchive/app.wsgi` 成功。
- 样包由 `samples/make_samples.py` 重新生成成功（三个 tar，大小
  20480/10240/10240 字节），`tar -tvf` 核对成员类型与链接串无误。

## 三、复现方式

```bash
# 方式 A：Docker Compose（在有 Docker 的环境）
docker compose up --build          # 打开 http://localhost:8000
# 页面上先点“写入演示旧文件”（容器入口已自动执行），再上传
# samples/packages/case-collision.tar；再上传 bad-link.tar 看失败页
docker compose run --rm selftest   # 容器内跑 116 项自测

# 方式 B：本地 venv
python3 -m venv .venv && . .venv/bin/activate
pip install -r requirements.txt
python samples/make_samples.py
python -m app.cli seed --target data/demo_target
python -m app.wsgi                  # http://127.0.0.1:8000
python scripts/selftest.py          # 116 项断言
```

## 四、未完成项 / 已知局限（如实说明）

1. **Docker Compose 未在本沙箱实跑**：环境无 docker 客户端/守护进程且无
   容器能力（`CapEff=0`、无 socket），无法执行 `docker compose build/up`。
   已用与 Dockerfile 完全相同的依赖版本和同款 gunicorn 命令在本机完成
   HTTP 实测，并校验了 compose YAML、Dockerfile 指令与入口脚本逻辑；
   在具备 Docker 的环境中首次构建会从 Docker Hub 拉 `python:3.11-slim`
   并安装固定版本依赖（本环境已验证这些包可从 PyPI 安装）。
2. **未做真实浏览器视觉回归 / 截图**：页面通过 Flask test-client、真实
   gunicorn + curl 验证状态码与全部关键文案/数据，CSS 可正常加载；
   没有无头浏览器做像素级检查。
3. **CI 语义是应用层 `casefold()`**：未模拟 Windows/macOS 共享盘的 Unicode
   NFC/NFD 规范化、保留设备名（`CON`、`NUL`）、尾部点/空格裁剪等规则；
   替代命名统一用 `.restored-<n>` 后缀（而非 `(1)` 风格），保证唯一与可追溯。
4. **归档类型范围按需求收敛**：只支持目录、普通文件、相对符号链接（且链接
   目标必须是归档内普通文件）；硬链接、设备、FIFO、绝对/逃逸链接会令整批
   失败（这是刻意的安全/语义约束，`bad-link.tar` 即演示此路径）。
5. **无认证与 CSRF 防护**：定位为本地/可信网络演示工具；compose 默认把
   8000 端口发布到宿主机所有接口，公网环境使用前应加反向代理与鉴权、
   覆盖 `SECRET_KEY`。
6. **大归档为内存读取**：设了 128 MiB 总量上限以适配演示；超大备份应改为
   流式暂存 + 流式规划，当前未实现。
7. 工作区改动按要求**未提交 git**（遵循“仅在用户要求时提交”）；所有新增
   文件均在 `/workspace` 工作树中，运行期数据已清理。

---

# 第二轮修复报告（2026-12-06）：报告写失败的事务一致性 + 同名上传交错判重

> 对应本轮需求：报告目录写不进去时，网页上传 TAR 虽报错，演示目标盘却留下
> 刚恢复的文件和链接——必须修好这条流程；文件校验通过且整份报告能回看后网页
> 才显示成功；报告写失败而目标盘可写时，页面说明原因并撤销本批新建的文件、
> 链接、目录，保留盘上原有内容，报告页不留半份报告；两个含同名文件的归档
> 同时上传时，后处理批次只按前一批成功或撤销后实际留下的路径判重，相对链接
> 仍指向本批恢复的文件；用 Docker Compose 启动并从原恢复页演示；自测正常
> 恢复与同名上传交错时的报告写失败。

## 五、复现到的原始缺陷（修复前）

在 `/tmp` 写复现脚本（独立目录、`sys.path` 指向 `/workspace`、以 venv 的
`python -I` 运行）：临时 `data/reports` 目录 `chmod 0555`（本机 euid=1001，
可真实触发 EACCES），通过 Flask test-client POST 一个含 `Same.txt` +
`links/to_same -> ../Same.txt` 的归档。修复前实测：

```
report_dir mode: 0o555 euid: 1001
HTTP status: 500
页面含‘还原完成’: False
页面含 Traceback/500 痕迹: True
PermissionError: [Errno 13] Permission denied:
  '/tmp/repro-reportfail-*/data/reports/d1e7c2eea9a8.json'
  File "/workspace/app/web.py", line 193, in restore
    _save_report(settings, report)
目标盘实际内容:
   Same.txt -> file
   links -> dir
   links/to_same -> ../Same.txt
reports 目录内文件: []
```

根因：`POST /restore` 先在 `restore_tar()` 内完成“加锁→规划→写入→校验”并
**释放目标盘锁**，随后才在 try 块之外调用旧 `_save_report()`（直接
`write_text`，非原子、无回读）。报告保存抛 `OSError` 时：

1. 异常未被路由捕获 → Flask 500  traceback 白页，用户看不到可读原因；
2. 引擎批次已提交到目标盘且**没有任何补偿回滚** → 文件/链接/目录残留；
3. 旧写法非原子，磁盘满 / 写中断时可能留下截断的半份 JSON；
4. 报告提交阶段发生在锁外，并发的下一批可能在前一批“报告失败→本应撤销”的
   窗口里扫描到尚未（或不再）存在的路径，判重依据与最终磁盘去留不一致。

## 六、修了什么

### 1. 把“报告提交”纳入目标盘事务（`app/engine.py`）

- 新增异常 `ReportCommitError(RestoreError)`，`stage = "report"`，与
  `plan / apply / rollback` 并列；网页据此渲染专门的错误阶段文案。
- `RestoreReport` 新增 `persisted: bool = True` 字段：报告 JSON 是否完整
  落盘且可回看；报告目录本身不可写、失败报告也存不进去时置 `False`，
  错误页不再给出必然 404 的“查看失败报告”链接。
- 抽出 `_read_plan_apply()`（读 TAR→`build_plan`→`apply_plan`，返回
  `(planned, journal)`）与 `_build_report()`；旧 `restore_tar()` 保持原
  签名与行为，继续供 CLI 和既有引擎自测使用。
- 新增网页事务入口 `commit_restore(..., save_report=None, fault=None)`：
  **同一把 `restore_lock`（`fcntl.flock`）覆盖全程**——读取/规划/写入/
  逐文件字节与逐链接校验 → 构造报告并调用 `save_report(report)` →
  报告回调抛任何异常时，用 `apply_plan` 返回的操作日志 `rollback(root,
  journal)` 逆序撤销本批新建的链接/文件/空目录：
  - 补偿回滚无错误 → 抛 `ReportCommitError`（消息含报告阶段原始原因与
    “已撤销本批新建内容、原有内容不变”）；
  - 回滚本身有错误 → 升级抛 `RollbackError`（stage=rollback，页面提示
    人工检查，并带逐条回滚错误）。
  锁一直持有到补偿回滚结束才释放，因此后一个并发批次进入临界区时，前一批
  的最终去留已经确定。

### 2. 报告原子写 + 回读闸门（`app/web.py`）

- 新 `write_report(settings, report)`：同目录随机临时文件
  （`O_WRONLY|O_CREAT|O_EXCL`）→ 写入 + `flush` + `fsync` →
  `os.replace` 原子改名 → 尽力 `fsync` 目录 → **重新 `read_text` +
  `json.loads` + 按 dataclass 字段重建 `RestoreReport`**（与
  `GET /reports/<id>` 同一加载口径）。任何失败都清理临时文件；若改名后
  回读失败则删除最终 JSON——报告目录不可能留下半份/不可回看报告。
- `/restore` 改为调用 `commit_restore(..., save_report=lambda r:
  write_report(settings, r))`；只有它正常返回（= 文件校验通过 **且**
  整份报告已原子落盘并回读成功）才渲染 `result.html`。
- `except RestoreError` 分支把失败整理成 `failure_report(...)`，失败报告
  也走 `write_report` 原子持久化；若报告目录本身不可写则捕获并置
  `report.persisted=False`（仅告警，不掩盖主异常），仍返回受控 422 错误页，
  不再出现 500 traceback。
- `_load_report` 改为按 `RestoreReport` 已知字段过滤后构造，兼容缺少
  `persisted` 的旧报告 JSON。
- `POST /demo/seed`、`POST /demo/reset` 也包进同一把 `restore_lock`，
  种子/清空与还原不再可能交错。

### 3. 页面文案（`app/templates/error.html`、`result.html`、`index.html`）

- 错误页新增“报告提交阶段（文件已校验通过，但报告未能完整写入/回看，
  本批已撤销）”阶段标签、专用红色事务说明（逆序删除本批文件/链接/空目录、
  旧内容保留、不留半份 JSON、排查权限/空间/路径占用），报告链接按
  `report.persisted` 显隐；新增第二个可折叠演练说明（`chmod 0555
  data/reports`；容器 root 下用 `rm -rf data/reports && touch
  data/reports`）。
- 成功页绿色通知改为明确“逐文件/链接校验通过 + 报告原子写入并回读重建
  成功后才显示本页”。
- 首页规则区新增“整批事务含报告提交”与“并发交错只按实际去留判重、
  链接各指本批”两条；上传区提示改为“还原+报告提交全程同目录加锁串行”。

### 4. 工程与自测

- `.gitignore` 增加 `data/.*.restore.lock`（锁文件在演示盘之外、`data/`
  根下，原先未被忽略）。
- `scripts/selftest.py` 从 **116 项增至 170 项断言**（新增 54 项），
  见第七节；`docker-compose.yml` 的 selftest 注释同步为 170 项。
- 未新增样包文件：交错用例用 `samples.make_samples.TarBuilder` 在
  临时目录即时构造两个同名小包（`Same.txt` + `links/to_same ->
  ../Same.txt`，内容带 `BATCH-A/B` 标记）。

## 七、自测结果（本环境真实执行）

沙箱仍无 docker / podman / socket / sudo，`CapEff=0`，
`unshare -Urn` 返回 `Operation not permitted`，无法实跑 Docker。
按上一轮同样的等价方式，用 PyPI 引导的隔离环境
`/tmp/ci-venv`（Python 3.11.2 + **Flask 3.0.3 + gunicorn 23.0.0**，
与 `requirements.txt` / Dockerfile 固定版本一致；另装 PyYAML 仅用于
compose 解析校验）执行：

```
$ /tmp/ci-venv/bin/python -I scripts/selftest.py
...
=== 报告提交失败补偿回滚+同名交错判重（引擎/线程） ===   # 新增，36 项
=== 报告写失败网页事务（HTTP） ===                      # 新增，16 项
================================================================
自测结果：通过 170 项，失败 0 项
🎉 全部自测通过
```

完整日志 `/tmp/final-selftest-170.log`（170 个 `✅`、0 个 `❌`，
退出码 0）；连续重跑 3 次结果一致，线程并发用例无 flake。
系统 Python（无 Flask）下 `python3 -I scripts/selftest.py`
为 **128 项通过、0 失败**，两个 HTTP 段按设计自动跳过。
`python -m compileall app` 通过。

新增覆盖的关键断言（全部实测通过）：

- **顺序场景（报告写失败→撤销→后批）**：A 批用注入失败的 saver，
  `commit_restore` 抛 `ReportCommitError`（stage=report，消息含“报告”
  与“撤销”）；回滚后目标 `rglob` 为空，`Same.txt`、`links/to_shared`
  均不存在；报告目录 `os.listdir == []`（无 JSON、无 tmp）。随后 B 批
  正常提交，`Same.txt` 直接落回原名 `Shared.txt`（处置 `create`，
  未改位），链接新串 `../Shared.txt`，经链接读到的是 **B 批**内容；
  B 的报告 JSON 落盘且可回读（3 行）。
- **真实线程并发、一成一败**：`Barrier(2)` 同时启动 A（失败 saver）/
  B（原子 JSON saver）两个 `commit_restore`（同一目标、各自
  `open()` 的 flock 互斥）。结果 A=`ReportCommitError`、B=committed；
  最终磁盘相对路径集合与 B 报告行的 `actual_rel` 集合**完全相等**
  （`['Shared.txt','links','links/to_shared']`）；盘上同名文件与链接
  跟随内容均为 B；全盘常规文件无 `BATCH-A` 字节残留；报告目录只有 B 的
  一份 JSON。该用例对锁获取顺序不敏感（A 先失败则撤销后 B 占原名；
  B 先成功则 A 撞名改位后再被补偿删除）。
- **真实线程并发、两批都成功**：C/D 两个同名包同时提交，两批均 200；
  实测调度顺序下先到的 D 占 `Shared.txt`（链接 `links/to_shared ->
  ../Shared.txt`，内容 D），后到的 C 改位 `Shared.restored-1.txt`、
  `README`/`docs/guide`/链接同样改位，链接为
  `links/to_shared.restored-1 -> ../Shared.restored-1.txt` 且跟随读到
  **C 自己**的内容；两批报告各一份 JSON。
- **HTTP 网页事务**：Flask test-client + 临时 app，把 `REPORT_DIR`
  路径替换成一个普通文件（对 root / 非 root 都稳定触发
  FileExistsError，等价“报告目录写不进去”）。POST A → **422**，
  页面含“报告提交阶段”“撤销”“半份”，不含“查看失败报告”链接，
  无 `Internal Server Error`/Traceback；目标为空。删除占用文件并重建
  报告目录后 POST B → **200**，页面含“还原完成，整批已提交”
  “回读重建成功”“直接落盘”“../Shared.txt”；盘上内容/链接正确；
  `reports/` 恰有 B 的一份 JSON，`/reports/<id>` 200 可回看；
  `uploads/` 暂存已清理。
- 既有 116 项全部保持通过（含主样包映射、坏链接 422 且目标快照不变、
  失败报告持久化与回看、重置、CLI `--json` 等）。

## 八、真实 gunicorn + curl 演示（与 Docker CMD 同款命令、同款依赖版本）

用 `/tmp/ci-venv/bin/gunicorn -w 2 -b 0.0.0.0:8000 --timeout 120
--chdir /workspace app.wsgi:application` 启动（日志
`/tmp/gunicorn-error.log`：master + worker pid 361/362 正常 Booting，
与 Dockerfile CMD 仅日志去向不同），默认配置即原恢复页
`http://127.0.0.1:8000/` 与 `/workspace/data/demo_target`。全程
curl 实测（访问日志 `/tmp/gunicorn-access.log`）：

1. **正常恢复**：`POST /demo/seed`（302）写入 4 个种子；POST
   `samples/packages/case-collision.tar` → **200，17639 B**，页面
   11 个关键串全部命中（`Report.restored-1.txt`、
   `report.restored-2.txt`、`Docs/notes.txt`、`DATA/config.json`、
   `../Docs/notes.txt`、`../DATA/config.json`、三种处置文案、
   新的“回读重建成功”）；报告 `data/reports/d38475d0e2e0.json`
   （5752 B），`GET /reports/d38475d0e2e0` → **200**（13446 B）；
   落盘树与首轮映射表一致，三条链接 `readlink` 正确且跟随内容正确，
   4 个 `LEGACY-MARKER` 旧文件全部保留。
2. **报告目录写失败 + 撤销**：重置并重新种子后 `chmod 0555
   data/reports`（euid 1001，真实 EACCES）；POST 自制
   `/tmp/demo-pkgs/same-a.tar`（含 `Same.txt`、`README.txt`、
   `docs/guide.txt`、`links/to_same`）→ **422，4209 B**；错误页
   命中“报告提交阶段”“已按操作日志”“逆序删除”“半份 JSON”
   “Permission denied”，且**没有**“查看失败报告”链接。失败后目标树
   恰好只剩 4 个种子：`REPORT.TXT`、`OLD-README.md`、
   `Docs/old-note.txt`、`DATA/legacy.txt`（A 合入 `Docs/` 后写入的
   `Docs/guide.txt` 也被删除，`Docs/` 旧目录保留）；`data/reports/`
   仍只有阶段 1 的旧报告，无新 JSON / 无 tmp（gunicorn 日志记录了
   两个 `Permission denied ... .json.tmp-361-...` 与
   `restore failed: report: ... 已按操作日志撤销...`）。
3. **撤销后后批判重**：`chmod 0755 data/reports` 后 POST
   `same-b.tar` → **200，10104 B**；`Same.txt` 落在原名且内容标记
   `BATCH-B`，`readlink links/to_same = ../Same.txt`，经链接读到
   `BATCH-B`；`Docs/guide.txt` 为 B 内容；新报告
   `d4d500953d51.json`。
4. **同名归档真正同时上传（跨 2 个 gunicorn worker 进程）**：清空
   目标后用两个后台 curl 同时 POST `same-a.tar` / `same-b.tar`
   → 两个都 **200**（8805 B / 10934 B）。实测 A 先拿锁占原名：
   `Same.txt`/`README.txt`/`docs/guide.txt`/`links/to_same` 均为
   `BATCH-A`，链接 `-> ../Same.txt` 跟随到 A；B 后处理全部改位：
   `Same.restored-1.txt`、`README.restored-1.txt`、
   `docs/guide.restored-1.txt`、`links/to_same.restored-1`
   （`-> ../Same.restored-1.txt`）均为 `BATCH-B` 且链接跟随到 B
   自己的文件。两份新报告 `22392e851e48.json`、
   `db3188517d65.json`；`GET /reports/db3188517d65` → 200 且含
   `Same.restored-1.txt`。
5. **回归**：gunicorn 下 POST `bad-link.tar` → 422，目标树
   md5 前后一致；失败报告 `8e10a3bae561.json` 原子落盘，
   `GET /reports/8e10a3bae561` → 422 且含 `broken_missing` 原因与
   可用回看链接；`GET /` → 200（11482 B，含新规则与“最近还原报告”
   中的 same-b 记录）；`/static/styles.css` → 200。错误日志中除
   预期的 `WARNING in web` 外无 traceback。

演示结束后已停止 gunicorn，清空 `data/demo_target` 运行期内容并
恢复 `data/demo_target/.gitkeep`，删除演示产生的 `data/reports`、
`data/uploads` 与 `data/.demo_target.restore.lock`，工作区 `data/`
回到交付占位状态（`data/.gitkeep`、`data/demo_target/.gitkeep`）。

### Docker 侧等价/静态验证

- `docker-compose.yml` 经 PyYAML 解析：服务 `web`（`8000:8000`、
  `./data:/app/data`、环境 `DATA_DIR=/app/data` 等、healthcheck）
  与 `selftest`（`profiles: ["test"]`、
  `command: ["python","-I","scripts/selftest.py"]`、
  `./:/app` 挂载）结构正确。
- `docker-entrypoint.sh` 通过 `bash -n`；`Dockerfile` 仍安装
  `requirements.txt` 中固定的 `Flask==3.0.3` / `gunicorn==23.0.0`，
  最终 CMD 与本次实测命令一致；`.dockerignore` 不排除
  `app/ scripts/ samples/`。
- 容器以 root 运行时 `chmod 0555` 不能阻止写报告，因此自测的 HTTP
  报告失败用例采用 root 也成立的“报告路径是普通文件”故障注入；
  错误页折叠说明同时给出了 root 下的等效演练命令。

## 九、本轮余项 / 如实说明

1. **Docker Compose 仍未在本沙箱实跑**：环境无 docker/podman
   二进制、无 `/var/run/docker.sock`、无 sudo、`CapEff=0`、
   用户命名空间不可用（`unshare -U` 被拒），已全盘搜索确认无
   dockerd/podman。已用与镜像相同的 Python 小版本、相同固定依赖版本、
   相同 gunicorn 双 worker 命令在宿主机完成全部 HTTP/并发实测，
   并校验了 compose YAML / 入口语法 / Dockerfile 指令。在有 Docker
   的环境中执行 `docker compose up --build` 后按 README 新增的
   第 6/7 步演练即可复现；`docker compose run --rm selftest`
   应输出 **170 项通过**。
2. 未做真实浏览器截图 / 视觉回归；页面验证靠 Flask test-client、
   真实 gunicorn + curl 对状态码与关键文案/数据的断言，CSS 正常加载。
3. 本轮只改报告事务与并发边界，未改动既有 CI 语义（`casefold()`、
   `.restored-<n>` 命名、仅三类成员等）；第一轮 REPORT 第四节列的
   其余局限（无认证/CSRF、内存读归档、无 Unicode 规范化等）依旧。
4. 演示中发现既有 `POST /demo/reset` 会连同 `data/demo_target/.gitkeep`
   占位文件一起删除（不影响功能，目录本身保留、应用会重建内容）；
   本轮演示后已手动恢复该占位文件。是否让 reset 保留 `.gitkeep`
   可作为后续小改进，未在本轮擅自改变其“清空目录”语义。
5. 补偿回滚自身失败的 `RollbackError(stage=rollback)` 路径沿用既有
   回滚错误升级逻辑，本轮未额外构造“回滚也失败”的注入用例
   （现有 `test_write_failure_rollback` 与权限用例覆盖正常回滚）。
6. 按要求未提交 git；所有修改均在 `/workspace` 工作树
   （`app/engine.py`、`app/web.py`、`app/templates/{error,result,
   index}.html`、`scripts/selftest.py`、`README.md`、`REPORT.md`、
   `docker-compose.yml`、`.gitignore`），运行期数据已清理。
