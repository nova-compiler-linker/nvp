# Nova 包管理器 `nvp` 设计说明

- 版本：0.1（实现设计稿）
- 状态：实现设计稿；Nova 依赖链接已通过真实 NVLD 验收，Native C ABI contract 仍待跨工具接口
- 适用仓库：独立 `nvp` 仓库
- 规范依据：NVC 仓库 `docs/spec/` 当前版本、`docs/frontend/contract-status.md`、`docs/backend/`

## 1. 文档目的与状态声明

本文档定义 Nova 包管理器 `nvp` 的首版产品边界、文件格式、依赖解析、缓存、
构建编排、安全策略、错误处理和与 `nvc`/`nvld` 的接口。它是包管理器的实现
设计，不是对语言语义的重新定义。

本文档必须与以下事实保持一致：

- Nova 语言的唯一实施规范来源是 NVC 仓库的 `docs/spec/`，本仓库不重复维护语言规范；
- 一个 `.nova` 文件是一个模块和一个编译单元；
- 包是目录，子目录是子包；
- `nvp.toml` 是项目清单，`nvp.lock` 是依赖锁文件；
- `import` 在编译期解析，源码模块间的循环 `import` 合法；
- `uni` 是唯一预导入包，其余包需要显式导入；
- `nvc` 负责语言前端、Typed AST/中端 lowering 和目标交付；
- 当前后端目标为显式选择的 `x86_64-unknown-linux-gnu`；
- `nvld` 作为独立工具由 linker 项目维护；NVC 提供显式工具接口，NVP 的 `--link`
  调用该接口，不把 linker 算法放进包管理器；
- 包管理器不实现 ELF linker、Runtime、GC、调度器或标准库。

“包管理器完成”只表示依赖和构建输入能够被确定、验证和交付；不能把它
表述为已经完成最终可执行文件链接。

## 2. 产品目标

### 2.1 首版必须解决的问题

`nvp` 首版应提供：

1. 项目清单的解析、规范化和诊断；
2. 包名、版本、源位置和包类型的校验；
3. 依赖版本约束的确定性解析；
4. `nvp.lock` 的生成、校验和一致性检查；
5. 内容寻址缓存和离线构建；
6. 项目包、路径包、注册表包和原生包的统一发现模型；
7. 将所有 Nova 模块交给 `nvc`，不依赖隐式文件发现；
8. 将导出元数据、目标文件和原生包产物交给后续链接阶段；
9. 默认只准备链接输入；只有用户显式配置 NVC/NVLD 工具链时才链接；
10. 可复现、可审计、可清理和可诊断的构建目录。

### 2.2 非目标

首版不实现：

- `nvld` 本身；
- ELF 符号解析或重定位；
- LLVM IR 生成或 Nova 语义 lowering；
- Runtime、GC、Task/Stream 调度；
- 原生包的 ABI 自动推断；
- 包内宏、泛型、条件编译或额外语言特性；
- 自动从宿主平台推断目标 profile；
- 未声明的网络源、Git 执行脚本或任意构建脚本；
- 将任意 C/C++ 库包装成 Nova 包。

### 2.3 设计原则

- **声明优先**：构建只使用清单、锁文件和已声明工具。
- **确定性优先**：同一清单、锁文件、源内容、工具链和目标配置产生同一依赖图。
- **内容完整性优先**：下载内容必须由哈希确认，不能只信 URL 或文件名。
- **最小权限**：包构建不默认执行网络访问、Shell 脚本或宿主写操作。
- **阶段隔离**：解析、获取、校验、编译、链接分别有独立状态和错误上下文。
- **显式失败**：不能用缺失依赖、未实现 linker 或 ABI 不匹配伪装成成功。
- **规范不越界**：语言规则由 NVC 的 `docs/spec/` 决定，`nvp` 只组织输入和产物。

## 3. 工具链角色

