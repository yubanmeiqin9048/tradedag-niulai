# tradedag-niulai（3.0.0 选股来源插件）

`niulai` 是 [TradeDAG](https://github.com/yubanmeiqin9048/TradeDAG) 的独立选股来源标准 Python 插件包（`tradedag-niulai`）。它通过根目录 `pyproject.toml`（`[project]`、`[project.entry-points."tradedag.plugins"]` 与 `[tool.tradedag]`）静态声明身份与能力，提供策略目录并在每次读取时返回一次 Niulai 候选观测结果。

兼容版本：

- Python：`>=3.14`
- TradeDAG 通用插件框架：`v3`（`framework_version = 3`）
- 选股来源能力接口：`tradedag_sdk.sources` `v3`（`sources = 3`）

插件仅依赖 Python 标准库（`dependencies = []`），无需额外安装第三方依赖。

## 安装与检查

可在 TradeDAG 工作台的 **设置 → 插件管理 → 安装插件** 中通过 Git 仓库、ZIP 或本地目录安装，或在已安装 `tradedag-sdk` 的 Python 环境中直接执行标准包安装与离线契约检查（开发调试使用 `-e` 可编辑链接）：

```powershell
python -m pip install -e .
python -m tradedag_sdk check .
python -m tradedag_sdk check . --config C:\本机配置\niulai.json
```

```bash
python -m pip install -e .
python -m tradedag_sdk check .
python -m tradedag_sdk check . --config /path/to/niulai.json
```

## 配置与热重载

在工作台的 **设置 → 插件管理** 中为“选股来源”能力选用 `niulai`，填写以下字段并保存（接口地址由插件内置，无需配置）：

- **访问凭据（`token`）**：必填，无默认值，类型为 `secret`。不得为空、包含首尾空白或控制字符。

配置保存、能力选用或插件版本更新由框架 v3 工作台通过热重载应用，无需手动重启工作台。正在进行的旧轮次继续使用旧实例与原配置，新发起的读取与轮次使用新实例与新配置；旧实例在排空结束后通过 `close()` 释放资源。凭据校验失败时，仅返回脱敏提示，不回显凭据内容。

`secret` 凭据遵循以下生命周期规则：

- **留空保留**：编辑并保存配置时，若 `token` 留空或未提交，工作台保留原已保存的凭据值。
- **清空撤销**：执行显式清空凭据操作后，原值立即撤销且优先于配置回退与旧轮次复用，禁止后续调用继续使用原值；缺少必需凭据的已选插件进入待配置状态。
- **补全恢复**：重新填写有效 `token` 并保存后，插件自动恢复可用状态。

## 使用须知

- 策略目录包含 `auction_long`（竞价多头策略）、`morning_star`（晨星量化）、`auction_alpha`（竞价阿尔法）、`gold_230`（黄金两点半）与 `half_past_ten`（十点半），全部声明 `point_in_time = True`；查询目录不联网。
- 读取接口按宿主传入的业务评估时点 `as_of`（接受任意带时区时间并统一换算为北京时间）执行盘中发布时刻门控，网络超时则基于真实时钟与 `deadline` 独立计算，确保历史回测传入过去日期的 `as_of` 时不会误判超时：
  - `auction_long`、`morning_star` 在 `trading_date` 当日 `09:25` 前返回 `pending`（`next_check_at` 指向当日 `09:25`），不发起网络请求；
  - `half_past_ten` 在当日 `10:30` 前返回 `pending`（`next_check_at` 指向当日 `10:30`），不发起网络请求；
  - `gold_230` 在当日 `14:30` 前返回 `pending`（`next_check_at` 指向当日 `14:30`），不发起网络请求；
  - `auction_alpha` 在真实当日 `09:27–09:30` 实时窗口内按分批发布处理（`09:27` 前返回 `pending` 且 `cutoff` 为 `09:30`；窗口内至少在两个不同的观测时刻发现新证券才返回 `complete`，此时 `available_at` 为实际完成时刻，重复读取或仅改名不增加批数；自 `09:30` 起读取到非空名单即按完整发布处理且 `available_at` 为当日 `09:30`）；在已收盘历史交易日或宿主以 `mode="replay"` 发起的同日回放中，因上游仅返回已合并名单，`as_of < 09:30` 返回 `pending`（`next_check_at` 指向当日 `09:30`，不发起网络请求），`as_of >= 09:30` 读取到非空名单即单次返回 `complete`（`available_at` 为当日 `09:30`）。
- 空名单与历史缺失规则：所有完整观测（`complete`）均通过 `available_at` 显式声明当日可见起始时刻，供工作台统一归档并还原 `as_of` 门控。当 `trading_date` 严格早于当前北京自然日且 `as_of` 已到达策略当日发布完成时刻时，接口返回 `200` 空列表确认为合法空名单 `complete`（`members = ()`），而返回 `404`（`no_data`）表明上游缺少该历史交易日数据（例如超出上游保留窗口），明确返回 `failed` 而不伪装空名单；真实当日遇到 `404`（`no_data`）或 `200` 空列表时继续返回 `pending` 等待下次轮询，避免在策略发布前过早锁定空快照。
- 候选通过 `SourceObservation.members` 中的 `Security.name` 携带证券名称，需使用支持该字段的工作台。同一响应内按市场和代码去重，保留去除首尾空白后的最后一个非空名称；名称均为空白时返回 `None`。
- 响应仅接受标的范围内的沪深普通 A 股与场内 ETF 二级市场交易代码（通过工作台公开接口校验，拒绝沪市末位非 `0` 的一级市场申赎/认购代码及其他范围外品种）并核对 `trading_date`，支持 `gzip` 压缩；网络错误、HTTP 异常或格式不符均返回脱敏后的 `failed` 观测，不会在错误或日志中输出 token。
- 读取前检查协作停止信号 `stop.is_set()`，已停止时直接返回脱敏后的 `failed` 观测且不发起网络请求。
- 工作台统一管理在途读取、观测合并与已确认响应归档；插件保持无状态且不访问本地存储或数据库。

## 开发检查

在插件仓库根目录创建并初始化独立 Python 3.14 虚拟环境，安装开发依赖（含 `tradedag-sdk`）后运行全部检查：

```powershell
py -3.14 -m venv .venv
.\.venv\Scripts\python.exe -m pip install -e ".[dev]"
.\.venv\Scripts\ruff.exe check .
.\.venv\Scripts\ruff.exe format --check .
.\.venv\Scripts\ty.exe check --python .\.venv\Scripts\python.exe
.\.venv\Scripts\python.exe -m tradedag_sdk check .
.\.venv\Scripts\python.exe -m pytest -q
```

```bash
python3.14 -m venv .venv
./.venv/bin/python -m pip install -e ".[dev]"
./.venv/bin/ruff check .
./.venv/bin/ruff format --check .
./.venv/bin/ty check --python ./.venv/bin/python
./.venv/bin/python -m tradedag_sdk check .
./.venv/bin/python -m pytest -q
```
