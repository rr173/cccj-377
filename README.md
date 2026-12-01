# 旧手册拆分 · 兼容别名与外部引用服务

把旧手册拆分给多个产品线维护时，本服务负责五件事：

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
   「同一当前版本」的正文与仍然有效的已审译段。

纯 Python 标准库实现，无第三方依赖。

## 运行

```bash
# 启动 HTTP 服务（默认 127.0.0.1:8080）
python3 -I run_server.py --port 8080
# 带持久化：重启后继续读取/操作已启用章节的校订与译审
python3 -I run_server.py --port 8080 --data ./state.json

# 复跑全部测试（108 个：领域单元 + HTTP 端到端 + 并发 + 持久化）
python3 -I run_tests.py

# 端到端演示
bash demo.sh
```

> 一律用 `-I`（隔离模式）运行：不把当前目录、脚本目录放进 `sys.path`，
> 防止工作目录中被植入的同名模块（如 `json.py`）劫持导入。两个入口脚本
> 会显式把项目根加入 `sys.path`。

## 目录结构

```
manual_service/
  store.py    # 领域核心：章节/别名/稿件/引用/版本/译文、环检测、原子切换、持久化
  server.py   # 标准库 ThreadingHTTPServer + JSON 路由
tests/
  test_store.py            # 领域层单元测试
  test_http.py             # 真实 HTTP 端口端到端测试（含并发压测）
  test_collaboration.py    # 校订/译审领域层：落位、冲突、失效、并发、持久化
  test_collaboration_http.py  # 校订/译审 HTTP 端到端（含重启）
run_server.py   # 服务入口
run_tests.py    # 测试入口
demo.sh         # curl 端到端演示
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
| 410 | `gone` | 引用断开：撤权、删稿或别名链断裂；**不返回正文**，但带 `explanation` |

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
  版本、基于旧版本提交改动、审核与发布译文。
- 不传 `--data` 时行为与之前一致（纯内存）。`Store` 也可通过
  `set_persist_path()` + `load()` 在测试中显式开启持久化。
- 所有领域读写在单个 `RLock` 内完成；「校验 + 生成版本 + 失效译段」
  与「取正文 + 取有效译段」各自是一个不可分割的临界区，因此并发校订、
  审核与读者请求不会漏掉已接纳的改动，也不会把过期译段显示在新正文上。
