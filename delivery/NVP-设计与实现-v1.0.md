# NVP（Nova 包管理器）设计与实现

产品版本 0.1.2 ｜ 文档版本 1.0 ｜ 基线提交 40d57a1 ｜ 2026-12-12

## 目录

1. 概述
2. 总体设计
3. 包模型与清单
4. 依赖解析与锁
5. 来源、完整性与缓存
6. 构建编排
7. 链接集成
8. Native 包
9. 安全设计
10. 实现与测试
附录 A 错误码

## 1. 概述

### 1.1 背景

Nova 语言工具链由 NVC、LLVM 18 backend、NVLD、SDK 与 Runtime 等组件构成。NVC 负责语言前端、IR 与 ABI 声明，backend 负责目标代码生成，NVLD 负责最终符号解析、重定位与可执行文件发布。随着项目规模扩大和多包协作增加，需要一层独立的包管理器统一项目清单、依赖版本、来源完整性、缓存和构建编排。

NVP 作为该层组件实现，为 Nova 项目提供从依赖声明到可执行文件生成的完整链路。NVP 关注“把哪些源码、以什么顺序、交给哪些工具、如何验证结果”，将包管理与构建编排从编译器和链接器中独立出来。

### 1.2 系统定位

NVP 是 Nova 工具链中的包管理器与构建编排器。它把 Nova 源码、依赖和工具链组织成可复现的构建：解析并锁定依赖，校验来源与缓存，按显式目标调用 NVC、LLVM 18 backend 和 NVLD。

NVP 聚焦于包与构建编排；Nova 语言语义由 NVC 负责，目标代码由 backend 生成，最终链接由 NVLD 完成。包管理器、编译器、后端和链接器之间通过显式文件格式、命令行参数和 JSON 协议协作，各组件职责清晰。

### 1.3 设计目标与原则

| 原则 | 设计含义 |
|---|---|
| 声明优先 | 构建只使用清单、锁文件和显式工具参数 |
| 确定性 | 相同清单、锁、源码、工具链与目标配置产生相同的依赖图和产物身份 |
| 完整性 | 归档、源树、缓存和工具二进制均通过 SHA-256 校验 |
| 最小权限 | 默认离线、默认不执行包脚本，联网与 Native 编译通过显式开关开启 |
| 阶段隔离 | 解析、获取、校验、编译、链接分别有独立状态和错误上下文 |
| 显式诊断 | 工具路径、能力协商和协议状态均通过分类错误码报告 |
| 规范边界 | Nova 语言规则由 NVC 定义，NVP 只组织输入和产物 |

### 1.4 实现范围

| 项目 | 实现内容 |
|---|---|
| 实现语言 | Python 3.11+，标准库 |
| 目标平台 | `x86_64-unknown-linux-gnu` |
| Runtime ABI | `nova-runtime-v1` |
| 锁格式 | format 2 |
| registry | 本地 format 1 JSON index |
| Git 来源 | HTTPS 固定 commit 或 `file://` |
| 项目形态 | 单包、workspace 多成员 |
| 构建模式 | 非链接构建、显式 `--link` executable pipeline |
| NVC 对象协议 | `nvc-nova-2.0-elf-v1` |
| Backend | Nova LLVM 18 backend |
| Native | `.novai` 检查、C/C++ 目标编译、对象缓存 |
| 发布 | 本地 registry 归档与 index 更新 |

### 1.5 术语

| 术语 | 说明 |
|---|---|
| 清单（manifest） | `nvp.toml`，描述包、构建、依赖、registry、Native 与 workspace |
| 锁文件（lockfile） | `nvp.lock`，固定解析结果、来源与摘要 |
| 工作区（workspace） | 根包加多个成员目录，共享依赖图与锁文件 |
| registry | 本地 `format: 1` JSON index 与归档目录 |
| 内容寻址缓存 | 以 SHA-256 或完整输入身份定位缓存条目 |
| IR | NVC 生成的中间表示 |
| lowering manifest | NVC 生成的构建元数据，`*.ll.json` |
| ABI declarations | Nova 依赖导出接口声明，供 object binder 使用 |
| object binder | NVLD 提供的对象绑定工具，按 Runtime interface 绑定依赖对象 |
| capabilities | NVLD 通过 `--capabilities` 声明的目标、ABI、Runtime 与扩展能力 |

## 2. 总体设计

### 2.1 系统上下文

```mermaid
flowchart LR
  Dev[开发者 / CI] --> NVP[NVP 包管理器]
  NVP --> Manifest[nvp.toml / nvp.lock]
  NVP --> Cache[内容寻址缓存]
  NVP --> NVC[NVC 编译器]
  NVC --> Backend[LLVM 18 Backend]
  NVP --> NVLD[NVLD 链接器]
  NVP --> SDK[SDK / Runtime Interface]
  NVC --> NVLD
  Backend --> NVLD
  NVLD --> Exe[可执行文件]
```

NVP 的输入包括项目清单、锁文件、来源（path、registry、Git）、工具链路径、SDK 与 Runtime interface。输出包括解析图、锁文件、IR、lowering manifest、对象文件、构建报告和最终可执行文件。

### 2.2 总体架构

```mermaid
flowchart TD
  A[项目清单 nvp.toml] --> B[解析依赖]
  B --> C[生成或校验 nvp.lock]
  C --> D[获取来源并校验]
  D --> E[内容寻址缓存]
  E --> F[按拓扑顺序构建]
  F --> G[NVC 生成 IR 与 manifest]
  G --> H[Backend 生成对象]
  H --> I[NVLD 对象绑定与链接]
  I --> J[构建报告 nvp-build.json]
```

架构按逻辑职责划分为 CLI、清单与包模型、版本与解析、锁与来源、安全与缓存、Nova 构建、NVLD 链接、Native、报告与运行。逻辑模块之间通过数据契约连接，不共享可变全局状态。

### 2.3 模块划分

