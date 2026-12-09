# 温箱测温间隔换档 · 漏采诊断 API

温箱运行中更换过测温间隔（“档”），出现漏读时，维修员需要查清**哪一档少采了哪些拍**。
本项目实现了一个零第三方依赖的诊断 HTTP API（Python 3.11 标准库），内置由真实单调时钟
驱动的取样状态机；并附带一个用 Linux `timerfd` 实际定时器驱动取样的 **C11 Linux ELF 样例**
（源码 `elf/elf_sampler.c`，已编译产物 `bin/elf-sampler`）。诊断服务可用 Docker Compose 启动。

任务规定的验收场景在本项目中被精确复现并自动断言：

> 旧档积压第 2、3 拍时换档；新档只到期一拍时恢复 → 查询结果必须是
> **旧档漏采 `[2, 3]`、旧档实采 `[1]`；新档实采第 `1` 拍**。

```text
旧档 #1 (P=800ms)                换档受理 C                新档 #2 (P=900ms)
拍1 截止 t=P        实采 ✓         │                          拍1 截止 C+P
拍2 截止 t=2P       到期未采       │  换档受理：               │
拍3 截止 t=3P       到期未采       │  旧档 2,3 记为漏采 ✗       │ 恢复时仅 1 拍到期
拍4 截止 t=4P       尚未到期        │                          │ 恢复只取 1 次样
                                   │                          │ → 记到最新到期拍 #1 ✓
```

最终 `GET /api/report` 中：

```json
{
  "gears": [
    { "gear": 1, "interval_ms": 800, "status": "closed",
      "sampled": [1], "pending": [], "missed": [2, 3] },
    { "gear": 2, "interval_ms": 900, "status": "active",
      "sampled": [1], "pending": [], "missed": [] }
  ]
}
```

---

## 1. 语义模型（与需求逐条对应）

- **档（gear）**：一次连续的测温间隔设置。第 1 档锚点为会话启动时刻；之后每一次
  `shift` 的**受理时刻**就是新档锚点。每档拍号从 `1` 重新编号。
- **拍（beat）**：第 `n` 拍的截止时刻 = `锚点 + n × 间隔`。因此**每档首拍都在一个间隔
  之后**到期（包括新档）。内部统一使用 `CLOCK_MONOTONIC` 纳秒整数运算，无浮点边界误差。
- **运行中（running）**：专用定时器线程按绝对截止时刻唤醒，每个到期拍取一次样，记为
  `sampled`（实采），并记录模拟温度值与时间戳。
- **暂停（paused）**：停止取样，但拍的时间表继续按真实时间推进，到期未采的拍积累为
  `pending`（待采/积压）。
- **换档（shift）受理瞬间**：旧档封档；凡截止时刻已到且尚未实采的旧档拍，**全部记为
  `missed`，原因 `gear_shift`**。已实采的拍保留；此前已按恢复规则判定漏采的拍保持漏采。
  新档以新间隔开始；暂停/运行状态被保留（场景中换档发生在暂停态）。
- **恢复（resume）时存在积压**：**只取一次样，记到最新到期的那一拍**；其余到期未采的
  积压拍全部记为 `missed`，原因 `resume_backlog`；随后定时器从下一拍继续正常节奏。
  若恢复时没有到期积压，则仅切换回运行态。
- **查询（GET /api/report）是纯快照**：不创建状态、不推进时钟、不触发任何判定；
  反复查询不影响取样。每个档返回三个拍号列表 `sampled`（实采）、`pending`（到期未采的
  待采积压）、`missed`（漏采），另附 `upcoming`/`scheduled`（未来尚未到期的下一拍预览）
  和逐拍明细 `beats`（含截止时间、状态、实采时间、温度、漏采原因）。

> 说明：`pending` 特指“已到截止时刻但尚未取样/判定”的积压拍；未来的计划拍在
> `upcoming`/`scheduled` 中给出，避免把无限未来拍混进三桶之一。

---

## 2. 目录结构

