# Local Git Merge Queue（容量 2 的合并队列）

给**本地 Git 仓库**使用的两席位合并队列。FastAPI 接收待合入的提交 SHA，
按入队顺序生成**真实的双父合并提交**：

- 队首候选 `C1 = merge(main, SHA1)`，基线是当前 `main`；
- 次项候选 `C2 = merge(C1, SHA2)`，叠在队首候选上，因此可以**提前送测**；
- CI 通过 `GET /ci/tasks` 取「送测编号 `test_id` + 候选 SHA」，回报时两者必须配对；
- 次项的成败先存着，**等队首有结果后才采用**；队首通过并落 main 后，
  若次项此前已报绿，直接把 `main` 推进到**当初测过的那个候选提交**，不再重测；
- 队首测不过 / 合并冲突 → 退回；剩余项从**现行 main** 重新合并、领取新编号并重新送测；
- 次项若与队首候选冲突 → 状态 `waiting_head`，先等队首结果，不立即判死；
- 合入使用 `git update-ref refs/heads/main <candidate> <base_sha>` 的
  **旧值比较交换（CAS）**：只有 main 仍指向该候选基线时才推进，且只推进到
  测试通过的候选 SHA 本身；
- 一旦发现 main 被外部推进，所有在队候选立即作废、按新基线重建并发放新
  `test_id`；任何针对作废候选（旧编号 / 旧 SHA）的回报一律 `409 stale_candidate`，
  不会再生效；
- 队列状态持久化到 JSON，重启后自动恢复；停机期间 main 若被外部推进，
  重启时同样会检测并重建。

服务**单容器、单 uvicorn worker 进程**；另有一个守护线程轮询外部 main 移动
（与所有 API 共用同一把锁，API 调用本身也会惰性同步）。

---

## 目录

```
app/
  config.py    # 环境变量配置
  models.py    # pydantic 状态/API 模型与状态枚举
  gitrepo.py   # git plumbing 封装：merge-tree/commit-tree/update-ref CAS
  queue.py     # 队列状态机、持久化、作废/重建/采用逻辑
  main.py      # FastAPI 路由、错误码、watcher lifespan
scripts/
  create_sample_repo.sh   # 生成样例仓库（干净特性/冲突对/外部推进分支）
  demo_ci.py               # 纯标准库：对真实运行服务模拟 CI 回报的完整演示
  run_selftest.sh          # 一键自测（缺依赖时自建 .venv）
requests/
  merge-queue.http         # 可直接发送的 API 请求 + 模拟 CI 回报
tests/
  selftest.py              # 11 个关键流程 / 110 个断言（TestClient + 真实 git 仓库）
Dockerfile
docker-compose.yml
entrypoint.sh              # 空目录自动播种样例仓库，然后单进程启动 uvicorn
requirements.txt
```

样例仓库已生成在 `./sample-repo/`（内含 `QUEUE_SHAS.txt` 与各演示分支）。
重建：

```bash
scripts/create_sample_repo.sh ./sample-repo
```

---

## 用 Docker Compose 启动（推荐）

```bash
# 可选：重建样例仓库（entrypoint 发现 /data/repo 没有 .git 时也会自动播种）
scripts/create_sample_repo.sh ./sample-repo

docker compose up --build
# API:  http://127.0.0.1:8000
# 文档: http://127.0.0.1:8000/docs
```

Compose 只有一个 `merge-queue` 服务，显式 `--workers 1`；
`./sample-repo` 挂载为 `/data/repo`，队列状态放在命名卷 `mq-state`。
容器内开启了 `MQ_SYNC_WORKTREE=1`：因为 `/data/repo` 是一次性样例检出，
每次落 main 后会 `git reset --hard` 同步工作区，方便直接 `git log` 查看。
**默认（非 Docker）该选项关闭**，以免在真实仓库上清掉未提交的跟踪文件改动。

模拟 CI 回报（另开终端，纯标准库脚本）：

```bash
python3 scripts/demo_ci.py
```

或按 `requests/merge-queue.http` 逐个发请求。

---

## 不用 Docker 的本地运行 / 自测