| 模块 | 主要职责 |
|---|---|
| CLI 与命令层 | 参数解析、命令分派、退出码与用户诊断 |
| 清单与包模型 | 严格 TOML 校验、包身份、源目录与模块发现 |
| 版本与解析 | SemVer、依赖遍历、冲突/循环检测、workspace |
| 锁与来源 | format 2 锁、本地 index、固定 commit、来源完整性 |
| 安全与缓存 | tar 边界、SHA-256、原子发布、并发与缓存恢复 |
| Nova 构建 | NVC/backend 编排、依赖顺序、IR/manifest/对象 |
| NVLD 链接 | 能力协商、SDK/Runtime 校验、对象绑定与响应验证 |
| Native | `.novai` 检查、C/C++ 编译、头文件依赖与对象缓存 |
| 报告与运行 | 机器可读报告、阶段与错误状态、新鲜产物验证 |

模块依赖方向：

```mermaid
flowchart TD
  CLI --> Manifest
  CLI --> Resolver
  Resolver --> SemVer
  Resolver --> Lock
  Resolver --> Sources
  Resolver --> Cache
  CLI --> Build
  Build --> Cache
  Build --> Bridge[backend_bridge.py]
  CLI --> Native
  Native --> Cache
  CLI --> Linker
  Linker --> BIND[NVLD object binder]
  CLI --> Report
```

### 2.4 端到端流程

1. **解析**：读取并校验 `nvp.toml`，读取或生成 `nvp.lock`，深度优先访问 path、registry、Git 依赖，检测循环、冲突和身份不一致，生成 `ResolvedGraph`。
2. **获取与校验**：path 依赖做边界和内容校验；registry 读取本地 index 并校验归档 SHA-256；Git 固定完整 commit，在隔离环境归档并复用同一套安全检查。
3. **缓存**：来源缓存以归档摘要寻址；构建产物缓存以完整输入身份寻址，命中时恢复并复核，否则进入编译。
4. **构建**：按拓扑顺序调用 NVC 生成 IR 与 lowering manifest；提供 backend 时通过 `backend_bridge.py` 生成对象；写入构建报告。
5. **链接**：显式 `--link` 时查询 NVLD capabilities，校验 SDK 与 Runtime interface，为 Nova 依赖生成并绑定对象，调用 `nvc --emit=exe`，验证最终 JSON 响应与产物摘要。
6. **运行**：`nvp run` 读取本次构建报告，校验可执行文件 SHA-256，以 argv 启动程序并转发退出码。

### 2.5 关键设计决策

| 决策 | 理由 |
|---|---|
| 显式工具链 | target、ABI、编译器、backend、NVLD、SDK 均由清单或命令行指定，构建结果可复现 |
| 单一版本解析 | 同一包名在依赖图中只保留一个版本，依赖图封闭且可审计 |
| 锁与来源分离 | 锁文件固定解析结果和摘要，来源可以是 workspace、path、registry 或 Git |
| 内容寻址缓存 | 缓存条目由完整输入身份定位，工具或源码变化会使缓存自然失效 |
| 构建与链接分阶段 | 默认完成 IR/manifest/对象准备，链接通过显式 `--link` 和完整工具链开启 |
| 机器可读报告 | `nvp-build.json` 记录工具、输入、缓存与产物摘要，支持审计和自动化 |

## 3. 包模型与清单

### 3.1 项目、包、模块

- **项目（project）**：包含根目录 `nvp.toml` 的工作树。
- **包（package）**：具有名称、版本、edition 和 kind 的目录，是依赖解析和锁定的基本单位。
- **模块（module）**：一个 `.nova` 文件对应一个模块；NVP 递归收集 `src/` 下全部 `.nova` 文件并按路径排序交给 NVC。

包依赖图由 NVP 解析，源码中的 Nova `import` 关系由 NVC 处理。两者分别对应包级依赖和模块级引用，边界清晰。

### 3.2 清单结构

`nvp.toml` 顶层支持 `[package]`、`[build]`、`[dependencies]`、`[registries]`、`[native]` 和 `[workspace]`。未知字段在解析阶段给出诊断，避免拼写错误被忽略。

| 表 | 字段 | 说明 |
|---|---|---|
| `[package]` | `name` | 必需；匹配 `[A-Za-z_][A-Za-z0-9_]*` |
| `[package]` | `version` | 必需；SemVer 2.0 |
| `[package]` | `edition` | 当前支持 `nova-2` |
| `[package.targets]` | `main`、`library` | 可选相对路径 |
| `[build]` | `target`、`abi` | 可选；与命令行构建 profile 一致 |
| `[dependencies]` | 依赖名对应版本字符串或来源表 | 版本、path、registry、git、rev、kind |
| `[registries]` | registry 名对应 `{ index = "相对路径" }` | 本地 index |
| `[native]` | `interface`、`compiler`、`standard`、`target`、`abi`、`sources`、`include_dirs` | Native 包元数据 |
| `[workspace]` | `members`、`default_members` | 成员目录与默认构建成员 |

最小清单示例：

```toml
[package]
name = "demo"
version = "0.1.0"
edition = "nova-2"

[package.targets]
main = "src/main.nova"

[build]
target = "x86_64-unknown-linux-gnu"
abi = "nova-runtime-v1"
```

### 3.3 包身份与源树摘要

`Package` 是解析后的包视图，包含：

- 身份：`name`、`version`、`edition`、`kind`；
- 文件：`root`、`manifest_digest`、`source_digest`；
- 依赖：排序后的 `dependencies`；
- 来源：`source_type`、`source_reference`、`archive_sha256`、`git_revision`；
- 构建：`build_target`、`build_abi`、Nova 模块或 Native 元数据；
- workspace：成员路径与默认成员。

`source_digest` 对源树做确定性 SHA-256 汇总，排除 VCS 元数据、`.nvp`、`build`、`nvp.lock` 与来源缓存标记。源码符号链接按不安全输入处理。这样版本控制操作不会改变包内容身份，而源文件变化会使摘要失效。

### 3.4 依赖声明

依赖可以使用简写版本约束，也可以使用表形式声明来源：

```toml
[dependencies]
math = "^1.4.0"
local_core = { path = "../local_core", kind = "nova" }
graphics = { git = "https://example.invalid/graphics.git", rev = "0123456789abcdef0123456789abcdef01234567", kind = "nova" }
native_core = { path = "../native_core", kind = "native" }
```