| 工具 | 职责 | 首版状态 |
|---|---|---|
| `nvp` | 清单、依赖、缓存、构建编排、产物清单 | 当前实现，含显式 NVC/NVLD 接入 |
| `nvc` | Nova 源码分析、Contract、lowering、IR/目标交付 | 当前已有 |
| `nova-llvm-backend` | LLVM 18 IR 到 x86-64 ELF `.o`/`.s` | 当前已有 |
| `nvld` | Nova 符号、包元数据、目标文件和 Runtime 链接 | 外部工具；由 NVC 显式调用 |
| Clang + LLD | 通用开发阶段链接 | 不作为 NVP/NVC 的隐式回退 |
| Nova Runtime | GC、字符串、数组、任务和运行时函数 | 不由 `nvp` 实现 |

`nvp` 必须将工具版本、路径和能力写入构建上下文。不能因为系统上存在
某个 `ld`、`clang` 或 LLVM 版本就静默改变 Nova 目标或 ABI。

## 4. 包模型

### 4.1 包、模块和项目

- **项目（project）**：包含根目录 `nvp.toml` 的工作树。
- **包（package）**：一个可发布或可缓存的源目录，具有唯一包名和版本。
- **模块（module）**：一个 `.nova` 文件；模块名为去掉 `.nova` 后缀的文件名。
- **子包（subpackage）**：包目录下的子目录，限定名使用 `::`。
- **目标（target）**：由 `nvc` 和后续后端处理的一组源码入口。

语言规范中的包作用域、模块作用域、顶层导出和 `import` 规则由编译器执行，
`nvp` 不替代名字解析。`nvp` 的职责是把合法包根和完整模块集合交给编译器。

### 4.2 包类型

首版支持以下包类型：

1. `nova`：包含 `.nova` 源码，可被编译为 Nova 库或程序；
2. `native`：包含 `.novai` 接口和 C/C++ 原生实现源码；
3. `workspace`：本地开发工作区中的多个成员包，不作为单一发布包；
4. `path`：通过本地路径引用的 `nova` 或 `native` 包。

包类型必须来自清单和已校验内容，不能从目录中猜测。

### 4.3 包身份

包身份由下列字段共同决定：

```text
(package_name, package_version, source_digest)
```

依赖解析节点还包含：

```text
(package_name, version, source_digest, target_profile, abi_profile)
```

包名和模块名必须是规范允许的标识符。包名不能与同一作用域中的模块或
导出顶层名字产生违反规范的冲突；冲突由编译器诊断，包管理器在可知时提前
报告结构性冲突。

## 5. 项目目录布局

推荐布局：

```text
project/
├── nvp.toml
├── nvp.lock
├── src/
│   ├── main.nova
│   └── support.nova
├── packages/
│   └── local_package/
│       ├── nvp.toml
│       └── src/
├── native/
│   └── package_name/
│       ├── nvp.toml
│       ├── include/
│       ├── src/
│       └── package_name.novai
├── tests/
├── build/
└── .nvp/
    ├── cache/
    ├── sources/
    ├── artifacts/
    └── state/
```

约束：

- `nvp.toml` 和 `nvp.lock` 必须位于项目根；
- `src/` 中的每个 `.nova` 文件是一个模块；
- `main.nova` 只在完整程序 target 中承担入口候选，不由包管理器把库强行变成程序；
- 包单元不得包含 `main`；完整程序链接阶段要求恰好一个合法 `main`；
- `.nvp/` 和 `build/` 是可删除产物，不应提交；
- 清单中不能通过路径穿越引用项目根之外未声明的文件。

## 6. `nvp.toml` 清单设计

### 6.1 最小程序清单

```toml
[package]
name = "hello"
version = "0.1.0"
edition = "nova-2"

[package.targets]
main = "src/main.nova"

[build]
target = "x86_64-unknown-linux-gnu"
abi = "nova-runtime-v1"
```

`edition` 是包管理器和编译器的兼容入口，不改变语言规范版本；首版只接受
已经实现并在工具链中声明支持的值。

### 6.2 Nova 库包

```toml
[package]
name = "text_utils"
version = "1.2.0"
edition = "nova-2"

[package.targets]
library = "src/lib.nova"

[build]
target = "x86_64-unknown-linux-gnu"
abi = "nova-runtime-v1"
```

库包不要求 `main`，也不得通过库目标隐藏地生成程序入口。

