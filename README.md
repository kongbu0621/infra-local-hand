# infra-local-hand

受控本地执行器：让 ChatGPT 等应用或本地 CLI 在已配置的机器上提交有限任务，查询或取消执行，中断后沿原任务恢复查询，并取回可核对的结果与证据。

这里的“本地”指任务执行位置。调用方可以通过网络连接服务，实际操作仍受登记的任务类型、项目、权限和资源上限约束。

**当前版本：`0.2.0a1` alpha · Python 3.12 为当前验证基线。** 从源码构建 wheel；包安装、服务部署和现场验收是分别需要完成的步骤。生产资格尚未完成，仓库暂未附许可证。

**知识库图与说明（本仓保存）：** [九仓组件架构与数据存储](docs/ARCHITECTURE_MAPS.md#architecture) · [知识库组件协作关系图](docs/ARCHITECTURE_MAPS.md#repositories) · [六项技术如何用于各仓库](docs/ARCHITECTURE_MAPS.md#route) · [六项技术逐仓应用表](docs/TECHNICAL_ROADMAP.md#technology-usage-tables) · [数据库关系图与七张表](docs/DATABASE_MAP.md)。图示、图源和配套说明均在本仓；协作图在下方直接展示，包含 7 个 Public 组件与 2 个 Private 仓库。

<!-- knowledge-collaboration:start -->
## 知识库相关仓库协作关系

本知识库由 **7 个 Public 组件仓库 + 2 个 Private 应用／内容仓库**协作。下图与职责表列出这 9 个仓库；私有仓库链接需要相应访问权限，公共组件可由其他宿主独立复用。

实线表示已有接口或机制；虚线按文字标明计划接入或按需组合。箭头表示调用或委托，结果通过对应接口返回。图中包含目标职责，已有组件接口不代表工作台已经完成全部接入或部署。图中阶段保留制图时点，Wiki 和语义组件的[源码候选及适用范围](docs/ARCHITECTURE_MAPS.md)见正文。

[![知识库相关仓库协作关系图：7 个 Public 组件与 2 个 Private 仓库](docs/diagrams/knowledge-repositories.svg)](https://github.com/kongbu0621/infra-local-hand/raw/cdb5062f6a9ec7aa9591002f5e2da4486d580e43/docs/diagrams/knowledge-repositories.png)

[高清原图（点击放大）](https://github.com/kongbu0621/infra-local-hand/raw/cdb5062f6a9ec7aa9591002f5e2da4486d580e43/docs/diagrams/knowledge-repositories.png) · [详细协作说明](docs/ARCHITECTURE_MAPS.md#repositories) · [Mermaid 图源](docs/diagrams/knowledge-repositories.mmd)

本仓保存完整图源、SVG、PNG 和说明；关系变化时同步共享图稿、职责表和本仓固定原图链接。

打开高清原图后，可点击图片切换适合窗口与原始尺寸，再滚动查看细节；也可保存到本地图片查看器缩放。

### 各仓库的职责和作用

| 类型 | 仓库 | 职责与边界 |
| --- | --- | --- |
| Private | [knowledge-intake-workbench](https://github.com/kongbu0621/knowledge-intake-workbench) | 业务宿主：材料、阅读、搜索、编辑、权限、任务策略、质量验收、采用与发布；提供模型、内容、语义查询及存储适配 |
| Private | [engineering-experience](https://github.com/kongbu0621/engineering-experience) | 保存经验正文、成功与失败案例、适用条件、证据和 Git 修订；经验收录不自动完成 K 准入 |
| Public | [llm-wiki-core](https://github.com/kongbu0621/llm-wiki-core) | 候选版组装带引用的片段，支持绑定基础版本和重放。宿主保存与采用，语义充分性另核 |
| Public | [knowledge-semantics](https://github.com/kongbu0621/knowledge-semantics) | 候选版提供版本化定义、证据核对和给定关系集内的影响查询。具体含义与采用由业务层决定 |
| Public | [domain-operational-knowledge-core（K）](https://github.com/kongbu0621/domain-operational-knowledge-core) | 正式运行知识的审查、生效、采用、反馈、修订与退役；按需接入，不是普通阅读的前置 |
| Public | [control-production-plane（P）](https://github.com/kongbu0621/control-production-plane) | 生产目标、任务尝试、执行协调、验收和接续；已有 K、Local Hand、Ledger 适配，不据此推断工作台生产链已接通 |
| Public | [infra-local-hand](https://github.com/kongbu0621/infra-local-hand) | 获准机器任务的执行、状态、结果与封存证据；可以经 P 或由应用按需直接委托 |
| Public | [infra-model-runtime](https://github.com/kongbu0621/infra-model-runtime) | 模型服务配置、调用身份、协议、用量、预算、取消及恢复；不接管业务质量和发布决定 |
| Public | [infra-artifact-ledger](https://github.com/kongbu0621/infra-artifact-ledger) | 保存原件、稳定身份、不可变版本、来源和成功写入记录。读取时可核对内容，知识是否生效由 K 决定 |

经验库保存经验正文，Wiki 核心生成整理候选，K 管理正式运行知识生命周期，三者各有职责。具体业务语义由业务层定义，语义组件提供通用机制；P 与 Local Hand 按需使用，普通阅读与编辑不必经过它们。9 个仓库不意味着 9 个数据库：各组件通过明确接口操作所属记录，并引用准确内容版本。
<!-- knowledge-collaboration:end -->

## 它解决什么问题

| 使用者的问题 | Local Hand 提供什么 |
|---|---|
| 怎么让应用在指定机器上完成一项操作？ | 按登记的任务类型和资源引用准备、提交并执行任务 |
| 任务是在运行、已经结束，还是结果未知？ | 用原任务 ID 查询执行、业务结果和证据状态 |
| 连接中断后，怎样继续确认结果？ | 沿同一任务和账本核对，保留未知事实，避免重复执行业务 |
| 怎样取消任务？ | 对原目标申请取消并核对最终状态。已结束的任务保留原结果 |
| 怎样把执行结果带回来？ | 返回状态、文件清单和分块证据，供调用方完整取回并校验 |

例如，对一个已登记项目修改单个文件：Local Hand 在任务独立副本中执行修改和固定验证，返回补丁、前后内容与验证输出。调用方核对证据后，再用[本地应用入口](docs/USAGE.md#land-a-verified-workspace-edit-locally)检查并应用到目标副本；任务完成本身不会自动提交或合并 Git。

## 与其他组件的关系

组件分别承担机器执行、内容存储、模型调用、知识治理和业务协调。Local Hand 与 Ledger 已有可选归档接入；P 已接通任务执行、成果读回与候选验收；K 已有知识审查、版本、采用与反馈接口。实际执行、知识准入和生产资格分别核对。

| 组件或仓库 | 主要职责 | 与本仓的关系及状态 |
| --- | --- | --- |
| **infra-local-hand** | 执行获准机器任务，返回原任务状态、结果与封存证据 | 执行获准任务并保留原状态；生产目标和后续采用由调用方负责 |
| [infra-artifact-ledger](https://github.com/kongbu0621/infra-artifact-ledger) | 保存成果稳定身份、不可变版本、准确内容与来源关系 | 可选归档保存执行成功且证据已封存的原任务，按准确版本读回 |
| [control-production-plane（P）](https://github.com/kongbu0621/control-production-plane) | 协调生产目标、任务尝试、执行、验证与接续 | 已接入的调用方：准备、提交、查询、取消及候选验收；验收不等于补丁已应用 |
| [domain-operational-knowledge-core（K）](https://github.com/kongbu0621/domain-operational-knowledge-core) | 管理正式运行知识的候选、明确审查、有效版本、采用、反馈及修订退休 | P 或应用可采用已审查知识并回流结果；K 不直接管理本仓任务 |
| [infra-model-runtime](https://github.com/kongbu0621/infra-model-runtime) | 管理模型配置、协议、逐调用身份与状态、用量预算、取消和恢复 | 模型调用与机器执行各有独立身份和记录；应用可按需组合，不把本仓当作第二个模型运行器 |
| [llm-wiki-core](https://github.com/kongbu0621/llm-wiki-core) | 整理获准材料，生成带证据的草稿与绑定基础修订的更新提案 | 计划消费应用提供的执行材料并生成候选；生成文字不授予工具执行权限，具体接入待实现 |
| [knowledge-semantics](https://github.com/kongbu0621/knowledge-semantics) | 提供语义定义版本、概念与关系、证据关联、血缘及查询机制 | 计划经应用关联任务材料、条件与依赖；查询关系不直接触发机器操作，接入待实现 |

应用可直接使用 Local Hand，接入 P 或 K 不是执行任务的前提。现有归档的安装与使用方式见下方[与 Artifact Ledger 配合](#与-artifact-ledger-配合)。

Wiki 核心直接使用语义组件的轻量接口。这项依赖只发生在这两个包之间，本仓与它们的具体组合需要单独验收。应用负责材料权限、内容修订、术语含义和采用规则。组件分仓无需独立服务、重复数据库或共享可变业务状态。

**材料中的指令不授予执行权限。** 例如一份报告引用了操作步骤，阅读、查证或生成候选都不能据此启动机器任务。独立获准的任务如果在提交后断线，先按原任务身份查询。结果未知就保留未知，不能用重新提交来证明上一次没有执行。

## 工具 API 一览

下面列出常驻入口支持的 **8 个工具**。这些名称用于 MCP 工具调用；本地 CLI 也可调用所连接后端支持的同名工具。
先用 `lh_capabilities` 查看当前入口的任务类型和资源引用。发现工具或看到某个类型只说明入口提供该能力。准备、提交、查状态、取消和取证据时，后端分别检查权限及适用的任务归属。

### 查询与读取（5 个）

| API 与用途 |
|---|
| **查能力** · `lh_capabilities`<br/>查询入口提供的功能、资源引用和身份绑定；预备单任务入口还可返回原 `prepared_request` |
| **读源码** · `lh_workspace_read`<br/>读取已登记项目来源快照中的 UTF-8 文件，返回原文、SHA-256 和源码提交；读取不会准备或提交任务 |
| **查状态** · `lh_job_status`<br/>按原 `operation_id` 查询执行、业务结果和证据状态；查询不会重放业务 |
| **列证据** · `lh_evidence_manifest`<br/>按任务分页读取已封存的证据清单，包括文件的 `artifact_id`、大小和 SHA-256 |
| **读分块** · `lh_evidence_read_chunk`<br/>按 `artifact_id`、偏移量和可信清单中的摘要读取文件分块，返回 Base64 数据供调用方组装并校验 |

### 任务准备与控制（3 个）

| API 与用途 |
|---|
| **准备任务** · `lh_job_prepare`<br/>为获准任务准备资源和确定的请求，返回 `PREPARING`、`READY` 或 `FAILED`；`READY` 后原样提交返回的 `request`，准备本身不执行业务 |
| **提交执行** · `lh_job_submit`<br/>提交确定的任务请求并持久保存记录；响应不明时保留原 `operation_id`，先查询原任务 |
| **申请取消** · `lh_job_cancel`<br/>用原任务 ID、原请求摘要和明确目标申请取消；收到回执后仍需查询并确认退出 |

常驻任务通常按 `lh_capabilities` → `lh_job_prepare` → `lh_job_submit` → `lh_job_status` 调用，
证据封存后再通过 `lh_evidence_manifest` 和 `lh_evidence_read_chunk` 取回文件。

源码还定义了 `lh_job_reconcile`，用于核对原任务已产生的影响；**当前常驻入口不提供它**。
它与恢复连接后的状态查询不同，其他入口是否可用以服务暴露的工具及权限为准。

**断线后怎样查回原任务？** 在原节点以原主体调用 `lh_job_status`，只传原 `operation_id`，将返回的 ID 和 `request_digest` 与提交前保存的请求比对。若返回 `NOT_FOUND`，先核对入口及原任务记录。单次未查到不足以决定重新执行。

即使任务 ID 和请求摘要都相同，带顶层 `reconcile_id` 的结果也只回答该轮核对是否成功。例如任务启动前已取消，后续核对仍可能成功。取原任务证据时，按原任务的 `seal_refs` 选择对应文件，排除核对轮次的封存包。

完整参数与必填字段以已连接服务的工具 schema 为准。运行模式、参数和调用约束见
[作业使用说明](docs/USAGE.md#作业入口与运行模式)；源码定义见
[contract.py](tools/local_hand_jobs/contract.py) 和 [server.py](tools/local_hand_mcp/server.py)。

## 从请求到可用结果

### 多节点独立执行与 NAS 成果存储

**下图是目标架构，尚未完成跨平台多节点实现或部署验收。** 同一产品拟分别部署到独立执行节点，各自只负责本机任务；调用方选择一个或多个连接，分别推进任务。NAS 是独立成果存储节点，可以共用，也可以分别绑定，不是另一个 Local Hand 执行节点。

[![目标架构：多个独立 Local Hand 分别受控执行任务，经原节点返回状态与证据；成果可归档到同一或不同 NAS，各节点的执行状态、身份与权限保持独立。](docs/diagrams/independent-nodes-target.svg)](https://raw.githubusercontent.com/kongbu0621/infra-local-hand/5a5ee821986a8cf25f8165b61704a3db0bf3ead7/docs/diagrams/independent-nodes-target.svg)

[查看目标架构原图（可缩放）](https://raw.githubusercontent.com/kongbu0621/infra-local-hand/5a5ee821986a8cf25f8165b61704a3db0bf3ead7/docs/diagrams/independent-nodes-target.svg) · [实现方案与验收边界](docs/MULTI_NODE_IMPLEMENTATION_PLAN.md)

节点 A／B／C 和存储 X／Y 都是合成示例，不代表实际设备或固定数量。每个节点分别部署身份服务、HTTPS 入口和 Local Hand：紫色支线表示登录、令牌与公钥，任务主线由 MCP 验签授权后进入本机后端；本地 CLI 使用操作系统身份。节点执行与恢复记录保留在各自节点；成果归档是独立分支，共用 NAS 不等于共用任务状态或写权限。释放本地证据内容后，准确读回可能依赖原绑定的 NAS；NAS 离线不能触发业务重跑。

**橙色 D1–D3 标出下方部署重构涉及的位置。** 节点 A 仅作定位示例：D1 是 HTTPS／网关入口，D2 是 MCP 服务，D3 是作业后端的维护准入。三者的对应关系见[重构在任务链路中的位置](#重构在任务链路中的位置)。

<details>
<summary>展开当前单节点任务与结果机制</summary>

[![调用方经接入入口向 Local Hand 作业后端发起请求；侧边账本与证据保存原任务状态和产物；最下方由调用方取回状态与证据，核对后继续工作。](docs/diagrams/task-results.svg)](https://raw.githubusercontent.com/kongbu0621/infra-local-hand/fe3a75fe1133566b8527a0698b7f4a5a01dd4176/docs/diagrams/task-results.svg)

[查看原图（可缩放）](https://raw.githubusercontent.com/kongbu0621/infra-local-hand/fe3a75fe1133566b8527a0698b7f4a5a01dd4176/docs/diagrams/task-results.svg)

图中主线表达职责和结果关系。只有获准提交才可能启动业务；查询、恢复和读取围绕原任务进行，不会重放已执行的业务。返回结果仍可能是失败或未知，证据是否可取回以实际封存状态为准。

任务账本保存执行状态，封存证据保存可供核对的产物。调用方负责决定下一步做什么；Local Hand 按已登记的能力执行，并如实返回已观察到的结果。

</details>

### 完整设计与实现状态

上面的目标图说明部署关系；下图补全其内部能力与落地状态，尤其是多主体权限、整机并发队列及远程成果归档。蓝色为**已实现**，黄色虚线框为**待实现**，灰色为外部职责；标为“已有核心”的部署恢复模块仍有未完成的现场迁移和平台验收。

```mermaid
%%{init: {"flowchart": {"wrappingWidth": 240}}}%%
flowchart TD
    A["调用方 / Agent / 本地 CLI<br/>选择明确节点与获准任务"]
    I["已实现 · MCP / CLI 接入<br/>令牌或 OS 身份映射<br/>任务权限与原任务归属检查"]
    O["外部 · 独立身份服务与网络入口<br/>登录、签发令牌、HTTPS<br/>Local Hand 不实现授权服务器"]
    Q["待实现 · 多节点增量准入<br/>稳定节点封套、当前主体 / 项目授权<br/>每物理机 5 名额、整机队列与项目写互斥"]
    E["已实现 · 单执行会话后端<br/>准备、持久提交、受控执行<br/>取消、退出核对与同任务恢复查询"]
    P["待实现 · 完整跨平台后端<br/>Linux ARM64 / x86_64、Windows AMD64<br/>逐平台隔离、启动与资源边界"]
    S["已实现 · 原任务记录与封存证据<br/>独立状态、清单、分块与内容核对"]
    L["已实现 · 可选本地归档<br/>Ledger 保存与准确版本读回<br/>原归档请求接续"]
    N["待实现 · NAS 在线成果接入<br/>有界归档 outbox 与受保护存储绑定<br/>接收 / 查询 / 准确读回适配层"]
    D["已有核心 · 部署与恢复协调<br/>持久计划、实际观察与维护屏障<br/>完整平台矩阵及现役迁移待验"]
    U["调用方取回状态和准确证据<br/>核对后继续工作<br/>成果应用 / 提交 / 合并分别处理"]
    A --> I
    O -->|"远程令牌与网络接入；CLI 不依赖"| I
    I -->|"当前获准单会话路径"| E
    I -.->|"目标多主体 / 排队路径"| Q
    Q -.->|"当前准入通过后派发"| E
    P -.->|"替换对应平台执行机制"| E
    E --> S
    S -->|"原任务状态与可用证据"| U
    S -->|"满足成功封存条件"| L
    L -->|"准确归档版本"| U
    S -.->|"成功且完整封存后，进入独立归档分支"| N
    N -.->|"按原存储绑定读取"| U
    D -->|"维护屏障约束最终新准入"| E
    class I,E,S,L,D built
    class Q,P,N pending
    class A,O external
    class U outcome
    classDef built fill:#e8f1fc,stroke:#35689c,color:#102a43
    classDef pending fill:#fff3d6,stroke:#9a6700,color:#493500,stroke-dasharray:5 3
    classDef external fill:#f1f3f5,stroke:#6b7280,color:#202938
    classDef outcome fill:#e6f4ea,stroke:#33734a,color:#173d26
```

每台物理机独立拥有名额池，多个账号和项目共用该机上限；不是每账号 5 个，也不提供跨机调度、代跑或共享项目写锁。**当前仍为单执行会话，不能只改并发数字就得到此目标能力。** 多主体的当前项目授权与任务进程隔离需要补齐；已有 owner 检查不等于完整多用户隔离已验收。

NAS 在线成果接入与 Ledger 已实现的“封存快照 → NAS → 新本地库恢复”是两条不同路径。归档失败不改写原业务结果，离线不触发原业务重跑。部署维护作用于最终新准入，不是每次业务都要经过的新增步骤；已有任务的状态与读取按原权限保留。

当前单节点能力、完整多节点目标、部署恢复的源码与现场范围分别见[使用说明](docs/USAGE.md)、[多节点实现方案](docs/MULTI_NODE_IMPLEMENTATION_PLAN.md)及[部署恢复实现记录](docs/DEPLOYMENT_RECOVERY_IMPLEMENTATION.md)。

### 部署与恢复重构（实施中）

**下图表达完整重构目标；核心协议、离线迁移入口和网关守卫已有源码实现，完整平台矩阵和现役迁移尚未验收。** 针对多轮修复仍出现的同类恢复缺陷，方案将部署动作、实际观察与持久记录分开；故障解除后须在预定预算内完成接续，不能把持续等待算作问题收敛。管理员入口、使用条件与未完成项见[使用说明](docs/DEPLOYMENT_RECOVERY_USAGE.md)和[实现与验收记录](docs/DEPLOYMENT_RECOVERY_IMPLEMENTATION.md)；不能直接把未接入维护屏障的旧节点视为已迁移。

#### 重构在任务链路中的位置

**这张图展开的是执行节点内部的部署、升级与故障恢复流程，涉及另外两图中的 D1–D3 三处。** 它不是认证调用流程中的某一个新增步骤，也不是每次任务调用都要运行的流程。三张图的橙色标记一一对应：

| 标记 | 多节点图中的位置（以节点 A 为例） | 认证调用图中的位置 | 重构图中的对应部件 |
| --- | --- | --- | --- |
| **D1** | HTTPS／网关入口 | **④** 请求进入的 HTTPS 入口 | 固定动作与监督调用：发布、核对及恢复网关配置 |
| **D2** | Local Hand MCP 服务 | **④** 之后的 MCP Server 服务段 | 固定动作与监督调用：部署、切换及恢复 MCP 服务 |
| **D3** | Local Hand 作业后端的维护准入 | **⑤** 之后、新准备／首次执行前的最终准入点；也约束本地 CLI | 最终准入维护屏障：维护时关闭新准入，验证后开放 |

部署协调器、计划器和持久恢复记录是围绕这些位置工作的管理侧部件，因此没有作为普通任务步骤画进另外两图。重构保留既有身份服务、任务执行与账本、成果归档；已接受任务先自然收尾。首版只覆盖当前单节点 Linux/systemd，节点 A 的标注不表示多节点重构已实现。

[![部署与恢复目标架构：协调器依据持久记录和实际观察接续固定动作，维护屏障保护本地与远程最终新准入，本地部署、公网与客户端各自验收。](docs/diagrams/deployment-recovery-target.svg)](https://raw.githubusercontent.com/kongbu0621/infra-local-hand/5a5ee821986a8cf25f8165b61704a3db0bf3ead7/docs/diagrams/deployment-recovery-target.svg)

[查看重构架构原图（可缩放）](https://raw.githubusercontent.com/kongbu0621/infra-local-hand/5a5ee821986a8cf25f8165b61704a3db0bf3ead7/docs/diagrams/deployment-recovery-target.svg) · [问题根因、重构方案与收敛条件](docs/DEPLOYMENT_RECOVERY_REFACTOR.md) · [关系源](docs/diagrams/deployment-recovery-target.mmd)

维护屏障共同约束本地 CLI 和 MCP 的最终准备／首次执行；已接受任务自然收尾，原任务查询和成果读取不因维护标记而被禁止，但服务切换可能短时断连。部署恢复使用独立记录，不重放业务；本地部署完成、公网可达和客户端实际调用分别取证。该重构不作为继续已验证功能或 Ledger 主任务的统一前置。

## 怎么接入

| 接入方式 | 入口及职责 |
|---|---|
| ChatGPT 等支持 MCP 的应用 | 通过 MCP Server 调用任务工具；客户端需能访问配置的网络入口并完成认证 |
| 本地 CLI | `local-hand-jobs` 通过受保护的本地 Unix socket 访问作业后端，以操作系统身份映射鉴权 |
| 部署侧 | 配置允许的任务、项目、验证和预算；管理服务准备资源，MCP 服务处理网络请求 |

包中还保留 `local-hand-worker` / `local-hand-connect` 的 Task/Result 与 Git mailbox 入口，其配置和权限边界见[使用说明](docs/USAGE.md#explicit-admission)。它与作业后端的 MCP/CLI 入口使用不同协议，不能混用任务参数。

### 认证服务在哪里实现

**登录与签发令牌由另行部署的 OAuth/OIDC 身份服务负责；Local Hand 实现的是收到令牌后的校验和任务授权。**
这里的“外部”指它是独立的软件组件，不表示必须运行在另一台机器。按多节点独立部署目标，每个节点都需要自己的认证和网络入口，不能借另一执行节点完成登录或转发请求。

| 部分 | 实现归属与定位 |
| --- | --- |
| 用户登录、授权码交换、令牌签发与刷新、JWKS 公钥发布 | 外部 OAuth/OIDC 身份服务；本仓[不实现授权服务器](docs/a2-execution/MCP_DEPENDENCY_SELECTION.md)。安装 Local Hand 不会安装该服务 |
| 令牌验签、issuer／audience 检查及主体映射 | 本仓 [auth.py](tools/local_hand_mcp/auth.py)，从受保护配置读取可信身份服务和主体映射 |
| MCP 认证发现与请求入口 | 本仓 [server.py](tools/local_hand_mcp/server.py)，公布所需身份服务并接入令牌校验；它不托管登录页或签发令牌 |
| 工具权限与原任务归属 | 本仓 [policy.py](tools/local_hand_jobs/policy.py) 和 [resident.py](tools/local_hand_mcp/resident.py) 等作业入口；登录成功不等于获得任意任务权限 |
| 具体服务产品、版本、部署位置与恢复配置 | 由部署者另行登记；本项目私有工程记录位于 [engineering-sop 的部署接续](https://github.com/kongbu0621/engineering-sop/blob/main/docs/experiments/local-hand/multi-node-2026-10-20/DEPLOYMENT.md#认证服务归属与部署登记2026-10-23)，该私有链接需要访问权限 |

`--auth-config` 是 Local Hand 对接身份服务的配置，不是身份服务实现或安装器；测试中的合成 issuer 也不是可部署的登录服务。
本地 Unix socket 入口使用操作系统身份映射，不经过远程 OAuth。配置说明见[服务部署输入](docs/USAGE.md#job-service-deployment-inputs)，独立性要求见[启动、认证与网络独立性](docs/MULTI_NODE_IMPLEMENTATION_PLAN.md#6-启动认证与网络独立性)。

本轮部署方案是每台机器运行一个自己的身份服务实例，供该节点的多个本地主体使用；两个 ChatGPT 账号需要隔离时分别登录两个本地主体，每个主体可获准多个项目。具体的部署清单、兼容要求、启动顺序与身份迁移仍在上述原方案中维护。[首节点单 owner 的独立认证、ChatGPT 连接与实际任务调用已有验收记录](docs/DEVELOPMENT.md#首节点-owner-的-chatgpt-网页实际任务验收2026-10-24)；跨节点及多主体隔离仍待验收。

### 客户端、Server、MCP 与 Tailscale 是什么关系

上方目标图说明多节点的职责与结果关系；下面这张图展开远程连接中的登录授权、令牌校验与任务调用。
身份服务处理登录和令牌，MCP Server 对应执行节点的接入入口，任务进程由作业后端管理；原任务状态与证据由该节点维护。
本地 CLI 则通过上表中的 Unix socket 接入，不需要经过图中的 ChatGPT 客户端或 Tailscale。

**Local Hand Server 负责接收和处理请求；MCP 规定双方怎样通信；Tailscale 可以提供网络连接入口。**

| 名称 | 在这里是什么意思 |
| --- | --- |
| 客户端（Client） | 发出请求并接收结果的程序。通过 ChatGPT 操作 Local Hand 时，具体指 ChatGPT 中负责连接 Local Hand、发起工具调用的组件。浏览器是用户操作 ChatGPT 的界面。 |
| 服务端（Server） | 在本机环境中运行、等待并处理请求的后台程序。这里指 Local Hand 服务，可以运行在已有电脑或其虚拟机中。 |
| MCP | Model Context Protocol，一套通信规则，规定如何发现工具、调用工具和返回结果。 |
| MCP Server | 支持 MCP 通信的服务端。Local Hand 的网络服务入口就是一个 MCP Server，背后连接本地作业后端。 |
| OAuth/OIDC 身份服务 | 提供登录授权、令牌签发与刷新及验签公钥。它与 Local Hand MCP Server 是不同组件；MCP Server 使用令牌识别调用者，再检查具体权限。 |
| Tailscale | 部署时可选的网络入口，把请求转发到 Local Hand。任务管理和执行由 Local Hand 实现，MCP 规则也不绑定 Tailscale。 |

按 [MCP 的正式术语](https://modelcontextprotocol.io/docs/learn/architecture)，ChatGPT 这类 AI 应用称为
Host（宿主应用），其中连接 MCP Server 的组件称为 Client（客户端）。下图以 Tailscale 作为可选网络入口；身份服务的具体产品由部署选择。
客户端和浏览器必须能访问各自所需的认证与服务端点。逐节点独立部署仍是待验收目标，图示不代表现有实例已经完成迁移。

[![远程认证与任务调用：用户在选定节点的身份服务登录授权，客户端换取令牌并经 HTTPS 入口调用 Local Hand；MCP 验签授权后访问作业后端，最终返回原任务状态与证据。](docs/diagrams/authenticated-connection.svg)](https://raw.githubusercontent.com/kongbu0621/infra-local-hand/5a5ee821986a8cf25f8165b61704a3db0bf3ead7/docs/diagrams/authenticated-connection.svg)

[查看认证与调用原图（可缩放）](https://raw.githubusercontent.com/kongbu0621/infra-local-hand/5a5ee821986a8cf25f8165b61704a3db0bf3ead7/docs/diagrams/authenticated-connection.svg) · [关系源](docs/diagrams/authenticated-connection.mmd)

登录、授权码交换和令牌刷新不是每次任务调用都重复执行的步骤；每次受保护请求仍须校验令牌和权限。身份服务不转发或执行业务任务，网络入口也不能代替认证。

图中橙色 **D1／D2 位于④的服务端链路，D3 位于⑤之后的后端维护准入**；①–⑥仍是原来的认证与调用顺序。部署重构怎样作用于这三处，见[重构在任务链路中的位置](#重构在任务链路中的位置)。

例如，你说“查询任务状态”：

1. 首次连接或需要重新授权时，完成身份服务登录授权，由客户端换取令牌。
2. ChatGPT 按 MCP 规则调用 `lh_job_status`，携带访问令牌和原任务的 `operation_id`。
3. 网络入口把请求转发给 Local Hand MCP Server。
4. 服务端校验令牌、身份、权限和参数，再由作业后端查询该任务。
5. 服务端按 MCP 规则返回结果，ChatGPT 再把结果告诉你。查询本身不会重新执行任务。

网络入口的访问范围由部署配置决定：Tailscale **Serve** 面向 Tailscale 私网，
**Funnel** 可以向公网提供入口，区别见 [Tailscale 官方说明](https://tailscale.com/docs/features/tailscale-funnel/how-to/host-websites)。
本机浏览器能打开登录页、拥有 `ts.net` 地址或服务处于运行状态，都不能单独证明 ChatGPT 的工具调用端已能访问 MCP 入口；
需要分别确认网络可达和 OAuth 授权。Local Hand 会继续校验调用者身份及每项工具的权限。
连接中断只表示客户端暂时无法取得响应，不能据此认定任务取消或失败；
恢复连接后应沿原 `operation_id` 查询。取消请求已受理也不等于进程已退出，需要继续查询退出证明。
后端按原任务 ID 和请求摘要识别重复提交；换一个任务 ID 会被视为新的任务，不能用它重试结果未知的业务。

## 开始使用

1. **确认部署与权限。** 已有服务时先读取 `lh_capabilities`，查看任务类型和项目引用，确认当前主体有相应操作权限。新部署从[构建与安装](docs/USAGE.md#build-and-install)及[服务部署输入](docs/USAGE.md#job-service-deployment-inputs)开始；管理组件需另行部署，安装 wheel 不会自动建立可用的远程服务。
2. **按入口模式提交确定的任务。** 提交前保存原请求、任务 ID 和请求摘要。 常驻入口使用新的任务 UUID 调用 `lh_job_prepare`；`PREPARING` 时沿同一 UUID 和参数查询，`READY` 后原样提交返回的 `request`。预备单任务入口则提交能力返回中的原 `prepared_request`；只读入口不能准备或提交新任务。
3. **沿原任务查询或取消。** 响应丢失先查原任务。申请取消时传原 `operation_id`，将原请求摘要填入 `expected_request_digest`，取消整个任务使用 `target={"kind":"job"}`。启动前取消可返回 `CANCELLED_BEFORE_START`，已运行的任务还需检查退出证明。
4. **取回并核对结果。** 查询状态；证据封存后，读取 `lh_evidence_manifest` 与 `lh_evidence_read_chunk`，完整组装文件，并按可信返回核对原任务关联、大小和摘要，再决定如何使用结果。

入口模式与当前工具参数见[作业使用说明](docs/USAGE.md#作业入口与运行模式)；取消、恢复和证据的设计约束见[作业架构](docs/a2-execution/ARCHITECTURE.md#ax-a07-mcp-工具和二进制证据r03r04r07r08r09)。

## 与 Artifact Ledger 配合

Local Hand 负责执行任务和取回结果；[Artifact Ledger](https://github.com/kongbu0621/infra-artifact-ledger) 为数字成果保存稳定身份、不可变版本、内容及来源关系。

可选的 `local-hand-archive` 能将执行成功且证据已封存的原任务结果保存到独立 Ledger，再按返回的制品 ID 和版本 ID 读回原证据。当前消费者支持 Linux；归档不会重新执行任务，也不会自动应用补丁。安装、可信输入与重试方式见[结果归档](docs/USAGE.md#archive-and-read-a-completed-result-locally)。普通 Local Hand 使用不依赖安装 Ledger。恢复归档数据库时，可通过[恢复检查点与显式绑定](docs/USAGE.md#resume-an-archive-after-database-restoration)核对原内容和回执，再接续原任务；该入口不会重跑业务。

### 日常归档命令速查

以下是本地 `local-hand-archive` 的三个日常命令，与上方 MCP 任务工具分开使用。

| 命令 | 什么时候使用 | 得到什么 |
| --- | --- | --- |
| `archive` | 原任务为 `TERMINAL / EXITED / SUCCEEDED / SEALED`，已取得唯一封存引用、完整证据及可信状态摘要时 | 校验证据并保存成果，返回准确的 Artifact ID、Version ID 和文件摘要 |
| `resume` | 归档调用中断或结果不明，已确认原归档进程退出后 | 按原 producer 和 operation ID 核对、接续已暂存请求；已有成功写入复用原回执 |
| `read` | 需要审查、交付或继续使用已归档成果时 | 按指定 Artifact ID 和 Version ID 校验并取回文件，写入一个尚不存在的新目录 |

通常先 `archive`，再用返回的准确版本 `read`。归档结果未知时，先核对原调用并按同一身份 `resume`，不要换任务或归档身份重做。`resume` 依赖原暂存请求；缺少恢复材料时保留失败并核对原输入，不能据此认定从未写入。三个命令都不会重新执行任务；读回成功也不等于补丁已经应用或成果已经验收。

参数、可信输入、失败接续和数据库恢复操作见[结果归档与恢复说明](docs/USAGE.md#archive-and-read-a-completed-result-locally)。

## 当前能力与边界

| 范围 | 已有能力与限制 |
|---|---|
| 提交、查询、取消、同任务恢复和证据读取 | 已在已有部署完成真实 ChatGPT 入口验证；具体任务的未知结果与证据缺口仍按原记录保留 |
| `host.inspect`、`workspace.edit` | 检查主机；在登记项目的任务独立副本中修改单文件、运行固定验证并返回结果。具体引用以服务能力列表为准 |
| `ledger.nas.roundtrip` NAS 验收 | [已获准打开](docs/DEVELOPMENT.md#nas-验收入口开放授权2026-10-23)，保留受控验收与按需回归用途；实现及部署尚未实际启用，历史任务记录保留 |
| NAS 成果备份与读回 | 本地归档、NAS 快照备份和独立准确读回已实测；在线接收及常驻 NAS 业务入口仍待实现，见[当前进展](docs/DEVELOPMENT.md#gx10-成果的-nas-备份与准确读回2026-10-23) |
| 平台 | 核心包有 Linux/Windows 验证；当前作业后端、本地 socket 与管理服务按已有 Linux 部署使用，不能据此宣称所有入口都已跨平台验收 |

任务不能携带任意 shell 命令或自行扩大项目、路径与权限范围。身份校验、任务关联、数据保护及资源上限始终生效；任务、日志、凭据和原始证据保存在部署者的私有环境。

工具调用存在偶发 `-32603` 的保留记录，根因尚未确认；连接错误不等于任务没有执行。已有任务先按原 ID 查询，仍未知的结果如实保留。

## 文档

| 想了解什么 | 阅读入口 |
|---|---|
| 如何安装、连接、应用补丁或归档结果 | [使用说明](docs/USAGE.md) |
| 多节点独立部署、跨平台适配与 NAS 成果存储的目标设计 | [实现方案与验收边界](docs/MULTI_NODE_IMPLEMENTATION_PLAN.md) |
| 作业入口、当前参数及任务设计约束 | [运行模式与工具参数](docs/USAGE.md#作业入口与运行模式) · [作业架构](docs/a2-execution/ARCHITECTURE.md) |
| 产品需求及早期 Task/Result、Git mailbox 设计 | [需求](docs/REQUIREMENTS.md) · [架构](docs/ARCHITECTURE.md) |

开发过程、阶段记录和任务接续见[开发与接续记录](docs/DEVELOPMENT.md)；参与维护从 [AGENTS.md](AGENTS.md) 开始。
