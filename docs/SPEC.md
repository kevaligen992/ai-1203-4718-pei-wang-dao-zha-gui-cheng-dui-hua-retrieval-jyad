# 系统规格说明书（SPEC）

## 1. 业务目标与运行约束

本系统服务于供电所配网运行值班员在倒闸操作前的多轮规程核查场景，确保每条操作依据均满足以下四项硬性约束：

1. **先鉴权后检索**：仅在操作员于目标变电站享有对应操作类别与密级授权的条款集合中执行召回与打分。
2. **仅引用现行版本**：条款必须处于 `ACTIVE` 状态且查询时刻落在左闭右开 `[effective_from, effective_to)` 有效时间窗内。
3. **变更即刻失效重检**：规程升版/作废、权限撤销或检索配置变更时，自动识别并失效历史会话中的旧引用，并触发重新检索。
4. **可审计可复核**：每轮问答记录写入 SQLite WAL 台账，绑定 `acl_generation`、`index_generation`、`config_hash` 与逐句原文锚点，支持原子 JSON 快照导出。

## 2. 数据契约与状态机

### 2.1 权限规则（`AclRule`）
- 关键字段：`rule_id`, `operator_id`, `role`, `substation_id`, `region`, `max_clearance`, `allowed_categories`, `effect` (`ALLOW`/`DENY`), `priority` (`0..1000`), `version` (乐观锁版本号), `active`。
- 裁决排序键：`(-priority, -specificity_score, 0 if DENY else 1, rule_id)`，保证结果与规则存储顺序完全无关。

### 2.2 规程版本（`ProcedureVersion`）
- 状态集合：`ACTIVE`、`SUPERSEDED`、`REVOKED`、`WITHDRAWN`、`OVERLAP_CONFLICT`。
- 时间窗语义：`effective_from <= as_of < effective_to`（`effective_to` 为 `null` 表示无限期有效）。
- 升版事务：在单个 SQLite 事务内校验旧版本 `lock_revision`，将旧版本置为 `SUPERSEDED` 并截断 `effective_to` 为新版本 `effective_from`，插入新版本条款并递增 `index_generation`。
- 版本截断可逆：被截断旧版的原始截止时刻保存于 `declared_effective_to`，并以 `effective_to_truncated` 标记，供批次撤回时精确恢复。

### 2.2.1 规程换版批次（`ProcedureBatch`）
- 状态集合：`PUBLISHED`、`WITHDRAWN`；模式集合：`FULL`（整规程接管）、`PARTIAL`（仅核准改写部分槽位）。
- 成批发布：在单个事务内校验整批版本（同批规程编码唯一、FULL 新版本生效时刻不早于被接管旧版），任一失败整体回滚，`index_generation` 只递增一次，保证并发问答要么看到整批旧版、要么看到整批新版。
- 条款槽位解析：以 `clause_slot` 为粒度，同一答复只取发布序最靠后的现行版本，**同一槽位绝不混用新旧版**。
- PARTIAL 继承：后批未改写的槽位继续由前批现行版本支撑，条款标注 `basis_kind=INHERITED_FROM_EARLIER_BATCH` 与 `supporting_batch_id`，答复末尾 `[版本依据]` 行显式说明。
- 安全撤回：撤回批次只置本批版本为 `WITHDRAWN`；后批已独立生效的条款保留且仍可检索（记入 `preserved_later_batch_ids/..._clause_ids`）；被替换旧版仅在无 FULL 后批接管时恢复，且按 `declared_effective_to` 校验，**已过期条款不因回滚重新进入召回**。
- 支撑范围评估：`assess_batch_support` 判定某批次可支撑条款、被后批接管槽位（`shadowed`）、依赖的前批批次，以及过期/撤回/缺失的不可支撑项。


### 2.3 检索与拒识状态码
- 召回状态：`OK`、`NO_AUTHORIZED_CORPUS`、`EMPTY_HIT`。
- 评估状态：`OK`、`PARTIAL_EMPTY_POSITIVE`、`ZERO_POSITIVE_EVAL`、`EMPTY_EVAL_BATCH`。
- 回答状态：`ANSWERED`、`ABSTAIN_UNAUTHORIZED`、`ABSTAIN_NO_EVIDENCE`、`ABSTAIN_LOW_CONFIDENCE`、`REJECT_OOD`。
- 版本依据种类：`CURRENT_BATCH`（现行批次条款）、`INHERITED_FROM_EARLIER_BATCH`（前批未改写继承条款）、`LEGACY_VERSION`（未纳入批次的既有版本）。
- 批次支撑判定码：`SUPPORTED_BY_BATCH`、`SHADOWED_BY_LATER_BATCH`、`DEPENDS_ON_EARLIER_BATCH`、`UNSUPPORTED_EXPIRED`、`UNSUPPORTED_WITHDRAWN`、`UNSUPPORTED_MISSING`。

## 3. HTTP API 接口清单

| 方法 | 路径 | 功能说明 |
|---|---|---|
| `GET` | `/healthz` | 返回服务状态、代码版本、配置哈希与最新 ACL/规程世代 |
| `GET` | `/routes` | 返回全部已注册 HTTP API 端点清单 |
| `GET` | `/api/acl/rules` | 查询变电站权限规则列表 |
| `POST` | `/api/acl/rules` | 创建权限规则或携带 `expected_version` 执行乐观锁更新（冲突返回 `409`） |
| `POST` | `/api/acl/evaluate` | 执行变电站权限裁决并输出冲突报告 |
| `GET` | `/api/procedures` | 查询配网倒闸规程版本及条款 |
| `POST` | `/api/procedures` | 登记新规程版本并执行时间窗重叠检查（重叠严格模式返回 `409`） |
| `POST` | `/api/procedures/supersede` | 原子升版规程并作废旧版本 |
| `GET` | `/api/procedures/batches` | 查询换版批次列表 |
| `POST` | `/api/procedures/batches/publish` | 成批原子发布规程条款并整批切换 |
| `POST` | `/api/procedures/batches/withdraw` | 安全撤回整批规程，保留后批独立生效条款（重复撤回返回 `409`） |
| `GET` | `/api/procedures/batches/{batch_id}/support` | 评估批次仍可支撑的答复条款范围（`?as_of=`） |
| `POST` | `/api/sessions/ask` | 执行单轮或多轮续问检索、失效重检与依据单生成（答复携带版本依据与现行批次） |
| `GET` | `/api/sessions/{session_id}/audit` | 校验会话全部历史依据单是否仍为现行有效 |
| `POST` | `/api/journal/export` | 原子导出台账 JSON 快照并返回 SHA-256 摘要 |

## 4. 配置说明

- `configs/retrieval_policy.json`：定义 BM25 参数、RRF 常数 `rrf_k`、三路融合权重、IPS 裁剪下限、温度缩放参数与 OOD 拒识门限。
- `configs/substation_catalog.json`：定义密级等级映射、变电站基础目录与冲突决胜默认策略。