表形式依赖字段为 `version`、`path`、`registry`、`git`、`rev`、`kind`；来源字段 `path`、`registry`、`git` 至多一个。Git 依赖使用完整 40 或 64 位十六进制 commit，支持不含凭据的 HTTPS 与本地 `file://`。依赖名与解析后的包名一致。

### 3.5 Workspace

Workspace 根包保留 `[package]` 身份，成员路径位于根目录内：

```toml
[workspace]
members = ["packages/core", "packages/tools"]
default_members = ["packages/core"]
```

解析和锁文件纳入全部成员；`build` 构建根包、默认成员及其传递依赖。`default_members` 省略时构建全部成员。成员间可使用 path 依赖，锁文件使用 `workspace:<相对成员路径>` 标识，项目移动后锁身份保持稳定。

## 4. 依赖解析与锁

### 4.1 SemVer 子集

NVP 实现 SemVer 2.0 的核心版本、预发布优先级和常用范围语法。版本由主版本、次版本、补丁版本和可选预发布/构建元数据组成。

| 形式 | 示例 | 语义 |
|---|---|---|
| 通配 | `*` 或空 | 任意版本 |
| 精确 | `1.2.3`、`=1.2.3` | 精确匹配 |
| 比较 | `>=1.2.0`、`<2.0.0` | 比较范围 |
| caret | `^1.2.3` | `>=1.2.3, <2.0.0` |
| caret 零主版本 | `^0.2.3` | `>=0.2.3, <0.3.0` |
| caret 零主次版本 | `^0.0.3` | `>=0.0.3, <0.0.4` |
| tilde | `~1.2.3` | 固定 minor，允许 patch 更新 |
| 交集 | `>=1.2.0, <2.0.0` | 逗号分隔的区间交集 |

预发布版本在约束显式包含同一核心版本的预发布比较项时参与选择。registry 候选经过 target、ABI、包 kind、锁与版本范围过滤后，选择最高 SemVer 版本。

### 4.2 解析状态与算法

```mermaid
flowchart TD
  CLI[NVP 命令] --> M[读取并校验 nvp.toml]
  M --> L[读取 nvp.lock]
  L --> Mode{locked / frozen / update}
  Mode --> D[深度优先访问依赖]
  D --> P[path 依赖]
  D --> R[本地 registry]
  D --> G[Git 固定 commit]
  P --> Graph[ResolvedGraph]
  R --> Graph
  G --> Graph
  Graph --> C[循环 / 冲突 / 身份校验]
  C --> W[写入或比对 nvp.lock]
```

解析器以根包为起点，按依赖名稳定排序进行深度优先遍历。每个依赖先确定来源类型，再执行对应的获取与校验流程：

- **path**：规范化路径，要求位于项目或 workspace 允许范围内，计算源树摘要并读取包清单。
- **registry**：读取 `[registries]` 声明的本地 index，按 target、ABI、kind 和版本范围筛选候选，选择最高版本，校验归档 SHA-256 后解压到内容寻址缓存。
- **Git**：要求完整 commit，HTTPS 来源通过 `--allow-network` 开启；在隔离 bare 仓库中 fetch 固定 commit，归档后复用同一套安全解压和摘要校验。

解析模式：

| 模式 | 行为 |
|---|---|
| 默认 | 读取现有锁；输入变化时重新解析并写入新锁 |
| `--locked` | 要求锁与当前输入完全一致，锁文件保持不变 |
| `--frozen` | 在 locked 基础上采用离线模式，锁文件保持只读 |
| `--update` | 按当前约束重新选择 registry 版本并更新锁 |

### 4.3 冲突、循环与确定性

解析图要求同一包名只出现一个版本。版本约束交集为空、同名包来源不同或内容摘要不同时，解析器在构建图阶段给出分类诊断。包依赖循环同样在解析阶段检测，并报告循环路径。

确定性通过以下方式保证：

- 包、依赖、workspace 成员和模块按稳定顺序处理；
- registry 候选按版本排序，选择规则固定；
- 锁文件与报告使用稳定字段顺序；
- 源树摘要排除 VCS 元数据、缓存目录和锁文件；
- target 与 ABI 由清单或命令行显式指定。

### 4.4 锁文件 format 2

`nvp.lock` 是确定性 TOML，固定解析 profile、根包、包版本、来源类型及 manifest/source 摘要：

```toml
lock_format = 2
target = "x86_64-unknown-linux-gnu"
abi = "nova-runtime-v1"
root = "app"

[[package]]
name = "app"
version = "0.1.0"
kind = "nova"
source = "workspace:."
source_type = "workspace"
manifest_sha256 = "<sha256>"
source_sha256 = "<sha256>"

[[package]]
name = "math"
version = "1.2.0"
kind = "nova"
source = "registry:default"
source_type = "registry"
archive_sha256 = "<sha256>"
manifest_sha256 = "<sha256>"
source_sha256 = "<sha256>"
```

锁来源引用使用稳定形式：

| 来源 | 锁引用 |
|---|---|
| workspace root | `workspace:.` |
| workspace 成员 | `workspace:<相对路径>` |
| path 依赖 | `path:<相对路径>` |
| registry | `registry:<名称>` |
| Git | `git:<URL>#<commit>` |

workspace 引用不包含 checkout 绝对路径，项目移动后锁身份保持稳定。registry 来源固定归档摘要，Git 来源固定 commit，两者与 manifest/source 摘要共同构成包身份。

### 4.5 locked、frozen 与 update

`--locked` 校验锁格式、profile、包身份、来源、manifest、源码及 registry/Git 归档摘要，并重新生成锁文本逐字节比较。任何漂移都会返回 `NVP-E-LOCK`。

`--frozen` 在 locked 基础上采用离线模式，依赖来源从已校验缓存恢复；该模式适合 CI 和离线构建，锁文件保持只读。

`update` 支持更新全部 registry 包或仅更新列出的 registry 包，保留其他锁定版本。`add` 与 `remove` 修改清单后重建锁；解析过程出现错误时，清单与锁文件回滚到操作前状态。

## 5. 来源、完整性与缓存

### 5.1 来源模型

