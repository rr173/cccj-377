# 旧手册拆分 · 兼容别名与外部引用服务

把旧手册拆分给多个产品线维护时，本服务负责六件事：

1. **历史章节编号（外部书签）的兼容解析**——旧编号可被确认为兼容别名，
   声明以后只指向主线（`mainline`）或一个明确迁移章节（`migration`）；
2. **拆分歧义**——同一旧章拆成多个新章且未选兼容目标时，返回 **300 歧义
   候选**，绝不任意挑一个；
3. **外部引用登记**——`pinned` 固定登记那一刻的版本快照，或 `follow`
   跟随管理员认可的兼容别名 / 当前真实章节；
4. **整组原子切换**——公开站一次切换一整组别名，暂定图先做全量校验
   （目标存在、无自环、全图无环），任一失败整组拒绝，外部引用不可能
   观察到中间态的重定向循环；
5. **协作校订与译审**——编辑基于旧版本提交区间改动（可自动落到当前原文
   的对应位置），译员按原文区间提交译文，审稿人通过或驳回；读者拿到
   「同一当前版本」的正文与仍然有效的已审译段；
6. **离线清单发布、错版永久撤回与终端同步**——出版人员按「产品线 + 现有
   章号 + 原文版本号」发布完整离线清单（发布即快照，编辑后续校订不影响
   已发布清单）；章版可永久撤回并立即退出清单、禁止再发布与下载；现场
   终端以唯一编号登记到产品线，凭请求号领取全局唯一、对终端递增的单号
   对账单（待装章版正文 + 待删章号），支持跳过中间单、乱序/重复回执与
   重启续接；每次撤回给出受影响终端的「待清除 / 已清除」判定，只有足以
   排除错版残留的安装回执才能结案。

纯 Python 标准库实现，无第三方依赖。

## 运行

```bash
# 启动 HTTP 服务（默认 127.0.0.1:8080）
python3 -I run_server.py --port 8080
# 带持久化：重启后继续读取/操作已启用章节的校订与译审
python3 -I run_server.py --port 8080 --data ./state.json

# 复跑全部测试（184 个：领域单元 + HTTP 端到端 + 并发 + 持久化 + 离线撤回同步 + 检修工单）
python3 -I run_tests.py

# 端到端演示（旧拆分/别名/引用/校订/译审）
bash demo.sh

# 离线清单发布 -> 终端领单回执 -> 错版撤回 -> 清除结案 -> 重启续接
bash demo_offline.sh 8098

# 检修工单 -> 设备周期就绪 -> 签核 -> 结案/停工 -> 交回 -> 重启续接
bash demo_works.sh 8099
```

> 一律用 `-I`（隔离模式）运行：不把当前目录、脚本目录放进 `sys.path`，
> 防止工作目录中被植入的同名模块（如 `json.py`）劫持导入。两个入口脚本
> 会显式把项目根加入 `sys.path`。

## 目录结构

```
manual_service/
  store.py    # 领域核心：章节/别名/稿件/引用/版本/译文、环检测、原子切换、持久化
  offline.py  # 离线清单/章版撤回/终端登记/领单对账单/回执/可能状态结案分析
  works.py    # 检修工单：步骤依赖/设备条件/占用周期/就绪/签核/停工/交回
  server.py   # 标准库 ThreadingHTTPServer + JSON 路由
tests/
  test_store.py            # 领域层单元测试
  test_http.py             # 真实 HTTP 端口端到端测试（含并发压测）
  test_collaboration.py    # 校订/译审领域层：落位、冲突、失效、并发、持久化
  test_collaboration_http.py  # 校订/译审 HTTP 端到端（含重启）
  test_offline_distribution.py  # 离线发布/撤回/单号协议/结案 DP/并发/持久化
  test_offline_http.py     # 离线分发 HTTP 端到端：终端模拟器、并发、重启
  test_works.py            # 工单/设备周期领域层：依赖环、条件唯一、占用原子性
  test_works_http.py       # 工单 HTTP 端到端：开单/就绪/签核/停工/交回/并发/重启
run_server.py   # 服务入口
run_tests.py    # 测试入口
demo.sh         # 旧功能 curl 端到端演示
demo_offline.sh # 离线撤回与终端同步 curl 演示（含重启续接）
demo_works.sh   # 检修工单与设备交回 curl 演示（含重启续接）
```

## HTTP API

