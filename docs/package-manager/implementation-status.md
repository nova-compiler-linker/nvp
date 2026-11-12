# `nvp` 首版实现状态

本文档记录 `nova-package-manager` 分支当前实际实现，不把设计稿中的未来
接口写成已经存在的能力。

## 已实现

- Python 3.11+ 标准库实现的 `tools/nvp.py` 和可执行入口 `tools/nvp`；
- `nvp init` 创建 Nova 2 项目清单和 `src/`；
- `nvp resolve` 读取 `nvp.toml`，校验包名/版本/目标/ABI；
- path 依赖和包级依赖图；
- 精确版本、`^`、`~`、比较运算符和逗号区间；
- 包依赖循环、同名不同版本和不满足约束的拒绝；
- 本地 registry index（`format: 1` JSON）、按 SemVer 选择最高兼容版本、锁文件保存归档/源树摘要；
- `.nvp/cache` 中的 SHA-256 source cache 与编译 artifact cache、原子目录发布、并发锁及命中校验；
- tar 包安全解压：拒绝绝对路径、`..`、硬链接/特殊文件及越界符号链接，并限制文件数/文件大小/总大小；
- 内容摘要、稳定 `nvp.lock` 和原子文件写入；
- `nvp list`、`nvp tree`、`nvp clean`、`add`、`remove`、`update`、`fetch`；
- `nvp build` 的锁校验、显式模块发现、`nvc` 编译编排和
  `.nvp/build/<target>/nvp-build.json`；
- 在显式提供 backend executable 时，通过现有 `backend_bridge.py` 生成 `.o`；
- 构建报告记录 nvp/nvc/backend 版本、manifest/lock 摘要、完整包依赖图、目标/ABI/Runtime profile 和产物摘要；
- 原生包 `.novai` 的有限结构校验及 compiler/standard/target/ABI/interface 摘要记录；不执行原生构建；
- linker 不可用时的非零失败，不生成伪造可执行文件；
- 包根外路径依赖拒绝；
- Python 回归测试：`python3 -m unittest discover -s tests -p 'test_nvp.py'`。

## 当前明确未实现

- 远程 registry 下载、签名验证和信任根；
- Git source 获取；
- 增量编译产物缓存；
- 原生 `.novai` 的完整 Nova 语法/类型校验及 C/C++ 编译；
- backend `.o` 生成编排；
- `nvld`、ELF 符号解析、重定位、Runtime 链接；
- `nvp run`、`publish`、`update`、`add`、`remove`、`fetch`；
- 正式 package registry/lock schema 的跨工具兼容冻结。

因此当前 `nvp build` 的产品含义是：解析、锁定并可选调用现有 `nvc` 生成
每个包的 LLVM IR 和 manifest，然后生成供未来 linker 使用的输入描述；它
不是完整可执行程序构建。
