# Nova 构建编排与报告

## 1. 职责

Nova 构建模块把 `ResolvedGraph` 转换为可审计的工具调用和产物：

- 确定构建顺序；
- 收集 `.nova` 模块；
- 计算 artifact cache key；
- 调用 NVC 生成 IR 与 lowering manifest；
- 可选调用 backend 生成对象；
- 复核源码与工具快照；
- 写 `nvp-build.json`。

链接是独立子流程，见 [NVC/NVLD 链接接入](07-linker-integration.md)。

## 2. 核心符号

| 符号 | 作用 |
|---|---|
| `manifest_line()` | 生成包、模块和 Native 元数据行 |
| `write_plan()` | 创建初始构建报告 |
| `compile_graph()` | 非链接 Nova 构建主管线 |
| `_link_input()` | 记录单包 IR/manifest/对象摘要 |
| `_restore_artifact_cache()` | 恢复 Nova 产物缓存 |
| `_store_artifact_cache()` | 发布 Nova 产物缓存 |
| `_tool_metadata()` | 采集工具路径、版本和摘要 |
| `_verify_package_snapshot()` | 复核包内容快照 |
| `_verify_tool_snapshot()` | 复核工具快照 |

## 3. 输入与前置条件

`command_build()` 在调用构建模块前完成：

1. 依赖解析；
2. locked/frozen 锁校验；
3. workspace executable target 选择；
4. Native 授权和编译器前置检查；
5. 链接模式下的 Native 拒绝；
6. 必要时更新锁文件；
7. 创建初始报告。

非链接 Nova 编译要求显式 `--nvc`。如果只提供 `--backend` 而没有 `--nvc`，会在编译前报错。

## 4. 构建顺序

`ResolvedGraph.build_order()` 使用 DFS：

```text
visit(package):
  mark visited
  for dependency in sorted(package.dependencies):
    visit(dependency)
  append(package)
```

因此依赖总在消费者之前。Workspace 非链接构建以 root 和默认成员为起点；没有显式 build roots 时退化为全部包。

`dependency_order(root)` 用于链接，只返回指定 executable root 的传递 Nova 依赖，不包含 root 自身。

## 5. 单包编译流程

对每个 Nova 包：

```text
_verify_package_snapshot()
  → package.modules()
  → 确认模块非空
  → 计算直接依赖导出摘要
  → 计算 cache key
  → 尝试恢复 artifact cache
      ├─ 命中：恢复 IR/manifest/object，复核快照
      └─ 未命中：调用 NVC，可选调用 backend，复核快照，发布缓存
  → 记录 link_input 和 cache hit/miss
  → 更新 dependency_exports[package.name]
```

### 5.1 输出文件

目标根目录：

```text
.nvp/build/x86_64-unknown-linux-gnu/
```

每个包：

```text
<package>.ll
<package>.ll.json
<package>.o        # 仅提供 backend 时
```

构建报告：

```text
nvp-build.json
```

### 5.2 NVC 命令

基础参数：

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

模块按路径排序后逐个作为 argv 传入，不经过 shell。`--entrypoint` 只对 graph root 且用户显式请求时添加。

### 5.3 Backend 桥接

存在 backend 时，通过同目录的 `backend_bridge.py` 调用：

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

桥接不链接 LLVM，也不解释 Nova 语义。

## 6. 缓存记录

每个包的缓存命中或未命中写入报告：

```json
{
  "cache_hits": ["core"],
  "cache_misses": ["app"]
}
```

缓存 key 与恢复校验细节见[内容寻址缓存](05-cache.md)。

## 7. 构建报告 schema 1

初始报告包含：

```text
schema
target
abi
runtime_profile
nvp_version
manifest_sha256
lock_sha256
toolchain
dependency_graph
linker
packages
link_inputs
native_link_inputs
cache_hits/cache_misses
native_cache_hits/native_cache_misses
```

### 7.1 `toolchain`

记录 NVP、NVC、backend、backend bridge，以及构建过程中使用的 Native/NVLD 工具。每项尽可能包含：

- `path`：规范化绝对路径；
- `sha256`：二进制摘要；
- `version`：`--version` 的第一行输出。

无法查询版本时保留 `null`，不伪造版本。

### 7.2 `packages`

每包记录：

- 名称、版本、kind；
- 相对 root；
- manifest 与源摘要；
- Nova 模块列表或 Native 元数据。

### 7.3 `linker`

非链接构建初始状态：

```json
{
  "status": "unavailable",
  "required": "nvld"
}
```

这表示没有请求链接，不是链接失败，也不是可执行文件已生成。

## 8. 非链接构建的退出语义

`command_build()` 在完成产物准备后：

- 打印报告路径；
- 输出“未提供 linker 选项，未生成可执行文件”；
- 返回 `4`。

因此自动化脚本不能把退出码 `4` 当作可执行文件构建成功。若显式传入 `--allow-dev-link`，仍会返回 linker unavailable 错误，不会绕过协议。

## 9. 快照与并发变化

NVP 在以下时点复核：

- 编译前；
- 缓存恢复后；
- NVC/backend 返回后；
- 缓存发布前。

检查内容包括：

- `resolved_source_digest == package.source_digest`；
- manifest 文件摘要未变；
- 工具路径、版本和二进制摘要未变。

如果构建期间源码或工具被替换，NVP 报错，不发布成功报告。

## 10. 失败与旧产物

构建失败不会把旧文件标记为本次成功。链接失败时，报告额外记录：

- `linker.status`；
- `stage`；
- 错误码与消息；
- root package；
- 输出路径；
- `output_state`：旧输出是否存在、大小和摘要。

非链接编译失败可能保留临时或旧文件，但不会写入 `linker.status=succeeded`。

## 11. 测试覆盖

- 无 linker 的 build 只写计划并返回 `4`；
- 显式链接生成验证后的 executable；
- 缓存命中与源码变化失效；
- 构建期间源文件变化拒绝；
- 构建报告记录绝对工具路径；
- 链接失败不伪装成功；
- 链接期间工具替换拒绝；
- workspace 默认成员构建；
- `nvp run` 只运行报告验证的新鲜产物。