```text
/workspace
├── docker-compose.yml          # 一键启动诊断 API（另有 demo profile 跑 ELF）
├── Dockerfile                  # python:3.11-slim 镜像，内含编译好的 elf-sampler
├── Makefile                    # elf / test / e2e / check / run / demo / drive
├── requirements.txt            # 仅注释：服务只用 Python 标准库，无第三方依赖
├── service/
│   ├── engine.py               # 时钟、档位/拍状态机、换档与恢复判定、定时器线程、快照
│   ├── server.py               # ThreadingHTTPServer 路由、JSON API、CORS、别名
│   ├── dashboard.html          # 维修员可视面板 GET /ui（无外部依赖）
│   └── __main__.py             # python -m service
├── elf/
│   └── elf_sampler.c           # timerfd 驱动的 Linux ELF 样例源码（demo + HTTP drive）
├── bin/
│   └── elf-sampler             # 已编译的 x86-64 Linux ELF（glibc 2.36，仅依赖 libc）
├── scripts/
│   └── e2e_check.py            # 52 项 HTTP 端到端断言（可自启服务或指向 BASE_URL）
└── tests/
    └── test_engine.py          # 12 项引擎规则 + 进程内 HTTP 集成测试
```

---

## 3. 快速开始

### 3.1 Docker Compose（推荐，符合题目要求）

```bash
docker compose up --build            # 前台启动 API；Ctrl-C 停止
# 或后台：
docker compose up -d --build
docker compose logs -f diagnostic-api
```

服务监听容器内 `8080`，宿主机映射 `${DIAG_PORT:-8080}`（可用 `DIAG_PORT=9090` 覆盖）。
健康检查：

```bash
curl -s http://localhost:8080/api/health
# {"ok": true, "service": "chamber-sampling-diagnostic", "state": "running", ...}
```

用仓库自带的端到端校验指向 Compose 服务（脚本只依赖标准库）：

```bash
BASE_URL=http://localhost:8080 python3 scripts/e2e_check.py
# E2E RESULT: PASS  (all 52 checks passed)
```

在 Compose 中运行 ELF 样例（`demo` profile，不影响默认 `docker compose up`）：

```bash
# 容器内运行 timerfd 独立规范场景，断言 旧漏[2,3] / 新采[1]
docker compose --profile demo run --rm elf-scenario

# 让 ELF 以 timerfd 节奏作为 HTTP 客户端驱动 API 并自检
docker compose --profile demo up elf-drive
```

镜像内也可直接执行：`docker compose exec diagnostic-api elf-sampler --demo`。

### 3.2 本地直接运行（无需 Docker、无需 pip）

```bash
python3 -m service                 # 默认 0.0.0.0:8080，启动即带 1000ms 默认会话
DIAG_API_PORT=18080 python3 -m service
```

打开 `http://localhost:8080/ui` 可看到自动刷新的按档诊断面板。

### 3.3 一键本地校验

```bash
make check        # 编译 ELF + 12 项单元/集成测试 + 52 项 HTTP 端到端断言
make test         # 仅 Python 测试
make e2e          # 仅端到端（会自行拉起临时端口的服务）
make elf          # 用 gcc 从 elf/elf_sampler.c 重建 bin/elf-sampler
make demo         # 运行 ELF 独立规范场景
make drive         # 运行 ELF HTTP 驱动（默认 http://127.0.0.1:8080，可用 BASE_URL=... 覆盖）
```

---

## 4. HTTP 诊断 API 参考

所有请求/响应均为 `application/json; charset=utf-8`。服务对控制类动作同时接受
`POST`（JSON body）与 `GET`（查询参数），并提供多组路径别名，便于不同客户端对接。

### 4.1 主契约