| 方法 | 路径 | 说明 |
| --- | --- | --- |
| GET | `/health` | 健康检查 |
| POST | `/chapters` | 建新章（`chapter_id/title/product_line/content`） |
| GET | `/chapters/{id}` | 查章节 |
| DELETE | `/chapters/{id}/retire` | 章节退休 |
| POST | `/manuscripts` | 登记旧站稿件（`legacy_id/title/content`） |
| DELETE | `/manuscripts/{legacy_id}` | 旧站删除自己持有的稿件 |
| POST | `/manuscripts/{legacy_id}/revoke` | 作者撤权（`reason`） |
| POST | `/splits` | 登记拆分：`legacy_id` + 多个 `candidate_chapter_ids` |
| POST | `/aliases` | 工作人员提议兼容别名（`alias_name/target/kind`） |
| POST | `/aliases/{name}/approve` | 管理员认可别名 |
| GET | `/aliases` | 列出全部别名（含挂起草案） |
| POST | `/aliases/groups` | **整组原子切换**（见下） |
| GET | `/resolve/legacy/{legacy_id}` | 公开解析历史编号（书签入口） |
| POST | `/references` | 登记外部引用（`mode=pinned|follow`） |
| GET | `/references/{id}` | 解析外部引用 |
| POST | `/references/{id}/revoke` | 撤权单个引用 |

### 协作校订与译审

| 方法 | 路径 | 说明 |
| --- | --- | --- |
| POST | `/chapters/{id}/collaboration` | **启用校订**：当前正文成为第一版（幂等） |
| GET | `/chapters/{id}/collaboration` | 校订状态、当前版本与版本列表 |
| GET | `/chapters/{id}/revisions` | 版本列表（含当前版本 id） |
| GET | `/chapters/{id}/revisions/{rev}` | **按版本读取原文** |
| POST | `/chapters/{id}/edits` | 一次校订：`base_revision` + `ops[]` |
| POST | `/chapters/{id}/translations` | 译员提交译文 |
| GET | `/chapters/{id}/translations?language=&status=` | 审稿人查阅（可按语言/状态过滤） |
| GET | `/chapters/{id}/translations/{tr}` | 单条译文详情 |
| POST | `/chapters/{id}/translations/{tr}/approve` | 通过；可带 `supersedes` |
| POST | `/chapters/{id}/translations/{tr}/reject` | 驳回（`reason`） |
| GET | `/chapters/{id}/read?language=` | **读者视图**：正文 + 有效已审译段 |

### 离线清单、撤回与终端同步

| 方法 | 路径 | 说明 |
| --- | --- | --- |
| POST | `/offline/manifests` | **发布完整离线清单**：`product_line` + `entries[]`，每条 `{chapter_id, version?\|revision_id?}`（`version` 即章内原文版本号）；返回带正文快照的清单 |
| GET | `/offline/manifests?product_line=` | 列出清单发布历史（可按产品线过滤） |
| GET | `/offline/manifests/{manifest_id}` | 查看某次发布的完整清单（不可变历史） |
| GET | `/offline/lines/{product_line}/manifest` | 该产品线**当前有效清单**（已过滤永久撤回版） |
| GET | `/offline/lines/{product_line}/package` | 离线分发包：当前有效清单 + 每版正文 |
| GET | `/offline/lines/{pl}/chapters/{cid}/versions/{v}/content` | 按章号+版本号从离线分发接口取正文（撤回版 410） |
| GET | `/offline/editions/{edition_id}/content` | 按稳定章版 ID 取正文（撤回版 410） |
| POST | `/offline/withdrawals` | **永久撤回章版**：`{product_line?, chapter_id, version?\|revision_id?\|edition_id?, reason?}`；返回本次撤回的受影响终端报告 |
| POST | `/offline/editions/{edition_id}/withdraw` | 按章版 ID 撤回（body 可带 `reason`） |
| GET | `/offline/withdrawals` | 撤回事件列表 |
| GET | `/offline/withdrawals/{withdrawal_id}?status=` | **本次撤回影响报告**：每个受影响终端的 `pending_clear`/`cleared`、暴露单号、回执单号与证据 |
| POST | `/terminals` | **终端登记**：`{terminal_id, product_line, name?}`；重复登记幂等且不重置进度；同 ID 改登记其他产品线 409 |
| GET | `/terminals?product_line=` | 终端列表 |
| GET | `/terminals/{terminal_id}` | 终端详情：确认进度、全部单号、请求记录、回执 |
| POST | `/terminals/{terminal_id}/pull` | **领单**：`{request_id}` → 单号对账单；同请求号幂等返回原单，变化后 409 `request_expired` |
| GET | `/terminals/{terminal_id}/pull?request_id=` | 同上（GET 形式，便于简单终端） |
| POST | `/terminals/{terminal_id}/receipts` | **安装回执**：`{order_no, status?, installed?[], deleted?[]}`；重复回执幂等，乱序不退化进度，跨终端单号 403 |
| POST | `/orders/{order_no}/receipt` | 回执的另一种路径（body 必须带 `terminal_id`） |

