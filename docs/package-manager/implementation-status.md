# `nvp` 实现状态

本文记录 `nova-package-manager` 分支实际交付的包管理器能力。NVP 调用 linker 工具，
但不实现链接算法；依赖外部安全策略或暂缺工具接口的能力仍标为未实现。

## 已实现

- Python 3.11+ 标准库实现 `tools/nvp.py` 和 `tools/nvp`。
- `nvp init/up/resolve/list/tree/metadata/clean/build/add/remove/update/fetch`；`update <package...>`
  可选择性更新 registry 包并保留其他锁定版本；`up`/`resolve` 和 `build` 支持
  locked/frozen，frozen 不联网并且不得改写锁文件。
- 清单字段和类型校验、目标/ABI/edition 校验、稳定 TOML 锁文件；锁文件使用
  workspace 相对来源引用，可在不同 checkout 绝对路径下保持相同。
- SemVer 2.0 核心与预发布优先级、预发布约束规则、零主版本 caret 范围、精确/比较/
  caret/tilde/逗号区间；拒绝非法版本和重复 registry 版本候选。
- 项目内 path 依赖、本地 registry `format: 1` JSON index、按约束选最高版本；lock
  format 2 固定相对来源引用、registry 版本、归档摘要和源树摘要。源摘要排除 VCS
  管理目录、构建缓存与锁文件，避免 Git 提交/fetch 改变包身份。frozen 优先从已校验缓存重建锁定包。
- Workspace 支持 root package + 多成员：成员路径严格限定在根目录，所有成员进入依赖图
  和 lock，default_members 控制默认构建集合；未配置时构建全部成员，成员间 path 依赖
  使用稳定的 workspace 相对锁引用。
- 固定完整 commit 的 Git 依赖，支持 HTTPS 和本地 `file://`；HTTPS 需要显式
  `--allow-network`。禁用 hooks、全局配置和子模块递归，归档经过同一套安全检查。
- SHA-256 source/artifact cache、缓存损坏检测、原子发布和并发锁；artifact cache key
  包含源码/清单/依赖导出、编译器和 backend 二进制摘要及版本、target、ABI、Pass 与
  entrypoint 配置。
- tar 归档摘要校验和隔离解压；拒绝穿越、绝对/Windows 路径、重复条目、符号链接、
  硬链接及特殊文件，限制压缩体积、文件数、单文件和总解压大小。
- `add/remove` 失败时回滚 manifest/lock；`fetch` 只获取和校验，不编译、不链接；
  `clean --cache` 明确清理缓存，普通 `clean` 只清构建产物。
- 显式收集 Nova 模块并编排 `nvc` 生成 IR/manifest；显式提供 backend 时可调用
  `backend_bridge.py` 生成 `.o`。
- `nvp-build.json` 记录 NVP/NVC/backend/NVLD 工具路径、可查询版本与二进制摘要，以及
  清单/锁摘要、依赖图、目标/ABI/Runtime profile、缓存命中和产物摘要；未请求链接时
  linker 明确 unavailable，不生成可执行文件。
- 显式 `build --link` 会为 Nova 依赖生成 IR/manifest/ABI declarations、backend 对象，
  调用 NVLD object binder 绑定，再将 package objects 与根包源码交给 `nvc --emit=exe`；
  传入工具、SDK、Runtime interface 和输出路径必须显式指定。链接前查询
  `nvld --capabilities`，校验协议 schema、目标、对象 ABI、Runtime family 与静态链接扩展，
  并核对 SDK/Runtime interface 的目标、策略和 Runtime 归档摘要；结果写入构建报告。
  Object binder 和 NVC 转发的 NVLD 机器响应会校验 schema、status、输出路径、大小与摘要；
  `nvp-build.json` 记录依赖对象角色、binding 状态和最终响应。仅在响应验证成功且最终
  文件非空后记录链接成功及 SHA-256。失败、能力拒绝和工具缺失分别写入
  linker.status=`failed`/`rejected`/`unavailable`、阶段与错误编号；已有输出只记录
  `output_state`，不伪装成本次成功产物。支持 NVC 提供的 build directory、link cache、map、
  trace 参数。Native 依赖目前因缺少 native ABI contract 生成而明确拒绝。
- Workspace root 默认链接自身；可通过 `--workspace-member <name>` 选择成员作为
  executable target，该成员的传递 Nova 依赖会绑定并传递给 NVC/NVLD。
