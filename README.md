# 大小写不敏感的 Linux TAR 备份恢复台（Flask + Docker Compose）

把 Linux TAR 备份还原到一块“**不区分大小写的共享盘**”（用本地演示目录模拟，
判重由本应用完成，而不是依赖底层 Linux 文件系统）。核心目标：

- 同名文件（仅大小写不同，如 `Report.txt` / `report.txt` / `REPORT.TXT`）
  **互不覆盖、全部保留**；目标盘里的旧文件原样不动；
- **同名目录自动合用**，子项路径前缀跟随目录的实际落盘路径；
- 其余路径撞名时，给新条目在同目录下另找 `原名.restored-<n>扩展名` 的空闲位置；
- 支持目录、普通文件、以及**指向归档内普通文件的相对符号链接**；
  链接会按目标文件的**实际新路径**重写相对指向（目录合并 / 撞名改位后依然指对）；
- 网页表格列出每条归档路径与实际落盘路径（含链接的旧/新指向）；
- **链接目标不明或写入失败时整批不生效**：先零写入规划，再带日志写入、逐文件校验，
  失败即逆序回滚本批全部新建内容；
- **报告也是事务的一部分**：文件校验通过后，报告 JSON 原子写入并回读重建成功，
  网页才显示“恢复成功”；报告目录写不进去 / 报告无法回看时，页面说明原因，
  并把本批已恢复的文件、链接、目录逆序撤销（盘上原有内容不动），报告目录不留半份 JSON；
- **并发上传同名归档不串判重**：同一目标盘的“还原 + 报告提交 + 补偿回滚”由同一把
  跨进程锁串行化，后处理批次只按前一批成功留下或撤销后实际存在的路径判重，
  每批的相对链接始终指向本批文件的实际新路径。

## 目录结构

```
app/
  config.py       环境变量配置（DATA_DIR / RESTORE_ROOT / 上传上限等）
  tararchive.py   安全读取 TAR：路径规范化、防逃逸、大小/数量上限、类型白名单
  engine.py       CI 判重索引、撞名让位、目录合用、链接重写、事务应用+回滚、跨进程锁
  seed.py         演示旧文件种子 / 目录树浏览 / 重置
  web.py          Flask 路由（上传、结果页、报告回看、种子、重置、健康检查）
  cli.py          命令行 seed / reset / restore（--json）
  wsgi.py         gunicorn 入口（app.wsgi:application）
  templates/      base / index / result / error 四个中文页面
  static/styles.css
samples/
  make_samples.py            确定性生成样包
  packages/case-collision.tar   主样包：撞名 + 目录合用 + 跨目录链接
  packages/crossdir-links.tar   纯跨目录/深层相对链接
  packages/bad-link.tar         坏链接（目标缺失/绝对/逃逸），用于失败演示
scripts/selftest.py          170 项断言的端到端自测（引擎 + 线程并发交错 + HTTP + CLI）
data/                         运行期数据（demo_target 演示盘、uploads、reports）
Dockerfile / docker-compose.yml / docker-entrypoint.sh
```

## 方式一：Docker Compose（推荐）

```bash
docker compose up --build
# 浏览器打开 http://localhost:8000
```

容器启动时入口脚本会幂等写入 4 个演示旧文件到 `/app/data/demo_target`
（即宿主机 `./data/demo_target`，bind mount），因此打开页面后直接上传
`samples/packages/case-collision.tar` 就能看到完整的撞名 / 合用 / 链接重写效果。

常用命令：

```bash
# 查看日志
docker compose logs -f web
# 跑完端到端自测（不随 up 启动的 test profile）
docker compose run --rm selftest
# 停止
docker compose down
```

Compose 服务：

| 服务 | 说明 |
| --- | --- |
| `web` | gunicorn 2 worker 运行 Flask，端口 `8000`，带 `/healthz` 健康检查 |
| `selftest` | `profiles: ["test"]`，一次性运行 `scripts/selftest.py` |

> 数据卷 `./data:/app/data`：还原产物、上传暂存、JSON 报告都落在宿主机 `data/` 下，
> 可直接用 `find data/demo_target` 或 `readlink` 核对。

## 方式二：本地直接运行

需要 Python 3.11+（引擎本身只用标准库；网页需要 Flask）。