> 为兼容不同客户端的命名习惯，同一能力还注册了别名路由：
> `POST /manifests`、`POST /offline/publish`、`POST /offline/lists`；
> `GET /manifests/{id}`、`GET /product-lines/{pl}/manifest`、
> `GET /offline/product-lines/{pl}/manifest`；
> `POST /offline/withdraw`、`POST /offline/revocations`、
> `GET /offline/revocations/{id}`；
> `/terminal`（单数）系列、`/terminals/{id}/orders`、
> `/terminals/{id}/ack`、`POST /receipts`。
> 字段名同时接受 `request_no/request_number/req_id/requestId`、
> `order_number/order_seq`、`revisionNumber/sourceVersion/revisionId`、
> `productLine/chapterId` 等 camelCase 变体。

### 检修工单与设备占用周期

| 方法 | 路径 | 说明 |
| --- | --- | --- |
| POST | `/work-orders` | **开工单**：`chapter_id` + 已有原文版本（`revision_id` 或 `version`）+ `steps[]` + `conditions`；返回工单、原文快照、步骤进度与设备占用 |
| GET | `/work-orders?status=` | 工单列表（可按 `open/closed/stopped` 过滤） |
| GET | `/work-orders/{work_order_id}` | **查询工单**：步骤进度、`open/closed/stopped`、已签核记录（人员与当时实际依赖的设备周期） |
| POST | `/work-orders/{wo}/steps/{step_id}/sign` | **签核一步**：`{signer}`；也可 `POST /work-orders/{wo}/sign` 带 `{step_id, signer}` |
| POST | `/work-orders/{wo}/stop` | **主动停工**：`{reason, stopped_by}`；解除本单剩余占用、保留已签记录 |
| POST | `/equipment` | 登记设备（`equipment_id`, `name?`）；重复登记幂等 |
| GET | `/equipment` | 设备列表 |
| GET | `/equipment/{equipment_id}` | **设备查询**：当前周期条件、阶段、仍持有占用的工单、全部周期历史 |
| GET | `/cycles/{cycle_id}` | 按周期编号查询（含设备信息与持有工单） |
| POST | `/equipment/{equipment_id}/ready` | 值班员确认**当前周期**条件已就绪（`{cycle_id?, confirmed_by}`） |
| POST | `/equipment/{equipment_id}/handback` | 值班员**开始交回**当前周期（`{cycle_id?, started_by}`）；须无占用 |
| POST | `/equipment/{equipment_id}/handback/complete` | 值班员**确认交回完成**（`{cycle_id?, confirmed_by}`） |
| POST | `/cycles/{cycle_id}/ready` | 按周期编号就绪；跨周期迟到不生效 |
| POST | `/cycles/{cycle_id}/handback` | 按周期编号开始交回 |
| POST | `/cycles/{cycle_id}/handback/complete` | 按周期编号确认交回完成 |

> 设备端点也接受 `ready|return` 等别名（`/equipment/{id}/return`、
> `/equipment/{id}/return/complete`），字段同时接受
> `chapterId/revisionId/sourceVersion`、`stepId/signedBy` 等 camelCase 变体。

### 状态码约定

| 状态码 | code | 场景 |
| --- | --- | --- |
| 200/201 | — | 成功 |
| 300 | `ambiguous` | 旧编号对应多个新章且无已确认兼容目标，返回 `candidates` |
| 404 | `not_found` / `unresolvable_legacy_id` | 编号或资源不存在 |
| 409 | `alias_cycle` | 别名图存在环（含自环），整组/认可被拒绝 |
| 409 | `conflict` | ID 冲突（如别名与现行章节 ID 撞名） |
| 409 | `edit_conflict` | 校订改动冲突（相交、插入落入替换区间、同点插入） |
| 409 | `translation_not_reviewable` | 过期/被替代/已驳回的译段不能审核 |
| 409 | `overlapping_translation` | 同语言已审译段重叠，需要显式替代 |
| 409 | `translation_stale` | 提交译文时区间已被后续改动覆盖 |
| 404 | `collaboration_disabled` | 章节尚未启用协作校订 |
| 404 | `terminal_not_found` / `manifest_not_found` / `order_not_found` / `withdrawal_not_found` / `edition_not_found` / `chapter_not_found` / `source_version_not_found` | 离线子系统资源或版本号不存在 |
| 409 | `duplicate_chapter_in_manifest` | 一份清单里同一章选了多个版本（每章至多一版） |
| 409 | `product_line_mismatch` | 选稿章号不属于清单产品线，或终端/撤回目标产品线不一致 |
| 409 | `terminal_line_mismatch` | 同一终端编号试图登记到另一条产品线 |
| 409 | `edition_withdrawn` | 章版已永久撤回：禁止再发布（409）；经分发下载接口取正文时为 **410** |
| 409 | `request_expired` | 同 `request_id` 重领时清单状态或终端最新确认已变化；body 带 `expired:true`，需用新请求号 |
| 403 | `order_terminal_mismatch` | 终端提交了属于其他终端的单号回执（不能代为确认） |
| 410 | `gone` | 引用断开：撤权、删稿或别名链断裂；**不返回正文**，但带 `explanation` |
| 404 | `work_order_not_found` / `step_not_found` / `equipment_not_found` / `cycle_not_found` / `chapter_not_found` / `source_revision_not_found` | 工单/步骤/设备/周期/章节/原文版本不存在 |
| 409 | `duplicate_step` / `unknown_prerequisite` / `dependency_cycle` | 步骤编号重复、前置步骤不存在、步骤依赖成环（返回 `cycle` 路径） |
| 409 | `mixed_equipment_condition` | 同一工单对同一设备要求了两种条件 |
| 400 | `missing_equipment_condition` | 步骤使用的设备没有给出条件 |
| 409 | `equipment_condition_conflict` | 设备当前周期条件不同，须等当前周期交回后再开单 |
| 409 | `equipment_handing_back` | 设备正在交回，暂停接收新工单 |
| 409 | `prerequisite_unsigned` / `equipment_not_ready` | 前置步骤未签核 / 所需设备周期未就绪 |
| 409 | `step_already_signed` | 每步只能签核一次 |
| 409 | `work_order_stopped` / `work_order_closed` | 已停工不能签核 / 已结案 |
| 409 | `equipment_in_use` | 周期仍被工单占用，不能开始交回 |
| 409 | `stale_cycle` | 就绪/交回操作指向的周期已不是该设备当前周期（跨周期迟到） |
| 409 | `invalid_cycle_transition` | 未开始交回就确认完成等非法阶段迁移 |

