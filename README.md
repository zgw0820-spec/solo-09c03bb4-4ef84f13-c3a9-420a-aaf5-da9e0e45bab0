# pypilab — 内网 pip 插件包源

FastAPI 实现的私有 Python 包索引，兼容 pip 的 Simple API（PEP 503 HTML / PEP 691 JSON）
和撤回语义（PEP 592）。支持上传 wheel 时提交 SHA-256 校验、按版本撤回、重启后状态保留。

同时实现 PEP 658 / PEP 714：轮子发布时把 ``.dist-info/METADATA`` 原字节取出，单独以
``<wheel URL>.metadata`` 提供，索引里只在字节确实可下载时才声明 ``core-metadata``
（HTML 用 ``data-core-metadata``，JSON 用 ``core-metadata``），pip 因此可以只凭元数据
完成选包和解依赖，无需下载整个 wheel。

## 目录

```
app/
  main.py        FastAPI 应用（工厂函数 create_app），路由 / simple 索引 / 上传 / 撤回
  store.py       持久化存储：state.json + blobs/ 不可变文件，版本级 yank tombstone
  metadata_index.py  PEP 658 元数据提取与补齐（上传时 + 启动/周期扫描）
samples/
  demo-pkg/      样包源码（demo-pkg）
  dist/          两版样包 wheel：1.0.0、2.0.0
  build.sh       重新生成样包
scripts/e2e.sh   真实 uvicorn + 真实 pip 的端到端演示
tests/test_api.py
Dockerfile, docker-compose.yml, requirements.txt
```

## 启动

```bash
docker compose up --build -d
curl -s http://127.0.0.1:8080/simple/          # 索引
docker compose down                            # 停止；数据在 named volume pypilab-data
```

环境变量：

| 变量 | 默认 | 说明 |
|---|---|---|
| `PYPILAB_PORT` | `8080` | 宿主机端口 |
| `PYPILAB_TOKEN` | 空（关闭鉴权） | 设置后 `/api/*` 写操作需 `X-API-Token` 或 `Authorization: Bearer` |
| `PYPILAB_MAX_UPLOAD_BYTES` | `536870912` | 单包上限（512 MiB） |
| `PYPILAB_METADATA_EXTRACTION_FAULT` | 空 | 设为 `1` 时故意让元数据提取失败，用于演练“故障—恢复” |

本地不用 Docker 时：

```bash
python3 -m venv .venv && .venv/bin/pip install -r requirements.txt
PYPILAB_DATA_DIR=./data .venv/bin/uvicorn app.main:create_app --factory --port 8080
```

## API

### 上传 wheel

`POST /api/upload`（multipart/form-data）

| 字段 | 说明 |
|---|---|
| `project` | 项目名，如 `demo-pkg` |
| `version` | 版本号，如 `1.0.0` |
| `sha256` | 文件的 SHA-256（64 位小写 hex） |
| `file` | `.whl` 文件 |

处理顺序：流式写入临时文件 → 计算 SHA-256 与提交值比对 → 校验 wheel 文件名/METADATA
中的项目名与版本 → 与现有元数据比对（同名文件必须内容一致）→ 原子重命名进 `blobs/`
→ 持久化元数据后才进入索引。任一步失败都不会留下索引项。

成功返回 201（新文件）/ 200（同内容重传），响应含 `sha256`、`size`、`version_yanked`，
以及 `metadata_url` 与 `metadata_sha256`（提取成功时；失败则为 `null`，见下节）。

### 元数据（PEP 658 / PEP 714）

上传通过校验后，服务从 wheel 归档中读出唯一的 `.dist-info/METADATA`，**原字节**写入
`metadata/<project>/<filename>.metadata`。索引只在对应字节已落盘时才声明：

| 位置 | 声明 |
|---|---|
| HTML | `data-core-metadata="sha256=<hex>"`（同时给出等值的 `data-dist-info-metadata` 兼容旧客户端） |
| JSON | `"core-metadata": {"sha256": "<hex>"}`（不输出易让旧版 pip 报错的旧键） |
| 下载 | `GET /packages/{project}/{filename}.metadata`，即 wheel 地址加 `.metadata` |

上传示例见下；发布后可这样直接试：

```bash
# 索引中的声明与元数据地址
curl -sS -H 'Accept: application/vnd.pypi.simple.v1+json' \
  http://127.0.0.1:8080/simple/demo-pkg/ | python3 -m json.tool

# 元数据原字节（应与 wheel 内 METADATA 完全一致）
curl -sS http://127.0.0.1:8080/packages/demo-pkg/demo_pkg-1.0.0-py3-none-any.whl.metadata

# pip 只用元数据选包/解依赖（dry-run 不下载 wheel）
pip install --dry-run --report - \
  --index-url http://127.0.0.1:8080/simple/ demo-pkg | python3 -m json.tool
```

`scripts/api-demo.sh` 把上面这些串起来跑一遍（`BASE_URL` 可指向 Compose 服务）。

行为约定：

- **旧数据卷无需重传**。`state.json` 里缺少 `metadata` 的文件仍是普通已发布文件；
  服务启动时扫描一次、之后每 5 分钟扫描一次，对仍缺元数据的 wheel 就地提取并补齐。
  也可手动触发：`POST /api/metadata/reindex`（受 token 保护），返回
  `{"extracted": n, "failed": n, "skipped": n}`。
- **提取期间整包照常可下载**；只有元数据声明受影响。提取失败时该文件不声明，
  `.metadata` 返回 404，索引里没有该属性；故障解除后的下一轮扫描（或同内容重传、
  重启）会补上。
- **声明只在字节确实可下载时出现**：渲染索引和 `.metadata` 响应都检查 sidecar 文件，
  不会给出指向 404 的声明。若 sidecar 文件丢失，声明会被撤回并在下一轮重建。
