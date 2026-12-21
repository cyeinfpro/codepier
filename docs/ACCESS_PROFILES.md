# Access Profiles：一个 ChatGPT 账号的多种连接身份

本功能是 Hub 源码变更，不代表线上服务或 ChatGPT 工具目录已更新。保持现有 Agent 的项目、本机目录、Shell、浏览器与桌面权限检查，不自动部署或重启 Agent。

## 两种明确的授权模式

**秘书等自用场景请选择动态角色授权**：Profile 关联角色，连线明确同意 `codepier.role_access` 后，角色的能力和项目清单可以持续增减（含新增项目），不再与首次项目清单取交集。入口及委派创建见 [动态角色授权](DYNAMIC_ROLES.md)。以下交集说明只针对固定授权。

旧固定 grant 不自动升级；关联角色也不改变它原来的同意范围。

固定 OAuth 授权页始终列出读取、写入、执行、桌面四项，标明本次是否申请。只预勾必选的读取；批准仅发放本次勾选的权限，不记住上一次的工具权限。在请求未指定 scope 时，使用服务与客户端登记所支持的默认范围，而非自动同意全部权限。

- 支持返回实际授权范围的客户端可在动态登记（DCR）时用 \`scope\` 声明自己支持的权限上限。当前空间所有者审阅授权页后，可以勾选该上限内、本次未申请的权限；页面会明确标出额外权限。新凭据只包括实际所选，OAuth 兑换以响应中的 \`scope\` 为准。Profile 范围和项目权限依然有效。
- 没有登记相应范围的连接或非空间所有者，不能直接同意客户端未申请的权限。回到客户端使用对应操作所需的补授权，或由客户端按需要重新发起 OAuth，再选择权限。不要编辑、复制或重放旧授权 URL。旧 grant、已发凭据和动态角色不受影响。

## 固定授权使用流程

1. 登录管理面板，进入侧栏 **访问 Profiles**。
2. 建立有明确用途的身份，例如 `NewAPI Dev`（指定项目 + read/write/execute）、`Codex Review`（指定项目 + read）。`computer` 必须按需明确选择。
3. 在 ChatGPT 的 CodePier 应用连接设置增加另一个连接；OAuth 确认页面选择 **以哪个 Profile 连接**。权限仍全部可见，但可勾选项和可选项目不会超过 Profile 上限。
4. 重新连接、刷新凭据或升级同意范围时选择原 Profile，不要新建一个同名身份。Profile 的不透明 ID 保持不变，显示名称可以修改。
5. 可以要求读取 `get_profile()` 确认当前身份；完整和编码 MCP 目录均提供 `get_access_context()`，显示当前有效 scopes 和可见项目别名，不返回密码、Token、主机根路径或其他连接。

ChatGPT 的多账户入口和显示取决于当前宿主。服务端提供标准身份工具，不保证每个第三方宿主都实现相同 UI。上线后需重新读取工具目录并做真实 ChatGPT 连接验收。

## 权限交集，不是新的超级权限

对于绑定 Profile 的**固定模式**连接：

```text
有效 MCP 权限 = 原 grant 明确同意的 scopes/projects ∩ 当前 Profile 上限
实际执行 = 有效 MCP 权限 ∩ Hub 项目策略 ∩ Agent 本机策略 ∩ 工具检查
```

Profile 增加项目或 execute/computer **不会超出旧 grant 原来的同意范围**。新增权限需要重新 OAuth 同意或新建 PAT。缩小 Profile 会影响后续请求和尚未派送的操作；再次放宽上限只能恢复原 grant 曾经同意的能力。停用 Profile 会令其所有绑定连接的 Bearer 认证和 Token 兑换/刷新失败。重新启用不会复活已经撤销的 grant。

默认只勾 read，不默认授权全部项目。仍保留明确的 **全部现有及未来项目** 选项；Profile 和原 grant 都同意这一选项时才涵盖未来项目。已有 1.13 版本的批量扩大连接范围设置只作用于传统 OAuth grant，不作用于 Profile 连接。传统 grant 的项目编辑接口拒绝修改 Profile grant，避免绕过原来的同意范围。

**停用不是取消命令。** 已经被 Agent 接收或结果不明的操作继续使用原回执恢复；不会自动重放、杀进程或回滚。确实需要停止任务时使用相应停止入口并检查原结果。

## 查看连接实际访问结果

在「连接 → MCP 接入」选择某份连接的「查看实际访问结果」。只读接口
`GET /api/grants/{grant_id}/access-preview` 仅显示当前登录人、当前空间内自己的连接，
不会显示 Token 或其他人的私有连接，也不会试跑工具。结果区分 fixed、
fixedProfile 和已明确同意的动态 role 模式，并显示每个可见项目在 Hub 的
读取、写入、执行、桌面权限及拒绝原因。暂停、撤销、过期、待兑换和待刷新
均与有效连接区分；不能把等待客户端刷新视为刷新已经成功。

这些是当前 Hub 的代表性工具政策检查，不是节点执行保证。Agent 在线状态、
本机策略、路径、命令、桌面 opt-in、租约及审批仍在实际调用时检查。
Profile 选择不会默认勾选全部项目、写入、执行或桌面；原先由用户明确保存的
项目范围默认选项继续保留；OAuth 配对的可选工具权限不预勾选。查看或刷新结果不会转换已有连接的模式。

「CodePier 使用外部工具」位于独立的 MCP 网关入口：外部账号与已审阅工具
需要自己的明确授权，不会因为建立一个 Profile 而自动取得。

## 不把聊天当作安全边界

同一 ChatGPT 账号可能同时拥有多个连接。Profile 确保使用 A 凭据不能访问 B 未授权的项目，但**不能保证某个 ChatGPT 聊天或 Project 只能选择某一个连接**。

聊天标题、Project 名称、模型提供的 profile_id、workspace_id，以及 MCP 的 `?profile=coding` 都不是身份凭据。`?profile=coding` 只选择精简工具目录，与 Access Profile 完全无关。服务器只从经过认证的 Token 读取身份。

文件工具保留项目路径约束；完整 Shell、允许执行的本机任务、语言服务和桌面应用不是操作系统沙箱。需要跨项目强隔离时仍需使用独立 OS 用户、容器或虚拟机及相应凭据隔离。

## 身份和历史记录分开

`access_profiles.id` 使用随机、不可编辑、不可回收的 `prf_…` 标识。管理页支持创建、编辑、停用和重新启用，不提供删除后重用 ID。名称在同一 owner 内唯一。创建使用幂等键；更新使用乐观版本检查；更改均写入审计。

OAuth/PAT 的 `grants.profile_id` 绑定身份；固定模式使用 Profile 上限，角色模式绑定 `role_id` 并读取实时规则。原来的 `grant_id` 仍然拥有操作、工作流、审阅、浏览器租约和桌面会话。

**两个连接即使选同一个 Profile，也不会因此互读原 grant 的私有操作，或接管它的桌面会话。** 重新连接保持身份 ID，不等于重新连接后自动继承旧 grant 的历史。面板管理员仍可通过原管理接口查看记录。

## 旧数据兼容与升级

Hub 数据库增量迁移到 schema 7，包含 `access_profiles`、`access_roles` 及可空身份/角色绑定。旧 grant 默认保留 fixed 模式，不修改已有 grant 的 scopes、projects、Token、操作或 owner。迁移可以重复运行，不更换 `master.key`。

旧连接继续原样工作；其 `get_profile` 返回原 owner 的持久不透明账号 ID，不把每个旧 Token 伪装成不同的新 Profile。需要多个可辨识用途时，新建 Profile 并重新授权；不会静默将旧连接合并或重绑定。传统连接仍可使用原 PAT/OAuth 确认流程。

升级前备份 Hub 数据库和对应主密钥。新 schema 下已有 Profile 时，不要把旧 Hub 代码直接接回升级后的数据库；回退须使用配套的旧数据库备份。

## 授权期限

新建 PAT 和 OAuth 同意页默认 30 天，可明确选择无限期。无限期只取消连接的日历到期日，不绕过账号、角色、Profile、项目范围或撤销检查；OAuth access token 仍最多 1 小时，并保持 refresh token 轮换与重放撤销。

在「连接 → MCP 接入 → 修改授权期限」可为现有授权选择未来日期或无限期。缩短立即限制现存 access/PAT/refresh；延长不会恢复已消费的 refresh token，也不会创建或找回已经清理的凭据。修改已过期授权必须明确勾选恢复确认；若凭据已清理，需要重新连接。已撤销授权不能通过修改期限恢复。并发修改采用版本检查，并记录修改前后期限和恢复确认的审计。

升级新增独立期限表，不回填或更改旧凭据。旧 OAuth 授权保留原来的滚动刷新期限，直到用户明确编辑期限；新 OAuth 授权的有限期限从同意时计算。API 创建时省略 `days` 仍为 30 天，只有显式 `days: null` 才是无限期。编辑接口 `PUT /api/grants/{id}/expiration` 要求 `expires`（未来 Unix 秒或明确 null）、`expected_revision`，以及需要时的 `confirm_reactivate: true`；不可省略期限。该接口限定当前用户和空间，并保留 CSRF / Origin 检查。

无限期增加长期凭据泄露风险，请只在可信客户端使用；随时可手动撤销。

## API 和 MCP

管理 API 仅接受原面板管理员会话，写操作还要求原 CSRF / Origin 校验：

- `GET /api/access-profiles`、`GET /api/access-profiles/{id}`
- `POST /api/access-profiles`：label、scopes、projects 或 all_projects、enabled、可空 role_id、idempotency_key
- `PUT /api/access-profiles/{id}`：同上策略字段及 expected_version

OAuth 同意 `/api/oauth/requests/{id}/decide` 和 PAT 创建 `/api/grants` 可附加 `profile_id`、`profile_version`。绑定在同一个数据库事务中重新检查，过期页面、停用或跨 owner Profile 都会被拒绝。不能在 Token refresh 中切换 Profile。

`get_profile` 是空参数、只读、非破坏性、非外部副作用的已认证 MCP 工具，标记 `_meta["openai/profile"] = true`。成功响应使用标准 schema：

```json
{"id":"prf_<opaque persistent ID>","name":"CodePier","nickname":"NewAPI Dev"}
```

`structuredContent` 和 JSON 文本返回同一个对象。不接受 profile/account selector。错误通过 `isError` 和文字返回，不把错误伪装成 profile 对象。固定目录保留原工具集合；动态角色目录额外提供 devices_list 和 projects_create，完整与编码模式均支持。另保留原 app-only 工作区读取工具。

官方接口参考：<https://developers.openai.com/plugins/build/auth>。

## 授权上下文 v2：Profile 与任务委托是不同概念

`get_access_context()` 的 `access_profile_managed` 只表示当前凭据是否绑定 Access Profile。旧字段 `managed` 保留为兼容别名，并在输出 schema 中标记 deprecated；两个字段返回相同布尔值。`managed_field_meaning` 固定为 `access_profile_binding`。不要把任一布尔值解释成宿主消费者模式、是否拥有任务委托，或免除审批的许可。

响应还返回 `authorization_context_version: 2`、`server_version` 和 `authorization_domains`。前者用于识别此语义修复是否实际出现在响应中；`server_version` 只是响应代码的版本字符串，不证明客户端缓存的工具目录或 Git 提交已同步。

四个授权概念分别描述为：

- `access_profile`：凭据的访问 Profile 上限。
- `interactive_queries`：普通交互查询使用当前凭据与资源权限。
- `managed_tasks`：受管任务使用真实房主批准和当前工作租约。
- `host_approval`：宿主审批独立，CodePier 的上下文接口不作判定。

普通交互 `project_query`／`task_query` 的输入没有委托 ID 前置参数，仍检查凭据、项目和原操作可见性。已经交给受管任务的工作继续走原委托与租约链路；不能把它改用普通工具来规避原拒绝，也不能依据 `managed=false` 跳过任何校验。固定授权、动态角色和访问 Profile 状态均不等于任务执行模式。

### 定向动作诊断不是新的授权入口

普通项目工作不必先调用 get_access_context；该 v2 接口继续作为显式的连接级诊断，保留其必需 projects 与 managed 兼容字段。已有项目通过 project_query.open 直接进入；动作诊断使用 project_query.readiness 的 options.operation_kind（file_read/file_write/command_exec）。

诊断分别返回当前 CodePier 策略检查、Agent 时间点观察和调用平台决定。平台无可信反馈时为 not_observed；未知不等于批准、拒绝或需要再次确认。Agent 未升级、离线或映射已改变时不能用旧快照宣称所有检查完成。查询不会创建任务、批准或续租，具体操作仍逐次检查真实参数和适用任务约束。文件写入不因命令或电脑控制权限关闭而自动拒绝。

### 关联真实拒绝，而不是猜原因

新旧协议的工具调用结果在 `_meta["com.codepier/requestId"]` 返回与 `X-CodePier-Request-ID` 响应头一致的服务端生成编号；它只用于查找同一请求的诊断记录，不授予访问权限，也不是 `delegation_id`。旧版 `ping` 的空响应保持不变。

诊断保留固定白名单中的委托、批准和租约错误码，例如 `DELEGATION_NOT_FOUND`、`DELEGATION_GRANT_REQUIRED`、`WORK_LEASE_EXPIRED`；未知或任意文本仍归为 `OTHER`，不记录原始请求、令牌或正文。

遇到拒绝时保留原工具、参数、错误码、请求号和原操作号。宿主在请求到达 CodePier 前拦截时，CodePier 无法为该请求生成回执。没有请求号本身也不能证明请求未到达：响应丢失、旧客户端或元数据未展示同样可能导致看不到编号。不要以另一个入口或另一个项目成功代替原失败请求的验收。

## 验证

```bash
python -m pytest -q tests/test_access_profiles.py tests/test_continuous_access.py \
  tests/test_audit_api.py tests/test_audit_store.py tests/test_audit_runtime.py \
  tests/test_coding_workflow.py tests/test_bridge.py
python -m pytest -q tests/test_access_profiles_ui.py
```

UI 用真实临时 Hub/Agent、Chromium/WebKit、桌面/手机尺寸测试，不使用生产账号。需要显式使用本机 Chromium 时设置 `CODEPIER_TEST_CHROMIUM_EXECUTABLE`；只跑 Chromium 不能声称 WebKit 或真实 ChatGPT 已验收。测试结果应随实际提交记录。