## 关键语义

### 1. 历史编号解析优先级

`GET /resolve/legacy/{id}` 按以下顺序：

1. **已认可兼容别名**——沿别名链解析到唯一章节（支持多级跳转，链上做
   visited 防御）；旧编号以后只指向该目标；
2. **拆分候选**——有多个候选且无兼容目标 → 300 + 候选清单；
3. **旧站原稿**——稿件被删除后公开解析返回 410（`manuscript_deleted`）；
4. 都没有 → 404。

未认可的别名不参与公开解析；对已存在别名的重新提议只作为
`pending_proposal` 挂起，管理员认可前线上目标不变。

### 2. 整组原子切换与循环拒绝

`POST /aliases/groups` 的 body：

```json
{"entries": [
  {"alias_name": "old-5", "target": "ch-x", "kind": "mainline"},
  {"alias_name": "old-6", "target": "ch-z", "kind": "migration"},
  {"alias_name": "old-7", "target": null}
]}
```

- `target: null` 表示删除该别名；
- 先在**暂定图**上校验：kind 合法、无自环、目标是存在的章节或有效别名、
  别名不与章节 ID 撞名；
- 再对暂定全图跑迭代 DFS 环检测（`find_cycle`，返回具体环路径）；
- 任一失败 → **整组拒绝，线上状态一字不改**；全部通过 → 在锁内原子生效。
  整组发布即视为管理员认可（`approved=true`）。

并发测试（`test_alias_group_switch_is_atomic_and_no_intermediate_loop`）
用 8 线程交替提交坏组（必被拒）和好组，最终断言所有外部解析都不可能
遇到循环。

### 3. 外部引用的两种模式

- **pinned（固定那一版）**：登记时对当前真实章节内容做版本快照。
  - 旧站随后删除稿件 → 快照**仍可读**，响应里 `manuscript_deleted=true`；
  - 作者撤权（稿件级或引用级）→ **410，不返回正文**，但保留
    `reference_id / reason / revoke_reason / created_at / explanation`，
    足以解释引用为何断开；
- **follow（跟随）**：登记到当前真实章节；之后解析时若该引用带着
  `legacy_id`，走公开解析路径，即跟随管理员认可的兼容别名；别名链断裂
  或稿件删除 → 410 并说明原因。
- 登记时若历史编号处于歧义状态，follow 登记直接被 300 拒绝，要求先确认
  兼容别名或显式指定 `chapter_id`。

### 4. 线程安全

所有领域读写在单个 `RLock` 内完成；HTTP 层使用 `ThreadingHTTPServer`。
整组切换的「校验 + 生效」在同一把锁内，因此不存在校验通过后被其他
请求插入修改的窗口。


### 5. 协作校订

**启用与版本**。`POST /chapters/{id}/collaboration` 以当时的正文为首版
（`revision_id`），重复调用幂等。之后每次获准的校订生成一个新版本，
章节的 `content` 同步更新为最新版本正文。`GET /chapters/{id}/revisions/{rev}`
可读取任意历史版本的原文，包括首版。

**改动格式**。

```json
{"base_revision": "rev_...", "author": "alice",
 "ops": [{"start": 0, "end": 5, "text": "Hello"},
         {"start": 11, "end": 11, "text": "!"}]}
```

- 坐标按**从零开始的 Unicode 码点**计数，区间**左闭右开**；
- `start == end` 表示插入，插在该码点位置之前；
- 同批改动须**互不冲突**，否则整批拒绝（400/409），不生成版本。