```bash
python3 -m venv .venv
. .venv/bin/activate
pip install -r requirements.txt

# 1) 生成样包（仓库已附带生成好的 tar，这一步仅在想重新生成时需要）
python samples/make_samples.py

# 2) 写入演示旧文件（制造与目标旧文件的大小写撞名；幂等）
python -m app.cli seed --target data/demo_target

# 3) 启动网页
python -m app.wsgi
# 或：gunicorn -w 2 -b 0.0.0.0:8000 app.wsgi:application
# 打开 http://127.0.0.1:8000
```

也可以不启动网页，直接用 CLI 验证引擎：

```bash
python -m app.cli restore \
  --tar samples/packages/case-collision.tar \
  --target data/demo_target --tree
python -m app.cli restore --tar samples/packages/bad-link.tar \
  --target data/demo_target          # 退出码 2，且目标目录无本批残留
```

## 网页操作流程

1. 打开首页，右侧“演示目标盘”会显示当前 `data/demo_target` 的内容；
   首次使用点 **“写入演示旧文件”**（Docker 启动时已自动执行）。
2. 在左侧上传 `samples/packages/case-collision.tar`（支持点击或拖拽），点 **开始还原**。
3. 结果页顶部是统计卡片；主表逐行列出：
   - **备份中的路径**（TAR 内原始路径与类型）；
   - **处置**：直接落盘 / 同名目录合用 / 撞名改位 / 链接已重指；
   - **实际落盘路径**，符号链接还显示 `原目标 → 新指向`；
   - 撞名对象与说明。
4. 页面下方是还原后的目标盘目录树；报告以“同目录临时文件 + fsync + 原子改名”
   持久化到 `data/reports/<id>.json`，并在返回成功页前回读重建校验；
   可通过“报告固定链接”或首页“最近还原报告”回看。
5. 上传 `bad-link.tar` 会得到 422 错误页，说明失败阶段与原因，并保证整批未生效；
   首页目标树可核对旧文件仍在、包内条目一个都没落地。
6. **报告目录写失败演练**：`chmod 0555 data/reports`（非 root；容器内 root 可改用
   `rm -rf data/reports && touch data/reports` 把报告路径变成文件）后上传任意 TAR，
   页面返回 422 并标明“报告提交阶段”失败、原因（如 `Permission denied`）与补偿撤销结果；
   此时 `data/demo_target` 中本批文件 / 链接 / 目录已全部撤销、原有旧文件保留，
   `data/reports` 中没有半份 JSON 或临时文件。恢复目录可写后重传即正常成功。
7. **同名归档交错演练**：把两个都含 `Same.txt` 及 `links/to_same -> ../Same.txt`
   的归档（可用 `scripts/selftest.py` 内的 `TarBuilder` 快速生成）同时上传；
   先处理的一批占原名，后处理的一批改位到 `Same.restored-1.txt` 等，
   两批链接分别指向各自的实际文件；若前一批恰在报告提交阶段失败被撤销，
   后一批会按撤销后的空出路径直接落回原名。
8. “清空演示目录”仅清空 `data/demo_target`（带确认与危险路径护栏），便于反复演示。

## 判重与落盘规则（实现要点）

- **CI 键**：相对 POSIX 路径 `.casefold()`。判重索引在规划前扫描目标盘现有全部
  条目（含已有符号链接，不跟随），规划中每放置一个条目立即登记。
- **规划与写入分离**：`build_plan()` 只计算映射，不触碰磁盘；所有条目按
  `(路径深度, 路径字典序)` 排序，祖先目录先于子项，结果与 TAR 内成员顺序无关、可复现。
- **目录合用**：CI 命中双方均为目录时，归档目录映射到已存在目录的实际路径，
  其子项用“已映射父目录实际路径 + 自身原名”重新拼接，因此 `docs/notes.txt`
  在目标已有 `Docs/` 时落到 `Docs/notes.txt`。
- **撞名改位**：候选名 `<主干>.restored-<n><扩展名>`，从 1 递增到 CI 命名空间空闲；
  候选编号同时考虑目标旧文件与本批已规划条目（含同批大小写变体互相占位）。
