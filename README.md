# 展馆封道审批与围栏交接 API

换展封过道的审批与交班服务：场务批量申报封道，系统把新申报与已获批封道叠加后逐分钟校验，
任一开放展区在开放时段从入口走不通就整批退回；审批期间可按分钟查询从入口到指定
开放展区的路线（只计入已批准的封道）。获批批次存入 SQLite。

在此之上新增**围栏交接 API**：交班时按当日分钟把"获批封道覆盖"与 SQLite 里的
"最近一次摆撤确认"对照，列出每条过道该摆栏还是该撤栏——只要该分钟还有获批封道
覆盖这条过道，围栏就该留着。场务确认待办时填办理分钟；取单后记录已更新、或按
办理分钟的最新获批安排动作已无需执行时，接口 409 退回并附上当前待办，已有记录
照旧。审批与摆撤确认共用同一写锁/事务串行化，碰撞时按实际生效顺序核对。

## 快速开始

```bash
docker compose up --build
```

打开 <http://localhost:8000/docs> 即可在 Swagger UI 里演示全部接口（含
"围栏交接"分组的 4 个新接口）。

本地开发（不用 Docker）：

```bash
pip install -r requirements.txt
uvicorn app.main:app --reload
```

自测（需另起一个终端先启动服务，且数据库为空）：

```bash
python3 scripts/smoke_test.py        # 封道审批回归，默认打 http://127.0.0.1:8000
python3 scripts/fence_smoke_test.py   # 围栏交接：待办/确认/退回/接续/交错并发
```

两个脚本都假定服务用的是全新空库；`fence_smoke_test.py` 启动时会检查库是否非空，
非空则打印重置指引并以退出码 2 结束（与 `smoke_test.py` 的空库约定一致）。

## 内置展馆布局

```
             C1        C2        C3        C4
ENT(入口) ──────── J1 ──────── J2 ──────── J3 ──────── J4
                    │          │          │          │
                    │ C5       │ C6       │ C7       │ C8
                    │          │          │          │
                    A          B          C          D
                  (瓷器)     (书画)     (青铜)     (特展)

备用通道：C9 = J1 ── J3（封了 C2/C3 时可改道绕行）
```

- 过道全部双向；J4/展区D 为尽头式，唯一通道 C4。
- 展区当天开放时段（当日分钟，含起点、不含终点）：
  A 09:00–12:00，B 10:00–18:00，C 09:00–20:00，D 12:00–17:00。

## 接口一览

| 方法 | 路径 | 说明 |
| --- | --- | --- |
| GET | `/layout` | 内置布局：入口、过道、展区开放时段 |
| POST | `/batches` | 批量申报封道；可达性校验通过则获批入库（201），否则整批退回（409） |
| GET | `/batches` | 已获批批次及封道明细 |
| GET | `/route?zone_id=C&minute=630` | 按分钟查入口到展区的最短路线，只计已批准封道 |
| GET | `/fences/todos?minute=630` | 围栏交接待办：按分钟对照获批封道与最近摆撤确认，列摆栏/撤栏项 |
| POST | `/fences/confirm` | 确认一条待办，填办理分钟与取单版本；失效/冲突返回 409 + 当前待办 |
| GET | `/fences/state` | 9 条过道当前围栏现状（有栏/无栏、版本、最近一次确认） |
| GET | `/fences/events?corridor_id=C9` | 围栏摆撤确认流水（SQLite 落库记录，可按过道过滤） |

### 申报封道（POST /batches）

```json
{
  "note": "换展：封备用通道C9",
  "closures": [
    {"corridor_id": "C9", "start_minute": 600, "end_minute": 660}
  ]
}
```

- 时间一律为当日分钟：`start_minute` 含、`end_minute` 不含（如上例生效于 10:00–10:59）。
- 校验规则：新申报 ∪ 已获批封道叠加后，逐分钟检查每个开放展区能否从入口到达；
  任一分钟走不通则整批退回，响应指出最早走不通的分钟和当时受影响的展区：

```json
{
  "detail": {
    "error": "batch_rejected",
    "earliest_blocked_minute": 620,
    "earliest_blocked_time": "10:20",
    "affected_zones": [{"id": "C", "name": "展区C·青铜展"}]
  }
}
```