| 方法 | 路径 | 说明 |
|---|---|---|
| GET | `/api/health` | 存活/状态摘要（`/healthz` 别名） |
| GET | `/api/report` | **完整诊断报告**：按档列出实采/待采/漏采拍号、逐拍明细、事件日志；`?compact=1` 返回紧凑 JSON |
| GET | `/api/events` | 控制与判定事件审计流 |
| GET | `/api/samples` | 全部取样记录（含温度值、时间戳） |
| POST | `/api/sampling/start` | 重置并启动新会话，body `{"interval_ms": 1000}`，返回 201 与报告 |
| POST | `/api/pause` | 暂停取样（幂等），返回报告 |
| POST | `/api/resume` | 恢复；执行积压规则（一次样记最新到期拍，其余漏采），返回报告 |
| POST | `/api/shift` | 换档，body `{"interval_ms": 2000}`；受理时刻封旧档、开新档，返回报告 |
| POST | `/api/reset` | 清空会话回到 idle |
| GET | `/ui` | 维修员可视化面板 |
| GET | `/api` 或 `/` | 接口索引与规范场景说明 |

常用别名（全部可用）：

- 报告：`/api/state`、`/api/status`、`/api/query`、`/api/diagnosis`、
  `/api/sampling/report`、`/report`、`/state`、`/query`，以及 `/api/v1/...` 前缀。
- 启动：`/api/start`、`/api/session/start`、`/api/sessions`、`/start`。
- 暂停：`/api/pause`、`/api/sampling/pause`、`/pause`。
- 恢复：`/api/resume`、`/api/sampling/resume`、`/resume`。
- 换档：`/api/shift`、`/api/gear/shift`、`/api/gear`、`/api/set-interval`、
  `/api/interval`、`/api/update-interval`、`/shift`。
- 重置：`/api/reset`、`/api/session/reset`、`/api/sampling/reset`、`/reset`。

### 4.2 间隔参数格式

`interval_ms` 接受正数（数字，单位毫秒），也接受时长字符串：`"250ms"`、`"1.5s"`、
`"2m"`、`"1h"`。同样识别 `intervalMs`、`interval`、`period_ms`、`interval_s`
（秒）、`seconds` 等键名，以及查询参数。非法/非正间隔返回 `400`；无会话时
`pause/resume/shift` 返回 `409`；未知路由返回 `404`。

### 4.3 报告结构（节选）

```json
{
  "ok": true,
  "service": "chamber-sampling-diagnostic",
  "version": "1.0.0",
  "session": { "id": 3, "active": true, "state": "running",
               "started_at": "2026-12-09T15:34:05.159+00:00",
               "elapsed_ms": 2658.552, "sample_count": 2 },
  "current_gear": 2,
  "gears": [
    {
      "gear": 1, "interval_ms": 800.0, "anchor_ms": 0.0, "closed_ms": 2400.1,
      "status": "closed",
      "sampled": [1], "pending": [], "missed": [2, 3],
      "sampled_beats": [1], "pending_beats": [], "missed_beats": [2, 3],
      "upcoming": null, "scheduled": [],
      "counts": { "sampled": 1, "pending": 0, "missed": 2 },
      "beats": [
        { "beat": 1, "deadline_ms": 800.0, "state": "sampled",
          "sampled_at_ms": 800.1, "value_c": 25.58, "reason": null },
        { "beat": 2, "deadline_ms": 1600.0, "state": "missed",
          "resolved_at_ms": 2400.1, "reason": "gear_shift" },
        { "beat": 3, "deadline_ms": 2400.0, "state": "missed",
          "resolved_at_ms": 2400.1, "reason": "gear_shift" }
      ]
    },
    {
      "gear": 2, "interval_ms": 900.0, "anchor_ms": 2400.1, "closed_ms": null,
      "status": "active",
      "sampled": [1], "pending": [], "missed": [],
      "upcoming": { "beat": 2, "deadline_ms": 4200.1, "due_in_ms": 620.0, "state": "scheduled" },
      "beats": [
        { "beat": 1, "deadline_ms": 3300.1, "state": "sampled",
          "sampled_at_ms": 3300.4, "value_c": 25.7, "reason": "resume_backlog_sample" }
      ]
    }
  ],
  "events": [
    { "type": "session_start", "t_ms": 0.04, "gear": 1, "interval_ms": 800.0 },
    { "type": "pause", "t_ms": 802.0, "gear": 1 },
    { "type": "shift", "t_ms": 2400.2, "from_gear": 1, "to_gear": 2,
      "interval_ms": 900.0, "old_due_count": 3, "old_newly_missed": [2, 3],
      "sampling_state_at_acceptance": "paused" },
    { "type": "resume", "t_ms": 3300.4, "gear": 2,
      "backlog_size": 1, "sampled_beat": 1, "missed_beats": [] }
  ]
}
```

