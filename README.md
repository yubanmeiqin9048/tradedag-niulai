# Gushi 1.0.0 选股来源插件

本仓库为独立维护的 [trading](https://github.com/yubanmeiqin9048/trading) 选股来源插件，用于在工作台中接入 Gushi 选股接口，提供策略目录与单次原始候选观测读取。需要 Python 3.12+ 以及支持通用插件框架 v1 和 `app.plugin_api.sources` v1 的 `trading` 工作台。

## 安装与更新

1. 停止工作台，将本仓库完整目录放入 `<工作台>/plugins/gushi/`。
2. 更新时先把旧目录移出 `plugins/` 留作备份，再放入新目录。
3. 在工作台根目录运行：

   ```powershell
   .\.venv\Scripts\python.exe -m pip install plugins\gushi
   .\.venv\Scripts\python.exe -m app.plugin_api check plugins\gushi
   ```

   插件依赖声明在本目录的 `pyproject.toml`，该命令仅向当前虚拟环境安装依赖与元数据；插件源码仍由工作台从目录加载。声明检查不会调用 `start()`，也不会发起网络请求。

## 配置与启用

1. 在工作台的插件设置中为“选股来源”能力选用 `gushi`，填写以下字段并保存：
   - **接口地址（`endpoint`）**：Gushi 选股接口根地址，默认为 `https://www.gushi.in/quant_api/v1/`，须使用 `http` 或 `https` 协议。
   - **访问凭据（`token`）**：Gushi 接口访问 token；类型为 `secret`，保存后仅显示已设置状态，不回显内容。
2. 重启工作台，使插件选择与配置生效。后续修改配置或更新插件同样需要重启。

## 使用须知

- 策略目录包含 `auction_long`（竞价长龙）、`morning_star`（早盘之星）、`auction_alpha`（竞价阿尔法）、`gold_230`（金股230）与 `half_past_ten`（十点半）；查询目录不联网。
- `auction_long` 与 `auction_alpha` 在北京时间 `09:27`–`09:30` 发布窗口内按分批发布判断完整性，至少需要两次不同观测时刻才返回 `complete`；`09:30` 起读取按完整发布交付。
- 响应仅接受沪深普通 A 股代码并核对 `trading_date`，支持 `gzip` 压缩；网络错误、HTTP 异常或格式不符均返回脱敏后的 `failed` 观测，不会在错误或日志中输出 token。
- 共享在途读取、观察批次去重合并与快照持久化由工作台宿主负责，本插件不持有数据库状态。

## 开发检查

先在目标工作台完成开发环境初始化并安装本插件依赖。当本仓库位于 `<工作台>/plugins/gushi/` 时，在插件目录使用工作台虚拟环境运行：

```powershell
..\..\.venv\Scripts\python.exe -m pytest -q
..\..\.venv\Scripts\ruff.exe check .
..\..\.venv\Scripts\ruff.exe format --check .
..\..\.venv\Scripts\ty.exe check --python ..\..\.venv\Scripts\python.exe
```

在工作台根目录运行离线契约检查：

```powershell
.\.venv\Scripts\python.exe -m app.plugin_api check plugins\gushi
```
