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
- **两个 CI 测试目录的领取 / 归还 API**：执行器用 `request_id` +
  `/ci/tasks` 配对的 `test_id`/`candidate_sha` 领取，返回 `claim_id` 与一个
  HEAD 恰好检出该 SHA 的独立 `git worktree` 路径；请求号只分配一次，准备 /
  清理中也占两席之一，准备不阻塞入队与 CI 回报，检出后候选失效则不交付并在
  清理后才腾名额，已交付目录保留到凭领取号归还，清理失败可重试且旧领取号伤不到
  复用目录的新领取（详见下文「CI 工作区领取 / 归还」）。
- 队列状态持久化到 JSON，重启后自动恢复；停机期间 main 若被外部推进，
  重启时同样会检测并重建。

服务**单容器、单 uvicorn worker 进程**；另有一个守护线程轮询外部 main 移动
（与所有 API 共用同一把锁，API 调用本身也会惰性同步）。

---

## 目录

```
app/
  config.py      # 环境变量配置（含 MQ_WORKSPACE_DIR / SLOTS）
  models.py      # pydantic 状态/API 模型与状态枚举（含领取/归还模型）
  gitrepo.py     # git plumbing：merge-tree/commit-tree/update-ref CAS/worktree
  queue.py       # 队列状态机、持久化、作废/重建/采用 + 送测配对校验
  workspaces.py  # 两个固定工作区槽位、请求号幂等、领取号代数与准备/清理状态机
  main.py        # FastAPI 路由、错误码、watcher lifespan
scripts/
  create_sample_repo.sh   # 生成样例仓库（干净特性/冲突对/外部推进分支）
  demo_ci.py               # 纯标准库：对真实运行服务模拟 CI 回报的完整演示
  demo_workspaces.py       # 纯标准库：领取→核对 HEAD→幂等重放→归还完整演示
  run_selftest.sh          # 一键自测（缺依赖时自建 .venv）
requests/
  merge-queue.http         # API 请求 + CI 回报 + 领取/归还样例
tests/
  selftest.py              # 18 个关键流程 / 203 个断言（TestClient + 真实 git）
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
`./sample-repo` 挂载为 `/data/repo`，队列状态放在命名卷 `mq-state`，
两个测试工作区放在命名卷 `mq-workspaces`（`MQ_WORKSPACE_DIR=/data/workspaces`）。
容器内开启了 `MQ_SYNC_WORKTREE=1`：因为 `/data/repo` 是一次性样例检出，
每次落 main 后会 `git reset --hard` 同步工作区，方便直接 `git log` 查看。
**默认（非 Docker）该选项关闭**，以免在真实仓库上清掉未提交的跟踪文件改动。
领取流程本身从不 reset/checkout 原工作区，只 `git worktree add` 独立目录。

模拟 CI 回报（另开终端，纯标准库脚本）：

```bash
python3 scripts/demo_ci.py
```

领取 / 归还工作区的端到端演示（同样纯标准库）：

```bash
python3 scripts/demo_workspaces.py
# 容器部署时，返回的是容器内路径 /data/workspaces/slot-1，脚本会自动改用
# GET /claims/{id}/head 核对；也可按上面的 docker compose exec 命令直接核对。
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
MQ_WORKSPACE_DIR=./.mq-data/workspaces \
MQ_SYNC_WORKTREE=1 \
.venv/bin/uvicorn app.main:app --port 8000 --workers 1

# 另一个终端
python3 scripts/demo_ci.py --base-url http://127.0.0.1:8000
python3 scripts/demo_workspaces.py --base-url http://127.0.0.1:8000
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
| `POST` | `/ci/claim`（同义 `/claim`、`/claims`、`/workspaces`、`/ci/tasks/{test_id}/claim`） | 执行器领取工作区：body `{"request_id","test_id","candidate_sha"}` |
| `POST` | `/claims/{claim_id}/return`（同义 `/return`、`/ci/return`、`DELETE /claims/{claim_id}`） | 凭领取号归还并清理工作区，清理失败可重试 |
| `GET` | `/workspaces`（同义 `/claims`、`/slots`） | 两个固定槽位 + 本次运行全部领取记录与占用计数 |
| `GET` | `/claims/{claim_id}` | 单条领取状态 |
| `GET` | `/claims/{claim_id}/head` | 在目录内实跑 `git rev-parse HEAD` 并与候选 SHA 比对 |
| `GET` | `/entries/{id}` | 单条目（含全部候选尝试与作废原因） |
| `GET` | `/health` | 仓库 / main 是否就绪（含工作区占用） |

