# 石材切片开放孔隙率外推

蒙川石材工程实验站样片组的纯后端工作流。冷冻前按干密度、回波、吸液速率和细纹宽度推测孔隙率。缓砂片偏线性，开裂片在高吸液区出现非线性，单一模型在两端误差大。向饱水复验岗交接孔隙率估计、两基模型分歧和需要重做吸液试验的样片。

## 目录结构

```text
├── backend/                   构建 FastAPI 服务和后台计算进程
│   ├── migrations/            PostgreSQL 建表脚本，定义用户、数据集、计算任务和审核记录
│   ├── scripts/               装载演示账号和样本数据
│   │   └── seed_demo.py       创建演示用户并导入本项目的样本批次
│   ├── src/                   API 和后台任务共用的 Python 源码
│   │   ├── app.py             FastAPI 应用入口，挂载路由和中间件
│   │   ├── worker.py          后台进程入口，领取并执行队列中的计算任务
│   │   ├── domain/            石材切片开放孔隙率外推的输入约束、算法和样本生成逻辑
│   │   │   ├── contract.py    定义观测字段、取值范围和计算参数
│   │   │   ├── algorithm.py   实现折外堆叠回归（支持只替换近邻参照片的候选库评分）
│   │   │   ├── decision.py    3.5 MAE 门槛与交班结论
│   │   │   ├── neighbor.py    近邻库门槛、两条漏报统计与 Pareto 淘汰选择
│   │   │   ├── rack.py        去重槽位台账与确认顺序/幂等销单的纯内存桌面
│   │   │   ├── catalog.py     确定性演示近邻库目录
│   │   │   ├── library_switch.py  上述选择与桌面能力的统一门面
│   │   │   └── fixture.py     生成演示用的合成观测数据
│   │   ├── tests/             规则单测（pytest；DB 集成测试按需启用）
│   │   ├── models/            读写 PostgreSQL 中的用户、数据集、任务和审计记录
│   │   ├── routes/            提供登录、数据集导入、任务查询和结果审核接口
│   │   ├── schemas/           校验数据集和计算任务的请求字段
│   │   └── services/          处理数据导入、执行计算，并导出审核通过的结果
│   ├── Dockerfile             构建 API 和后台进程共用的镜像
│   └── requirements.txt       后端 Python 依赖
├── gateway/                   Nginx 入口配置，将 HTTP 请求转发至后端 API
└── docker-compose.yml         配置网关、API、后台进程、PostgreSQL 和 Redis
```

## 本机启动

```bash
cp .env.example .env
docker compose up -d --build --wait
curl --fail http://127.0.0.1:18262/healthz
curl --fail http://127.0.0.1:18262/api/workflow
```

直接访问 API 使用端口 19262，通过网关使用 18262，PostgreSQL 映射至 17762。所有对外端口绑定到回环地址。`/openapi.json` 提供请求与响应结构。Redis、PostgreSQL、API、后台作业和 Nginx 网关各自带健康检查。

首次启动会按 `SEED_DEMO=true` 准备 `limestone-coupon-a23.csv` 的合成观测及三种角色。可在容器里执行 `docker compose exec -T backend python -m scripts.seed_demo` 重跑装载。密码 `Local-stone-2026!` 仅供本地演示。非演示部署应设置独立的 `JWT_SECRET` 和 `POSTGRES_PASSWORD`，禁用 `SEED_DEMO`，并按部署环境配置 TLS。手工清理使用 `docker compose down`。只有明确要清除本地数据时才加 `-v`。

| 用户 | 角色权限 |
|---|---|
| analyst | 导入观测、提交计算、浏览并下载已发布产物 |
| reviewer | 审核门槛、记录最终结论、读取审计、下载已发布产物 |
| reader | 查看观测、运行摘要和已发布产物 |

## 按班次交接