```bash
python3 -m venv .venv
.venv/bin/pip install -r requirements-dev.txt

# 启动真实服务（指向样例仓库，状态写到 .mq-data/）
MQ_REPO_PATH=./sample-repo \
MQ_STATE_PATH=./.mq-data/demo.json \
MQ_SYNC_WORKTREE=1 \
.venv/bin/uvicorn app.main:app --port 8000 --workers 1

# 另一个终端
python3 scripts/demo_ci.py --base-url http://127.0.0.1:8000
```

一键关键流程自测（全部使用 `/tmp` 下新建的一次性真实 git 仓库，不碰当前仓库）：

```bash
scripts/run_selftest.sh
# 或：python3 tests/selftest.py
```

---

## HTTP / CI 协议

| 方法 | 路径 | 说明 |
| --- | --- | --- |
| `POST` | `/enqueue` | body `{"sha": "<commit-ish>"}`；容量 2，满了 `409 queue_full` |
| `GET` | `/queue` | 队列 + 最近历史；调用时惰性检测外部 main 移动并自愈 |
| `POST` | `/sync` | 显式触发外部 main 检测 / 候选重建 |
| `GET` | `/ci/tasks?pending=true` | CI 查询当前送测对：`test_id` + `candidate_sha`（含基线、位置） |
| `GET` | `/ci/tasks/{test_id}` | 查询单个送测 |
| `POST` | `/ci/report` | body `{"test_id","candidate_sha","result":"success|failure","note?"}` |
| `GET` | `/entries/{id}` | 单条目（含全部候选尝试与作废原因） |
| `GET` | `/health` | 仓库 / main 是否就绪 |

错误码（HTTP 状态 + `detail.code`）：

- `404 unknown_test_id`
- `409 sha_mismatch`：编号存在但候选 SHA 不配对
- `409 stale_candidate`：候选已作废（基线外部移动 / 队首被退回后的连锁重建）
- `409 result_already_recorded`：同一编号先报了相反结果
- `409 queue_full` / `duplicate_entry` / `already_merged` / `repo_not_ready`
- `422 invalid_commit`：SHA 在仓库中无法解析

相同结果的重复回报按**幂等**处理（`duplicate: true`），不会触发第二次状态迁移。

### 一次完整的提前送测时序

```text
main=M0
POST /enqueue SHA1        -> C1=merge-tree(M0,SHA1)  T1
POST /enqueue SHA2        -> C2=merge-tree(C1,SHA2)  T2
CI GET /ci/tasks          -> (T1,C1), (T2,C2)
POST /ci/report T2 C2 ok  -> E2=passed_waiting（main 仍 M0）
POST /ci/report T1 C1 ok  -> CAS main: M0 -> C1 成功
                             CAS main: C1 -> C2 成功（采用已测候选，无新提交/无重测）
```

---

## 实现要点：为什么「无须重测」是安全的

落 main 不是重新跑一遍 `git merge`，而是 `update-ref main C2 C1`：
当队首候选 `C1` 通过并以 CAS 落 main 后，`main == C1`，恰好就是 `C2` 的第一父基线；
于是直接把 main 推进到 `C2`——它就是 CI 已经测过的那棵树 / 那个提交。
如果这期间 main 被任何外部进程移动，CAS 旧值校验失败，整个候选链作废并按新基线重建。

所有合并都走 plumbing（`merge-tree --write-tree` + `commit-tree`），
不 checkout、不碰索引和工作区，因此可以安全地管理正在使用的本地仓库。

---

## 已做成什么

- FastAPI 服务 + 上述全部接口，pydantic 校验，统一错误码。
- 两席位状态机：`queued / testing / passed_waiting / failed_waiting /
  waiting_head / merged / rejected_ci / rejected_conflict`，候选带
  `testing/success/failure/invalidated` 状态与完整审计列表。
- 真实双父合并提交（自测用 `rev-list --parents` 校验父提交顺序）。
- 测试编号自增且**每次重建都换新号**，状态原子写 JSON，重启恢复。
- 外部 main 推进的三重检测：每次 API 调用惰性同步、`POST /sync`、
  进程内 2s 守护轮询（间隔可用 `MQ_WATCH_INTERVAL` 调整/置 0 关闭）。