### 6.3 依赖声明

```toml
[dependencies]
math_tools = { version = "^1.4.0", registry = "nova" }
local_core = { path = "../local_core" }
graphics = { git = "https://example.invalid/graphics.git",
             rev = "0123456789abcdef0123456789abcdef01234567" }
```

首版依赖来源：

- `registry`：包必须有版本和归档哈希。当前本地 index 仅适用于由用户本地信任的开发源，
  不提供签名验证；远程来源在签名/信任策略冻结前保持未实现；
- `path`：本地相对路径包，规范化后以 workspace 相对来源写入锁文件；
- `git`：仅允许 HTTPS 或本地 `file://`，并且必须指定完整不可变 commit `rev`；
  HTTPS 获取要求显式 `--allow-network`。Git hooks、全局配置和子模块递归关闭。

当前 Git 来源不验证 commit 签名；锁文件固定 commit、归档摘要和源树摘要。HTTPS Git
仅用于显式信任的来源，不等同于有签名和信任根的生产 registry。

### 6.4 原生包声明

```toml
[dependencies]
image_native = { version = "2.0.1", kind = "native",
                 registry = "nova-native" }

[native]
compiler = "cxx"
standard = "c++17"
interface = "native/image_native/image_native.novai"
```

原生包必须提供 `.novai` 接口。`nvp` 只验证接口文件、源码摘要、目标和 ABI
配置，不自动从 C++ 头文件推断 Nova 声明。原生包必须自行提供符合规范的
wrapper、符号和异常边界。

### 6.5 工作区

```toml
[workspace]
members = ["packages/core", "packages/cli"]
default_members = ["packages/cli"]
```

工作区成员各自拥有包身份和清单。根清单只负责成员集合、默认构建集合和统一
锁文件策略，不把多个包合并为一个语言包。

### 6.6 不允许的清单行为

- 未声明的源码文件自动加入编译；
- 依赖声明覆盖锁文件内容；
- 使用宿主环境变量改变目标或 ABI 而不记录；
- 使用任意 Shell 片段作为默认 build hook；
- 通过 `path = ..` 逃出工作区且不显式允许；
- 以包管理器配置改变 Nova 语言语义；
- 自动下载或替换 Runtime；
- 把 `nvld` 不存在伪装成成功链接。

## 7. 版本与依赖约束

### 7.1 版本格式

首版包版本采用 SemVer 2.0 形式：

```text
MAJOR.MINOR.PATCH[-pre][+build]
```

版本比较必须按规范化 SemVer 规则执行，不能使用字符串字典序。

### 7.2 支持的约束

首版建议支持：

| 约束 | 含义 |
|---|---|
| `1.2.3` | 精确版本 |
| `^1.2.3` | 兼容的主版本范围 |
| `~1.2.3` | 兼容的次版本范围 |
| `>=1.2.0, <2.0.0` | 区间 |
| `*` | 仅允许在开发配置，不允许无锁发布 |

预发布版本不得被普通稳定约束隐式选中。

### 7.3 解析优先级

依赖解析按以下优先级固定：

1. 工作区成员；
2. 明确 `path` 依赖；
3. 已锁定且哈希匹配的缓存；
4. 配置允许的注册表；
5. 明确锁定 commit 的 Git 来源。

同名包的不同版本不能在同一依赖图中静默合并。若语言符号或包作用域无法
区分，必须报版本冲突；首版不设计 npm 风格的多版本同名运行时共存。

### 7.4 源码 import 与包依赖的区别

- 语言规范允许源码模块之间的循环 `import`；
- `nvp` 的包依赖图用于获取、版本和构建顺序；
- 包依赖循环不能被当作普通拓扑排序成功；
- 如果未来允许包级循环，必须定义接口预扫描和构建语义；首版默认拒绝，
  并明确提示“源码 import 循环与包依赖循环不是同一层次”。

## 8. `nvp.lock` 锁文件

### 8.1 目的

锁文件必须使以下内容可重建：

- 依赖包版本；
- 来源和来源版本；
- 下载归档或工作树摘要；
- 包清单摘要；
- 目标 profile；
- ABI/runtime profile；
- 原生编译配置；
- 工具链能力摘要。