| 来源 | 声明 | 解析与校验 |
|---|---|---|
| path | `{ path = "../local_core", kind = "nova" }` | 路径规范化、边界检查、源树摘要、清单校验 |
| registry | `{ version = "^1.4.0", registry = "default" }` | 本地 index 候选、版本选择、归档 SHA-256、安全解压 |
| Git | `{ git = "https://...", rev = "<commit>", kind = "nova" }` | 完整 commit、隔离 fetch、归档、安全检查 |

依赖来源字段 `path`、`registry`、`git` 至多一个。HTTPS Git 需要显式 `--allow-network`；Git hooks、全局配置和子模块递归关闭，归档内容经过与 registry 相同的安全检查。

### 5.2 本地 registry index

在清单中声明 index：

```toml
[registries]
default = { index = "registry/index.json" }
```

Index 为 UTF-8 JSON：

```json
{
  "format": 1,
  "packages": {
    "math": [
      {
        "version": "1.2.0",
        "archive": "math-1.2.0.tar",
        "sha256": "<64 位十六进制 SHA-256>",
        "target": "x86_64-unknown-linux-gnu",
        "abi": "nova-runtime-v1",
        "kind": "nova"
      }
    ]
  }
}
```

Index 顶层字段为 `format` 与 `packages`；候选字段为 `version`、`archive`、`sha256`、`target`、`abi`、`kind`。重复 JSON 键、重复 package version、非法摘要与越界归档路径在解析阶段给出诊断。

`nvp publish` 生成 `archives/<name>-<version>.tar.gz`，归档内为包根内容，固定 mtime/uid/gid；重复发布同一内容幂等，同一版本不同摘要返回 `NVP-E-PUBLISH`。

### 5.3 归档安全

tar 解压执行统一的安全检查：

- 绝对路径、Windows 路径与 `..` 穿越按不安全输入处理；
- 重复规范路径、符号链接、硬链接与特殊文件按不安全输入处理；
- 归档上限 512 MiB、条目上限 10,000、单文件上限 64 MiB、总解压上限 512 MiB；
- 解压到隔离目录，重新计算源树摘要后再发布到缓存。

归档摘要必须与 index 或 Git 来源记录一致。解压后的源树摘要写入锁文件，作为包内容身份的一部分。

### 5.4 缓存布局

```text
.nvp/
├── build/<target>/             # NVC 输入、IR、manifest、对象、构建报告
└── cache/
    ├── git/                    # 隔离的 bare Git 缓存
    ├── sha256/<前两位>/<摘要>/  # registry/Git 校验后的源包
    └── artifacts/              # Nova 与 Native 编译产物缓存
```

来源缓存按归档 SHA-256 寻址，目录内保存 `nvp.toml`、`.nvp-archive-sha256`、`.nvp-source-sha256` 和包源文件。构建产物缓存位于 `.nvp/cache/artifacts/`，按完整输入身份寻址。

### 5.5 缓存 key 与恢复

Nova artifact cache key 是规范化 JSON 的 SHA-256，输入包括：

```text
source_sha256
manifest_sha256
source_type
archive_sha256
git_revision
dependency_export_sha256
compiler metadata
backend metadata
backend_bridge_sha256
nvp_pipeline version/sha256/python
target
abi
pass_configuration
entrypoint
```

`dependency_export_sha256` 只包含当前包直接依赖的导出 manifest 摘要，并按依赖名排序。依赖接口变化会使消费者缓存失效，无关包变化不会造成全局失效。工具 metadata 包含路径、二进制 SHA-256 和可查询版本；工具替换后，旧缓存按失效处理。

`cache.json` 保存完整输入与输出摘要：

```json
{
  "inputs": { "...": "完整缓存输入" },
  "outputs": {
    "ir": "<sha256>",
    "manifest": "<sha256>",
    "object": "<sha256>"
  }
}
```

恢复时要求 `inputs` 与本次输入完全相等，请求的每个输出文件存在，且每个文件 SHA-256 与 metadata 一致。缺失、损坏或输入漂移按缓存失效处理。

### 5.6 并发与原子发布

缓存写入使用文件锁协调并发：在目标旁创建 `<name>.lock`，使用 `O_CREAT | O_EXCL` 原子创建，等待上限 30 秒，每 50 毫秒重试。读取前先做无锁快速检查，需要时再加锁并重复检查，避免并发进程重复工作。

发布流程：

1. 获取缓存项锁；
2. 再次检查是否已被其他进程有效发布；
3. 在缓存父目录创建临时 stage；
4. 复制 IR、manifest 和可选对象；
5. 计算 stage 内文件摘要；
6. 原子写入 `cache.json`；
7. 用 `stage.replace(entry)` 发布整个目录。

消费者不会看到只写了一半的缓存项。缓存读取时重新计算摘要，损坏条目按缓存失效处理。

## 6. 构建编排

### 6.1 构建图与顺序

NVP 以 `ResolvedGraph` 为输入，使用 DFS 后序遍历生成构建顺序：

```text
visit(package):
  mark visited
  for dependency in sorted(package.dependencies):
    visit(dependency)
  append(package)
```

依赖总在消费者之前。Workspace 非链接构建以 root 和默认成员为起点；没有显式 build roots 时退化为全部包。`dependency_order(root)` 用于链接，只返回指定 executable root 的传递 Nova 依赖，不包含 root 自身。

### 6.2 NVC 调用

对每个 Nova 包，NVP 收集 `src/` 下全部 `.nova` 文件并按路径排序，调用 NVC：

```text
nvc
  --target <target>
  --package <name>
  --output <package.ll>
  --manifest <package.ll.json>
  [--pass <name>]...
  [--entrypoint]
  <sorted .nova modules...>
```

模块通过 argv 逐个传入，不经 Shell。`--entrypoint` 只对 graph root 且用户显式请求时添加。NVC 生成 IR 与 lowering manifest，供 backend 桥接和链接阶段使用。

### 6.3 Backend 桥接

存在 backend 时，NVP 通过同目录的 `backend_bridge.py` 调用：

```text
python3 backend_bridge.py
  --backend <executable>
  --input <package.ll>
  --manifest <package.ll.json>
  --output <package.o>
  --emit obj
```

