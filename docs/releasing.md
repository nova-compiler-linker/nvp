# 发布与版本

NVP 是纯 Python 标准库工具，没有编译产物；发行物是确定性源码 zip。

## 1. 版本

版本号定义在 `tools/nvp.py`：

```python
NVP_VERSION = "0.1.0"
```

- 开发版本直接使用该值。
- Git tag 为 `v<version>`，例如 `v0.1.0`。
- tag 去掉 `v` 后必须与 `NVP_VERSION` 一致；release 工作流会拒绝不一致。
- 仅修复、无接口变化时提升补丁版本；新增向后兼容能力提升次版本；不兼容的 CLI/锁格式变化提升主版本。

## 2. 发行物

```text
nvp-<version>-src.zip
nvp-<version>-src.zip.sha256
```

zip 内：

```text
nvp-<version>/
  tools/                  nvp、nvp.py、backend_bridge.py、package-release.py
  docs/                   架构、设计、使用、实现状态、发布说明、流程图
  tests/                  单元与集成检查
  README.md
  LICENSE / NOTICE
  SOURCE_INFO.json        版本、tag、提交、Python、目标 profile
  SHA256SUMS              包内文件摘要
  SHA256SUMS.asc          可选 GPG 分离签名
```

## 3. 打包

```sh
python3 tools/package-release.py \
  --output dist \
  --version 0.1.0 \
  --tag v0.1.0 \
  --require-clean
```

脚本会校验 `tools/nvp --version`、tag 一致性、写入 `SOURCE_INFO.json` 和 `SHA256SUMS`，并用固定 mtime 生成可复现 zip。存在 `--gpg-key` 时对 `SHA256SUMS` 做分离签名。

## 4. CI 与发布工作流

`.github/workflows/ci.yml`：

- Ubuntu Python 3.11 / 3.12 单元测试；
- 语法编译与 `git diff --check`；
- 源码包冒烟 + 校验和；
- macOS 任务由仓库变量 `NVP_MACOS_RUNNER` 指定 runner 标签，未设置时跳过。

`.github/workflows/release.yml`：

1. 校验 tag 格式、`NVP_VERSION`、tag 是否在 main；
2. 跑单元测试；
3. 生成源码 zip、校验和，存在 GPG secret 时签名；
4. 创建 GitHub Release。

## 5. 安装与回滚

解压后直接运行：

```sh
unzip nvp-0.1.0-src.zip
cd nvp-0.1.0
./tools/nvp --version
```

不写入系统路径、不注册服务。升级替换目录即可；回滚使用上一个通过校验和的 zip。解锁/锁格式变化时按 README 的兼容矩阵重新生成锁文件，不手工复用旧缓存。

## 6. 兼容边界

- Python 3.11+；仅标准库。
- 目标固定 `x86_64-unknown-linux-gnu`，Runtime ABI `nova-runtime-v1`。
- registry 当前为本地 `format: 1` JSON index；`nvp publish` 只发布到显式本地 index。远程 registry、认证、签名和远程发布协议未实现，发行说明中不得写成已支持。
- Native 依赖的 ABI contract 与端到端链接未实现。