“清单 + 锁相同 ⇒ 依赖集合与内容相同”是首版的可复现目标。

### 8.2 锁文件示例

```toml
lock_format = 2
manifest_sha256 = "..."
resolver = "nvp-0.1"
target = "x86_64-unknown-linux-gnu"
abi = "nova-runtime-v1"

[[package]]
name = "text_utils"
version = "1.2.0"
source = "registry+https://registry.nova.example"
source_revision = "sha256:..."
manifest_sha256 = "..."
dependencies = []

[[package]]
name = "image_native"
version = "2.0.1"
kind = "native"
source = "registry+https://registry.nova.example"
source_revision = "sha256:..."
interface_sha256 = "..."
native_config_sha256 = "..."
dependencies = []
```

实际格式在实现时必须使用稳定 TOML 序列化：键排序、数组顺序、换行和编码
规则固定，避免同一图产生无意义 diff。

### 8.3 锁文件更新策略

- `nvp up`：按清单解析并更新锁文件；
- `nvp resolve/build/fetch --locked`：锁文件缺失或解析结果不匹配即失败；
- `nvp resolve/build/fetch --frozen`：只用匹配锁定内容和本地缓存，不联网、不改锁；
- `nvp add`/`remove`：修改直接依赖并重新解析受影响子图；
- 手工编辑锁文件后必须重新校验哈希和依赖图。

## 9. 依赖解析算法

### 9.1 输入

解析器输入：

- 根清单；
- 工作区成员；
- 现有锁文件；
- registry index；
- path/git source 元数据；
- 目标和 ABI profile；
- offline/locked/frozen 策略。

### 9.2 算法步骤

1. 读取根清单并规范化路径、包名和版本；
2. 检查清单 schema、重复键、未知字段和非法组合；
3. 收集工作区成员并建立包身份；
4. 加载锁文件并验证 `manifest_sha256`；
5. 解析直接依赖约束；
6. 深度优先发现依赖包及其清单；
7. 对每个包合并约束并计算候选版本；
8. 过滤目标、ABI、包类型和最低工具版本不匹配的候选；
9. 选择确定性最高的候选，排序键为包名、版本、来源摘要；
10. 发现冲突时输出完整约束来源链；
11. 检测包级循环、缺失包和非法来源；
12. 计算每个包的内容摘要；
13. 生成排序稳定的 `nvp.lock`；
14. 返回依赖图、构建顺序和诊断。

### 9.3 确定性要求

以下因素不得影响解析结果：

- 文件系统遍历顺序；
- 哈希表遍历顺序；
- 网络响应顺序；
- 本机时区和 locale；
- 宿主 CPU；
- 临时目录名称。

网络注册表必须提供带版本和摘要的索引；`nvp` 不应根据实时网页内容猜测
版本。

## 10. 获取、校验和缓存

### 10.0 当前本地 registry index 格式

当前只读取清单显式配置的本地 JSON registry index；远程 registry 的 HTTP、认证、签名
和信任根仍未实现。固定完整 commit 的 Git 依赖是单独的来源类型，HTTPS 需要显式
`--allow-network`，并关闭 hooks、全局配置和子模块递归。
配置方式为 `[registries.default]` 下的 `index = "registry/index.json"`；路径
必须位于项目 workspace 根目录内。文件使用 UTF-8、`format: 1`，包候选按版本
列出，例如：

```json
{"format":1,"packages":{"math_tools":[{"version":"1.2.0",
 "archive":"archives/math_tools-1.2.0.tar.gz","sha256":"<64位小写SHA-256>",
 "target":"x86_64-unknown-linux-gnu","abi":"nova-runtime-v1","kind":"nova"}]}}
```

归档必须是 tar 格式且恰含一个 `nvp.toml`。解析器在满足版本、kind、target、ABI
的候选中选择最高版本。`nvp.lock` 固定所选版本、来源类型、归档摘要及解包源树
摘要。index 只允许本地路径；远程网络获取仍未实现。