### 路线查询（GET /route）

响应含展区当时是否开放、是否可达、生效中的已批准封道、最短路线步骤及
`path_text`（如 `ENT -> J1 -> J2 -> J3 -> C`）。闭馆时段也可查，以 `zone_open` 区分。

## 围栏交接（/fences）

### 判定规则

- 时间仍是当日分钟区间 `[start_minute, end_minute)`（含起点、不含终点）。
- 某分钟 `m` 上，过道 `c` 的"应有状态"：只要存在任一已获批封道区间覆盖 `c`
  且 `start <= m < end`，就应为**有栏**（围栏留着）；否则应为无栏。
  封道首尾相接（如 `[600,660)` 后接 `[660,720)`）时，边界分钟 660 仍被后一段
  覆盖，围栏连续留设，不会在接续点误生撤栏待办。
- 过道"现状"只由 SQLite 表 `fence_events` 中该过道 **id 最大（最近落库）的一次
  确认**决定：`place`（摆栏）=> 有栏，`remove`（撤栏）或从无记录 => 无栏，
  其版本号 `fence_version` 即该确认记录 id（从无确认时为 `0`）。
- 对照结果只有两种待办：有覆盖 + 现状无栏 => `action="place"`；
  无覆盖 + 现状有栏 => `action="remove"`；一致则不出现在列表里。

### 取待办（GET /fences/todos）

```bash
curl 'http://localhost:8000/fences/todos?minute=630'
```

`minute` 可省略，缺省取服务器当前本地分钟（Docker 镜像默认 UTC，演示确定性
场景时建议显式传分钟）。响应示例（C9 有 10:00–11:00 获批封道、尚未摆栏）：

```json
{
  "minute": 630,
  "time": "10:30",
  "todos": [
    {
      "corridor_id": "C9",
      "endpoints": ["J1", "J3"],
      "action": "place",
      "action_text": "摆放围栏",
      "current_state": "none",
      "current_state_text": "无栏",
      "fence_version": 0,
      "minute": 630,
      "time": "10:30",
      "active_closures": [
        {"batch_id": 1, "note": "换展：封备用通道C9",
         "start_minute": 600, "end_minute": 660, "period": "10:00-11:00"}
      ],
      "reason": "10:30 有 1 条获批封道覆盖本过道（10:00-11:00），按规则围栏应留设；但最近一次摆撤确认的现状为无栏，需摆栏。"
    }
  ],
  "summary": {"total": 1, "place": 1, "remove": 0}
}
```

撤栏待办同样带 `fence_version`，并附 `latest_closure`（最近一段获批封道）
帮助场务核对。`GET /fences/state` 返回全部 9 条过道的现状与最近确认；
`GET /fences/events?corridor_id=C9` 返回摆撤确认流水。

### 确认待办（POST /fences/confirm）

场务到场办理后，把待办里的 `fence_version` 作为 `expected_version` 原样回传，
并填写**办理分钟** `handled_minute`：

```json
{
  "corridor_id": "C9",
  "action": "place",
  "handled_minute": 635,
  "expected_version": 0,
  "note": "已在 C9 摆好围栏"
}
```

成功返回 `201`，含新确认记录 id、确认后的 `current_state`/`fence_version`
以及按办理分钟重算的剩余 `todos`，同时向 `fence_events` 追加一条记录。

服务端在与 `POST /batches` 相同的进程内写锁 + `BEGIN IMMEDIATE` 事务内，
按实际提交顺序做两项核对，任一不通过都返回 `409` 且**不写任何记录**，
`detail.todos` 是按 `handled_minute` 重算的当前待办（与
`GET /fences/todos?minute=<handled_minute>` 一致）：

1. **取单后记录已更新**：`expected_version` 不等于该过道当前最近确认 id
   -> `detail.error = "fence_record_updated"`，并回 `current_version`/`current_state`。
   典型场景：两名场务取了同一条待办，一人先确认，另一人持旧版本提交。
2. **动作按办理分钟已无需做**：按 `handled_minute` 读取最新获批封道——
   摆栏要求"当时仍有覆盖且现状无栏"，撤栏要求"当时已无覆盖且现状有栏"；
   不满足 -> `detail.error = "fence_action_not_needed"`，并回
   `covered_at_handled_minute`。典型场景：取撤栏单后、办理前，接续封道
   （或新的获批安排）已覆盖该办理分钟，围栏必须继续留着。