领取请求体里的编号字段兼容常见写法：`request_id`（亦接受 `req_id` /
`request_no` / `requestId`）、`test_id`（`testId`）、`candidate_sha`
（`sha` / `candidateSha`）。成功返回（HTTP 200；显式 `"wait": false` 时
准备中先回 202）包含 `claim_id`（领取号 `C0001`…）、`path`（亦以
`workspace_path` / `workdir` / `directory` 等键给出同一绝对路径）、
`head_sha`、`detached`、`slot`、`generation`、`status:"delivered"`。

错误码（HTTP 状态 + `detail.code`）：

- `404 unknown_test_id` / `404 unknown_claim`（旧运行的领取号不持久化）
- `409 sha_mismatch`：编号存在但候选 SHA 不配对（领取与回报同一套校验）
- `409 stale_candidate`：候选已作废 / 已不是队内现行候选
- `409 request_id_conflict`：同一请求号提交了不同的送测对
- `409 workspaces_full`：两个槽位都在 准备 / 已交付 / 清理失败 / 清理中
- `500 checkout_failed`：`git worktree add` 或 HEAD 核对失败
- `500 cleanup_failed`：归还清理失败，名额仍占用，可用原领取号重试
- `503 claim_preparation_timeout`：等待自身准备超时（领取仍在后台，可轮询）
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

## CI 工作区领取 / 归还（整机只留两个目录）

执行器从 `GET /ci/tasks` 取到配对的 `(test_id, candidate_sha)` 后，用自己的
**请求号 `request_id`** 调 `POST /ci/claim`。服务在
`MQ_WORKSPACE_DIR`（Compose 内为 `/data/workspaces`）下维护**两个固定槽位**
`slot-1`、`slot-2`，每个都是用 `git worktree add --detach` 建出的**独立链接
工作树**，HEAD 精确检出到候选 SHA（响应里的 `head_sha` 与
`GET /claims/{id}/head` 可核对）。

名额 / 状态机：

```text
                 领取（新 request_id，校验配对）
  （无槽） 409 workspaces_full  ← 两个槽在 preparing/delivered/cleaning/cleanup_failed
                 │ 占用一个槽
                 ▼
            preparing（后台 git worktree add + HEAD 核对；仍占名额）
                 │
        检出失败 / 检出后复核候选已非现行
                 ▼
            cleaning（清理目录与 worktree 登记，仍占名额）
                 │ 清理成功 → failed（不交付，槽位释放）；清理失败 → cleanup_failed（仍占名额，可凭领取号重试清理）
                 │ 检出成功且候选仍现行
                 ▼
            delivered（已交付，占名额；候选之后作废也不删目录）
                 │ POST /claims/{claim_id}/return
                 ▼
            cleaning → returned（删目录、worktree remove --force + prune，槽位释放）
```

关键保证（均有自测覆盖）：

- **一个请求号只分配一次**：相同 `request_id` 重放返回同一个 `claim_id` 与
  同一路径（准备中则一起等结果）；同号但送测对不同 → `409 request_id_conflict`。
  被拒的配对 / 满员请求不占用请求号，名额空出后可用原号重试。
- **准备、清理都占两个名额之一**：`GET /workspaces` 的 `occupied/free` 与每个
  槽位状态实时可见；只有清理成功才 `free`。
- **准备不阻塞队列 API**：检出在独立守护线程执行，git I/O 与可注入的准备延迟 /
  栅栏期间不持有队列锁或槽位锁；实测 2s 准备窗口内并发 `POST /enqueue`
  ~0.03s 返回，`/ci/report`、`/health` 同样不等待。
- **检出结束复核**：add + `rev-parse HEAD` 核对后，再用队列锁做一次
  「是否仍是该条目现行且未作废候选」的检查（含惰性外部 main 同步）。
  不满足就**不交付**，转入清理，清理完成才腾名额；同 `request_id` 之后重放的是
  同一个 `stale_candidate` / `checkout_failed` 结果，不会二次分配。
- **已交付目录归执行器**：即使外部推进 main 使候选作废，服务也绝不删 / 不改该
  目录，HEAD 保持为当初的候选 SHA；执行器仍可凭 `claim_id` 正常归还。