缓存对象放在 `.nvp/cache/`，摘要命名；读取前核验归档摘要和缓存源树摘要。并发
写入使用独占锁文件，内容先写入同目录暂存项后原子改名。

### 10.1 内容寻址缓存

缓存键使用：

```text
sha256(source archive or canonical source tree)
```

缓存目录示例：

```text
.nvp/cache/sha256/<prefix>/<digest>/
```

缓存对象必须只读使用；写入采用临时目录、完整校验、原子重命名，避免并发
下载留下半成品。

### 10.2 下载校验

获取包后按顺序执行：

1. 校验传输文件大小上限；
2. 校验归档格式和路径安全；
3. 校验锁文件中的 SHA-256；
4. 校验包清单摘要；
5. 校验签名或信任策略；
6. 解压到隔离目录；
7. 重新计算规范化源树摘要；
8. 写入内容寻址缓存。

拒绝：

- `../` 路径穿越；
- 绝对路径；
- 重复文件名；
- 符号链接逃出包根；
- 特殊设备文件；
- 超过文件数、单文件大小或总大小限制的归档。

### 10.3 离线模式

`--offline` 只能使用本地缓存和 path 依赖。缺失对象必须报告包名、版本、
摘要和需要的来源，不得悄悄使用未锁定的替代版本。

## 11. 源码发现和 `nvc` 编译编排

### 11.1 模块清单

`nvp` 生成给 `nvc` 的显式模块列表：

```text
package root
  ├── src/main.nova
  ├── src/support.nova
  └── dependency/src/lib.nova
```

不能把整个目录直接传给编译器并依赖目录遍历顺序。

### 11.2 编译单元边界

- 一个 `.nova` 文件对应一个模块和编译单元；
- 同包模块的可见性遵守语言规范；
- `import` 图由 `nvc` 解析；
- `nvp` 负责提供包根、模块文件和依赖顺序；
- 同一模块不能被重复映射到两个不同包身份。

### 11.3 编译缓存

编译缓存键至少包含：

```text
source_digest
manifest_digest
dependency_export_digest
compiler_version
contract_version
semantic_baseline
target_profile
abi_profile
pass_configuration
```

命中缓存前必须校验所有键；不得只按源码文件名命中。

### 11.4 产物

每个编译单元或包目标可产生：

- LLVM IR 或 Bitcode；
- ELF relocatable object `.o`；
- 汇编 `.s`；
- 导出元数据；
- 包构建 manifest；
- 诊断和依赖图报告。

`nvp` 不应把未通过 `nvc`/后端验证的文件标成可链接产物。

## 12. 导出元数据和链接前输入

语言规范要求编译器为跨模块信息提供导出元数据。`nvp` 应保留并聚合这些
元数据，但不重新推断符号。

导出元数据至少包括：

- 包名、模块名和包版本；
- 导出名字；
- 修饰后的符号名；
- 函数/成员函数类型签名；
- 类布局和方法表布局；
- 目标 ABI 版本；
- 源 Contract/编译器版本；
- 依赖包身份和内容摘要。

`nvp` 只负责：

1. 收集元数据；
2. 校验元数据之间的包身份、目标和 ABI 一致；
3. 生成供 `nvld` 使用的输入清单；
4. 在 `nvld` 缺失时停止在链接前阶段，或调用用户显式指定的开发链接适配。

`nvp` 不负责：

- 解析 ELF relocation；
- 分配符号地址；
- 选择未声明的 Runtime；
- 修改符号修饰；
- 猜测缺失导出；
- 把多个不兼容 ABI 的对象强行合并。

## 13. 链接阶段行为

### 13.1 默认行为

默认 `nvp build` 只准备经过校验的 IR、manifest、可选对象和构建报告，不链接。
仅当用户显式使用 `--link` 并提供 NVC、backend、NVLD 主程序、object binder、
compiler linker、SDK 和 Runtime interface 后，才调用 `nvc --emit=exe`。链接前查询
`nvld --capabilities` 并校验协议版本、目标、ABI、Runtime 和静态链接扩展。显式链接时工具缺失或失败：