**冲突判定**（同批与跨版本一致，以每次获准的**实际改动范围**为准）：

| 情形 | 判定 |
| --- | --- |
| 两个替换区间相交 | 冲突 |
| 插入点落在另一替换区间内（含端点） | 冲突 |
| 两次在同一位置插入 | 冲突 |
| 区间端点相接（如 `[0,2)` 与 `[2,4)`、插入在替换端点） | 不冲突 |

上述判定记录在每个版本的实际覆盖区间里。正文**事后改回原样也不会
消除冲突**：基于旧版本的改动只要与历史上获准过的改动范围相交，仍然
被拒绝。

**旧稿落的落位**。`base_revision` 可以是任何有效版本。提交时沿版本链
把区间映射到当前正文：不受后续改动影响的区间按长度差平移后落到对应
位置；与后续改动相交的区间整体拒绝。`base_revision` 省略时取当前版本。
返回体里的 `applied_ops` 给出改动在当前正文中的实际区间。

### 6. 译文与审核

**提交**。`POST /chapters/{id}/translations`：

```json
{"language": "fr", "text": "Bonjour", "start": 0, "end": 5,
 "revision_id": "rev_...", "translator": "bob"}
```

`start/end` 必须是该版本上的**非空区间**（左闭右开）；`revision_id`
省略时用当前版本。译文记录提交时的 `source_text` 与版本号。若区间已被
后续改动覆盖，提交直接 409（`translation_stale`）；否则先映射到当前
版本再保存，初始状态为 `pending`。

**状态**：

| status | 含义 |
| --- | --- |
| `pending` | 待审 |
| `approved` | 已通过 |
| `rejected` | 已驳回 |
| `superseded` | 被替代 |
| `stale` | 因源文改动过期 |

**失效规则**（每次新版本生成时按该版本的实际改动范围计算）：

- 替换区间与译段**相交** → 译段失效（`stale`）；
- 插入点落在译段**内部** → 译段失效；
- 插入在译段**外部或边界上** → 只平移译段位置，插入的字不计入原文片段；
- 译段整体位于改动之后 → 平移到新版本坐标；
- 失效**不可逆**：原文改回也不恢复待审资格或已通过状态。

待审与已通过的译段都会失效；失效后的译段不能再通过审核。

**审核**。

- `approve` 只接受 `pending` 状态；`rejected`/`stale`/`superseded`
  一律 409 `translation_not_reviewable`；
- 同语言不允许同时发布重叠的已审译段。通过时若存在重叠的 `approved`
  译段，必须显式给出 `{"supersedes": "<translation_id>"}`，且该目标
  必须同语言、仍有效、当前区间**完全相同**；其余重叠一律拒绝
  （409 `overlapping_translation`）；
- 被替代的译段置为 `superseded`，记录 `superseded_by`。

**读者视图**。`GET /chapters/{id}/read?language=fr` 在**同一次原子快照**
里返回当前版本的正文与所有有效的已审译段：

```json
{"chapter_id": "ch-1", "revision_id": "rev_...", "revision_number": 3,
 "content": "...",
 "translations": [{"translation_id": "tr_...", "language": "fr",
                   "revision_id": "rev_...", "start": 3, "end": 8,
                   "source_text": "...", "text": "..."}]}
```

每个译段都带 `revision_id` 与在该版本中的 `[start, end)`，且正文、
版本号、译段来自同一时刻：并发写不会让读者拿旧版本号配新正文，也不会
在新正文上显示已经过期的译段。省略 `language` 时返回全部语言。

### 7. 持久化与并发

- 启动参数 `--data path/to/state.json` 会在**每次状态变更时**原子写盘
  （临时文件 + `os.replace`），启动时自动载入。重启后可继续读取历史
  版本、基于旧版本提交改动、审核与发布译文；离线子系统的清单、撤回黑名单、
  全局单号序列、终端请求号记录、订单与回执同样落盘，重启后单号接续、
  原请求号重放/过期判定与撤回报告都与重启前一致。
- 不传 `--data` 时行为与之前一致（纯内存）。`Store` 也可通过
  `set_persist_path()` + `load()` 在测试中显式开启持久化。
- 所有领域读写在单个 `RLock` 内完成；「校验 + 生成版本 + 失效译段」
  与「取正文 + 取有效译段」各自是一个不可分割的临界区，因此并发校订、
  审核与读者请求不会漏掉已接纳的改动，也不会把过期译段显示在新正文上。
  离线侧的「发布校验 + 清单生效」「撤回 + 黑名单 + 状态版本递增」
  「签发订单 + 记录请求」「回执入账 + 进度更新」也都在同一把锁的单个
  临界区内完成，撤回与并发领单因此具有线性一致的先后关系。

### 8. 离线清单、错版撤回与终端同步

#### 8.1 选稿与发布