- 原生包 `.novai` 检查现具备注释/字符串感知的词法切分和受限声明结构校验，拒绝未知
  顶层声明、函数体、实例字段初值、async 和非法构造入口；检查实例引用字段与静态值字段，
  检查 `.novai` 扩展名、别名循环，并对本接口内的简单别名做展开。还不等同于 NVC 完整类型检查。记录 compiler、standard、
  target、ABI、接口与源文件摘要。
- 原生 C/C++ 目标文件可通过 `build --allow-native` 编译，且必须显式传入
  `--native-cc`/`--native-cxx`；只执行固定参数的编译器命令，不运行包脚本、不链接。
  编译器依赖扫描纳入系统/项目头文件摘要；原生对象也有校验过的内容缓存。
- `nvp run` 要求本次 NVC/NVLD build 成功，并校验报告中的产物摘要后才运行程序；
  参数通过 argv 传递，不经 shell。
- Python 回归由 CTest `nvp.unit` 注册。
- CTest `compiler.nvp-toolchain` 使用真实 NVC CLI 和明确标注的 backend/NVLD 替身，
  验证 NVP→NVC executable 参数、ABI 声明交接与构建报告；不替代真实 NVLD 链接验收。
- 配置 `NVC_BACKEND_SOURCE_DIR` 启用 LLVM 18 backend 时，CTest 额外注册
  `compiler.nvp-real-backend`：真实 NVP/NVC/backend 生成并检查 ELF 对象，再用明确标注的
  NVLD 替身验证最终参数和版本报告；不声称替身产物是真实可执行文件。

## 未实现

- Native 依赖的 ABI contract 生成、对象绑定与最终链接。Nova dependency object 链路
  已接通；native compiler产物不能仅凭 `.novai` 路径安全地伪装为已校验 ABI 对象。
- 远程 registry 下载、认证、签名验证、信任根和发布协议。当前 registry 仅为显式配置
  的本地 index；没有伪装成远程能力。
- Git commit 签名验证和远程来源身份策略；当前 HTTPS Git 只保证 commit/hash 固定，
  使用前仍须由项目维护者信任来源。
- `.novai` 与 NVC 共用的完整 Nova 语法、名称解析、类型和完整别名展开校验；当前校验器
  只处理受限接口结构和简单本地别名，不能替代编译器。
- 原生编译的 OS 级沙箱隔离和 ABI 自动推断。显式 `--allow-native` 是授权开关，
  不是沙箱；不可信 native 源仍需在隔离构建环境中运行。
- `nvp publish`、正式跨工具 lock/index 格式兼容保证。
- NVP 不实现 `nvld`、ELF 符号解析/重定位；真实 executable pipeline 通过显式 NVC/NVLD
  工具接入；native 依赖端到端链接尚未交付。

## 交付边界

`nvp build` 默认交付校验过的 IR、manifest、可选 `.o` 和构建报告，不伪造最终产物。
用户可显式提供完整工具链参数使用 `--link` 调用 NVC/NVLD；Nova 依赖对象由 NVP 生成
并绑定，native 依赖暂时拒绝。NVP 不实现链接算法。只支持
`x86_64-unknown-linux-gnu` 与 `nova-runtime-v1`。

详见[《NVP 使用与交付说明》](使用手册.md)。

## 验证

最近回归命令：

```sh
python3 -m unittest discover -s tests -p 'test_nvp.py' -v
ctest --test-dir build/clang-debug -R '^nvp.unit$' --output-on-failure
git diff --check
```

本轮使用 Clang 配合 GCC 15.2.0 的系统头文件与运行库配置完成构建；未使用 GCC 16。
完整 CTest 结果为 23/23 通过，其中包含 `nvp.unit` 与真实 NVC CLI 的包管理器
交接测试。另用 LLVM 18.1.8 构建了真实 backend，并经 NVP→NVC→backend 生成有效 ELF
目标文件；无 NVLD 时 NVP 返回 4、报告 linker unavailable，且不生成可执行文件。
交接测试中的 backend、NVLD binder 和 linker 是明确标注的替身。正式 NVLD binder/linker
及 SDK/Runtime interface 尚不可用；backend 完整测试中的运行链接用例也因系统未安装
`ld.lld` 而无法通过，因此真实 NVLD 最终链接仍未验收。
