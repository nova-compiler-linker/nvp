# nvp 架构总览

本文描述当前 `nvp` 实现的职责模块、数据契约和端到端控制流。架构按逻辑职责划分；当前物理实现主要集中在 `tools/nvp.py`，`tools/backend_bridge.py` 是唯一独立的工具桥接脚本。

![NVP 端到端流水线](pipeline.png) · [可编辑 draw.io](pipeline.drawio)

## 1. 系统定位

`nvp` 是构建编排器，不是编译器或 linker：

```text
nvp.toml / nvp.lock / 本地或 Git 来源
              │
              ▼
             nvp
       解析、校验、缓存、编排
              │
      ┌───────┼────────────┐
      ▼       ▼            ▼
     IR   manifest/ABI   构建报告
      │       │            │
      ▼       ▼            ▼
   backend  NVLD binder   审计与运行校验
      │       │            │
      └───────┴─────► nvc --emit=exe
                           │
                           ▼
                          NVLD
                           │
                           ▼
                       executable
```

NVP 负责“把哪些源码、以什么顺序、交给哪些工具、如何验证结果”。NVC 负责 Nova 语义、IR 和 ABI 声明，backend 负责目标对象，NVLD 负责最终符号解析、重定位和可执行文件发布。

## 2. 逻辑模块

| 模块 | 主要符号 | 职责 |
|---|---|---|
| CLI 与命令层 | `parser`、`main`、`command_*` | 参数解析、命令分派、退出码和用户诊断 |
| 清单与包模型 | `Package`、`Dependency`、`load_package` | 严格 TOML 校验、包身份、源目录和模块发现 |
| 版本与解析 | `parse_version`、`satisfies`、`Resolver`、`ResolvedGraph` | SemVer、依赖遍历、冲突/循环检测、workspace |
| 锁与来源 | `lock_text`、`resolve_registry`、`resolve_git` | format 2 锁、本地 index、固定 commit、来源完整性 |
| 安全与缓存 | `extract_archive`、`cache_lock`、`*_cache*` | tar 边界、SHA-256、原子发布、并发与缓存恢复 |
| Nova 构建 | `compile_graph`、`compile_link_dependencies` | NVC/backend 编排、依赖顺序、IR/manifest/对象 |
| NVLD 链接 | `_nvld_capabilities`、`_link_input_identity`、`_verify_*_response` | 能力协商、SDK/Runtime 校验、对象绑定和链接响应验证 |
| Native | `validate_native_interface`、`compile_native_graph` | `.novai` 受限检查、C/C++ 编译、头文件依赖与对象缓存 |
| 报告与运行 | `write_plan`、`write_link_failure`、`command_run` | 机器可读报告、失败阶段、新鲜产物验证 |

## 3. 核心数据契约

### 3.1 `Package`

`Package` 是解析后的包视图，包含：

- 身份：`name`、`version`、`edition`、`kind`；
- 文件：`root`、`manifest_digest`、`source_digest`；
- 依赖：排序后的 `dependencies`；
- 来源：`source_type`、`source_reference`、`archive_sha256`、`git_revision`；
- 构建：`build_target`、`build_abi`、Nova 模块或 Native 元数据；
- workspace：成员路径与默认成员。

`source_digest` 对源树做确定性 SHA-256 汇总，排除 VCS 元数据、`.nvp`、`build`、`nvp.lock` 和来源缓存标记。源码符号链接会被拒绝。

### 3.2 `Dependency`

`Dependency` 只描述依赖声明，不直接代表已解析内容。来源由 `source` 和对应字段共同确定：

- `path`：本地相对路径；
- `registry`：显式配置的本地 index；
- `git`：HTTPS 或 `file://` URL 加完整 commit。

依赖名必须与解析后包名一致，版本约束在解析时再次验证。

### 3.3 `ResolvedGraph`

`ResolvedGraph` 是单次解析的封闭结果：

- `root`：根包；
- `packages`：按包名索引的完整包集合；
- `workspace_build_roots`：root 加默认成员；
- `ordered()`：稳定包名排序；
- `build_order()`：依赖先于消费者的拓扑顺序；
- `dependency_order(root)`：指定 executable root 的传递依赖顺序。

当前解析器要求同一包名只能出现一个版本；版本冲突直接拒绝，不实现多版本并存。

## 4. 端到端流程

### 4.1 解析流程

```text
CLI 参数
  → 读取 nvp.toml
  → 校验 package/build/native/workspace/dependencies
  → 读取并校验 nvp.lock（locked/frozen/update）
  → 深度优先访问依赖
      → path：边界与内容校验
      → registry：index 候选、缓存、归档校验
      → git：固定 commit、隔离 fetch、archive、缓存
  → 检测包依赖循环、同名版本冲突、同名不同内容
  → 加入 workspace 成员
  → 生成 ResolvedGraph
  → 生成或精确比对 nvp.lock
```

解析阶段不调用 NVC，不判断 Nova 源码语义。