- **重启后仍可从原地址取回**：元数据字节与 `sha256` 记录在 `state.json`，查询只读
  sidecar 文件，不打开 wheel。
- 同内容重传既幂等，也会顺带补齐该文件缺失的元数据。
- wheel 文件本身从不改写，原下载地址内容与 SHA-256 不变。

```bash
SHA=$(sha256sum samples/dist/demo_pkg-1.0.0-py3-none-any.whl | cut -d' ' -f1)
curl -X POST http://127.0.0.1:8080/api/upload \
  -F project=demo-pkg -F version=1.0.0 -F sha256="$SHA" \
  -F file=@samples/dist/demo_pkg-1.0.0-py3-none-any.whl

# 2.0.0
SHA=$(sha256sum samples/dist/demo_pkg-2.0.0-py3-none-any.whl | cut -d' ' -f1)
curl -X POST http://127.0.0.1:8080/api/upload \
  -F project=demo-pkg -F version=2.0.0 -F sha256="$SHA" \
  -F file=@samples/dist/demo_pkg-2.0.0-py3-none-any.whl
```

### 按版本撤回

`POST /api/projects/{project}/{version}/yank`，body 可选 `{"reason": "..."}`。

- 索引中对应文件带 `data-yanked="<reason>"`（HTML）/ `yanked` 字段（JSON）。
- 普通安装 `pip install demo-pkg` 会跳过撤回版本；`pip install demo-pkg==2.0.0` 仍能安装。
- 文件与旧链接不删除，撤回只影响选版。
- 对尚无文件的版本撤回会写入 tombstone：之后晚到的同版上传自动带撤回标记。

```bash
curl -X POST http://127.0.0.1:8080/api/projects/demo-pkg/2.0.0/yank \
  -H 'content-type: application/json' \
  -d '{"reason": "bad build, use 1.0.0"}'
```

### 只读查询

| 路径 | 说明 |
|---|---|
| `GET /simple/` | 项目列表（HTML / PEP 691 JSON） |
| `GET /simple/{project}/` | 项目文件列表，链接带 `#sha256=`；元数据可用时带 PEP 714 声明 |
| `GET /packages/{project}/{filename}` | 下载，响应头含 `X-Checksum-Sha256` |
| `GET /packages/{project}/{filename}.metadata` | PEP 658 元数据原字节 |
| `POST /api/metadata/reindex` | 重试所有缺元数据的文件（受 token 保护） |
| `GET /api/projects` | 项目与版本概览 |
| `GET /api/projects/{project}` | 版本、撤回状态、文件摘要与大小 |
| `GET /healthz` | 健康检查 |

## pip 使用

```bash
pip install --index-url http://127.0.0.1:8080/simple/ demo-pkg            # 选最新未撤回版本
pip install --index-url http://127.0.0.1:8080/simple/ 'demo-pkg==2.0.0'  # 精确指定，撤回版本也可装
```

索引只包含本服务，不会回落到公网 PyPI；依赖公网包时用 `--extra-index-url`。

## 端到端演示

```bash
PYTHON=/path/to/python-with-pip bash scripts/e2e.sh
```

脚本会启动真实 uvicorn，依次：上传两版 → 校验 PEP 714 声明与 `.metadata` 原字节 →
pip 仅凭元数据 dry-run 解析 → 普通安装（得 2.0.0）→ 撤回 2.0.0 → 普通安装（回落到 1.0.0）
→ 精确安装 `==2.0.0` → 重启进程验证撤回状态与旧链接 → 先撤回再上传（晚到包带标记）
→ 慢速上传途并发撤回 → 同内容重传幂等 → 旧数据卷（删掉元数据声明与 sidecar）重启后
自动补齐 → 注入提取故障（wheel 仍可下载、索引不声明）后重启恢复。

## 存储与一致性

- `state.json` 每次变更用临时文件 + `os.replace` 原子替换，并 fsync。
- wheel 文件落在 `blobs/<project>/<filename>`，落盘且校验通过后才登记。
- 元数据 sidecar 落在 `metadata/<project>/<filename>.metadata`，同样原子写入；
  先写 sidecar、再在 `state.json` 里记录声明，中断不会留下“已声明但取不到”的状态。
- 升级到本版本后 `schema` 仍为 1：旧 `state.json` 直接加载，缺 `metadata` 的条目
  由扫描补齐，无需迁移、无需重传已有 wheel。
- yank 与 upload 落在同一把进程内锁上：若撤回先到，正在上传的 wheel 提交时会看到
  tombstone 并带 `version_yanked=true`；若上传先提交、撤回后到，撤回仍覆盖该版本。
- 进程内锁意味着单 worker 部署（Dockerfile 默认单进程 uvicorn）。多 worker 需改为
  文件锁或外部数据库，见“未完成项”。

## 测试

```bash
.venv/bin/python -m pytest -q
```

## 未完成项

- 进程内锁，仅支持单 worker/单实例；多副本部署需换共享锁/数据库。元数据补齐扫描同理。
- 无删除（un-yank）接口；撤回不可逆。
- 只接受 `.whl`，不支持 sdist 上传；也不解析依赖，仅按文件分发。
- 鉴权是单个静态 token；没有按用户/项目的权限模型。
- 索引响应未做 ETag/304 优化；大列表每次都全量渲染。
- 元数据补齐扫描是一次全量遍历（每 5 分钟）；文件数很多时会更适合做持久化任务队列。
- 未在真实 Docker 环境跑过（当前沙箱无 Docker），Compose/Dockerfile 按官方
  `python:3.12-slim` 编写但未实际 `docker compose up` 验证；同等的 uvicorn + pip
  流程已由 `scripts/e2e.sh` 与 `pytest` 覆盖。