其他过道新批次获批、或本过道其他时段的封道获批，只要本动作在办理分钟仍有效、
版本未变，确认照常 `201`（自测脚本 4b 覆盖）。

### 交错顺序的语义

审批与摆撤确认撞车时，两者都串行经过同一把写锁，先提交者先线性化：

- **审批先落库**：确认事务读到最新封道，若办理分钟已被（接续）覆盖，撤栏被
  409 退回、围栏记录照旧（仍有栏），当前待办中该过道状态一致、不再出现。
- **确认先落库**：撤栏在当时的获批安排下有效 -> 201、现状变无栏；随后接续
  审批获批，按同一分钟对照会重新生成一条 `place` 待办（版本为刚写入的撤栏
  确认 id），场务据新单重新摆栏。

`scripts/fence_smoke_test.py` 用顺序化场景把两种顺序都断言了一遍
（第 5 节审批先、第 5b 节撤栏先），第 6/7 节另用 `Barrier` 让审批与确认
真正并发对撞并按实际分支核对不变量。

## 并发与一致性

- 所有写操作（`POST /batches` 的"校验 + 入库"、`POST /fences/confirm` 的
  "版本核对 + 动作有效性核对 + 写确认"）都在同一把进程内写锁 + SQLite
  `BEGIN IMMEDIATE` 事务内串行完成；只读接口也走同一把锁访问共享连接。
  同时到达的申报/确认被线性化，后执行者必然读到先提交者的封道与围栏记录，
  因此：获批批次任意叠加都不会出现开放展区走不通；审批与摆撤确认碰撞时
  按实际提交（生效）顺序核对，不会出现"确认基于已被推翻的旧状态"。
- 只有获批批次写入 SQLite（表 `batches` / `closures`），退单不落库；
  围栏确认写入表 `fence_events`，两种 409 退回均不写记录。
- 数据库路径由环境变量 `DB_PATH` 指定（Compose 中为 `/data/closures.db`，
  挂载命名卷持久化）；删除数据库文件即可重置。新增的 `fence_events` 表用
  `CREATE TABLE IF NOT EXISTS` 建表，旧库启动时自动补建，无需迁移脚本。

## 自测结果

验证环境：本机无 Docker、系统 Python 3.11.2，在用户站点安装
`requirements.txt` 锁定的 fastapi 0.115.6 / uvicorn[standard] 0.34.0
（连带 pydantic 2.14.4 / starlette 0.41.3 / httpx 0.29.0），以与 Dockerfile
相同的 `uvicorn app.main:app` 命令起服务、`DB_PATH` 指向 `/tmp` 下全新库。

- **封道审批回归 `scripts/smoke_test.py`：31 项断言全部通过（0 失败）**，
  与改动前基线一致；覆盖改道、断路退单（620/展区C、600/展区A）、
  并发送审恰好一个 201 一个 409、落库与全部参数/边界校验。