- **链接重写**：`resolve_link_target(链接所在归档目录, linkname)` 做词法规范化，
  拒绝绝对路径、盘符与 `..` 逃逸；解析目标必须是归档内 `kind=file` 的条目；
  新链接串为 `os.path.relpath(目标实际路径, 链接实际所在目录)`。
- **事务**：应用阶段按规划顺序创建目录 / 临时文件 `fsync` + 同盘 `rename` 落盘 /
  `os.symlink`，每步记入日志；成功后逐文件比对字节、逐链接比对 `readlink`。
  任何写入/校验失败执行逆序回滚（删链接/文件、空目录 `rmdir`），回滚错误会升级为
  `RollbackError`。网页流程 `commit_restore()` 把**报告原子落盘 + 回读校验**也放在
  同一事务内：报告提交失败时用同一日志补偿回滚本批目标写入并抛 `ReportCommitError`
  （stage=`report`），不会留下“目标已恢复、报告却失败”的不一致。
- **并发串行化**：同一目标目录用 `fcntl.flock` 锁文件
  （`<target父目录>/.<target名>.restore.lock`，在演示盘之外）跨进程串行化，
  且锁覆盖“读取→规划→写入校验→报告提交→（失败）补偿回滚”全程；gunicorn 多 worker、
  多线程或重复请求都不会让后一批在前一批去留未定的时候扫描判重。
- **TAR 安全**：拒绝绝对路径、`..` 逃逸、NUL、盘符、硬链接、设备/FIFO；
  单文件 32 MiB、总量 128 MiB、成员 10000 上限；全程不使用 `extractall`。

## 自测

```bash
# 纯标准库 + Flask（HTTP 用例需要 Flask；未装 Flask 时自动跳过 HTTP 段）
pip install -r requirements.txt
python scripts/selftest.py
# 推荐用隔离环境并以 -I 运行（与 Docker selftest 服务一致）：
/tmp/ci-venv/bin/python -I scripts/selftest.py
# Docker：
docker compose run --rm selftest
```

当前版本：**170 项断言全部通过**，覆盖撞名恢复（含三方大小写同名、重复还原）、
目录合用、跨目录链接重写与跟随、坏链接规划失败原子性、注入写入失败回滚、
只读目录真实权限失败、路径安全单元、**报告提交失败的补偿回滚（含真实权限 /
报告路径被文件占用 / 注入故障）、两个同名归档线程并发交错（前批失败撤销后
后批按实际路径判重、前批成功后后批改位且两批链接各指本批）**、
Flask test-client 全路由（含报告写失败 422 页面与恢复后重传）、CLI。
实测记录与未完成项见 [`REPORT.md`](./REPORT.md)。

## 配置（环境变量）

| 变量 | 默认 | 说明 |
| --- | --- | --- |
| `DATA_DIR` | `<仓库>/data` | 数据根（报告/上传/演示盘的父目录） |
| `RESTORE_ROOT` | `$DATA_DIR/demo_target` | 本地演示还原目录（模拟共享盘） |
| `UPLOAD_DIR` | `$DATA_DIR/uploads` | 上传暂存（处理后即删） |
| `REPORT_DIR` | `$DATA_DIR/reports` | JSON 报告 |
| `MAX_UPLOAD_BYTES` | `268435456` (256 MiB) | Flask 上传上限 |
| `SECRET_KEY` | 内置开发值 | Flask flash/session 密钥，部署请覆盖 |
| `HOST` / `PORT` | `0.0.0.0` / `8000` | `python -m app.wsgi` 监听地址 |

## 局限与安全说明

- 本演示模拟的是“大小写不敏感 + 保留全部撞名”的语义，并没有真正挂载
  大小写不敏感文件系统；判重完全在应用层。替代命名采用 `.restored-<n>` 后缀，
  与某些真实共享盘（Windows/macOS）的 `(1)` 风格不同，但保证唯一、可追溯。
- 未做 Unicode 规范化（NFC/NFD）与更复杂的 CI 规则（如某些文件系统的
  保留字符/保留名）；判重键为 `casefold()`。
- 仅支持普通文件、目录、相对符号链接三类归档成员；硬链接、设备、FIFO 等会令整批失败。
- 页面无登录认证 / CSRF 防护，仅供本地或可信网络演示；不要直接暴露公网。
