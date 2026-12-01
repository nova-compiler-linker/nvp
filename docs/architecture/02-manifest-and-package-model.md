# 清单与包模型

## 1. 职责

清单与包模型模块把磁盘上的 `nvp.toml` 和源目录转换为严格的 `Package`/`Dependency` 对象。它是所有解析、锁文件和构建流程的共同输入边界。

该模块负责结构校验，不负责 Nova 名字解析、类型检查或 lowering。

## 2. 核心符号

| 符号 | 作用 |
|---|---|
| `_read_manifest()` | 读取 UTF-8 TOML，并计算原始文件 SHA-256 |
| `_check_keys()` | 拒绝未知字段 |
| `Dependency` | 不可变依赖声明 |
| `Package` | 可变解析上下文中的包视图 |
| `load_package()` | 校验清单并构造 `Package` |
| `Package.source_digest` | 确定性源树摘要 |
| `Package.modules()` | 收集 `src/` 下的 `.nova` 模块 |

## 3. 清单结构

顶层只允许：

```toml
[package]
[build]
[dependencies]
[registries]
[native]
[workspace]
```

### 3.1 `[package]`

允许字段：

- `name`：包名，必须匹配 `[A-Za-z_][A-Za-z0-9_]*`；
- `version`：SemVer 2.0 版本；
- `edition`：当前只接受 `nova-2`；
- `targets`：只允许 `main` 和 `library`，值必须是相对路径字符串。

`name` 与 `version` 共同形成用户可见身份 `name@version`。当前依赖图以包名作为唯一键，因此同名不同版本会被解析器拒绝。

### 3.2 `[build]`

允许：

- `target`：可选，若声明必须与本次构建 target 一致；
- `abi`：可选，若声明必须与本次构建 ABI 一致。

目标配置不会从宿主推断。清单值和 CLI 值不一致时，在解析阶段失败。

### 3.3 `[dependencies]`

每个依赖可以写成版本字符串：

```toml
[dependencies]
math = "^0.2.0"
```

也可以写成表：

```toml
[dependencies]
math = { version = "^0.2.0", registry = "default", kind = "nova" }
local = { path = "../local", kind = "nova" }
pinned = { git = "https://example.invalid/repo.git", rev = "<40-or-64-hex>", kind = "nova" }
```

依赖字段只允许：

- `version`、`path`、`registry`、`git`、`rev`、`kind`。

约束：

- `path`、`registry`、`git` 最多声明一个来源；
- path 必须是相对路径；
- `kind` 只能是 `nova` 或 `native`；
- Git 必须同时提供完整 40 或 64 位十六进制 commit；
- Git URL 只接受无凭据的 HTTPS 或受限 `file://`；
- `rev` 只能与 Git 来源一起使用。

### 3.4 `[registries]`

每个 registry 只允许 `index` 字段，且 index 必须是相对路径：

```toml
[registries]
default = { index = "registry/index.json" }
```

当前没有远程 registry 客户端。index 的实际格式由来源解析模块校验。

### 3.5 `[native]`

Native 包通过 `[native]` 表识别，允许字段：

- `interface`：必须以 `.novai` 结尾；
- `compiler`：`cc` 或 `cxx`；
- `standard`：C 只接受 `c11`/`c17`，C++ 只接受 `c++17`；
- `target`、`abi`；
- `sources`：非空相对源文件列表；
- `include_dirs`：相对目录列表。

清单加载时会调用 `validate_native_interface()` 做受限结构检查。详见 [Native 包](08-native.md)。

### 3.6 `[workspace]`

允许：

- `members`：相对成员目录列表；
- `default_members`：必须是 `members` 的子集。

约束：

- 路径不能是绝对路径，不能包含 `*` 或 `?`；
- 成员不能逃逸 workspace root；
- 成员不能就是 root 本身；
- 每个成员必须存在 `nvp.toml`；
- 成员路径不能重复。

## 4. `Package` 数据模型

```text
Package
 ├─ 身份：name/version/edition/kind
 ├─ 文件：root/manifest_digest
 ├─ 依赖：dependencies[]
 ├─ 来源：source_type/source_reference/archive_sha256/git_revision
 ├─ Nova：modules()
 ├─ Native：interface/compiler/standard/sources/include_dirs
 └─ Workspace：members/default_members
```

`manifest_digest` 固定原始清单字节；`source_digest` 固定包内容。两者服务不同层次：

- manifest 变化会改变依赖声明身份；
- 源文件变化会改变包内容身份。

## 5. 源树摘要

`Package.source_digest` 使用确定性遍历计算 SHA-256：

- 路径按相对 POSIX 形式参与摘要；
- 目录和文件按名称排序；
- 排除 `.git`、`.hg`、`.svn`；
- 排除 `.nvp`、`build`；
- 排除 `nvp.lock`、`.nvp-archive-sha256`、`.nvp-source-sha256`；
- 拒绝源树中的符号链接；
- 只纳入常规文件。

这样 Git fetch、锁文件更新和 NVP 缓存目录不会无意义地改变包内容身份，但真实源码变化仍会使缓存和锁校验失效。

## 6. 模块发现

`Package.modules()`：

1. 要求存在 `src/` 目录；
2. 递归收集 `src/**/*.nova`；
3. 按路径排序；
4. 跳过符号链接。

当前实现把发现的全部 `.nova` 文件交给 NVC。`[package.targets]` 仍会校验，但模块收集不按 `main`/`library` 过滤；入口由 `--entrypoint` 控制。

## 7. 关键不变量

- 同一份清单字节总是得到同一 `manifest_digest`。
- 未知字段不会被静默忽略。
- 依赖来源声明必须唯一且类型明确。
- 包内容摘要不受版本控制元数据影响。
- 所有受管理路径必须位于允许根内。
- 包模型不预设 Nova 源码语义正确。

## 8. 测试覆盖

`tests/test_nvp.py` 覆盖：

- 未知字段与 target 不匹配拒绝；
- 依赖名与解析包名一致性；
- 同名同版本不同内容拒绝；
- path 依赖逃逸拒绝；
- workspace 重复与逃逸拒绝；
- Native 接口扩展名和结构校验；
- 源摘要忽略 VCS 元数据；
- 锁文件跨 checkout 迁移。
