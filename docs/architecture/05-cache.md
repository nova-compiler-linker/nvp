# 内容寻址缓存

## 1. 职责

缓存模块减少重复解析、归档解压和编译，同时保证缓存内容不能被静默替换或伪造。当前有四类相关数据：

1. registry/Git 来源缓存；
2. Git bare 仓库；
3. Nova artifact cache；
4. Native object cache。

所有缓存都位于项目 `.nvp/cache/` 下，并通过摘要或完整输入身份校验。

## 2. 目录布局

```text
.nvp/cache/
├── git/
│   └── <url-sha256>.git/
└── sha256/
    └── <digest[0:2]>/
        └── <digest>/
            ├── nvp.toml
            ├── .nvp-archive-sha256
            ├── .nvp-source-sha256
            └── 包源文件
```

构建产物缓存位于：

```text
.nvp/cache/artifacts/
├── <nova-cache-key>/
│   ├── cache.json
│   ├── output.ll
│   ├── output.json
│   └── output.o          # 请求 backend 时存在
└── native-<native-key>/
    ├── cache.json
    └── output.o
```

来源缓存按归档 SHA-256 寻址；产物缓存按完整构建输入身份寻址。

## 3. 并发锁

`cache_lock(path)` 在目标旁创建 `<name>.lock`：

- 使用 `os.open(..., O_CREAT | O_EXCL | O_WRONLY, 0o600)`；
- 锁等待上限 30 秒；
- 每 50ms 重试；
- 正常或异常退出都关闭并删除锁文件。

锁用于协调同一缓存项的发布。读取前会先做一次无锁快速检查，未命中后再加锁并重复检查，避免并发进程重复工作。

该锁文件机制适用于协作进程；进程崩溃可能遗留锁文件，后续会在超时后报告 `NVP-E-CACHE`。

## 4. Nova artifact cache key

Nova 缓存 key 是规范化 JSON 的 SHA-256。输入包括：

```text
source_sha256
manifest_sha256
source_type
archive_sha256
git_revision
dependency_export_sha256
compiler metadata
backend metadata
backend_bridge_sha256
nvp_pipeline version/sha256/python
target
abi
pass_configuration
entrypoint
```

`dependency_export_sha256` 只包含当前包直接依赖的导出 manifest 摘要，并按依赖名排序。这样依赖接口变化会使消费者缓存失效，而无关包变化不会造成全局失效。

工具 metadata 包含路径、二进制 SHA-256 和可查询版本。工具被替换后，即使源码不变也不能命中旧缓存。

## 5. Nova cache 元数据

`cache.json` 保存：

```json
{
  "inputs": { "...": "完整缓存输入" },
  "outputs": {
    "ir": "<sha256>",
    "manifest": "<sha256>",
    "object": "<sha256>"
  }
}
```

恢复时要求：

- `metadata.inputs` 与本次输入完全相等；
- 请求的每个输出文件存在；
- 每个文件 SHA-256 与 metadata 一致。

任何缺失、损坏或输入漂移都视为 miss，不使用旧产物。

## 6. 发布协议

产物缓存发布流程：

1. 获取缓存项锁；
2. 再次检查是否已被其他进程有效发布；
3. 在缓存父目录创建临时 stage；
4. 复制 IR、manifest 和可选对象；
5. 计算 stage 内文件摘要；
6. 原子写 `cache.json`；
7. 用 `stage.replace(entry)` 发布整个目录。

消费者不会看到只写了一半的缓存项。

## 7. Native cache key

Native 以单个源文件为编译单位，key 在包级输入之上加入：

- 当前源文件相对路径和摘要；
- 编译器依赖扫描结果；
- 包源码、manifest、接口摘要；
- 编译器 metadata；
- 标准版本、target、ABI、固定 flags；
- NVP 二进制摘要。

编译器依赖扫描使用 `-M -MT nvp`，结果同时包含源文件和实际包含的头文件。系统头文件若参与编译，也会通过其摘要影响缓存身份。

Native cache 元数据结构更简单：

```json
{
  "inputs": { "...": "完整缓存输入" },
  "output_sha256": "<sha256>"
}
```

对应文件固定为 `output.o`。

## 8. 缓存与快照复核

缓存命中并不代表可以跳过全部验证。Nova 恢复后会再次检查：

- 包源码与 manifest 快照；
- NVC 工具快照；
- backend 工具快照（若使用）。

Native 恢复后会再次检查：

- 包快照；
- 编译器依赖摘要；
- 编译器工具快照。

这防止构建期间文件或工具被替换后仍发布成功报告。

## 9. 缓存失效与清理

以下变化会使相关缓存失效：

- 源文件或 manifest；
- 依赖导出；
- NVP、NVC、backend、Native 编译器二进制；
- Python 版本；
- target、ABI、Pass 或 entrypoint 配置；
- Native 头文件依赖。

`nvp clean` 默认只删除：

```text
.nvp/build/
```

`nvp clean --cache` 额外删除：

```text
.nvp/cache/
```

两者都不会修改 `nvp.toml` 或 `nvp.lock`。

## 10. 安全不变量

- 缓存路径不得包含逃逸符号链接。
- 缓存内容必须重新计算摘要。
- 输入身份必须完整匹配。
- 发布必须是目录级原子替换。
- 损坏缓存按 miss 处理，不当成合法输入。
- frozen 模式下来源缓存缺失时失败，不静默联网。

## 11. 测试覆盖

- Nova 缓存命中与源码变化失效；
- 并发 registry 解析；
- 缓存符号链接攻击拒绝；
- frozen 使用已校验的锁定缓存；
- Native 接口与构建记录；
- `clean --cache` 保留 manifest/lock；
- 构建期间源文件变化拒绝；
- 链接期间工具替换拒绝。