- 产品线沿用章节上的 `product_line` 字符串；发布 body 是一份**完整**清单
  （不是增量），每个条目用现有章号 `chapter_id` 与原文版本号选稿：
  `version` 是协作校订版本的章内序号（`GET /chapters/{id}/revisions`
  里的 `number`），也可以直接给 `revision_id`；章节未启用校订时，
  当前正文视为第 1 版。
- 服务端解析到不可变的 `EditRevision` 正文并**快照进清单条目**（条目里
  同时保留 `revision_id/source_version` 与 `content`）。此后编辑继续
  校订原文、生成新版本，都不会改变已发布清单的任何正文。
- 校验：章必须存在；章的 `product_line` 必须等于清单产品线
  （`product_line_mismatch`）；同一章在一份清单里至多一版
  （`duplicate_chapter_in_manifest`）；版本号必须存在；已永久撤回的
  章版不能选入（`edition_withdrawn`）。
- 普通换版就是发布一份新的完整清单（新的 `manifest_id/version`）；
  旧版只要没被永久撤回，随时可以在新清单里重新选中发布。

```bash
curl -X POST http://127.0.0.1:8080/offline/manifests \
  -H 'Content-Type: application/json' -d '{
    "product_line": "line-field",
    "published_by": "publisher",
    "entries": [
      {"chapter_id": "c-manual", "version": 1},
      {"chapter_id": "c-safety", "revision_id": "rev_xxx"}
    ]}'
```

#### 8.2 永久撤回与影响报告

```bash
curl -X POST http://127.0.0.1:8080/offline/withdrawals \
  -H 'Content-Type: application/json' \
  -d '{"chapter_id":"c-manual","version":1,"reason":"错版数据"}'
# -> 200，body 即本次撤回报告（也可用 GET /offline/withdrawals/{id} 复查）
```

撤回在锁内原子完成：

1. 章版身份 `chapter_id#v<原文版本号>` 进入永久撤回黑名单；
2. 当前有效清单立即过滤掉该条目（若当前清单选的正是该版，终端下一次
   领单会收到对该章的**明确删除**；若当前清单已是另一版，则下一单改为
   下发新版正文做替换）；
3. 该版此后不能再发布（409 `edition_withdrawn`），离线分发下载接口
   返回 410 `edition_withdrawn`；重复撤回同一版幂等返回同一份报告；
4. 清单状态版本 +1，使持有旧请求号的重领判定为过期。

报告只列**领到过涉及该错版的单**的同产品线终端，每行给出：

| 字段 | 含义 |
| --- | --- |
| `status` / `status_zh` | `pending_clear`（待清除）/ `cleared`（已清除），另有 `cleared` 布尔与 `state/clearance_state/label` 同义字段 |
| `exposure_order_nos` | 该终端签出的、安装标记指向被撤回版的单号（含撤回前签出、回执丢失的单） |
| `receipt_order_nos` | 服务端已收到回执的单号集合（重复/乱序都保留） |
| `confirmed_order_no` | 已回执最大单号（进度，只增不减） |
| `clear_evidence_order_nos` | 回执中对本章动作足以排除错版的单号 |
| `possible_chapter_states` | 与全部回执一致的合法应用历史下，该章可能的版本集合（`<absent>` 表示已删除） |
| `summary` | `affected_terminals / pending_clear / cleared` 计数 |

**结案标准是保守的**：对每个终端，服务端按「订单动作 + 回执强制应用」
做集合可达性 DP——终端从空本地开始，按单号递增应用单子序列、可跳过
中间单；有回执的单视为已强制应用，无回执的单可应用可跳过。只有当
被撤回版在**所有**与回执一致的可能当前状态中都不可能存在时才判
`cleared`。因此：

- 只签发了清除单但没有回执 → 仍 `pending_clear`；
- 收到的是旧单回执，但之后还签出/可能应用过携带错版的新单（例如旧版
  在普通换版后被重新发布）→ 仍 `pending_clear`；
- 只有一张更晚的、其动作把该章置为正确版或删除的单被回执，才结案；
- 别的终端的单号回执对本终端无效（403）。

#### 8.3 终端登记、领单与请求号幂等

```bash
# 登记（初次本地为空；重复登记同一编号+同一产品线幂等，进度保留）
curl -X POST .../terminals -d '{"terminal_id":"t-01","product_line":"line-field"}'

# 领单：每次使用新的请求号；断网重试同一请求号必须原样重放
curl -X POST .../terminals/t-01/pull -d '{"request_id":"req-20261201-001"}'
```

领单响应（单号是全局递增整数，对同一终端的签出序列严格递增）：

```json
{
  "order_no": 7, "order_id": "ord-7", "terminal_id": "t-01",
  "request_id": "req-...", "state_version": 3,
  "manifest_id": "mf_...", "fingerprint": "3:2", "replayed": false,
  "installs": [
    {"chapter_id": "c-manual", "version": 2, "revision_id": "rev_...",
     "edition_key": "c-manual#v2", "content": "……正确正文……",
     "content_omitted": false}
  ],
  "deletes": ["c-old"],
  "protocol": "manual-offline-order/v1"
}
```