1. `nvp` 完成清单解析、依赖获取、源码编译和目标文件准备；
2. 保留失败诊断并返回非零退出码；
3. 不得生成成功形状的最终可执行文件；
4. 工具缺失、能力拒绝或链接失败分别写入构建报告，已有输出只记录摘要。

Nova 依赖通过 NVC ABI declarations、backend 对象和 NVLD object binder 进入链接流程；
Native 依赖因缺少正式 Native ABI contract 生成暂时拒绝。

### 13.2 NVLD 交接边界

当前 NVC driver 使用显式 argv 调用 backend、`nvld-object-bind` 和
`nvld-compiler-link`，不消费下列 JSON 文件。未来若 NVP 与 NVLD 增加独立机器协议，
该协议可包含：

```text
link-inputs.json
  - target profile
  - ABI/runtime profile
  - object files
  - export metadata
  - native binding manifests
  - required runtime symbols
  - exactly-one-main policy
```

`nvp` 与 `nvld` 的接口版本必须独立编号，版本不兼容时在链接前失败。

## 14. 原生包和 `.novai`

### 14.1 接口边界

原生包必须提供 `<module>.novai`，其受限语法只能包含：

- 函数声明；
- 类声明、字段、成员函数和构造入口；
- `type`；
- `const`。

`.novai` 不得包含：

- 函数体；
- 字段初值；
- `async`；
- 非法构造函数修饰符；
- 不符合规范的引用字段或静态字段。

### 14.2 构建流程

```text
.novai
  → nvc 接口检查
  → 读取 native manifest
  → C/C++ 编译
  → 校验符号/ABI/目标
  → native object + binding manifest
  → 等待 nvld 或显式开发 linker
```

原生包不能把内部 BorrowCell 当成 C referent 地址，不能让宿主异常穿过
Nova 边界，不能依赖未声明的全局初始化顺序。

### 14.3 原生工具链

原生编译器、标准版本、sysroot、编译参数和环境摘要必须写入构建报告。默认
不执行清单中的任意命令；如果未来引入受限 build hook，必须有独立能力声明、
沙箱、超时和输出目录约束。

## 15. 命令行设计

### 15.1 基础命令

```text
nvp init <name>
nvp add <package>@<version>
nvp remove <package>
nvp up
nvp update [package...]
nvp build
nvp run
nvp clean
nvp list
nvp tree
nvp metadata
nvp fetch
nvp publish
```

### 15.2 构建选项

```text
--target <triple>
--abi <profile>
--locked
--frozen
--offline
--release
--emit <ir|obj|asm|metadata>
--linker <path>
--verbose
--diagnostic-format <text|json>
```

目标必须显式记录。首版只接受已实现的 `x86_64-unknown-linux-gnu` 目标；
其它目标应报告能力不足，而不是从宿主 OS 推断或改写成另一目标。

### 15.3 `run` 的边界

`nvp run` 只有在本次 NVC/NVLD pipeline 成功且可执行文件摘要与构建报告一致后才运行；
参数经 argv 传递，不得运行旧的构建产物。

## 16. 构建状态机

```text
ReadManifest
  → ValidateManifest
  → ResolveDependencies
  → VerifyLock
  → FetchSources
  → VerifySources
  → DiscoverModules
  → CompileNova
  → CompileNative
  → VerifyArtifacts
  → PrepareLinkInputs
  → Link (nvld / explicit dev adapter)
  → Run (optional)
```

每个阶段：

- 输入和输出路径固定；
- 失败状态不可进入后续阶段；
- 产物写临时路径后原子提交；
- 日志包含 package、target、profile 和阶段；
- 重复执行不会依赖上次失败留下的半成品。

## 17. 错误处理和退出码

建议错误编号使用独立 `NVP-E-*` 命名空间，不与 `NOVA-E-*` 语言诊断混用：