1. 分析员在 08:30 从 `POST /api/auth/login` 获得令牌。
2. 值班员通过 `GET /api/stone-coupon-probes` 定位 `limestone-coupon-a23.csv`。自有批次通过 `POST /api/stone-coupon-probes` 以名称和 JSON 行导入。CSV 文件通过 `POST /api/stone-coupon-probes/csv?name=<文件名>` 上传，请求类型为 `text/csv`。
3. 通过 `POST /api/runs` 提交 `dataset_id` 及可选 `parameters`。重复请求复用 `Idempotency-Key`。
4. 运行从 `queued` 进入 `running`，最终保存 `succeeded` 或 `failed`。使用 `GET /api/runs/{id}` 获取结果。通过 `GET /api/runs/{id}/triage` 分页取得待复核项。
5. 审核员检查 折外堆叠回归 指标 `holdout_mae`。门槛为 ≤ 3.5，低质量输出只能拒绝。
6. 审核员向 `PUT /api/runs/{id}/review` 写入 `approve` 或 `reject` 及说明。
7. 下游从 `GET /api/runs/{id}/release` 取带输入 SHA-256 的发布清单，并从同前缀的 `release.csv` 获取观测级或特征级交付。

登录请求样例

```bash
curl --fail http://127.0.0.1:18262/api/auth/login \
  -H 'Content-Type: application/json' \
  -d '{"username":"analyst","password":"Local-stone-2026!"}'
```

后续请求需提供 `Authorization: Bearer <access_token>`。读接口使用 `limit`、`offset` 分页。数据名称在同一工程内唯一，重复上传相同内容返回同一批次 ID。

## 下游接口

批准后可从 `GET /api/runs/{id}/release/work-plan` 获取分流后的交班计划。下游可按 `mode=all|routine|review` 筛选，并以 `limit` 和 `offset` 分页。每次分页都返回发布批次 SHA-256。

## 近邻库装库交接

班次交接时，分析/审核员可从工程内登记的若干份**近邻库**（堆叠模型“近邻”基路线的参照片集合）中选一份装库；装库只替换堆叠模型的参照片，固定的同批留出片划分（`random_state=51`、25%）、线性基路线与堆叠元系数保持不变。规则全部落在 `backend/src/domain/neighbor.py` 与 `backend/src/domain/rack.py`，可脱离数据库单测：

1. **门槛**：候选库在同批留出片上的 `holdout_mae` 必须 ≤ 原门槛 `3.5`（`decision.RULE`），否则不可装（`gate_not_met`）。
2. **两条漏报账**（watch list 锚定**原库**的留出记录）：
   - 饱水岗：实测孔隙率 ≥ `28%`（`PRIORITY_POROSITY`）的高孔隙片，候选结果不再带 `review` 标志即记一次 `saturation_misses`；
   - 吸液岗：原两路（线性/近邻）分歧 ≥ `2.7`（`REPEAT_DISAGREEMENT`）的片，候选不再带 `review` 即记一次 `capillary_misses`。
3. **淘汰较差库**：通过门槛的候选中，A 比 B 一边少漏且另一边不多漏（至少一维严格更优）时，B 被 Pareto 淘汰（`dominates`/`eliminate_dominated`）；剩余前沿按饱水漏报、吸液漏报、MAE、编码确定性排序选出唯一装库候选。
4. **槽位与并发**：参照片按切片 ID 去重计位，多个库/未销单共用的同一片只占一位（`slot_reservations` 上 `COUNT(DISTINCT slice_id)`）。销单释放该单的预约；销单与装库的确认意图写入 `desk_events` 并取得单调 `confirmation_seq`，排空时在 `pg_advisory_xact_lock` 内严格按确认顺序应用；销单以订单状态 + 每单唯一关闭事件 + `Idempotency-Key` 保证重试不重复腾位。
5. **未销单与回读**：装库成功后，仍打开且绑定其他库（通常是原库）的订单标记 `queued`，由 `POST /api/shift-orders/recompute` 或装库流程内联用原库参照片做离线复算；每个订单始终保存并回读它确认时所用的库（`GET /api/shift-orders/{id}` 的 `library` / `used_library_id`）。
6. **都装不下就沿用原库**：确认顺序应用后若去重槽位超出 `desk_state.capacity`，装库事件记为 `skipped`（`reason=slot_capacity`），当前在用库不变。