服务端在签发每一单时，先对该终端的**全部可能安装状态**做推理，再生成
这一张「原子对账单」，保证终端无论跳过了哪些中间单、当前处于哪种与
回执一致的状态，只要原子应用本单，结果就恰好等于当前清单：

- 清单中的每章：若该章在所有可能状态里都已是目标版
  （`possible == {目标 edition_key}`），条目不重发正文
  （`content: null, content_omitted: true`，终端本地必有该正文，
  只核对版本标记）；否则携带完整快照正文，终端以「新装版替换同章旧版」
  原子覆盖；
- 已移出清单的章：只要在任一可能状态中仍存在，就必须出现在
  `deletes`；在所有可能状态中都已不存在则不重复删除；
- 新请求号总是签发新单号；同一 `request_id` 重领时，指纹
  `清单状态版本:终端最新确认单号` 未变 → 返回**原单**（`replayed:true`，
  单号与载荷逐字段一致）；清单发布/撤回或确认进度变化 → 409
  `request_expired`（body 带 `expired:true` 与两个指纹），终端换用
  新请求号继续；已签发的旧单永远可以迟交回执。

#### 8.4 回执与终端侧应用协议

```bash
curl -X POST .../terminals/t-01/receipts -d '{"order_no": 7}'
# 可选：{"status":"installed","installed":[{"chapter_id":"c-manual","version":2}],
#        "deleted":["c-old"],"note":"离线安装完成"}
```

- 回执按 `(terminal_id, order_no)` 入账；重复回执返回
  `duplicate:true` 且不改变进度；乱序回执（先高单号后低单号）照常
  记录，`confirmed_order_no` 取最大值，绝不倒退；
- 单号属于其他终端时返回 403 `order_terminal_mismatch`；未知单号 404；
- 终端侧约定：拉到单后仅当 `order_no > 本地已装单号` 时原子应用
  （先按 `installs` 替换/写入同章版本，再按 `deletes` 删除），随后提交
  回执；因此跳过中间单、回执丢失后迟交、响应丢失后用同一请求号重领都
  能收敛。`tests/test_offline_http.py` 里的 `SimTerminal` 就是按这套
  协议实现的可复跑参考终端。

#### 8.5 并发与重启

- 撤回与领单共用 Store 的 `RLock` 临界区：撤回报告记录
  `order_seq_at_withdrawal`（撤回临界区结束时的全局单号）。测试断言
  所有携带被撤回版标记的订单号都不大于该序号，而该序号之后签发的单
  绝不可能携带错版正文——即「撤回前签出的单计入可能持有范围，撤回后
  签出的单不带错版」；
- `--data` 持久化覆盖离线全部状态（见第 7 节）。`demo_offline.sh`
  在流程中途 `kill` 并以同一状态文件重启，演示单号从 5 续到 6、撤回
  报告与已清除状态保持、旧请求号按变化后的指纹正确过期、撤回黑名单
  仍然拦截发布；
- 复跑：`python3 -I run_tests.py`（新增 41 个离线测试，全量 149 个），
  或单独运行 `python3 -I -m unittest` 配合项目根 `sys.path`，
  推荐直接用 `python3 -I run_tests.py`。

### 9. 检修工单与设备占用周期

#### 9.1 开单：固定依据、唯一编号、无环依赖

```bash
curl -X POST http://127.0.0.1:8080/work-orders \
  -H 'Content-Type: application/json' -d '{
    "chapter_id": "c-manual",
    "revision_id": "rev_xxx",          # 或 "version": 2（章内原文版本号）
    "created_by": "bob",
    "steps": [
      {"step_id": "s1", "title": "断电挂牌", "equipment": ["eq-1"]},
      {"step_id": "s2", "title": "接地检查", "depends_on": ["s1"],
       "equipment": ["eq-1", "eq-2"]}
    ],
    "conditions": {"eq-1": "lockout", "eq-2": "grounded"}}'
```

- `chapter_id` 必须是已存在章节，且必须给出一个**已有**原文版本
  （`revision_id` 或 `version`）；开单把该版本正文快照进工单。之后
  校订产生新版本，`GET /work-orders/{id}` 读到的仍是开单时采用的原文，
  工单的依据不随后续校订改变。
- `steps` 至少一项；`step_id` 在工单内唯一；`depends_on`（别名
  `prerequisites`）指向的步骤必须存在；依赖图先做迭代 DFS 环检测，成环
  整单拒绝（409 `dependency_cycle` 并返回具体 `cycle`）。
- 设备条件可写在顶层 `conditions`，也可写在步骤的 `equipment` 里
  （`["eq-1"]`、`{"eq-1": "lockout"}` 或
  `[{"equipment_id": "eq-1", "condition": "lockout"}]`）。**同一工单对
  同一设备只能用一种条件**；步骤用到的设备都必须有明确条件。