| 编号 | 含义 |
|---|---|
| `NVP-E-MANIFEST` | 清单语法或字段错误 |
| `NVP-E-IDENTITY` | 包名、版本或路径身份错误 |
| `NVP-E-RESOLVE` | 依赖无法解析或版本冲突 |
| `NVP-E-LOCK` | 锁文件缺失、篡改或与清单不一致 |
| `NVP-E-FETCH` | 获取失败 |
| `NVP-E-INTEGRITY` | 哈希或签名校验失败 |
| `NVP-E-SOURCE` | 源码树不合法 |
| `NVP-E-COMPILE` | `nvc` 或原生编译失败 |
| `NVP-E-ABI` | 目标/ABI/元数据不匹配 |
| `NVP-E-LINKER-UNAVAILABLE` | 未请求链接或 linker 工具未显式提供 |
| `NVP-E-LINK` | 链接输入或链接过程失败 |
| `NVP-E-RUN` | 可执行文件启动失败 |

退出码建议：

```text
0  成功
1  清单、依赖、编译、链接或运行失败
2  CLI 参数或配置错误
3  网络/缓存/完整性失败
4  工具能力或目标不支持
```

错误输出必须包含阶段、包身份、来源、目标 profile 和可操作建议；JSON 诊断
还应包含机器可读的依赖路径和失败节点。

## 18. 安全模型

### 18.1 威胁

- 恶意注册表归档；
- 依赖混淆和同名包；
- 锁文件篡改；
- 归档路径穿越；
- 原生包编译代码执行；
- 构建缓存污染；
- 未声明网络和宿主文件访问；
- 仿冒 Runtime 或 ABI。

### 18.2 防护

- 包名和来源必须显式匹配；
- 锁文件记录源摘要；
- 默认校验 SHA-256；
- 可选签名和信任根；
- 归档路径严格限制；
- 网络、原生编译和 linker 适配均显式授权；
- 包构建使用独立输出目录和超时；
- 不把未校验缓存标为可用；
- 构建报告记录工具和环境摘要。

原生包是代码执行边界，不能仅依赖哈希证明安全。生产环境应使用隔离用户、
容器或操作系统级沙箱；首版 `nvp` 至少要提供 `--allow-native` 明确开关和
警告。

## 19. 可复现构建和供应链报告

每次构建应生成：

```text
build/<profile>/nvp-build.json
```

至少记录：

- nvp、nvc、backend、nvld（如有）的版本；
- Git commit 和工作树状态；
- manifest/lock 摘要；
- 完整依赖图；
- 每个源包的摘要；
- target、ABI、Runtime profile；
- 编译器、LLVM、Clang、LLD 版本；
- 原生包编译器和参数摘要；
- 产物 SHA-256；
- 链接器是否为正式 `nvld`；
- 测试和校验结果。

构建输出不得包含当前时间、随机临时路径或未排序容器内容，除非这些字段
明确标记为非可复现诊断元数据。

## 20. 测试计划

### 20.1 清单和解析

- 最小程序、库包、工作区；
- 缺失字段、重复字段、未知字段；
- 非法名称、版本和路径；
- path、registry、git 来源；
- 包类型和 native 字段组合。

### 20.2 依赖解析

- 精确、caret、tilde、区间约束；
- 版本冲突；
- 锁文件命中和失配；
- 离线模式；
- 包级循环和源码 import 循环区分；
- 文件系统/网络顺序不影响结果。

### 20.3 完整性和安全

- 哈希篡改；
- 签名失败；
- 归档路径穿越；
- 符号链接逃逸；
- 超大归档；
- 缓存并发写入；
- 中断恢复。

### 20.4 编译和链接边界

- 多模块交给 `nvc`；
- Contract/IR/目标文件产物一致；
- ABI/target 不匹配被拒绝；
- 默认不链接并在报告中标明 linker unavailable；
- 显式 NVC/NVLD 工具调用失败时不生成成功形状的产物；
- 缺失 `main`、重复 `main` 在正确阶段报告。

### 20.5 端到端验收

首批验收样例应覆盖仓库已有：

- `tests/nova/point.nova`；
- `tests/nova/inherit.nova`；
- `tests/nova/refs.nova`；
- `tests/nova/async_demo.nova`；
- `tests/nova/multi_mod.nova` 与 `lib_mod.nova`；
- 数组、字符串、构造、虚调用和 Runtime ABI 样例。

未提供真实 backend、NVLD、SDK 和 Runtime interface 时，工具替身验收止于 NVP→NVC
接口交接，不等同真实链接验收：

