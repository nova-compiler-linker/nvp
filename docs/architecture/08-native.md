# Native 包

## 1. 职责

Native 模块负责受限的 C/C++ 包输入：

- 校验 `[native]` 清单；
- 对 `.novai` 接口做词法感知的受限结构检查；
- 显式调用 C/C++ 编译器生成对象；
- 扫描并固定头文件依赖；
- 缓存 Native 对象；
- 在报告中记录接口、源码、工具和对象摘要。

它不实现 Native ABI contract，不自动推断 ABI，也不提供 OS 级沙箱。当前含 Native 依赖的图不能进入最终链接。

## 2. 核心符号

| 符号 | 作用 |
|---|---|
| `load_package()` | 校验 Native 清单字段并构造包模型 |
| `validate_native_interface()` | `.novai` 词法扫描与受限声明检查 |
| `compile_native_graph()` | Native 包编译主管线 |
| `_native_dependencies()` | 使用编译器 `-M` 扫描依赖 |
| `_verify_native_dependencies()` | 复核头文件与源文件摘要 |
| `_restore_native_cache()` | 恢复 Native 对象缓存 |
| `_store_native_cache()` | 发布 Native 对象缓存 |

## 3. 清单模型

Native 包由 `[native]` 表识别：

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

- `interface` 必须存在、位于包内且以 `.novai` 结尾；
- C 只接受 `c11`/`c17`；
- C++ 只接受 `c++17`；
- 源文件扩展名必须与 compiler family 一致；
- sources 和 include_dirs 必须是相对路径；
- 所有路径必须位于包内；
- target/ABI 必须与当前受支持 profile 一致。

## 4. `.novai` 检查范围

`validate_native_interface()` 使用正则词法扫描，识别并跳过：

- 空白；
- `//` 注释；
- `#` 注释；
- `/* ... */` 注释；
- 单引号和双引号字符串。

因此注释或字符串中的关键字不会被误判为声明。

### 4.1 已检查内容

- 顶层只接受 `function`、`class`、`type`、`const`；
- 函数声明必须有参数列表；
- 拒绝函数体和嵌套块；
- 拒绝实例字段初值；
- 静态字段必须有初值且只能是 `bool/char/int/float` 值类型；
- 拒绝实例引用字段；
- 拒绝 `async`；
- 构造入口 `__constructor__` 只能出现在 class 内，不能声明返回类型、static 或 override；
- 拒绝未知类成员、未配对访问组和未闭合声明；
- 检查简单本地类型别名循环并展开单层简单引用。

### 4.2 未覆盖内容

当前检查不等于 NVC 完整类型系统，不覆盖：

- 完整 Nova 语法；
- 名称解析和重载；
- 跨模块别名；
- 复杂泛型或完整类型等价；
- 函数参数、返回值和字段的完整语义校验；
- ABI layout 生成；
- Native C ABI contract。

不能把 `.novai` 检查通过表述为“Native ABI 已验证”。

## 5. 编译授权

Native 构建必须满足：

- 图中存在 Native 包；
- 用户显式传入 `--allow-native`；
- 对每个需要的 family 显式提供 `--native-cc` 或 `--native-cxx`。

`--allow-native` 只是授权开关，不是沙箱。Native 编译器可能读取系统头文件或执行工具链行为；不可信源码仍应在隔离构建环境中运行。

## 6. 单包编译流程

```text
native_packages = build_order 中 kind=native 的包
  → 为需要的 cc/cxx 采集工具 metadata
  → 对每个包：
      → 复核包快照
      → 计算 include_dirs 文件摘要
      → 构造包级 cache inputs
      → 对每个 source：
          → -M 扫描依赖
          → 复核工具与依赖
          → 构造单文件 cache key
          → 恢复缓存或调用编译器
          → 复核包、依赖和工具
          → 发布对象缓存
      → 写 native_link_inputs
```

### 6.1 编译器命令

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

- C 使用 `-fPIC`；
- C++ 额外使用 `-fno-exceptions`；
- 子进程 stdin 为 `/dev/null`；
- 环境只保留最小 `PATH`、`LC_ALL=C`、`LANG=C`；
- 超时为 300 秒；
- 不经 shell。

## 7. 依赖扫描与缓存身份

`-M` 输出经续行折叠和 `shlex.split`，每个依赖路径计算 SHA-256。扫描结果必须包含当前源文件，否则视为失败。

依赖路径显示规则：

- 项目内文件使用相对包根路径；
- 项目外文件使用规范化绝对路径。

缓存 key 包含：

- 包源码和 manifest；
- `.novai` 接口摘要；
- 编译器路径、版本、摘要；
- 标准、target、ABI、flags；
- 所有源文件摘要；
- include 目录文件摘要；
- 当前源文件；
- 编译器依赖；
- NVP 二进制摘要。

因此系统头文件变化也会使相关 Native 缓存失效。

## 8. 输出与报告

目标目录中每个源文件生成：

```text
<package>_<index>_<stem>.o
```

报告的 `native_link_inputs` 记录：

- 包名；
- 接口摘要；
- 编译器 metadata；
- 标准、target、ABI；
- 源文件摘要；
- 编译器依赖；
- 对象路径、大小和摘要。

报告同时记录 `native_cache_hits` 和 `native_cache_misses`。

## 9. 链接边界

`command_build()` 在链接模式下检查目标包的传递依赖。如果其中存在 Native 包，立即报：

```text
native packages need a verified Native ABI contract before linking
```

因此 `native_link_inputs` 当前只是经过校验的构建记录，不代表这些对象已安全进入 NVLD。非链接构建可以生成 Native `.o`，但不能据此声称端到端 Native 包链接已支持。

## 10. 安全与失败

- 路径不能逃逸包根；
- 源树和 include 目录拒绝符号链接；
- 不运行包脚本；
- 编译器必须显式指定；
- 编译超时、非零返回、空对象都视为失败；
- 构建期间源、头文件或工具变化会拒绝发布；
- 损坏缓存按 miss 处理。

常见错误：

- `NVP-E-NATIVE`：清单、接口、授权、编译或依赖扫描失败；
- `NVP-E-SOURCE`：路径或源文件无效；
- `NVP-E-TOOLCHAIN`：工具在构建期间变化；
- `NVP-E-LINKER`：尝试链接尚未支持的 Native 依赖。

## 11. 测试覆盖

- `.novai` 扩展名要求；
- 注释和字符串词法处理；
- 未知声明、函数体和非法构造拒绝；
- 接口被记录但不执行；
- Native 工具路径与构建记录；
- 缓存和清理行为；
- Native 依赖链接明确拒绝。
