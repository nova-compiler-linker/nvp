# NVC/NVLD 链接接入

## 1. 职责

链接模块在用户显式请求 `--link` 时，协调 NVC、backend 和 NVLD 完成可执行文件交付。NVP 不解析 ELF、不解析符号、不做重定位，也不实现 linker 算法。

它负责：

- 在编译前确认 NVLD 能力和 ABI 输入；
- 为 Nova 依赖生成并绑定对象；
- 把依赖对象和 root 源码交给 NVC executable pipeline；
- 验证工具 JSON 响应和最终产物；
- 把成功或失败状态写入构建报告；
- 为 `nvp run` 提供新鲜产物验证依据。

## 2. 核心符号

| 符号 | 作用 |
|---|---|
| `_nvld_capabilities()` | 查询并校验 NVLD capabilities |
| `_link_input_identity()` | 校验 SDK 与 Runtime interface |
| `compile_link_dependencies()` | 生成、编译并绑定 Nova 依赖对象 |
| `_verify_bound_object_response()` | 校验 object binder 响应 |
| `_verify_linker_response()` | 校验最终 NVLD 响应 |
| `write_link_failure()` | 记录失败阶段与旧输出状态 |
| `command_run()` | 验证报告后运行产物 |

## 3. 显式前置条件

链接要求全部显式提供：

- `--nvc`；
- `--backend`；
- `--nvld`；
- `--nvld-object-bind`；
- `--nvld-compiler-link`；
- `--sdk`；
- `--runtime-interface`；
- `--entrypoint`。

输出默认是项目根目录下的目标包名，也可用 `--output` 指定。

含 Native 依赖的图在链接开始前直接拒绝，因为 Native C ABI contract 与对象绑定协议尚未交付。

## 4. 处理阶段

链接状态机使用以下阶段：

| 阶段 | 含义 |
|---|---|
| `tools` | 必需工具或参数缺失 |
| `capabilities` | NVLD 能力不匹配 |
| `link_inputs` | SDK/Runtime interface 不一致 |
| `dependencies` | Nova 依赖编译或对象绑定失败 |
| `link` | NVC/NVLD 最终链接失败 |
| `verification` | 工具响应或输出摘要验证失败 |

阶段决定失败报告中的 `linker.status`：

- `tools` → `unavailable`；
- `capabilities`/`link_inputs` → `rejected`；
- 其余 → `failed`。

## 5. NVLD capabilities

NVP 执行：

```text
nvld --capabilities
```

要求返回单个 JSON 对象，并校验：

- `schema == 1`；
- `tool == "nvld"`；
- `operations` 包含 `link`；
- `targets` 包含本次 target；
- `abi` 包含 `nvc-nova-2.0-elf-v1`；
- `runtime` 包含 `nova-runtime-v1`；
- `extensions` 包含 `nvc-2.0-static-link`；
- `version` 是非空字符串。

返回的工具路径、二进制摘要、版本和完整 capabilities 会写入报告。

## 6. SDK 与 Runtime interface

### 6.1 SDK descriptor

要求：

- schema 1；
- `triple` 与 target 一致；
- `target.profile == "x86_64-linux-gnu"`；
- `target.abi == "nvc-nova-2.0-elf-v1"`；
- `target.runtime.family == "nova-runtime-v1"`；
- 存在非空 `runtime-version`；
- `libraries` 是列表，并收集其中摘要。

### 6.2 Runtime interface

要求：

- schema 1；
- `target` 一致；
- `abi-family == "nova-runtime-v1"`；
- `logical-type-policy == "native-c-abi-v1"`；
- `provides` 是列表；
- `archive-digest` 必须出现在 SDK 的库摘要集合中。

报告记录 SDK 和 interface 的路径、文件摘要、Runtime 版本、目标、archive digest 和提供实体数量。

## 7. Nova 依赖对象流水线

对 `dependency_order(link_root)` 中的每个 Nova 依赖：

```text
nvc
  --target <target>
  --package <name>
  --output <name>.link-dependency.ll
  --manifest <name>.link-dependency.json
  --abi-declarations <name>.abi.json
  --abi-package-origin <source_reference>
  --abi-package-version <version>
  <modules...>
  ↓
backend_bridge.py --emit obj
  ↓
<name>.o
  ↓
nvld-object-bind
  --declarations
  --runtime-interface <interface>
  <object> <abi.json> <bound.o>
  ↓
验证 binder JSON 响应
  ↓
记录 bound object、ABI、IR、manifest 摘要
```

依赖按拓扑顺序处理。每个产物必须存在且非空；包和工具快照在阶段结束后再次复核。

### 7.1 Object binder 响应

要求：

- schema 1；
- `status == "ok"`；
- `path` 与请求输出完全一致；
- `digest == "sha256:<actual>"`；
- `size` 与文件大小一致；
- `already-bound` 是布尔值。

报告保存 `already_bound` 和可选 warning。

## 8. 最终 executable pipeline

NVP 调用：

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

NVC 负责调用 NVLD compiler link 并转发机器响应。NVP 不直接拼装 ELF 链接命令行。

可选透传参数：

- `--build-directory`；
- `--link-cache-directory`；
- `--link-map`；
- `--link-trace`。

## 9. 最终响应验证

NVC 返回码为 0 还不够。NVP 解析 stdout 中的 NVLD JSON，并要求：

- schema 1；
- `status == "ok"`；
- `diagnostics` 是列表且没有 `severity == "error"`；
- `outputs` 恰好一项；
- 输出 kind 是 `executable`；
- 路径与请求一致；
- digest 与实际文件 SHA-256 一致；
- size 与实际文件大小一致。

随后再次确认输出文件存在且非空，并复核 NVC、backend、binder、compiler-link 和 NVLD 工具摘要。

只有全部验证通过，才写：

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

## 10. 失败报告

失败时 `write_link_failure()` 更新同一报告：

```json
{
  "linker": {
    "status": "failed",
    "stage": "link",
    "error": {
      "code": "NVP-E-LINKER",
      "message": "..."
    },
    "output_state": {
      "present": true,
      "size": 456,
      "sha256": "..."
    }
  }
}
```

`output_state` 只描述磁盘上已有文件，不表示它由本次构建生成。

## 11. `nvp run`

`nvp run`：

1. 强制进入 `command_build(link=True)`；
2. 构建失败时直接返回，不执行旧程序；
3. 重新解析图并选择 root/member；
4. 读取当前报告；
5. 要求 `linker.status == "succeeded"`；
6. 要求报告输出路径与本次目标一致；
7. 重新计算 executable SHA-256 并与报告比较；
8. 用 argv 启动程序，转发参数和退出码。

参数不经 shell，工作目录为项目根。

## 12. 测试与验收边界

单元测试使用明确标注的 backend/NVLD 替身验证：

- capabilities 拒绝；
- SDK/Runtime 不一致；
- Nova 依赖对象绑定；
- 最终响应路径、大小、摘要校验；
- 工具替换；
- 失败阶段与旧产物记录；
- `run` 新鲜产物限制。

真实 NVLD 集成脚本验证最小程序、Runtime 输出、依赖对象、workspace、确定性重建和失败路径。替身测试不能替代真实 ELF 链接验收；真实验收也不代表其他 OS/profile 或 Native 链接已支持。