---

## 5. 用 curl 复现规范场景

建议用“轮询报告条件”的方式同步真实定时器（固定 sleep 在负载高时可能跨过拍边界）。
下面给出手工步骤（间隔取大一些以留足裕量；`python3 scripts/e2e_check.py` 已把整套
同步、断言和附加规则自动化）：

```bash
B=http://localhost:8080

# 1) 以旧档 800ms 启动
curl -s -X POST "$B/api/sampling/start" -H 'Content-Type: application/json' \
     -d '{"interval_ms": 800}' >/dev/null

# 2) 等旧档第 1 拍实采（轮询）
until curl -s "$B/api/report" | python3 -c 'import sys,json; g=json.load(sys.stdin)["gears"][0]; exit(0 if 1 in g["sampled"] else 1)'; do sleep 0.02; done

# 3) 暂停
curl -s -X POST "$B/api/pause" >/dev/null

# 4) 等旧档积压恰好为 [2,3]（第 3 拍到期、第 4 拍未到期的窗口）
until curl -s "$B/api/report" | python3 -c 'import sys,json; g=json.load(sys.stdin)["gears"][0]; exit(0 if g["pending"]==[2,3] else 1)'; do sleep 0.02; done

# 5) 换档到新档 900ms（受理瞬间旧档 2,3 判定漏采）
curl -s -X POST "$B/api/shift" -H 'Content-Type: application/json' \
     -d '{"interval_ms": 900}' >/dev/null

# 6) 等新档恰好只有第 1 拍到期（pending == [1]）
until curl -s "$B/api/report" | python3 -c 'import sys,json; g=json.load(sys.stdin)["gears"][1]; exit(0 if g["pending"]==[1] else 1)'; do sleep 0.02; done

# 7) 恢复：积压 1 拍 -> 只取一次样记到最新到期拍 #1
curl -s -X POST "$B/api/resume" >/dev/null

# 8) 查询诊断结果（反复查询不影响取样）
curl -s "$B/api/report" | python3 -m json.tool
```

断言要点（`scripts/e2e_check.py` 全部自动检查，共 52 项）：

- 旧档 `missed == [2,3]`、`sampled == [1]`、封档后 `pending == []`；
- 新档 `sampled == [1]`、`missed == []`、`pending == []`；
- 恢复多拍积压时（另一个场景）：例如旧档暂停后积压 `[2,3]` 直接恢复，则只采第 3 拍、
  第 2 拍记 `resume_backlog` 漏采，即 `sampled == [1,3]`、`missed == [2]`，随后定时器
  继续正常采第 4 拍；
- 运行中健康换档不产生漏采，且新档首拍不会早于一个新间隔；
- 连续 12 次查询的桶状态完全一致（查询无副作用）；
- 别名路由、时长字符串、400/404/409、compact JSON、`/ui` 面板均正常。

---

## 6. Linux ELF 定时器样例

`elf/elf_sampler.c` 是一个自包含 C11 程序，使用 **Linux `timerfd_create(CLOCK_MONOTONIC,
TFD_CLOEXEC)` + `timerfd_settime` + `poll/read`** 驱动真实取样定时器（非忙等、非模拟时钟）：

- 默认 `--demo`：创建周期等于旧档间隔的取样 `timerfd`，每次到期调用一次
  `engine_tick()` 采下一拍（打印 `[timerfd] sample gear#.. beat#.. ...`）；另一个 20ms
  编排 `timerfd` 轮询引擎状态，**在观察到目标拍状态时**才执行暂停/换档/恢复（条件同步，
  对 CPU 节流/调度抖动稳健），最后打印人类可读报告、一行 `REPORT_JSON` 并自检
  `旧漏[2,3] / 旧采[1] / 新采[1]`，全部通过时退出码 `0`（失败为 `1`）。
