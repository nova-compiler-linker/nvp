# 锁文件、来源与完整性

## 1. 职责

本模块保证“解析到的包”和“实际使用的包内容”可复现、可校验：

- 生成和验证 `nvp.lock` format 2；
- 读取本地 registry index；
- 获取固定 commit 的 Git 来源；
- 校验归档摘要与包身份；
- 安全解压 tar；
- 维护 workspace 相对来源引用；
- 支持 frozen 离线恢复。

## 2. 核心符号

| 符号 | 作用 |
|---|---|
| `lock_text()` | 序列化 format 2 锁文件 |
| `write_atomic()` | fsync 后原子替换文件 |
| `resolve_registry()` | 本地 index 选择、缓存恢复、归档校验 |
| `resolve_git()` | 隔离 Git 缓存、固定 commit、archive 与校验 |
| `_unique_json_object()` | 拒绝 JSON 重复键 |
| `extract_archive()` | 受限 tar 解压 |
| `_safe_member_name()` | 归档路径规范化与攻击拒绝 |
| `ensure_no_symlink_components()` | 防止受管理路径被符号链接重定向 |

## 3. 锁文件 format 2

锁文件是确定性 TOML：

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
manifest_sha256 = "..."
source_sha256 = "..."

[[package]]
name = "math"
version = "1.2.0"
kind = "nova"
source = "registry:default"
source_type = "registry"
archive_sha256 = "..."
manifest_sha256 = "..."
source_sha256 = "..."
```

### 3.1 固定字段

- `lock_format`：当前为 `2`；
- `target`、`abi`：本次解析 profile；
- `root`：根包名；
- 每个 `[[package]]`：
  - `name`、`version`、`kind`；
  - `source`、`source_type`；
  - 可选 `archive_sha256`；
  - 可选 `git_revision`；
  - `manifest_sha256`；
  - `source_sha256`。

### 3.2 来源引用

| 来源 | `source_type` | `source` 示例 |
|---|---|---|
| 根包 | `workspace` | `workspace:.` |
| workspace 成员 | `workspace` | `workspace:packages/core` |
| path 依赖 | `path` | `path:../core` |
| registry | `registry` | `registry:default` |
| Git | `git` | `git:<url>#<commit>` |

workspace 引用使用相对路径，因此整个 checkout 移动到另一个绝对目录不会改变锁文件。

### 3.3 锁校验

locked/frozen 模式会校验：

- format、target、ABI 和 package 表；
- 重复包名；
- root 身份；
- workspace 成员版本、来源、manifest 和源摘要；
- 每个依赖的来源、版本、manifest 和源摘要；
- registry archive 摘要；
- Git commit 与 archive 摘要。

命令层还会把重新生成的锁文本与现有文件逐字节比较，确保序列化没有漂移。

## 4. 本地 registry

### 4.1 Index 格式

registry index 只接受：

```json
{
  "format": 1,
  "packages": {
    "math": [
      {
        "version": "1.2.0",
        "archive": "math-1.2.0.tar",
        "sha256": "<64 hex>",
        "target": "x86_64-unknown-linux-gnu",
        "abi": "nova-runtime-v1",
        "kind": "nova"
      }
    ]
  }
}
```

约束：

- 顶层只能有 `format` 和 `packages`；
- JSON 不允许重复键；
- candidate 只允许 `version/archive/sha256/target/abi/kind`；
- 版本、摘要和归档名必须有效；
- 同一包不能有重复版本候选；
- index 必须位于允许的项目根父目录范围内；
- 归档必须位于 index 所在目录范围内。

### 4.2 候选选择

筛选顺序：

1. target 匹配；
2. ABI 匹配；
3. kind 匹配；
4. locked 时版本和 archive 摘要匹配；
5. 满足依赖版本范围。

剩余候选按 SemVer 优先级选最高版本。没有可用候选时明确失败，不回退到任意文件。

### 4.3 归档校验与发布