- **围栏交接 `scripts/fence_smoke_test.py`：112 项断言全部通过（0 失败）**，
  在 3 个全新数据库上连跑 3 轮（外加首次干净库 1 轮）结果一致，进程退出码 0。
  覆盖：
  - 初始 9 条过道全部无栏、版本 0；无封道时待办为空；未知过道/非法 action/
    分钟越界/缺 `expected_version` 均 422。
  - C9 首段 `[600,660)` 的摆栏待办（含 600 含起点、659、660 不含终点、
    599 边界）、确认落库后状态/版本/流水正确；重复摆栏 409
    `fence_action_not_needed`、旧版本确认 409 `fence_record_updated`，
    两次退回均不落库。
  - C9 撤栏待办与确认（660 边界即生撤单、办理分钟 665）、重复撤栏/旧版本
    退回。
  - **封道接续**：C9 第二段 `[660,720)` 获批后，660 边界由第二段覆盖、
    仍生摆栏待办且 `active_closures` 指向新批次，719 仍覆盖、720 结束；
    在接续边界 660 确认摆栏成功。
  - **"其他申报获批但动作仍有效"**：取 C5 凌晨段摆栏单后，又获批无关过道
    C8 夜段、C7 午夜段及 C5 另一段 `[420,540)`（均不覆盖办理分钟 365），
    C5 摆栏确认照常 201。
  - **交错顺序（顺序化两种）**：C2 场景中接续审批先于撤栏确认提交 ->
    撤栏 409 `fence_action_not_needed`，`detail.todos` 与
    `GET /fences/todos?minute=845` 逐字段一致，C2 记录照旧（仍有栏、
    仅 1 条 place）；C6 场景中撤栏确认先提交（201、变无栏），接续段
    `[540,600)` 随后获批 -> 545 重新生出 C6 摆栏待办（版本=撤栏 id），
    再确认摆栏 201，流水为 place→remove→place。
  - **真并发撞车**：C3、C4 各一组 `Barrier(2)` 同时发撤栏确认与接续审批，
    审批恒 201，确认按实际顺序得到 201（撤栏先、随后新生摆栏待办）或
    409（审批先、当前待办与 GET 一致、记录照旧），脚本按实际分支核对全部
    不变量；3 轮连跑中内置两组 race 均落在审批先分支。
  - **落库总账**：脚本 14 个申报批次全部 201、共 14 条封道明细；
    `/fences/events` 流水数与成功确认数（10 条）一致且按 id 升序。
- **并发加严压测（临时脚本，未入库）**：在独立 8001 端口/全新库上跑
  13 轮"撤栏确认 vs 接续审批"真并发（每轮独立时间槽并校验线性化不变量），
  实际出现 4 轮撤栏先（201）、9 轮审批先（409），两种分支的最终状态、
  待办版本与 409 载荷一致性断言全部通过，无异常。
- **重启持久化**：用跑完自测的库文件重启 uvicorn 进程后，`/fences/events`
  仍为 10 条、`/fences/state` 六条有栏过道的状态/版本与重启前一致；
  直接查 SQLite 文件可见 `batches=14 / closures=14 / fence_events=10`。
- **空库保护**：对非空库运行 `fence_smoke_test.py` 时打印重置指引并以
  退出码 2 结束，不会产生误导性断言失败。
- `/docs` 与 `/openapi.json` 正常，4 个新接口均在 `围栏交接` 分组下，
  `FenceConfirmIn` 的必填字段、`action` 枚举、分钟范围在 OpenAPI 中可见；
  `docker-compose.yml` 已用 YAML 解析校验，结构与环境变量/卷配置未改动。

## 余项 / 限制

- 本环境无 Docker 可执行文件（`docker: command not found`），
  `docker compose up --build` 未实际构建/启动过；已验证 compose YAML 合法、
  Dockerfile 仍只 `COPY requirements.txt` + `COPY app ./app` 且启动命令与
  本地实测一致（新功能只用到 FastAPI/Pydantic/标准库，无新增依赖）。
  建议交付后在有 Docker 的机器上跑一次 `docker compose up --build` 并打开
  <http://localhost:8000/docs> 走一遍围栏交接演示。
- 单展馆、单日模型：布局与开放时段内置在 `app/data.py`，时间均为当日分钟，
  次日复用需清库（`docker compose down -v` 或删 `DB_PATH` 文件）；
  未做多日/多展馆维度。
- 围栏现状以确认记录的落库先后（`fence_events.id`）为准——这正是
  "按最近一次确认判断现状"与"按实际生效顺序核对"的线性化依据；
  `handled_minute` 是场务办理的业务时间，用于动作有效性核对，不用于重排
  确认顺序。若未来需要按办理时间补录/改单，需另加修正接口。
- 无认证鉴权、无操作审计（`fence_events.note` 只记备注，不记操作人）；
  获批批次不支持撤销/修改（如需可再加 DELETE 接口，撤销只影响未来对照，
  不影响已入库事实）；围栏确认本身也不支持删除/更正，只能用后续确认覆盖现状。
- `GET /fences/todos` 缺省分钟取服务器本地时钟；容器默认 UTC，跨时区演示
  请显式传 `minute`。
- 路线为"经过过道数最少"的最短路，未考虑过道长度/拥挤度等权重。
- 逐分钟校验（全天 1440 分钟 × BFS）在当前规模下足够快；若展区/过道数量
  大幅增长，可改为按事件点（封道起止、开放起止）离散化校验。