- **清理失败可重试 + 旧领取号安全**：清理报错返回 `500 cleanup_failed`，槽位
  保持占用，用同一 `claim_id` 再调归还会重试。槽位是固定目录、会被新领取复用，
  因此每个槽位带单调 `generation`；旧领取号的重复归还是幂等 no-op，真正执行
  删除前还会校验「槽位当前仍属于该 claim+generation」，双重保证旧号删不到后来
  分配的工作区。
- **只管本次运行的领取**：领取记录 / 序号只在内存，不写队列 JSON；进程启动
  （lifespan）会清掉两个固定槽位的上次残留并 `worktree prune`。重启后旧
  `claim_id` → `404 unknown_claim`。队列本身的持久化与 CI 回报规则完全没改，
  原仓库工作区 / HEAD / 索引也不被领取流程触碰（只用 linked worktree）。

容器内核对 HEAD（Compose 已挂载 `mq-workspaces:/data/workspaces`）：

```bash
docker compose exec merge-queue git -C /data/workspaces/slot-1 rev-parse HEAD
# 应等于 GET /ci/tasks 里的 candidate_sha；也可：
curl -sS http://127.0.0.1:8000/claims/C0001/head
```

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
  空目录自动播种样例仓库、safe.directory 处理绑定挂载 UID 差异、
  `mq-workspaces` 两目录命名卷）。
- **两个 CI 工作区槽位的领取 / 归还 API**：`request_id` 幂等、`claim_id` +
  linked `git worktree` 绝对路径、HEAD 精确检出候选 SHA；准备 / 清理占名额、
  准备不阻塞队列 API、检出后现行性复核、清理失败可重试、领取号代数防旧号误删、
  领取仅本次运行（详见上节）。
- 样例仓库生成脚本、`.http` 请求集、纯标准库可运行的 CI 模拟脚本与
  `demo_workspaces.py` 领取演示。

## 验过什么

在本环境实际执行（系统 Python 无 pip/fastapi/ensurepip，故用
`python3 -m venv --without-pip /tmp/mqvenv` + `get-pip.py` 后安装
`requirements-dev.txt`；Docker CLI / daemon 在本环境不存在，
**容器路径未能实际启动**）：

1. `tests/selftest.py`：**18 个场景、203 个断言全部通过**（自定义 runner 与
   `pytest tests/selftest.py` 均为 18 passed）。原有 11 个队列场景 / 110 断言
   全绿、无回归；新增 T12–T18 覆盖：
   - **T12（HTTP）** 领取返回 C0001 + `slot-1` 路径，真实
     `git -C <path> rev-parse HEAD` 等于候选 SHA、HEAD 为 detached、
     `/claims/{id}/head` 核对 `matches:true`；同 `request_id` 重放同号同路径、
     同号不同对 → `request_id_conflict`；第二领取占 slot-2、第三 →
     `workspaces_full`；`unknown_test_id` / `sha_mismatch` 不占槽；
     归还删目录、重复归还幂等；新领取复用 slot-1（C0003），**旧 C0001 归还
     动不到 C0003**；`DELETE /workspaces/{id}` 同义。
   - **T13** 用栅栏让首个检出停在 preparing：槽位已占 1、第二槽照常交付、
     第三领取 `workspaces_full`；让 C0002 清理停在 cleaning：两槽仍占满、
     新领取被拒，放行清理后才释放名额。
   - **T14** 检出完成后、现行性复核前用栅栏卡住，从仓库外部推进 main 并
     `sync()`：放行后领取以 `stale_candidate` 拒绝、记录 `failed` 且
     `delivered=false`、目录已清、**清理完成后 occupied 才归 0**；同
     `request_id` 重放同一 stale 结果；新编号候选可凭新请求号正常领取。
   - **T15** monkeypatch `worktree add` 真的抛错 → `500 checkout_failed`、
     failed+已清理、名额释放；注入首次清理抛错 → `500 cleanup_failed`、
     目录仍在、槽位 `cleanup_failed` 仍占名额；同 `claim_id` 重试成功并释放；
     新领取 C0003 以 generation 3 复用 slot-1，旧 C0002 的归还与内部清理例程
     都被幂等 / 代数守卫拦下，C0003 工作区与 HEAD 完好。
   - **T16** 准备栅栏期间实测 `queue.enqueue(B)` < 2s 完成并建好 E2 候选、
     `submit_report` 提前报绿 < 2s 完成、HTTP `/health` < 2s 响应；放行后
     领取正常 delivered。
   - **T17** 领取后原仓库 `main` 不变、`status --porcelain` 干净、仍在 main
     分支；新建 `WorkspaceManager` 并 `reset_for_run()`（模拟重启）清掉残留
     slot 目录、领取表为空、旧 `claim_id` → `UnknownClaimError`。
   - **T18** 交付后外部推进 main 使旧 T1 回报变 `stale_candidate`，但领取记录
     仍 delivered、目录与 HEAD 原样保留、HEAD 核对仍 matches；凭领取号归还
     后才删除。
