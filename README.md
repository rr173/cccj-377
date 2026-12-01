# 旧手册拆分 · 兼容别名与外部引用服务

把旧手册拆分给多个产品线维护时，本服务负责四件事：

1. **历史章节编号（外部书签）的兼容解析**——旧编号可被确认为兼容别名，
   声明以后只指向主线（`mainline`）或一个明确迁移章节（`migration`）；
2. **拆分歧义**——同一旧章拆成多个新章且未选兼容目标时，返回 **300 歧义
   候选**，绝不任意挑一个；
3. **外部引用登记**——`pinned` 固定登记那一刻的版本快照，或 `follow`
   跟随管理员认可的兼容别名 / 当前真实章节；
4. **整组原子切换**——公开站一次切换一整组别名，暂定图先做全量校验
   （目标存在、无自环、全图无环），任一失败整组拒绝，外部引用不可能
   观察到中间态的重定向循环。

纯 Python 标准库实现，无第三方依赖。

## 运行

```bash
# 启动 HTTP 服务（默认 127.0.0.1:8080）
python3 -I run_server.py --port 8080

# 复跑全部测试（39 个：领域单元 + HTTP 端到端 + 并发原子性）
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
  store.py    # 领域核心：章节/别名/稿件/引用、环检测、整组原子切换
  server.py   # 标准库 ThreadingHTTPServer + JSON 路由
tests/
  test_store.py  # 领域层单元测试
  test_http.py   # 真实 HTTP 端口端到端测试（含并发压测）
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

### 状态码约定

| 状态码 | code | 场景 |
| --- | --- | --- |
| 200/201 | — | 成功 |
| 300 | `ambiguous` | 旧编号对应多个新章且无已确认兼容目标，返回 `candidates` |
| 404 | `not_found` / `unresolvable_legacy_id` | 编号或资源不存在 |
| 409 | `alias_cycle` | 别名图存在环（含自环），整组/认可被拒绝 |
| 409 | `conflict` | ID 冲突（如别名与现行章节 ID 撞名） |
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
