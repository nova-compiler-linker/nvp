# 测试与扩展边界

## 1. 测试层次

当前测试分为两层：

1. Python 单元回归：不需要外部 NVC/backend/NVLD，使用临时目录和明确标注的工具替身；
2. 工具链接入检查：使用真实 NVC、真实 backend 或真实 NVLD，验证跨工具协议和产物。

独立仓库没有继承 NVC 的根 `CMakeLists.txt`，因此当前没有 `ctest` 注册。不要在没有配置的情况下把 CTest 命令当作仓库测试入口。

## 2. 单元回归

运行：

```sh
python3 -m unittest discover -s tests -p 'test_nvp.py' -v
git diff --check
```

当前 `tests/test_nvp.py` 共 44 项测试，主要通过调用真实 NVP CLI 和临时文件系统验证行为，而不是只测试内部函数。

覆盖范围：

| 领域 | 代表性验证 |
|---|---|
| SemVer | 预发布优先级、零主版本 caret、范围交集 |
| 清单 | 未知字段、target 不匹配、依赖身份 |
| 解析 | path、registry、Git、循环、版本与内容冲突 |
| 锁 | 稳定序列化、locked/frozen、漂移、迁移 |
| workspace | 默认成员、重复路径、逃逸、成员链接目标 |
| 来源安全 | tar 穿越、Windows 路径、符号链接、重复 JSON 键 |
| 缓存 | 命中、失效、并发、损坏、清理 |
| Nova 构建 | 计划、缓存、源变化、报告、工具摘要 |
| 链接 | capabilities、SDK、绑定、响应、失败、工具替换 |
| Native | `.novai` 词法、声明检查、记录与链接拒绝 |
| run | 只运行本报告验证的新鲜 executable |

## 3. 集成检查

### 3.1 真实 NVC + backend/NVLD 替身

```sh
python3 tests/integration/check_nvp_toolchain.py /path/to/nvc
```

验证：

- 真实 NVC CLI 参数；
- workspace 成员 executable；
- Nova 依赖 ABI declarations；
- NVP→backend→binder→NVC 交接；
- 构建报告中的工具和产物摘要。

最终 linker 输出是明确标注的测试替身，不是真实 ELF。

### 3.2 真实 NVC/backend + NVLD 替身

```sh
python3 tests/integration/check_nvp_real_backend.py \
  /path/to/nvc /path/to/nova-llvm-backend
```

验证真实 backend 生成 ELF 对象，并检查 binder 收到真实对象。最终 executable 仍是测试替身。

### 3.3 真实 NVLD

```sh
python3 tests/integration/check_nvp_real_nvld.py \
  /path/to/nvc \
  /path/to/nova-llvm-backend \
  /path/to/nvld-bin-dir \
  /path/to/sdk.json \
  /path/to/runtime-interface.json
```

`nvld-bin-dir` 必须包含：

- `nvld`；
- `nvld-object-bind`；
- `nvld-compiler-link`。

该脚本在 Linux x86-64 上实际链接并执行，不使用 NVLD 替身。验收范围包括：

- 最小程序返回码；
- Runtime 输出；
- `nvp run`；
- Nova path 依赖对象；
- workspace 成员；
- build/link cache、map、trace；
- 重复链接摘要；
- 工具缺失、能力拒绝和失败时旧产物保留。

### 3.4 共享 fixture

`tests/integration/link_fixtures.py` 只提供 NVLD capabilities、SDK 和 Runtime interface 的测试数据。文件头部明确说明这些值替身，任何使用它的检查都必须声明最终产物不是真实链接结果。

## 4. 新增功能的验证要求

新增或修改模块时，至少增加以下类别的测试：

1. 成功路径：生成的文件、报告字段和工具参数符合契约；
2. 拒绝路径：无效输入返回稳定错误码；
3. 完整性：摘要、路径或协议不匹配不能被接受；
4. 确定性：重复执行得到相同锁、报告或产物身份；
5. 写文件范围：失败不会留下成功报告或修改无关文件；
6. 安全边界：路径逃逸、符号链接、归档攻击和工具替换。

涉及编译器编排时，还应运行最小真实工具检查。涉及 linker 时，替身测试只能验证协议，不能替代真实 NVLD 端到端验收。

## 5. 当前明确未交付

- 远程 registry 下载、认证、签名和发布；
- Git commit 签名与来源身份策略；
- 完整 `.novai` 语法、名称解析和类型检查；
- Native ABI contract 生成与 Native 依赖链接；
- OS 级 Native 沙箱；
- 正式跨工具 lock/index 兼容保证；
- 其他 OS/profile。

扩展这些能力前，需要先定义版本化协议与信任模型，不能只增加一个命令或放宽现有校验。

## 6. 模块拆分建议

当前 `tools/nvp.py` 已超过 2,000 行。若未来拆分，建议保持逻辑边界：

```text
nvp/
├── cli.py
├── model.py
├── manifest.py
├── semver.py
├── resolver.py
├── lockfile.py
├── sources/
│   ├── registry.py
│   └── git.py
├── cache.py
├── build.py
├── linker.py
├── native.py
└── report.py
```

拆分原则：

- 先移动代码并保持导入兼容，再改变行为；
- 不把 CLI 参数类型传递到核心模块；
- 不把缓存布局散落到多个模块；
- 不把 linker 协议验证与对象生成混合；
- 保持 `tools/nvp` 启动脚本和 `tools/backend_bridge.py` 路径稳定；
- 每移动一个模块就运行完整单元回归。

## 7. 文档同步

当命令、格式、缓存 key、工具协议或支持 profile 变化时，同步更新：

- 根 `README.md`；
- 对应 `docs/architecture/*.md`；
- `docs/package-manager/implementation-status.md`；
- 必要时更新 `docs/package-manager/design.md` 与使用手册。

文档必须区分“已实现”“设计目标”和“尚未交付”，不能把测试替身、语法检查或设计样稿描述为完整能力。