1. 复制归档到临时目录；
2. 计算 SHA-256 并与 index 比较；
3. 安全解压；
4. 要求归档中恰好一个 `nvp.toml`；
5. 校验包名、版本和 kind；
6. 计算源树摘要；
7. 写入 `.nvp-archive-sha256` 和 `.nvp-source-sha256`；
8. 原子发布到内容寻址缓存。

## 5. frozen 与缓存恢复

locked registry 依赖优先使用：

```text
.nvp/cache/sha256/<digest[0:2]>/<digest>/
```

恢复条件：

- 存在 `nvp.toml`；
- archive marker 与锁定摘要一致；
- source marker 与重新计算的源摘要一致；
- 包名和版本与锁一致。

任何条件不满足都会视为缓存缺失或损坏。frozen 模式下不会重新下载，而是报 `NVP-E-FETCH`。

## 6. Git 来源

### 6.1 固定性

Git 依赖必须提供完整 commit，禁止分支名、tag 或短哈希。获取后再次执行 `rev-parse <rev>^{commit}`，确认结果与请求完全一致。

### 6.2 隔离环境

Git 子进程使用受限环境：

- `GIT_CONFIG_NOSYSTEM=1`；
- `GIT_CONFIG_GLOBAL=/dev/null`；
- `GIT_TERMINAL_PROMPT=0`；
- `GIT_ALLOW_PROTOCOL=https:file`；
- 固定 `LC_ALL=C`、`LANG=C`；
- hooks path 指向空设备；
- 不递归子模块。

本地 `file://` 来源可以离线使用；HTTPS 获取必须同时满足在线模式和 `--allow-network`。

### 6.3 归档流程

```text
bare cache repo
  → fetch --depth=1 --no-tags --no-recurse-submodules <url> <commit>
  → rev-parse 校验
  → git archive --format=tar <commit>
  → 限制 archive 总大小
  → SHA-256
  → extract_archive
  → 包身份与版本范围校验
  → 原子发布来源缓存
```

Git commit 签名和远程身份策略尚未实现。固定 commit 只保证内容定位，不保证来源可信。

## 7. tar 安全解压

`extract_archive()` 拒绝：

- 空路径；
- 绝对路径与 Windows 驱动器路径；
- `..` 路径穿越；
- 反斜杠路径；
- 重复规范化路径；
- 符号链接；
- 硬链接；
- 设备、FIFO 等特殊文件；
- 多个或缺失 `nvp.toml`。

限制：

| 限制 | 当前值 |
|---|---|
| 压缩归档 | 512 MiB |
| 条目数 | 10,000 |
| 单文件 | 64 MiB |
| 解压总大小 | 512 MiB |

解压先写入临时目录，只有全部校验成功才替换目标缓存目录。

## 8. 原子写与路径安全

`write_atomic()`：

1. 在同目录创建临时文件；
2. 写入并 `fsync`；
3. 保留已有权限或使用 `0644`；
4. `replace()` 原子替换；
5. `fsync` 父目录。

受管理路径在写入前调用 `ensure_no_symlink_components()`，避免缓存或构建目录中的符号链接把操作重定向到项目外。

## 9. 错误分类

- `NVP-E-LOCK`：锁缺失、漂移或格式错误；
- `NVP-E-REGISTRY`：index、候选或本地来源错误；
- `NVP-E-GIT`：Git 获取或 commit 校验错误；
- `NVP-E-FETCH`：离线来源不可用；
- `NVP-E-ARCHIVE`：不安全或不支持的归档；
- `NVP-E-INTEGRITY`：摘要或包身份不匹配；
- `NVP-E-PATH`：路径逃逸或符号链接。

## 10. 测试覆盖

- 重复 JSON 键拒绝；
- registry 归档校验与缓存；
- 并发 registry 解析只发布一个有效缓存项；
- archive 路径穿越、Windows 路径和符号链接拒绝；
- managed cache 符号链接拒绝；
- 本地 Git 固定来源与 frozen 缓存；
- HTTPS Git 未授权拒绝；
- 同名同版本不同内容拒绝；
- frozen 缓存损坏或缺失拒绝；
- 锁文件跨 checkout 保持稳定。