- `--drive http://host:port`：用原生 POSIX socket 实现最小 HTTP/1.1 客户端，以
  `timerfd` 节拍轮询 `/api/report?compact=1` 的档位条件，驱动真实 API 走完同一规范场景，
  并在进程内解析紧凑 JSON 做 6 项断言，输出 `DRIVE RESULT: PASS`。

构建与运行：

```bash
make elf                       # gcc -std=c11 -O2 -Wall -Wextra ...
file bin/elf-sampler           # ELF 64-bit LSB pie executable, x86-64, ...
./bin/elf-sampler              # 独立规范场景（约 3 秒，RESULT: PASS，退出 0）
./bin/elf-sampler --drive http://127.0.0.1:8080
```

实测在本环境（cgroup 限 2 CPU、宿主负载较高）连续 15 次 `--demo` 全部 `RESULT: PASS`；
`--drive` 对运行中的服务多次通过；`make check` 连续通过。

Docker 镜像 `Dockerfile` 基于 `python:3.11-slim-bookworm`，`COPY` 入已编译的
`bin/elf-sampler`（与镜像同为 Debian 12 / glibc 2.36，二进制仅依赖 libc），并把 C 源码
放到 `/opt/elf-sample/elf_sampler.c`。若希望在镜像内从源码编译 ELF，可改用如下多阶段
构建片段（`docker-compose.yml` 的 `elf-*` profile 服务直接复用同一镜像内的 ELF）：

```dockerfile
FROM gcc:13-bookworm AS elf-builder
WORKDIR /build
COPY elf/elf_sampler.c .
RUN gcc -std=c11 -O2 -Wall -Wextra -D_GNU_SOURCE -o elf-sampler elf_sampler.c
FROM python:3.11-slim-bookworm
COPY service /app/service
COPY --from=elf-builder /build/elf-sampler /usr/local/bin/elf-sampler
WORKDIR /app
CMD ["python", "-m", "service"]
```

---

## 7. 配置与运维

| 变量 | 默认 | 作用 |
|---|---|---|
| `DIAG_API_HOST` | `0.0.0.0` | 监听地址（本地测试可设 `127.0.0.1`） |
| `DIAG_API_PORT` | `8080` | 监听端口 |
| `DIAG_DEFAULT_INTERVAL_MS` | `1000` | 进程启动时自动建立的默认会话间隔；`POST /api/sampling/start` 可随时重置 |
| `DIAG_PORT`（Compose） | `8080` | 宿主机映射端口 |

实现要点：

- 服务为 `ThreadingHTTPServer` + 守护定时器线程；引擎用一把可重入锁 +
  `Condition` 保护，所有状态迁移在锁内完成；HTTP 快照在锁内构建为纯 dict/list。
- 定时器等待超时由“下一拍绝对截止时刻 − 当前单调时刻”重算，漂移不累积；
  控制操作 `notify_all` 立即唤醒重算。
- 时间全部为 `time.monotonic_ns()` 整数纳秒；API 以毫秒浮点输出（保留 3 位小数）。
- 无任何第三方 Python 依赖；镜像小、启动快；带 Docker `HEALTHCHECK`。

## 8. 验证一览

| 命令 | 覆盖 |
|---|---|
| `python3 -m unittest discover -s tests -v` | 时长解析、规范场景引擎规则、恢复积压规则、查询只读、409/400/404、进程内 HTTP 规范流程（12 项） |
| `python3 scripts/e2e_check.py` | 自启服务或 `BASE_URL` 指向 Compose；52 项断言覆盖规范场景、重复查询无副作用、恢复积压、运行中换档时序、别名/校验/面板/compact（52 项） |
| `./bin/elf-sampler` | 真实 timerfd 驱动的独立 ELF 规范场景，4 条 ASSERT + `RESULT: PASS`，退出 0 |
| `./bin/elf-sampler --drive $BASE_URL` | ELF 经 HTTP 驱动 API 并自检 6 条结果 |
| `make check` | 上述 ELF 构建 + 单元测试 + e2e 一条龙 |
| `docker compose up --build` | 启动诊断服务（含健康检查）；`--profile demo` 运行 ELF 样例 |