```text
nvp resolve → nvc → backend → verified .o + metadata + link-inputs.json
```

完整工具链环境的端到端验收应覆盖：

```text
verified .o + metadata + runtime → nvld → executable
```

## 21. 实施分阶段计划

### M0：只读设计和格式验证

- 固定清单 schema；
- 固定 lock schema；
- 实现 parser/serializer 的 golden tests；
- 明确诊断编号和退出码；
- 不下载、不编译、不链接。

### M1：本地依赖和离线构建准备

- `init`、`list`、`tree`、`metadata`；
- path/workspace 依赖；
- lock 生成与 `--locked`；
- 显式模块列表；
- `.nova` 源码交给 `nvc`；
- 产出 metadata 和 link inputs。

### M2：注册表和内容寻址缓存

- registry index；
- 归档下载、哈希和签名；
- offline/frozen；
- 原子缓存写入；
- 供应链报告。

### M3：原生包

- `.novai` 校验；
- C++17 编译隔离；
- binding manifest；
- native target/ABI manifest 字段校验；Native ABI contract 与链接仍未完成；
- `--allow-native` 权限控制。

### M4：链接适配

- 已由 NVC driver 显式调用 backend、NVLD object binder 与 NVLD compiler linker；
- NVP 为 Nova 依赖生成 ABI declarations 并绑定 package objects；
- 已用真实 NVLD、SDK 和 Runtime interface 完成 Nova 依赖的链接与执行验收；
- Native ABI contract 仍需编译器或独立工具生产，之后才能开放 native 依赖链接。

### M5：发布和 CI（已落地基础设施）

- NVP 是 Python 3.11+ 标准库工具，发行物为跨平台源码 zip，不是编译二进制；
- `tools/package-release.py` 生成确定性 `nvp-<version>-src.zip`、`SOURCE_INFO.json` 和 `SHA256SUMS`；
- CI 在 Ubuntu Python 3.11/3.12 跑单元测试，并对 zip 做 clean-room 解压、`--version` 和回归；
- 单元测试覆盖 tar 穿越/符号链接/重复条目、缓存损坏、锁回滚和来源摘要；
- 与 NVC/backend/NVLD 的目标、ABI、对象协议和工具版本兼容矩阵见 [发布说明](../releasing.md) 和[使用手册](使用手册.md)。

## 22. 首版验收标准

首版 `nvp` 达标必须同时满足：

1. 合法清单和锁文件可解析、序列化和稳定重建；
2. path/workspace 依赖可确定解析；
3. 版本冲突、哈希不匹配和目标不兼容有明确错误；
4. 离线、locked、frozen 语义可验证；
5. 模块列表显式传给 `nvc`；
6. 不修改 Nova 语言语义和前端 Contract；
7. 生成目标、ABI、包身份和依赖摘要；
8. `nvld` 缺失时明确停止在链接前；
9. 显式开发链接器适配有清晰标识和独立测试；
10. 原生包不会在无授权时执行；
11. 构建报告可追踪完整输入和工具版本；
12. 失败不生成成功形状的最终可执行文件。

## 23. 当前未决事项

以下事项不能由本设计单方面冻结：

- 注册表认证、签名算法、信任根分发和远程发布协议；
- 原生包沙箱的具体实现；
- 生产 Runtime 的发布包和长期版本兼容策略；
- 多目标 profile 的 ABI 和运行时矩阵；
- 共享库、动态包和插件；
- 包级循环依赖是否在未来支持；
- 包元数据与语言规范中导出元数据的最终字段集合。

`nvld` 的请求 schema 1、`nvc-nova-2.0-elf-v1` 对象协议和 `nova-runtime-v1` Runtime family
已由 [NVLD 工程契约](https://github.com/nova-compiler-linker/nvld/blob/main/docs/engineering-contract.md)
和 `nvld --capabilities` 冻结；NVP 只消费这些显式能力，不自行推断。

任何涉及语言语义、ABI 或链接器行为的冲突，必须回到相应规范板块和
跨团队接口评审，不通过 `nvp` 默认行为偷偷作出裁决。