桥接层在调用 backend 前校验：

- manifest schema 为 1；
- LLVM IR version 为 18；
- Runtime ABI 为 `nova-runtime-v1`；
- target 为受支持 triple；
- IR 的 FNV-1a-64 指纹与 manifest 一致；
- DataLayout 为允许值；
- 输入与输出路径不同。

桥接层不链接 LLVM，也不解释 Nova 语义。backend 只负责 IR 到目标对象。

### 6.4 构建报告

`nvp-build.json` 为 schema 1，主要字段：

| 字段 | 内容 |
|---|---|
| `schema` | 报告 schema 版本 |
| `target`、`abi`、`runtime_profile` | 目标、ABI 与 Runtime profile |
| `nvp_version` | NVP 版本 |
| `manifest_sha256`、`lock_sha256` | 清单与锁摘要 |
| `toolchain` | NVP、NVC、backend、backend bridge、Native/NVLD 工具的路径、摘要与版本 |
| `dependency_graph` | 依赖图与包身份 |
| `linker` | 链接状态、阶段、输出路径、大小、摘要 |
| `packages` | 每包名称、版本、kind、root、manifest/source 摘要、模块或 Native 元数据 |
| `link_inputs` | 每包 IR、manifest、对象摘要 |
| `native_link_inputs` | Native 接口、源文件、头文件依赖与对象摘要 |
| `cache_hits`/`cache_misses` | Nova 产物缓存命中情况 |
| `native_cache_hits`/`native_cache_misses` | Native 对象缓存命中情况 |

报告记录工具路径、版本和二进制 SHA-256；版本查询结果为空时保留 `null`，保证报告字段稳定。链接成功时报告记录最终 executable 的路径、大小与 SHA-256；报告同时记录链接状态、阶段、错误码与输出摘要，支持自动化审计。

### 6.5 快照复核

NVP 在以下时点复核包与工具快照：

- 编译前；
- 缓存恢复后；
- NVC/backend 返回后；
- 缓存发布前。

检查内容包括：

- `resolved_source_digest == package.source_digest`；
- manifest 文件摘要保持一致；
- 工具路径、版本和二进制摘要保持一致。

构建期间源码或工具被替换时，NVP 返回分类错误码，不发布成功报告。

## 7. 链接集成

### 7.1 NVLD capabilities

链接开始前，NVP 执行：

```text
nvld --capabilities
```

要求返回单个 JSON 对象，并校验：

| 字段 | 要求 |
|---|---|
| `schema` | `1` |
| `tool` | `nvld` |
| `operations` | 包含 `link` |
| `targets` | 包含本次 target |
| `abi` | 包含 `nvc-nova-2.0-elf-v1` |
| `runtime` | 包含 `nova-runtime-v1` |
| `extensions` | 包含 `nvc-2.0-static-link` |
| `version` | 非空字符串 |

工具路径、二进制摘要、版本和完整 capabilities 写入构建报告。能力协商在编译依赖或生成可执行文件之前完成。

### 7.2 SDK 与 Runtime interface

| 输入 | 校验要点 |
|---|---|
| SDK descriptor | schema 1；`triple` 与 target 一致；`target.profile` 为 `x86_64-linux-gnu`；`target.abi` 为 `nvc-nova-2.0-elf-v1`；Runtime family 为 `nova-runtime-v1`；存在非空 `runtime-version`；`libraries` 为列表并收集摘要 |
| Runtime interface | schema 1；`target` 一致；`abi-family` 为 `nova-runtime-v1`；`logical-type-policy` 为 `native-c-abi-v1`；`provides` 为列表；`archive-digest` 出现在 SDK 库摘要集合中 |

报告记录 SDK 与 interface 的路径、文件摘要、Runtime 版本、目标、archive digest 和提供实体数量。任一输入不一致时，NVP 在链接阶段前返回 `NVP-E-ABI`。

### 7.3 Nova 依赖对象流水线

```mermaid
sequenceDiagram
  participant NVP
  participant NVC
  participant BE as Backend
  participant BIND as nvld-object-bind
  participant NVLD
  NVP->>NVC: 生成依赖 IR / manifest / ABI
  NVC-->>NVP: IR + manifest + ABI declarations
  NVP->>BE: backend_bridge.py 生成对象
  BE-->>NVP: 对象文件
  NVP->>BIND: 绑定依赖对象
  BIND-->>NVP: bound object + JSON 响应
  NVP->>NVC: nvc --emit=exe
  NVC->>NVLD: compiler-link
  NVLD-->>NVC: JSON 响应
  NVC-->>NVP: 退出码 + JSON
  NVP->>NVP: 校验 schema / 路径 / 大小 / SHA-256
```

对 `dependency_order(link_root)` 中的每个 Nova 依赖：

1. 调用 NVC 生成 `<name>.link-dependency.ll`、`<name>.link-dependency.json` 与 `<name>.abi.json`，并传入 `--abi-package-origin` 与 `--abi-package-version`；
2. 通过 `backend_bridge.py --emit obj` 生成 `<name>.o`；
3. 调用 `nvld-object-bind`，传入 declarations、Runtime interface、对象文件与 ABI 文件，生成 bound object；
4. 校验 object binder JSON 响应；
5. 记录 bound object、ABI、IR 与 manifest 摘要。

依赖按拓扑顺序处理。每个产物必须存在且非空；包与工具快照在阶段结束后再次复核。

### 7.4 最终 executable pipeline

NVP 调用 NVC：

```text
nvc --emit=exe
  --target <target>
  --package <root-name>
  --abi-package-origin local:<root-name>
  --abi-package-version <version>
  --backend <backend>
  --nvld-object-bind <binder>
  --nvld-compiler-link <compiler-link>
  --sdk <sdk>
  --runtime-interface <interface>
  -o <output>
  [build/link diagnostics options]
  --link-package <bound-dependency-object>...
  <root modules...>
```

NVC 负责调用 NVLD compiler-link 并转发机器响应。NVP 负责组织输入、校验响应和记录报告，不拼装 ELF 链接命令行。