### 4.2 非链接构建流程

```text
解析 ResolvedGraph
  → 校验 locked/frozen 锁
  → 写初始 nvp-build.json
  → 选择 workspace 构建 root
  → 计算每个 Nova 包的缓存 key
  → 命中缓存或调用 nvc
  → 可选调用 backend_bridge.py
  → 复核包与工具快照
  → 写产物缓存和最终报告
```

未启用 `--link` 时返回 `4`，报告中的 `linker.status` 为 `unavailable`。

### 4.3 链接流程

```text
解析与锁校验
  → 拒绝 native 依赖链接
  → 校验 NVLD capabilities
  → 校验 SDK 与 Runtime interface
  → 为传递 Nova 依赖生成 IR/manifest/ABI declarations
  → backend 生成对象
  → NVLD object binder 绑定并验证响应
  → nvc --emit=exe 接收依赖对象和 root 源码
  → 验证 NVLD 最终 JSON 响应与输出摘要
  → 报告 linker.status=succeeded
```

任何阶段失败都会保留可审计的 `failed`、`rejected` 或 `unavailable` 状态，不把旧输出当成本次产物。

## 5. 模块依赖方向

逻辑上上层依赖下层，反向依赖只通过数据契约：

```text
CLI
 ├─ Manifest/Package Model
 ├─ Resolver
 │   ├─ Version/SemVer
 │   ├─ Lockfile
 │   ├─ Registry/Git Sources
 │   └─ Archive/Cache
 ├─ Nova Build
 │   ├─ Artifact Cache
 │   └─ Backend Bridge
 ├─ Native Build
 │   └─ Native Cache
 ├─ Linker Integration
 │   ├─ Link Dependencies
 │   └─ Response Verification
 └─ Report/Run
```

当前单文件结构尚未形成 Python 包边界。若未来拆分，应保持以下方向：CLI 不直接操作缓存布局；Resolver 不调用编译器；Linker 不重新实现对象生成；报告模块只消费已验证结果。

## 6. 横切设计不变量

### 确定性

- 包、依赖、成员和源文件按稳定顺序处理。
- 锁文件与报告序列化顺序稳定。
- 不从宿主推断 target/ABI。
- 相同输入与工具摘要应产生可复现的产物身份。

### 完整性

- 归档必须匹配 index 中的 SHA-256。
- 解压后源树必须重新计算摘要。
- 缓存命中前验证 `cache.json` 与输出摘要。
- 构建前后复核源码、清单和工具二进制。
- linker 成功必须同时满足退出码、JSON 协议、路径、大小和摘要。

### 最小权限

- 默认不联网、不运行脚本、不链接。
- HTTPS Git 需要 `--allow-network`。
- Native 编译需要 `--allow-native` 和显式编译器。
- 子进程参数使用 argv，不经 shell 拼接。

### 显式失败

- 使用 `NvpError.code` 分类诊断。
- 未实现能力不静默降级。
- 构建报告区分未请求、不可用、拒绝和失败。
- `nvp run` 只运行本报告本次验证过的可执行文件。

## 7. 错误与状态

| 错误前缀 | 模块 |
|---|---|
| `NVP-E-MANIFEST`、`NVP-E-IDENTITY` | 清单、包身份 |
| `NVP-E-RESOLVE`、`NVP-E-DEPENDENCY` | 版本与依赖解析 |
| `NVP-E-LOCK`、`NVP-E-REGISTRY` | 锁与本地 registry |
| `NVP-E-GIT`、`NVP-E-FETCH` | Git 获取与离线来源 |
| `NVP-E-ARCHIVE`、`NVP-E-INTEGRITY` | 归档安全与完整性 |
| `NVP-E-PUBLISH` | 本地 registry 发布冲突或不支持的包形态 |
| `NVP-E-CACHE`、`NVP-E-SOURCE`、`NVP-E-PATH` | 缓存、源树与路径边界 |
| `NVP-E-COMPILE`、`NVP-E-TOOLCHAIN` | 编译与工具快照 |
| `NVP-E-NATIVE` | Native 接口与编译 |
| `NVP-E-ABI`、`NVP-E-LINKER`、`NVP-E-LINK` | SDK、绑定与链接 |
| `NVP-E-RUN`、`NVP-E-WORKSPACE` | 运行与 workspace 选择 |

通用 CLI 退出码：成功为 `0`，一般错误为 `1`，未提供 linker 的产物准备状态为 `4`。

## 8. 阅读顺序

- 理解输入格式：[清单与包模型](02-manifest-and-package-model.md)
- 理解依赖图：[版本、依赖解析与 workspace](03-resolution-and-workspace.md)
- 理解可复现性：[锁文件、来源与完整性](04-lock-sources-and-integrity.md)
- 理解构建产物：[Nova 构建编排与报告](06-build-and-reports.md)
- 理解工具边界：[NVC/NVLD 链接接入](07-linker-integration.md)