2. 用真实 `uvicorn`（非 TestClient）多次起服务（端口 8123–8126，全部指向
   `/tmp` 下一次性仓库 / 状态 / 工作区），额外实测：
   - 手工 curl 跑通 领取→HEAD 核对→幂等重放→归还→slot-1 复用→旧号安全→
     `unknown_claim 404` 全链路；`scripts/demo_workspaces.py`
     输出 `WORKSPACE DEMO COMPLETED`。
   - **真实 HTTP 并发不阻塞**：`MQ_WORKSPACE_PREP_DELAY=2` 时领取耗时
     2.025s，期间并发 `POST /enqueue` 仅 **0.027s** 返回 201，
     `GET /workspaces` 显示 `occupied 1 / preparing`。
   - **真实文件系统清理失败 + 重试**：把工作区 `chmod -R a-w`（以非 root
     uid 1000 运行）后归还 → `500 cleanup_failed`、目录仍在、槽位
     cleanup_failed/occupied；未修权限再试仍 500；`chmod -R u+w` 后用**同一
     claim_id** 重试 → 200 returned、目录删除、名额归 0。
   - **真实进程重启**：留一个 delivered 目录后 kill 旧进程、用相同
     `MQ_STATE_PATH` / `MQ_WORKSPACE_DIR` 起新进程 → 启动即清掉残留 slot、
     claims=0、旧 `C0003` 归还 `404 unknown_claim`，而队列状态与 T1 配对仍在。
   - `?wait=false` 立即 202 + `preparing`，轮询 `/claims/{id}` 最终
     `delivered`，HEAD matches。
   - 嵌套路由 `/ci/tasks/{test_id}/claim`、别名字段 `req_no/testId/sha`、
     OpenAPI schema（31 个 claim/return/workspace 相关路径）均实测可用。
3. 原有真实服务演示仍然成立：跑通过 `scripts/demo_ci.py` happy + rebuild
   两套演示；用 `git log --graph` 核对了真实合并拓扑；实测过后台 watcher
   外部移动 main 自动换编号。
4. `bash -n` 校验全部 shell 脚本、`py_compile` 校验全部 Python、
   YAML 解析校验 `docker-compose.yml`（services + `mq-state`/`mq-workspaces`
   两个卷）；`scripts/run_selftest.sh` 通过 `.venv` 软链到已装好依赖的
   `/tmp/mqvenv` 实跑为 `ALL SELF-TESTS PASSED (203 ... 18 scenarios)`。

## 还缺什么 / 已知限制

- **Docker 镜像构建与 `docker compose up` 未在本环境实跑**（没有 docker
  CLI/daemon、`/var/run/docker.sock` 不存在）；已做 Dockerfile / compose
  YAML / `bash -n entrypoint.sh` 静态校验，并用等价的真实 uvicorn + git
  命令在本机验证了容器内会执行的同一流程（含 `git -C <worktree> rev-parse
  HEAD` 与 `safe.directory '*'` 配置项，git 2.39 接受该写法）。首次在有
  Docker 的机器上仍建议 `docker compose up --build` 后按 `.http` 第 11–16 节
  与 `docker compose exec merge-queue git -C /data/workspaces/slot-1
  rev-parse HEAD` 复核一次。
- 领取记录按需求**不持久化**：服务重启后旧 `claim_id` 一律 404，且启动会删除
  两个固定槽位的上次残留目录（设计如此，因为「只管理本次运行的领取」）。
  若执行器跨服务重启持有领取号，需要重新用新请求号领取。
- 工作区槽位数默认 2（`MQ_WORKSPACE_SLOTS` 可调），但目录固定名为
  `slot-1..N` 并在归还后被后续领取复用；隔离旧号靠内存领取表 + 槽位代数，
  不是一次性目录名。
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