链接模式支持 `--build-directory`、`--link-cache-directory`、`--link-map`、`--link-trace`，这些参数透传给 NVC/NVLD。

### 7.5 响应校验

Object binder 响应要求：

- schema 1；
- `status` 为 `ok`；
- `path` 与请求输出完全一致；
- `digest` 与文件 SHA-256 一致；
- `size` 与文件大小一致；
- `already-bound` 为布尔值。

最终 NVLD 响应要求：

- schema 1；
- `status` 为 `ok`；
- `diagnostics` 为列表且没有 `severity=error`；
- `outputs` 恰好一项，kind 为 `executable`；
- 输出路径与请求一致；
- digest 与磁盘文件 SHA-256 一致；
- size 与磁盘文件大小一致；
- 输出文件存在且非空。

全部校验通过后，报告写入：

```json
{
  "linker": {
    "status": "succeeded",
    "root_package": "...",
    "output": "...",
    "size": 123,
    "sha256": "..."
  }
}
```

随后再次复核 NVC、backend、binder、compiler-link 与 NVLD 工具摘要，确保链接期间工具身份一致。

### 7.6 nvp run

`nvp run` 的执行顺序：

1. 强制进入 `command_build(link=True)`；
2. 构建错误时直接返回，不执行旧程序；
3. 重新解析图并选择 root 或 workspace member；
4. 读取当前构建报告；
5. 要求 `linker.status` 为 `succeeded`；
6. 要求报告输出路径与本次目标一致；
7. 重新计算 executable SHA-256 并与报告比较；
8. 通过 argv 启动程序，转发参数和退出码。

程序工作目录为项目根，参数不经 Shell。

## 8. Native 包

### 8.1 Native 清单

Native 包通过 `[native]` 表声明：

```toml
[package]
name = "math_native"
version = "0.1.0"
edition = "nova-2"

[native]
interface = "src/math.novai"
compiler = "cxx"
standard = "c++17"
target = "x86_64-unknown-linux-gnu"
abi = "nova-runtime-v1"
sources = ["src/math.cpp"]
include_dirs = ["include"]
```

约束：

- `interface` 存在、位于包内且以 `.novai` 结尾；
- C 支持 `c11`/`c17`，C++ 支持 `c++17`；
- 源文件扩展名与 compiler family 一致；
- `sources` 与 `include_dirs` 为相对路径并位于包内；
- target/ABI 与当前受支持 profile 一致。

### 8.2 .novai 检查

`validate_native_interface()` 使用注释/字符串感知的词法扫描，识别并跳过空白、`//` 注释、`#` 注释、`/* ... */` 注释、单引号和双引号字符串，避免注释或字符串中的关键字被误判为声明。

检查内容：

- 顶层只接受 `function`、`class`、`type`、`const`；
- 函数声明必须有参数列表；
- 函数体和嵌套块按接口结构处理；
- 实例字段初值、实例引用字段、`async` 和非法构造入口在扫描阶段识别；
- 静态字段必须有初值且只能是 `bool`、`char`、`int`、`float` 值类型；
- `__constructor__` 只能出现在 class 内，不能声明返回类型、static 或 override；
- 检查类成员、访问组配对和声明闭合；
- 检查简单本地类型别名循环并展开单层简单引用。

### 8.3 编译与依赖扫描

Native 构建需要 `--allow-native` 与显式 `--native-cc`/`--native-cxx`。

依赖扫描：

```text
<compiler> --target=<target> -std=<standard> -M -MT nvp
  [-I <include-dir>]... <source>
```

编译：

```text
<compiler> --target=<target> -std=<standard>
  -fPIC [-fno-exceptions] -c <source> -o <staged-object>
  [-I <include-dir>]...
```

- C 使用 `-fPIC`，C++ 额外使用 `-fno-exceptions`；
- 子进程 stdin 为 `/dev/null`；
- 环境只保留最小 `PATH`、`LC_ALL=C`、`LANG=C`；
- 超时为 300 秒；
- 通过 argv 直接调用，不经 Shell。

`-M` 输出经续行折叠和 `shlex.split`，每个依赖路径计算 SHA-256。扫描结果必须包含当前源文件。项目内文件使用相对包根路径，项目外文件使用规范化绝对路径。

### 8.4 缓存与报告

Native 以单个源文件为编译单位，缓存 key 包含：

- 包源码和 manifest；
- `.novai` 接口摘要；
- 编译器路径、版本、摘要；
- 标准、target、ABI、固定 flags；
- 所有源文件摘要；
- include 目录文件摘要；
- 当前源文件；
- 编译器依赖；
- NVP 二进制摘要。

系统头文件变化也会使相关 Native 缓存失效。每个源文件生成 `<package>_<index>_<stem>.o`，报告的 `native_link_inputs` 记录包名、接口摘要、编译器 metadata、标准、target、ABI、源文件摘要、编译器依赖以及对象路径、大小和摘要。

## 9. 安全设计

### 9.1 信任边界

NVP 将以下对象视为需要校验的输入：

| 对象 | 校验方式 |
|---|---|
| 项目清单与锁 | 严格字段校验、确定性序列化、逐字节比对 |
| path/workspace 源树 | 路径边界、符号链接检查、源树 SHA-256 |
| registry 归档 | index 摘要、归档 SHA-256、安全解压 |
| Git 来源 | 完整 commit、隔离 fetch、归档安全检查 |
| 缓存条目 | 输入身份、输出摘要、目录级原子发布 |
| 工具链 | 路径、版本、二进制 SHA-256、构建前后快照 |
| SDK/Runtime interface | schema、target、ABI、Runtime family、archive digest |
| NVLD 响应 | schema、status、路径、大小、SHA-256 |

### 9.2 默认离线与显式授权

解析与构建默认采用离线模式。HTTPS Git 通过 `--allow-network` 与固定 commit 开启；Native 编译通过 `--allow-native` 与显式编译器路径开启。构建入口由清单声明的工具与固定参数组成，包内脚本不进入构建流程。

### 9.3 路径与归档安全

path、workspace、index、归档与构建路径受项目根约束。源码、include 与缓存路径的符号链接重定向按路径错误处理。