接口（均需登录；写操作允许 `analyst` 与 `reviewer`，读操作任意角色）：

| 方法与路径 | 作用 |
|---|---|
| `GET /api/neighbor-libraries` / `POST /api/neighbor-libraries` | 列出 / 登记近邻库（JSON 观测行，≥5 片，`code` 唯一） |
| `GET /api/neighbor-libraries/{id}` | 库详情、参照片与最近评估 |
| `POST /api/shift-selection` | 对 `dataset_id` 跑门槛 + 两条漏报 + 淘汰，返回前沿与选中库 |
| `GET /api/shift-desk` / `PUT /api/shift-desk/capacity` | 槽位台账、在用库、预约与最近确认事件；调整容量 |
| `POST /api/shift-desk/install` | 校验选中规则并按确认顺序装库（支持 `Idempotency-Key`），随后复算未销单 |
| `POST /api/shift-orders` / `GET /api/shift-orders` / `GET /api/shift-orders/{id}` | 开单（绑定当前或指定库）、列表、按单回读所用库 |
| `POST /api/shift-orders/{id}/close` | 销单腾位；重复调用幂等回放 |
| `POST /api/shift-orders/recompute` | 离线复算所有 `queued` 订单 |

`SEED_DEMO=true` 时 `scripts/seed_demo.py` 会经 `scripts/seed_libraries.py` 写入确定性演示目录：原库 `a23-original`（135 片折内参考）、`a23-safety-core`（31 片高孔隙核心，评估为 MAE≈2.81、双漏报 0，淘汰其余普通库并被选中）、`a23-compact-45`、`a23-wide-110`、`a23-shared-every5`（与原库大量共用片）以及标签漂移、MAE≈6.67 过不了门槛的 `a23-archive-drift`。规则单测见 `backend/tests/test_neighbor_selection.py` 与 `backend/tests/test_rack_desk.py`；`tests/test_shift_integration_db.py` 在设置 `SHIFT_TEST_DATABASE_URL` 与 `DATABASE_URL` 时对真实 PostgreSQL 验证确认顺序排空。

## 观测与算法

每行均需提供批次内唯一的 `id`。范围、参数默认值和错误由 `/api/workflow` 与 API 共同约束。

| 字段 | 输入范围 |
|---|---|
| `dry_density` | 1–3.8 |
| `echo_speed` | 500–7500 |
| `capillary_rate` | 0–12 |
| `fissure_mm` | 0–2 |
| `porosity_pct` | 0–55 |

调优字段为 `meta_alpha`。可查阅 `backend/src/domain/algorithm.py` 中的拟合、指标和导出字段。`fixture.py` 固定模拟数据随机种子，作业保存输入哈希及算法参数。演示数据用于验证代码和交接流程，门槛为该模拟团队的验收设置。

## 源码

- `backend/src/domain/` 定义观测、算法、复核门槛和样本。
- `backend/src/routes/`、`schemas/`、`services/`、`models/` 分别处理 HTTP、数据结构、业务和查询。
- `backend/src/worker.py` 执行后台任务。PostgreSQL 保存队列和领取租约，Redis 加速唤醒并执行请求配额。
- `backend/migrations/` 保存数据库约束。角色、作业状态及审核枚举同时见 `backend/src/enums.py`。

本地开发可在宿主机运行 Python 3.11。安装 `backend/requirements.txt` 并设置 `DATABASE_URL`、`REDIS_URL`、`JWT_SECRET` 后，在 `backend/` 执行 `uvicorn src.app:app` 及 `python -m src.worker`。也可以直接通过 Compose 验证完整工作流。

License: MIT
