# CLI 与命令层

## 1. 职责

CLI 层是用户、脚本和包管理器内部模块之间的边界，负责：

- 定义命令与参数；
- 将参数转换为 `argparse.Namespace`；
- 分派到命令处理函数；
- 把内部 `NvpError` 转换为稳定错误码和非零退出码；
- 控制命令的读写范围与退出语义。

CLI 不实现依赖解析、缓存或工具协议，这些逻辑由对应模块承担。

## 2. 入口与物理文件

```text
tools/nvp
  └─ exec python3 tools/nvp.py "$@"
       └─ nvp.main()
            ├─ parser()
            └─ args.function(args)
```

- `tools/nvp` 是 POSIX shell 启动器，只负责定位同目录的 `nvp.py`。
- `tools/nvp.py` 中的 `parser()` 构建 `argparse` 命令树。
- `main()` 捕获 `NvpError`、`OSError` 和 `subprocess.SubprocessError`，打印诊断并返回退出码。

Python 3.11 以下会在导入 `tomllib` 时直接退出，因为当前实现依赖标准库 TOML 解析器。

## 3. 命令模型

### 3.1 项目与依赖命令

| 命令 | 处理函数 | 主要副作用 |
|---|---|---|
| `init` | `command_init` | 创建 `nvp.toml` 和 `src/` |
| `resolve` | `command_resolve` | 解析、输出图、默认写 `nvp.lock` |
| `up` | `command_resolve` | 与 `resolve` 相同，是常用别名 |
| `list` | `command_list` | 输出包清单 |
| `tree` | `command_tree` | 输出依赖关系 |
| `metadata` | `command_metadata` | 输出稳定 JSON 元数据 |
| `fetch` | `command_fetch` | 获取并校验来源，不编译、不写锁 |
| `add` | `mutate_dependencies` | 修改 manifest、重建 lock，失败回滚 |
| `remove` | `mutate_dependencies` | 修改 manifest、重建 lock，失败回滚 |
| `update` | `command_update` | 更新全部或指定 registry 包的 lock |
| `publish` | `command_publish` | 生成本地 registry 归档并更新 `format: 1` index |
| `clean` | `command_clean` | 删除 `.nvp/build`，可选删除 `.nvp/cache` |

`resolve`、`metadata`、`fetch`、`build` 和 `run` 支持 `--locked` 或 `--frozen`。`--frozen` 在内部同时打开离线与锁定模式。

### 3.2 构建命令

| 命令 | 处理函数 | 行为 |
|---|---|---|
| `build` | `command_build` | 准备 IR/manifest/对象；显式 `--link` 时生成可执行文件 |
| `run` | `command_run` | 先执行完整链接构建，再验证并运行本次产物 |

`build` 不是单纯的“编译”开关。没有 `--nvc` 时，它仍会解析依赖并写构建计划；没有 `--link` 时，它不会生成可执行文件。

`run` 复用 `command_build()`，但强制开启 `args.link`，随后读取本次 `nvp-build.json`，核对输出路径和 SHA-256，最后通过 argv 启动程序并转发退出码。

## 4. 参数分组

### 4.1 通用参数

`resolve/list/tree/metadata/up/fetch/add/remove/update/build/run/clean` 共享：

- `--manifest`：项目清单路径；省略时使用当前目录的 `nvp.toml`；
- `--target`：目标 triple；
- `--abi`：Runtime ABI；
- `--offline`：禁止联网获取；
- `--allow-network`：允许固定 commit 的 HTTPS Git 获取。

`--target` 与 `--abi` 的默认值是当前唯一受支持 profile，不是根据宿主系统计算出来的。

### 4.2 构建参数

构建相关命令增加：

- 锁模式：`--locked`、`--frozen`、`--no-lock`；
- Nova 工具：`--nvc`、`--backend`、`--entrypoint`、`--pass`；
- Native：`--allow-native`、`--native-cc`、`--native-cxx`；
- 链接：`--link`、`--nvld`、`--nvld-object-bind`、`--nvld-compiler-link`；
- ABI 输入：`--sdk`、`--runtime-interface`；
- 输出与 workspace：`--output`、`--workspace-member`；
- 透传诊断：`--build-directory`、`--link-cache-directory`、`--link-map`、`--link-trace`。

参数只负责表达用户意图。路径边界、能力兼容、工具摘要和响应验证由对应模块执行。

## 5. 控制流

以 `build --link` 为例：

```text
parser()
  → command_build(args)
      → resolve_from_args(args)
      → 锁校验与 target package 选择
      → Native 前置检查
      → write_plan()
      → compile_graph()（仅非链接路径）
      → compile_native_graph()（仅允许的非链接 native 路径）
      → 链接子流程
          → capabilities
          → SDK/Runtime interface
          → dependency objects
          → nvc --emit=exe
          → response verification
          → 最终报告
  → main() 打印错误或返回退出码
```

## 6. 退出码与诊断

| 退出码 | 含义 |
|---|---|
| `0` | 命令成功完成 |
| `1` | 一般用户错误、校验失败、工具失败或 I/O 错误 |
| `4` | 已准备产物但未提供 linker，或显式开发链接入口不可用 |

`NvpError` 携带稳定 `code`，输出格式为：

```text
<NVP-E-...>: <message>
```

CLI 层不吞掉异常后返回成功。链接失败时，`command_build()` 先把失败阶段写入报告，再重新抛出错误，由 `main()` 输出诊断。

## 7. 扩展命令时的约束

新增命令应：

1. 在 `parser()` 注册明确的子命令和处理函数；
2. 复用 `resolve_from_args()`，不要另写一套目标或锁语义；
3. 明确是否写 manifest、lock、缓存或构建报告；
4. 对可审计工具调用记录路径、版本和摘要；
5. 使用 `NvpError` 分类失败，不打印 traceback 代替用户诊断；
6. 增加单元测试，覆盖成功、拒绝和写文件范围。