归档安全规则：

- 绝对路径、Windows 路径、`..` 穿越、重复规范路径、符号链接、硬链接与特殊文件均按不安全输入处理；
- 归档上限 512 MiB、条目上限 10,000、单文件上限 64 MiB、总解压上限 512 MiB；
- 解压到隔离目录，重新计算源树摘要后再发布到缓存。

### 9.4 子进程与工具快照

- 子进程通过 argv 数组直接调用，Shell 不参与命令拼接；
- Native 编译器 stdin 为 `/dev/null`，环境保留最小变量集；
- 构建前、缓存恢复后、工具返回后与缓存发布前复核包、头文件和工具身份；
- 工具路径、版本和二进制 SHA-256 写入构建报告。

### 9.5 错误分类

错误输出格式为 `NVP-E-...: <message>`，按责任域分类：

| 错误前缀 | 责任域 |
|---|---|
| `NVP-E-MANIFEST`、`NVP-E-IDENTITY` | 清单、包身份 |
| `NVP-E-RESOLVE`、`NVP-E-DEPENDENCY` | 版本与依赖解析 |
| `NVP-E-LOCK`、`NVP-E-REGISTRY` | 锁与本地 registry |
| `NVP-E-GIT`、`NVP-E-FETCH` | Git 获取与离线来源 |
| `NVP-E-ARCHIVE`、`NVP-E-INTEGRITY` | 归档安全与完整性 |
| `NVP-E-PUBLISH` | 本地 registry 发布 |
| `NVP-E-CACHE`、`NVP-E-SOURCE`、`NVP-E-PATH` | 缓存、源树与路径 |
| `NVP-E-COMPILE`、`NVP-E-TOOLCHAIN` | 编译与工具快照 |
| `NVP-E-NATIVE` | Native 接口与编译 |
| `NVP-E-ABI`、`NVP-E-LINKER`、`NVP-E-LINK` | SDK、绑定与链接 |
| `NVP-E-RUN`、`NVP-E-WORKSPACE` | 运行与 workspace 选择 |

通用退出码：`0` 表示命令成功或链接产物验证通过；`1` 表示输入、来源、工具、构建或 I/O 错误；`4` 表示构建输入已准备，链接由显式 `--link` 流程完成。

## 10. 实现与测试

### 10.1 代码结构

| 路径 | 职责 |
|---|---|
| `tools/nvp` | 命令行启动脚本 |
| `tools/nvp.py` | 核心实现：CLI、清单、解析、锁、缓存、构建、链接、Native、报告 |
| `tools/backend_bridge.py` | LLVM IR 到 backend 对象的桥接 |
| `tools/package-release.py` | 确定性源码 zip 打包与校验和 |
| `tests/test_nvp.py` | 单元回归，44 项 |
| `tests/integration/check_nvp_toolchain.py` | 工具链接口检查 |
| `tests/integration/check_nvp_real_backend.py` | 真实 backend 对象检查 |
| `tests/integration/check_nvp_real_nvld.py` | 真实 NVLD 端到端验证 |
| `tests/integration/link_fixtures.py` | NVLD capabilities、SDK、Runtime interface 测试数据 |

核心实现集中在 `tools/nvp.py`，按逻辑职责分为 CLI、包模型、SemVer、解析器、锁文件、来源、缓存、构建、链接、Native 和报告。模块之间通过数据契约连接，保持依赖方向清晰。

### 10.2 核心函数与数据流

| 符号 | 作用 |
|---|---|
| `load_package()` | 校验清单并构造 `Package` |
| `Resolver` | 构建 `ResolvedGraph`，检测冲突与循环 |
| `lock_text()` | 生成确定性锁文件文本 |
| `extract_archive()` | 安全解压归档 |
| `cache_lock()` | 缓存项并发锁 |
| `compile_graph()` | 非链接 Nova 构建主管线 |
| `compile_link_dependencies()` | 生成、编译并绑定 Nova 依赖对象 |
| `validate_native_interface()` | `.novai` 词法扫描与声明检查 |
| `write_plan()` | 创建构建报告 |

数据流：`nvp.toml` → `Package` → `ResolvedGraph` → `nvp.lock` → artifact cache key → NVC/backend 产物 → `nvp-build.json` → 可选 executable。

### 10.3 CLI 命令

| 命令 | 作用 |
|---|---|
| `init` | 创建项目清单与 `src/` |
| `up` / `resolve` | 解析依赖、生成或校验锁文件 |
| `list` | 展示解析后的包集合 |
| `tree` | 展示依赖关系 |
| `metadata` | 输出 schema 1 的稳定 JSON 元数据 |
| `fetch` | 获取并校验来源 |
| `add` | 添加依赖并重建锁 |
| `remove` | 删除依赖并重建锁 |
| `update` | 更新 registry 包 |
| `publish` | 生成确定性归档并更新本地 registry index |
| `build` | 写构建计划并编译；`--link` 时生成可执行文件 |
| `run` | 链接、校验报告、运行并转发退出码 |
| `clean` | 删除构建产物；`--cache` 同时清理缓存 |

通用参数包括 `--manifest`、`--target`、`--abi`、`--offline`、`--allow-network`、`--locked`、`--frozen` 与 `--no-lock`；构建与链接参数包括 `--nvc`、`--backend`、`--entrypoint`、`--pass`、`--nvld`、`--nvld-object-bind`、`--nvld-compiler-link`、`--sdk`、`--runtime-interface`、`--output` 与 `--workspace-member`；Native 参数包括 `--allow-native`、`--native-cc` 与 `--native-cxx`。

### 10.4 测试体系

| 层次 | 验证范围 | 入口 |
|---|---|---|
| 单元回归 | NVP CLI、清单、解析、锁、缓存、构建、链接协议、Native、`run` | `tests/test_nvp.py`，44 项 |
| 工具链接口检查 | 真实 NVC 与受控 backend/NVLD 接口，验证参数、ABI 声明、对象绑定与报告 | `tests/integration/check_nvp_toolchain.py` |
| 真实 backend 检查 | 真实 NVC 与 LLVM 18 backend 生成并检查 ELF 对象 | `tests/integration/check_nvp_real_backend.py` |
| 真实 NVLD 端到端 | 真实 NVC、backend、NVLD、SDK 与 Runtime interface，完成链接与执行 | `tests/integration/check_nvp_real_nvld.py` |