- Dockerfile + docker-compose（单进程单 worker、healthcheck、状态命名卷、
  空目录自动播种样例仓库、safe.directory 处理绑定挂载 UID 差异）。
- 样例仓库生成脚本、`.http` 请求集、纯标准库可运行的 CI 模拟脚本。

## 验过什么

在本环境实际执行（系统 Python 无 fastapi，故在 `/tmp/mqvenv` 安装依赖；
Docker CLI / daemon 在本环境不存在，**容器路径未能实际启动**）：

1. `tests/selftest.py`：**11 个场景、110 个断言全部通过**，覆盖：
   - 干净双项入队、候选基线/双父结构、次项提前报绿 → 队首报绿后一次迁移中两项合入，
     main 恰好等于原次项候选，且 E2 只有一次候选尝试（证明无重测）；
   - 队首 CI 失败 → E1 退回、E2 旧候选作废、基于现行 main 发新编号重建，
     旧回报 `409 stale_candidate`，新候选报绿后落地且 A 的内容不在 main；
   - 外部推进造成队首冲突 → 队首 `rejected_conflict`，次项基于新 main 重建落地；
   - 次项冲突先 `waiting_head`：队首失败后回到旧 main 干净合并并落地；
     队首通过后重试仍冲突 → `rejected_conflict`，main 只含队首改动；
   - 外部推进使两个候选全部重建，以及 `stale_candidate / sha_mismatch /
     unknown_test_id` 三种配对校验；
   - 容量 2、非法 SHA、重复入队、已合入提交；
   - 重启后状态恢复 + 跨重启采用提前报绿的结果；停机期间外部推进 →
     重启即重建，旧编号回报被拒；
   - CAS 原语：基线过期时 `update-ref` 失败且 main 不变；
   - 仓库目录缺失时 `/health` 为 degraded、`/enqueue` 返回 `repo_not_ready`；
   - 次项提前**报红**的两条分支：队首通过 → 采用红结果退回次项；
     队首失败 → 红结果一并作废、重建后可重新报绿落地。
2. 用真实 `uvicorn`（非 TestClient）起服务，跑通 `scripts/demo_ci.py`
   的 happy + rebuild 两套演示；用 `git log --graph` 核对了真实合并拓扑。
3. 实测后台 watcher：入队后从仓库外部移动 main，**未发任何请求**，
   约 1s 后日志出现 `main moved externally ... rebuilding`，
   CI 编号从 `T0006` 自动换成基于新 main 的 `T0007`。
4. `bash -n` 校验 shell 脚本、`py_compile` 校验全部 Python、
   YAML 解析校验 `docker-compose.yml` 结构。

## 还缺什么 / 已知限制

- **Docker 镜像构建与 `docker compose up` 未在本环境实跑**（没有 docker CLI/daemon）；
  已做 Dockerfile/compose/YAML/脚本静态校验，容器内启动命令等价于已实测的
  uvicorn 命令，但首次构建仍建议在有 Docker 的机器上验证一次。
- 没有鉴权 / 多租户 / HTTPS；默认信任能访问端口的调用方（CI 回报也不验签），
  面向本机或内网演示。生产化需要加 token 或 mTLS。
- 只跟踪 `MQ_BASE_BRANCH`（默认 main）；没有远程 push / PR 集成，
  「合入」即更新本地 ref。需要推远端时应在 CAS 成功后自行 `git push`
  （注意 push 也可能被远端拒绝，需要类似的失败重建处理）。
- 状态持久化是单文件 JSON + 进程内锁，设计前提就是需求要求的**单进程**；
  不能多 worker / 多副本共享。
- 冲突文件解析依赖当前 git（开发机为 2.39）`merge-tree --write-tree` 的输出格式；
  更老的 git（< 2.38）不支持该模式。
- 没有做 CI 超时回收 / 自动重测调度；当前模型里 CI 何时回报完全由外部驱动，
  服务只负责状态与候选。
