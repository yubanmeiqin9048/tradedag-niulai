# tradedag-niulai（1.0.0 选股来源插件）

`niulai` 是 [TradeDAG](https://github.com/yubanmeiqin9048/TradeDAG) 的独立选股来源插件。它提供策略目录，每次读取返回一次 Niulai 候选观测结果。需要 Python 3.14+ 以及支持通用插件框架 v1 和 `app.plugin_api.sources` v1 的 TradeDAG 工作台。

## 安装与更新

1. 停止工作台，将本仓库完整目录放入 `<工作台>/plugins/niulai/`。
2. 更新时先把旧目录移出 `plugins/` 留作备份，再放入新目录。
3. 在工作台根目录运行离线契约检查：

   ```powershell
   .\.venv\Scripts\python.exe -m app.plugin_api check plugins\niulai
   ```

   ```bash
   ./.venv/bin/python -m app.plugin_api check plugins/niulai
   ```

   工作台直接加载插件源码。插件只用 Python 标准库，无需另装依赖。声明检查不会调用 `start()`，也不会发起网络请求。

## 配置与启用

1. 在工作台的插件设置中为"选股来源"能力选用 `niulai`，填写以下字段并保存：
   - **接口地址（`endpoint`）**：选股接口根地址，由部署环境提供，须使用 `http` 或 `https` 协议。
   - **访问凭据（`token`）**：选股接口访问 token；类型为 `secret`，保存后仅显示已设置状态，不回显内容。
2. 重启工作台，使插件选择与配置生效。后续修改配置或更新插件同样需要重启。

## 使用须知

- 策略目录包含 `auction_long`（竞价多头策略）、`morning_star`（晨星量化）、`auction_alpha`（竞价阿尔法）、`gold_230`（黄金两点半）与 `half_past_ten`（十点半）；查询目录不联网。
- `auction_long` 与 `auction_alpha` 按北京时间分批发布。自 `09:27` 起至 `09:30` 前，至少要在两个不同的观测时刻发现新证券才返回 `complete`。重复读取或仅改名不增加批数。自 `09:30` 起按完整发布处理。
- 候选通过 `SourceObservation.members` 中的 `Security.name` 携带证券名称，需使用支持该字段的工作台。同一响应内按市场和代码去重，保留去除首尾空白后的最后一个非空名称；名称均为空白时返回 `None`。
- 响应仅接受沪深普通 A 股代码并核对 `trading_date`，支持 `gzip` 压缩；网络错误、HTTP 异常或格式不符均返回脱敏后的 `failed` 观测，不会在错误或日志中输出 token。
- 工作台共享正在进行的读取，合并观测批次、去重并保存快照。插件不访问数据库。

## 开发检查

先初始化工作台开发环境。将插件放入 `<工作台>/plugins/niulai/` 后，在插件目录用工作台虚拟环境运行：

```powershell
..\..\.venv\Scripts\python.exe -m pytest -q
..\..\.venv\Scripts\ruff.exe check .
..\..\.venv\Scripts\ruff.exe format --check .
..\..\.venv\Scripts\ty.exe check --python ..\..\.venv\Scripts\python.exe
```

```bash
../../.venv/bin/python -m pytest -q
../../.venv/bin/ruff check .
../../.venv/bin/ruff format --check .
../../.venv/bin/ty check --python ../../.venv/bin/python
```

在工作台根目录运行离线契约检查：

```powershell
.\.venv\Scripts\python.exe -m app.plugin_api check plugins\niulai
```

```bash
./.venv/bin/python -m app.plugin_api check plugins/niulai
```