单元回归共 44 项，macOS 环境 44/44 通过；Ubuntu 24.04 CI 在 Python 3.11 与 3.12 上运行同一套回归并通过。测试通过真实 NVP CLI 与临时文件系统验证行为，覆盖：

| 领域 | 代表性验证 |
|---|---|
| SemVer 与清单 | 预发布优先级、零主版本 caret、范围交集、未知字段、target 与依赖身份 |
| 解析与锁 | path/registry/Git、循环、版本与内容冲突、稳定序列化、locked/frozen、漂移 |
| workspace 与来源安全 | 默认成员、重复路径、逃逸、成员链接目标、tar 穿越、符号链接、重复 JSON 键 |
| 缓存与构建 | 命中、失效、并发、损坏、清理、构建计划、源变化、报告、工具摘要 |
| 链接与 Native | capabilities、SDK、绑定、响应、工具替换、`.novai` 检查、对象缓存 |
| run | 只运行本报告验证的新鲜 executable |

### 10.5 真实工具链验证

| 项目 | 验证环境 |
|---|---|
| 操作系统 | Linux x86-64 |
| NVLD | 外部 checkout `ddc2426`，工具版本 `0.1.0-dev` |
| 编译器与 backend | 真实 NVC、LLVM 18 backend |
| SDK | 本机 GNU CRT、GCC 15.2 静态库与 Runtime 归档 |
| Runtime interface | NVLD 外部生成工具产出 |
| 验证脚本 | `tests/integration/check_nvp_real_nvld.py` |

| 验证用例 | 结果 |
|---|---|
| 最小 Nova 程序链接为静态 ELF，返回码 7 | 通过 |
| `println` 经真实 Runtime 输出 `hello 3` | 通过 |
| `nvp run` 校验本次报告摘要后运行并转发退出码 | 通过 |
| Nova path 依赖生成 ABI declarations、绑定对象并进入 NVLD | 通过 |
| workspace 成员配合 `--build-directory`、`--link-cache-directory`、`--link-map`、`--link-trace` | 通过 |
| 相同输入重复链接得到相同 SHA-256 | 通过 |
| 边界路径：工具路径、能力协商、链接响应异常时报告状态与产物记录一致 | 通过 |

### 10.6 构建与发布

产品版本定义在 `tools/nvp.py` 的 `NVP_VERSION`，当前为 `0.1.2`。Git tag 为 `v<version>`，release 工作流校验 tag 与 `NVP_VERSION` 一致。版本规则：修复且无接口变化提升补丁版本；新增向后兼容能力提升次版本；CLI 或锁格式发生协议级变更提升主版本。

`tools/package-release.py` 生成确定性源码 zip 与校验和：

```sh
python3 tools/package-release.py \
  --output dist \
  --version 0.1.2 \
  --tag v0.1.2 \
  --require-clean
```

脚本校验 `tools/nvp --version` 与 tag 一致性，写入 `SOURCE_INFO.json` 与 `SHA256SUMS`，使用固定 mtime 生成可复现 zip；存在 `--gpg-key` 时对 `SHA256SUMS` 做分离签名。

CI 覆盖 Ubuntu 24.04 Python 3.11/3.12 单元测试、语法编译、`git diff --check`、源码包生成与 clean-room 解压回归；macOS 任务由仓库变量 `NVP_MACOS_RUNNER` 指定 runner 标签。Release 工作流由 `v<version>` tag 触发，依次校验 tag、运行单元测试、生成源码 zip 与校验和，并创建 GitHub Release。

## 附录 A 错误码

| 错误前缀 | 常见触发场景 | 处理 |
|---|---|---|
| `NVP-E-MANIFEST` | 清单字段、类型与未知字段 | 按第 3.2 节字段表修正 `nvp.toml` |
| `NVP-E-IDENTITY` | 包名、依赖名或版本身份一致性 | 对齐依赖别名与包名，检查版本声明 |
| `NVP-E-RESOLVE` | 版本范围无匹配、冲突或循环 | 调整版本约束，运行 `tree` 查看依赖图 |
| `NVP-E-DEPENDENCY` | 依赖来源与 kind 校验 | 检查 path/registry/git 声明与包类型 |
| `NVP-E-LOCK` | 锁漂移、格式与存在性 | 运行 `resolve` 更新并提交锁文件；CI 使用 `--frozen` |
| `NVP-E-REGISTRY` | index 路径、候选与归档范围 | 检查 `[registries]` 路径与 index 内容 |
| `NVP-E-GIT`、`NVP-E-FETCH` | commit 格式、HTTPS 授权、缓存状态 | 使用完整 commit 与 `--allow-network`，先执行 `fetch` |
| `NVP-E-ARCHIVE`、`NVP-E-INTEGRITY` | 归档路径或摘要一致性 | 校验 `sha256` 与归档内容，重新发布 |
| `NVP-E-PUBLISH` | 同版本摘要一致性、发布路径规范 | 检查 `archives/` 路径与版本摘要 |
| `NVP-E-CACHE`、`NVP-E-SOURCE`、`NVP-E-PATH` | 缓存完整性、源树与路径 | 运行 `clean --cache` 后重新解析 |
| `NVP-E-COMPILE`、`NVP-E-TOOLCHAIN` | 编译器参数、工具版本或摘要变化 | 检查 NVC/backend 路径与版本，保持构建期间工具稳定 |
| `NVP-E-NATIVE` | Native 清单、接口、授权或编译错误 | 检查 `[native]` 字段、`.novai` 声明与编译器参数 |
| `NVP-E-ABI`、`NVP-E-LINKER`、`NVP-E-LINK` | SDK/Runtime、能力、绑定或链接响应校验 | 核对 NVLD capabilities、SDK 与 Runtime interface |
| `NVP-E-RUN`、`NVP-E-WORKSPACE` | 运行产物摘要一致性、workspace 成员选择 | 重新执行 `build --link`，检查 `--workspace-member` |




