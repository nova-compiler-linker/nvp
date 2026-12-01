# 版本、依赖解析与 workspace

## 1. 职责

解析模块把清单中的依赖声明转换为确定的 `ResolvedGraph`，并完成：

- SemVer 版本与范围判断；
- path、registry、Git 来源解析；
- 包依赖循环检测；
- 同名版本冲突与同名不同内容检测；
- locked、frozen、选择性 update 语义；
- workspace 成员纳入和默认构建集合选择。

解析只处理包图，不处理 `.nova` 文件之间的 `import` 关系。源码模块循环由 NVC 判断，包依赖循环由 NVP 拒绝。

## 2. 核心符号

| 符号 | 作用 |
|---|---|
| `parse_version()` | 校验 SemVer 并拆分核心版本/预发布标识 |
| `version_key()` | 生成 SemVer 优先级比较键 |
| `satisfies()` | 判断版本是否满足范围 |
| `Resolver` | 有状态的深度优先解析器 |
| `ResolvedGraph` | 解析结果与稳定遍历接口 |
| `resolve_from_args()` | 从 CLI 参数构造解析器 |
| `_select_workspace_package()` | 选择链接目标包 |

## 3. SemVer 子集

### 3.1 版本格式

接受 SemVer 2.0 核心版本、预发布标识和 build metadata。预发布数字标识不允许前导零。

比较顺序：

1. major、minor、patch；
2. 正式版本高于同核心版本的预发布版本；
3. 预发布标识逐段比较，数字标识低于非数字标识；
4. 数字按数值比较，非数字按字典序比较。

build metadata 不参与优先级判断。

### 3.2 范围语法

当前支持：

- 空字符串或 `*`：任意正式版本；
- 精确版本：`1.2.3`；
- 比较符：`>=`、`<=`、`>`、`<`、`=`；
- caret：`^`；
- tilde：`~`；
- 逗号分隔的交集：`>=1.2.0, <2.0.0`。

caret 规则：

| 范围 | 上界 |
|---|---|
| `^1.2.3` | `<2.0.0` |
| `^0.2.3` | `<0.3.0` |
| `^0.0.3` | `<0.0.4` |

tilde 固定 minor 并允许 patch 升级，例如 `~1.2.3` 小于 `1.3.0`。

预发布版本只有在范围显式包含同一核心版本的预发布比较符时才可选；单独的 `*` 不会选择预发布版本。

## 4. 解析状态

`Resolver` 保存：

```text
root/target/abi
offline/locked/allow_network/update_packages
locked_packages
packages
visiting
source_roots
workspace_build_roots
workspace_source_paths
```

其中：

- `locked_packages` 来自 `nvp.lock`；
- `packages` 以包名为键，保证单版本图；
- `visiting` 是当前 DFS 栈，用于输出循环链；
- `workspace_source_paths` 把成员绝对路径映射为稳定的 workspace 相对引用。

## 5. 解析算法

### 5.1 根包与锁

1. 校验 target/ABI 是受支持 profile。
2. 加载 root package。
3.  locked 或选择性 update 时读取 `nvp.lock`：
   - format 必须为 2；
   - target/ABI 必须一致；
   - package 表必须存在；
   - 包名不能重复；
   - root 的版本、manifest 摘要和来源必须与锁一致。
4. 将 root 标记为 `workspace:.`。
5. 访问 root 依赖。

### 5.2 依赖访问

对每个依赖：

1. 检查当前包是否形成循环。
2. 检查包名是否已绑定到不同版本。
3. 检查同名同版本是否具有不同 manifest 或源摘要。
4. 根据来源获取包根：
   - path：直接使用规范化路径；
   - registry：读取本地 index、选择候选并验证归档；
   - Git：获取固定 commit、生成归档并验证。
5. 校验依赖名与包名一致。
6. 校验 target/ABI、版本范围和锁来源。
7. 记录来源引用与摘要。
8. 递归访问子包依赖。

### 5.3 冲突策略

当前不支持同一图内多版本并存：

```text
app → foo 1.0.0
bar → foo 2.0.0
```

会直接报 `NVP-E-RESOLVE`。如果同名同版本来自不同路径但内容摘要不同，也会拒绝，避免身份歧义。

## 6. 来源选择策略

- path 依赖不使用版本候选选择，但若声明版本范围仍会验证。
- registry 从满足 target、ABI、kind、版本和锁约束的候选中选择最高 SemVer 版本。
- Git 只解析固定 commit；若同时声明版本范围，归档内包版本必须满足。

锁文件存在时，来源、版本、manifest 和源摘要都必须与锁一致，不能用“更高版本”静默覆盖锁定结果。

## 7. workspace

Workspace root 自身仍必须是有效 package。解析流程：

1. 验证所有成员路径和清单；
2. 拒绝 root 与成员之间的重复包名；
3. 把每个成员标记为 `workspace:<相对路径>`；
4. 把所有成员纳入解析图和锁文件；
5. 计算默认构建 root：
   - 未配置 `default_members`：所有成员；
   - 已配置：仅默认成员；
6. `workspace_build_roots` 始终包含 root，然后追加默认成员。

成员之间可以使用 path 依赖。若 path 指向已登记成员，锁来源会改写为 `workspace:<相对路径>`，保证 checkout 可迁移。

### 构建集合

- 非链接 `build`：root + 默认成员及其传递依赖；
- 链接 `build`：默认 root 作为 executable；
- `--workspace-member <name>`：仅链接模式，选择成员作为 executable root；
- 非链接模式不接受 `--workspace-member`。

## 8. 锁模式与 update

| 模式 | 行为 |
|---|---|
| 普通解析 | 可选择新候选，成功后写锁 |
| `--locked` | 必须存在锁，所有输入与锁精确一致 |
| `--frozen` | locked + 离线，且不得改写锁 |
| `update` 无包名 | 重新解析全部 registry 候选 |
| `update <name>` | 只更新指定 registry 包，其他已锁包保持版本 |

选择性 update 会先以 locked 模式解析当前图，确认目标包存在且来源是 registry，再允许这些包重新选择候选。path、Git 和 workspace 包不能通过该命令更新。

## 9. 输出与错误

解析结果通过 `ResolvedGraph` 提供：

- `ordered()`：稳定包名顺序；
- `build_order()`：依赖先于消费者；
- `dependency_order(root)`：指定 root 的传递依赖。

常见错误：

- `NVP-E-RESOLVE`：循环、版本冲突、范围不匹配、目标不支持；
- `NVP-E-IDENTITY`：依赖名或包身份不一致；
- `NVP-E-LOCK`：锁缺失、漂移、来源变化；
- `NVP-E-SOURCE`：path 逃逸或源树不可接受；
- `NVP-E-WORKSPACE`：成员选择无效。

## 10. 测试覆盖

- SemVer 预发布与零主版本 caret；
- 稳定锁与跨目录迁移；
- locked/frozen 漂移拒绝；
- registry 选择性 update；
- 包循环拒绝；
- 同名不同内容拒绝；
- path 逃逸拒绝；
- workspace 默认成员与重复/逃逸拒绝。