#### 9.2 开单即占用：整单原子

- 开单时一次为所有必需设备取得占用：设备没有占用周期 → 开启一个带唯一
  编号（`cyc_...`，另有对设备递增的 `cycle_number`）的新周期，条件固定为
  本单要求，阶段 `awaiting_ready`；设备已有同条件周期 → 直接加入，成为
  该周期的又一个持有工单。
- 设备已有**另一条件**的周期 → 整单拒绝（409 `equipment_condition_conflict`），
  须等当前周期交回。
- 设备正在交回 → 整单拒绝（409 `equipment_handing_back`）。
- 校验先针对全部设备做完，全部通过才在锁内真正开周期 / 加持有者，
  因此任一设备无法取得占用都不会留下其他设备的部分占用。

```json
{"work_order_id": "wo_...", "status": "open", "content": "……开单时的原文……",
 "conditions": {"eq-1": "lockout", "eq-2": "grounded"},
 "progress": {"total": 2, "signed": 0, "remaining": 2, "signed_step_ids": []},
 "equipment": [{"equipment_id": "eq-1", "condition": "lockout",
                "cycle_id": "cyc_...", "stage": "awaiting_ready",
                "ready": false, "held": true}, ...]}
```

#### 9.3 设备周期：就绪与交回

```bash
# 值班员确认「这个周期」的条件已就绪（cycle_id 可省略 = 当前周期）
curl -X POST .../equipment/eq-1/ready \
  -d '{"cycle_id":"cyc_...","confirmed_by":"duty-01"}'
# 周期没有占用时，值班员才能开始交回
curl -X POST .../equipment/eq-1/handback -d '{"started_by":"duty-01"}'
# 开始交回后设备暂停接收任何工单；值班员确认交回完成
curl -X POST .../equipment/eq-1/handback/complete -d '{"confirmed_by":"duty-01"}'
```

- 阶段迁移：`awaiting_ready → ready → handing_back → completed`。等待
  就绪的周期也可直接开始交回并结束。
- **就绪 / 开始交回 / 交回完成都针对确切周期**。带 `cycle_id` 调用时，
  若该周期已不是设备当前周期（跨周期迟到的旧操作），返回 409
  `stale_cycle`，新周期一字不改；对已 `completed` 的旧周期重复「交回
  完成」是幂等空操作，同样不推进新周期。重复的「就绪」「开始交回」也
  只保持原阶段，不会把阶段推到别处。
- 开始交回要求周期**没有任何持有工单**（409 `equipment_in_use`）。

#### 9.4 签核：前置已签 + 设备就绪

```bash
curl -X POST .../work-orders/wo_.../steps/s1/sign -d '{"signer":"alice"}'
```

- 只有该步骤的前置步骤全部签核，且本工单所需设备**在本工单占用的周期
  内**全部处于 `ready` 才能签核；否则 409（`prerequisite_unsigned` /
  `equipment_not_ready`，后者逐台列出未就绪设备与阶段）。
- 每步只签核一次（重复 409 `step_already_signed`）。签核记录人员、时间
  与**当时实际依赖的设备周期**（`equipment_cycles: {设备: 周期}`）。
- 某台设备已没有本工单**未签**的依赖步骤时，立即解除本单对它的占用；
  于是该设备可以立刻开始交回，而不必等整张工单结案。
- 全部步骤签完 → 工单 `closed`（结案），并解除本单剩余全部占用。

#### 9.5 停工与查询

```bash
curl -X POST .../work-orders/wo_.../stop \
  -d '{"reason":"设备故障","stopped_by":"lead"}'
curl .../work-orders/wo_...
```

- 主动停工：解除本单剩余占用、**保留已签记录**，之后该工单不能继续签核
  （409 `work_order_stopped`）；重复停工幂等。已结案工单不能停工。
- 查询工单返回 `status`（`open/closed/stopped`，另带中文 `status_zh` 与
  `closed`/`stopped` 布尔）、`progress`（总数/已签/剩余/已签步骤号）、
  `signatures`（每步的签核人、时间、实际依赖设备周期）与每台设备的
  当前周期、条件、阶段和是否仍被本单持有。

#### 9.6 并发与重启

- 取得占用与开始交回共用 Store 的同一把 `RLock`：先取得占用则交回看到
  持有人而拒绝（`equipment_in_use`），先进入交回则开单看到 `handing_back`
  而拒绝（`equipment_handing_back`）——两者不可能同时成功。
- `--data` 持久化覆盖工单、步骤签核记录、设备、周期与事件。`demo_works.sh`
  在中途重启服务后继续就绪、签核、交回，依据与占用保持原样。
- 复跑：`python3 -I run_tests.py`（新增 34 个工单测试：领域层 + HTTP
  端到端 + 并发 + 重启）。
