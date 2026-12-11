# nvp — Nova 包管理器

`nvp` 是 Nova 语言的包管理器，负责项目清单、依赖解析、锁文件、来源校验、内容缓存、构建编排和工具链接入。它把确定的包与源码输入交给 `nvc`、backend 和 `nvld`，不自行实现 Nova 编译器、Runtime 或 ELF linker。

当前版本 **0.1.0**。CI 与发行入口：[CI 状态](https://github.com/nova-compiler-linker/nvp/actions/workflows/ci.yml) · [下载 Release](https://github.com/nova-compiler-linker/nvp/releases)。完整的安装、配置、依赖工作流、构建交付、安全边界与验收说明见[产品与交付手册](docs/package-manager/使用手册.md)。

当前实现使用 Python 3.11+ 标准库，目标 profile 固定为：

- target：`x86_64-unknown-linux-gnu`
- Runtime ABI：`nova-runtime-v1`
- backend 交付：LLVM 18 IR / 匹配的 lowering manifest
- NVLD 对象协议：`nvc-nova-2.0-elf-v1`

目标和 ABI 必须显式选择，不从宿主平台推断。

## 当前能力

| 能力 | 状态 |
|---|---|
| `nvp.toml` 严格校验、SemVer 2.0 常用范围 | 已实现 |
| path、本地 registry、固定完整 commit 的 Git 依赖 | 已实现 |
| workspace root、多成员与默认构建集合 | 已实现 |
| `nvp.lock` format 2、locked/frozen、离线缓存恢复 | 已实现 |
| SHA-256 来源与产物缓存、tar 安全解压、并发锁 | 已实现 |
| NVC 编译编排、IR/manifest 生成、可选 backend 对象 | 已实现 |
| Nova 依赖对象绑定与 NVC/NVLD 可执行文件链接 | 已实现 |
| `nvp run` 新鲜产物校验后执行程序 | 已实现 |
| 本地 registry 发布 `nvp publish` | 已实现（生成归档并更新 format 1 本地 index） |
| Native C/C++ 编译与 `.novai` 受限结构检查 | 已实现，但 native 依赖链接未实现 |
| 远程 registry、认证、签名、远程发布协议 | 未实现 |
| Git commit 签名验证 | 未实现 |
| Native ABI contract 生成与 native 依赖端到端链接 | 未实现 |

完整能力和限制见[实现状态](docs/package-manager/implementation-status.md)。

## 快速开始

要求 Python 3.11 或更新版本。仓库根目录即可运行，无需安装 Python 包：

```sh
./tools/nvp --version
./tools/nvp --help
```

创建项目：

```sh
./tools/nvp init --name demo --path ./demo
mkdir -p ./demo/src
```

在 `demo/src/main.nova` 中放入一个 Nova 程序，然后解析依赖并生成锁文件：

```sh
./tools/nvp resolve --manifest ./demo/nvp.toml
./tools/nvp list --manifest ./demo/nvp.toml
./tools/nvp tree --manifest ./demo/nvp.toml
```

`init` 只创建清单和 `src/` 目录，不生成 Nova 源文件。最小清单形如：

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

## 发布到本地 registry

```sh
./tools/nvp publish \
  --manifest ./lib/nvp.toml \
  --registry-index ./registry/index.json
```

命令生成确定性 `archives/<name>-<version>.tar.gz`，计算 SHA-256，并把 `version/archive/sha256/target/abi/kind` 写入 `format: 1` index。重复发布同一内容为幂等；同一版本不同摘要会拒绝。path 依赖和 workspace root 不能作为单个包发布；远程 registry 发布仍未实现。

## 构建与链接

准备 NVC 输入和构建报告：

```sh
./tools/nvp build --manifest ./demo/nvp.toml --nvc /path/to/nvc
```

显式提供 backend 后，还会生成 `.o`：

```sh
./tools/nvp build --manifest ./demo/nvp.toml \
  --nvc /path/to/nvc --backend /path/to/nova-llvm-backend
```

未请求链接时，`build` 不生成可执行文件，并返回状态码 `4`；这表示已准备产物但 linker 未启用，不是构建成功生成程序。

链接需要完整的 NVC/NVLD 工具链、SDK 和 Runtime interface：

```sh
./tools/nvp build --manifest ./demo/nvp.toml --link --entrypoint \
  --nvc /path/to/nvc --backend /path/to/nova-llvm-backend \
  --nvld /path/to/nvld \
  --nvld-object-bind /path/to/nvld-object-bind \
  --nvld-compiler-link /path/to/nvld-compiler-link \
  --sdk /path/to/sdk.json \
  --runtime-interface /path/to/runtime-interface.json \
  --output ./demo/demo
```

更多参数、workspace 和失败状态见[产品与交付手册](docs/package-manager/使用手册.md)。

## 常用命令

```text
nvp init      创建项目清单
nvp up        解析依赖并更新锁文件
nvp resolve   解析依赖并输出图摘要
nvp list      列出已解析包
nvp tree      输出依赖关系
nvp metadata  输出稳定的机器可读元数据
nvp fetch     获取并校验来源，不编译
nvp add       添加依赖并重建锁文件
nvp remove    移除依赖并重建锁文件
nvp update    更新全部或指定 registry 包
nvp publish   生成本地 registry 归档并更新 index
nvp build     准备 IR/manifest/对象，或显式链接
nvp run       构建、校验并运行可执行文件
nvp clean     清理构建产物，可选清理缓存
```

`--locked` 要求现有锁文件与当前输入完全一致；`--frozen` 还强制离线并禁止改写锁文件。网络访问只对固定 commit 的 HTTPS Git 获取开放，且必须显式传入 `--allow-network`。

## 仓库结构

```text
.
├── tools/
│   ├── nvp                   # POSIX 启动脚本
│   ├── nvp.py                # CLI 与包管理器主体
│   ├── backend_bridge.py     # NVP 与独立 backend 的校验桥接
│   └── package-release.py    # 确定性源码发行包
├── tests/
│   ├── test_nvp.py           # 44 项单元回归
│   └── integration/          # 真实工具或明确标注替身的集成检查
├── docs/
│   ├── architecture/         # 分模块架构文档与流程图
│   └── package-manager/      # 设计、实现状态与使用手册
├── .github/                  # CI 与 tag 发布工作流
├── LICENSE / NOTICE
└── README.md
```

`tools/nvp.py` 目前是单文件实现。架构文档按职责而不是按物理包划分模块，便于将来在不改变行为的前提下拆分包结构。

## 架构导航

![NVP 端到端流水线](docs/architecture/pipeline.png)

先阅读[架构总览](docs/architecture/README.md)，再按模块深入：

1. [CLI 与命令层](docs/architecture/01-cli-and-commands.md)
2. [清单与包模型](docs/architecture/02-manifest-and-package-model.md)
3. [版本、依赖解析与 workspace](docs/architecture/03-resolution-and-workspace.md)
4. [锁文件、来源与完整性](docs/architecture/04-lock-sources-and-integrity.md)
5. [内容寻址缓存](docs/architecture/05-cache.md)
6. [Nova 构建编排与报告](docs/architecture/06-build-and-reports.md)
7. [NVC/NVLD 链接接入](docs/architecture/07-linker-integration.md)
8. [Native 包](docs/architecture/08-native.md)
9. [测试与扩展边界](docs/architecture/09-testing-and-extension.md)

## 安全与确定性边界

- 不运行包内任意脚本；Native 编译必须显式授权并指定编译器。
- path 依赖和 workspace 成员不能逃逸允许的项目根范围。
- registry 只读取显式配置的本地 `format: 1` JSON index。
- tar 拒绝路径穿越、重复条目、符号链接、硬链接和特殊文件，并限制解压规模。
- Git 依赖必须固定完整 commit；HTTPS 获取需要显式网络授权。
- 来源、工具和产物使用 SHA-256 校验；构建期间重新检查包快照与工具快照。
- 目标、ABI、工具路径、版本、缓存命中和产物摘要写入 `nvp-build.json`。
- 未实现的能力明确拒绝，不用旧产物、零值或替身结果伪装为成功。

## 测试

独立仓库的单元测试命令：

```sh
python3 -m unittest discover -s tests -p 'test_nvp.py' -v
git diff --check
```

集成脚本位于 `tests/integration/`。其中真实 NVC、backend 或 NVLD 验收需要外部工具路径和环境变量；使用替身的脚本会明确标注其验证范围。独立仓库当前没有继承 NVC 的根 `CMakeLists.txt`，因此不假定存在 `ctest` 注册。

更多设计背景见[设计说明](docs/package-manager/design.md)；发行流程见[发布说明](docs/releasing.md)，Benchmark 与验证边界见[实现状态](docs/package-manager/implementation-status.md)。
