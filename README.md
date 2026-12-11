<p align="center">
  <picture>
    <source media="(prefers-color-scheme: dark)" srcset="assets/brand/png/nova-lockup-horizontal-white.png">
    <img src="assets/brand/png/nova-lockup-horizontal-color.png" width="360" alt="Nova">
  </picture>
</p>

<h1 align="center">NVP · Nova 包管理器</h1>

<p align="center">确定性依赖解析、内容缓存、构建编排与本地 registry 发布。</p>

<p align="center">
  <a href="https://github.com/nova-compiler-linker/nvp/actions/workflows/ci.yml"><img src="https://github.com/nova-compiler-linker/nvp/actions/workflows/ci.yml/badge.svg" alt="CI"></a>
  <a href="https://github.com/nova-compiler-linker/nvp/releases"><img src="https://img.shields.io/github/v/release/nova-compiler-linker/nvp?display_name=tag" alt="Release"></a>
  <a href="LICENSE"><img src="https://img.shields.io/badge/license-Apache--2.0-blue" alt="License"></a>
  <img src="https://img.shields.io/badge/python-3.11%2B-blue" alt="Python">
</p>

<p align="center">
  <img src="docs/architecture/pipeline.png" width="900" alt="NVP pipeline">
</p>

NVP 把 Nova 源码、依赖和工具链组织成可复现的构建：解析并锁定依赖，校验来源与缓存，按显式目标调用 NVC、LLVM 18 后端和 NVLD。它不实现编译器、Runtime 或链接算法。

## 亮点

- **可复现**：SemVer/workspace、lock format 2、SHA-256 来源与产物缓存。
- **可编排**：IR/manifest、ABI declarations、对象绑定和最终链接都有显式参数与构建报告。
- **可交付**：本地 `nvp publish`、CI、确定性源码包、校验和与可选签名。

## 快速开始

```sh
git clone https://github.com/nova-compiler-linker/nvp.git
cd nvp
./tools/nvp --version
./tools/nvp init --name demo --path ./demo
./tools/nvp resolve --manifest ./demo/nvp.toml
```

`build --link` 需要显式提供 NVC、backend、NVLD、SDK 和 Runtime interface；完整参数见[使用手册](docs/package-manager/使用手册.md)。

## 文档

[使用手册](docs/package-manager/使用手册.md) · [架构总览](docs/architecture/README.md) · [构建与发行](docs/releasing.md) · [实现状态](docs/package-manager/implementation-status.md)

## 状态

目标固定为 `x86_64-unknown-linux-gnu` / `nova-runtime-v1`，Python 3.11+。远程 registry、认证/签名、远程发布协议和 Native 依赖端到端链接是明确非目标。

## 许可证

[Apache-2.0](LICENSE) · [NOTICE](NOTICE)
