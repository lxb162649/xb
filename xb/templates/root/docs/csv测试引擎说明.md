# CSV 测试引擎说明（`--csv-test` 生成项目专有）

> 本文解释 `xb init demo --csv-test` 生成项目中 **CSV 测试引擎** 的完整机制：
> CSV 怎么写、指令怎么接、引擎怎么执行与判定、HTML 报告与历史查看在哪、
> 以及**新增测试项/新增指令键时必须遵守的纪律**。

---

## 一句话总览

```
configs/test_plan.csv 定义测试项（按行顺序执行）
  → 后端 TestRunner 逐项执行：控制流指令 / 注册指令键
  → 返回值与"判断PASS标准"列比对 → passed / failed / skipped
  → 每轮生成 HTML 报告 + 日志归档 datas/reports/<会话ID>/
  → 前端「产测」页执行控制，「看板」页查看统计与归档（报告/日志行内直看）
```

引擎**不绑定任何硬件**：与被测设备的通信（串口/网络/仪表）由项目在
`backend/services/factory_test/commands.py` 里注册指令键实现。

---

## 一、CSV 格式（configs/test_plan.csv）

| 列 | 语义 |
|----|------|
| 分组 | 测试项分组，前端按分组展示表格 |
| 测试功能 | 测试项名称（必填） |
| 测试方法 | 操作说明，人工确认弹窗会展示 |
| 判断PASS标准 | 判定规则，见下表 |
| 指令键 | 执行入口，见下节 |
| 夹具 | 夹具说明（可选） |
| 是否测试 | 否 = 整行不进入流程 |
| 是否隐藏 | 是 = 前端不展示 |
| 是否单独测试 | 是 = 只执行勾选项（可多选，勾选几项执行几项，前端勾选即时保存） |
| 说明 | 备注（可选） |

**PASS 标准格式**（`result_compare.py`）：

| 格式 | 示例 | 语义 |
|------|------|------|
| 空 | | 有返回值即通过 |
| `*` | `*` | 任意值通过（仅记录） |
| 范围 | `720~1340` | 取返回值中最后一个数值判区间 |
| 阈值 | `>=3.3`、`<5` | 同上 |
| 多段包含 | `OK|CRC`、`SN:{sn}` | 每段都要出现在返回值中；`{sn}` 替换实际 SN |

CSV 在前端「编辑测试项」里可视化维护（增删改/排序/单独测试勾选），
保存即生效无需重启（写前自动留 `.csv.bak`）。加载时会严格检查必需列，
缺列或重复列直接报错，不会静默按空指令执行。

**整体 PASS 条件**：测试计划非空，并且所有进入计划的测试项都实际执行且通过。
空计划、全部禁用、空指令占位、任一跳过或失败均不能判定整体 PASS。

---

## 二、指令键

### 内置控制流指令（无需注册）

| 指令键 | 行为 |
|--------|------|
| （空） | 占位项，自动跳过 |
| `delay` / `delay:N` | 延时 N 秒（缺省 1 秒），期间可停止 |
| `precheck_confirm:实际指令` | 准备确认项：弹窗等操作员完成准备，点「开始测试」后自动执行实际指令并判定 |
| `manual_confirm` / `manual_confirm:实际指令` | 人工确认项：可多次执行实际指令观察效果，操作员判定通过/不通过 |

### 项目指令（在 commands.py 注册）

```python
# backend/services/factory_test/commands.py
def _read_voltage(sn: str = "", **_) -> str:
    """与设备交互后返回测量值字符串（如 "5.02V"）。"""
    ...

command_registry.register("read_voltage", _read_voltage)
```

- 返回字符串 = 执行成功，交给 PASS 标准判定；
- 抛异常 = 失败；**抛 `ConnectionError` 子类 = 环境类故障（fatal）**，
  runner 中止后续所有测试项（按未执行跳过），避免工装问题导致整批误判；
- handler 不要自行 `print`，用 `get_logger` 记日志。

模板自带 `demo_echo` 示例指令（回显 SN），接入真实硬件后删除。

---

## 三、执行与报告

- 「开始测试」后引擎在后台线程按 CSV 行顺序执行，前端 500ms 轮询进度；
- 每轮会话归档到 `datas/reports/<SN>_<时间戳>/`：
  - `<会话ID>.html` — HTML 报告（PASS/FAIL 印章、统计、失败项详情、逐项结果）
  - `<会话ID>.log` — 完整执行日志
- 串口等长耗时指令执行中，前端轮询会实时显示 running 状态。

## 四、数据看板

「数据看板」弹窗聚合历次测试结果，**零配置开箱即用**（统计全部从通用字段推导，
任何项目自动生效）：

- **统计卡片**：测试次数 / 通过率 / 平均耗时 / 最近结果
- **通过率趋势**：最近 30 次测试的通过率柱状图（红=FAIL、绿=PASS、橙=中断）
- **测试项通过率**：每个启用且可见的项目一根柱，按当前 CSV 顺序排列。整轮和单独测试合并统计，移动 CSV 行或重启工装不影响归组。通过率 = 通过次数 ÷（通过次数 + 失败次数）；跳过另计，没有已判定样本显示 `—`。悬停可看次数，超过 20 项可滑动查看。
- **测试记录**：日期范围筛选、SN 搜索、结果筛选、测试时间正/倒序切换、
  多选删除（连报告日志文件一并删）；分页浏览（默认 20 条/页，可跳页）；
  「导出 CSV」把当前筛选结果导出（带 BOM，Excel 直接打开）。
  每行带「报告」「日志」按钮直接查看；报告预览使用无同源权限的 sandbox iframe
  （保留失败项筛选脚本，但不能访问应用页面、同源 API 或终端）

数据取自最近 200 次测试归档的 `result.json`（与 HTML 报告同目录），按测试时间取样。项目由「分组、测试功能、指令键」识别。旧报告没有指令键时，只归入当前计划中同组同名、且指令唯一的项目。停用项仍可在历史报告中查看。
**注意**：该功能上线前的历史会话没有 result.json，不参与统计（不解析 HTML）。

---

## 五、纪律（AI 协作必读）

1. **测试项只加在 CSV**：新功能 = 新增指令键（commands.py 注册）+ CSV 加行；
   不要把测试流程硬编码进 runner；
2. **runner 只改引擎逻辑**：暂停/停止/判定/报告流程是通用底座，改动需谨慎
   并同步两个产线项目的差异评估；
3. **CSV 列名不要改**：前端编辑器与 `definition.CSV_HEADERS` 强耦合；
4. **fatal 语义不要滥用**：只有"工装/链路连不上"这类环境故障才抛
   ConnectionError；被测件本身不合格正常返回失败即可。

---

## 六、文件速查

| 文件 | 职责 |
|------|------|
| `backend/services/factory_test/definition.py` | CSV 解析/保存/单独测试状态 |
| `backend/services/factory_test/runner.py` | 执行引擎（控制流指令 + 判定 + 报告） |
| `backend/services/factory_test/commands.py` | 项目指令注册表（硬件接入点） |
| `backend/services/factory_test/command_executor.py` | 指令注册表与执行封装 |
| `backend/services/factory_test/result_compare.py` | PASS 标准比对 |
| `backend/services/factory_test/report.py` | HTML 报告 + 日志归档 |
| `backend/services/factory_test/test_data.py` | 历史会话列表/详情 |
| `backend/services/factory_test/test_control.py` | 后台线程托管 + 暂停/继续/停止 |
| `backend/api/factory_test/routes.py` | REST 接口（/api/factory-test/*） |
| `frontend/src/views/FactoryTestView.vue` | 产测主页 |
| `frontend/src/components/factory_test/` | 编辑器/分组表/日志/人工确认/历史报告 |
| `configs/test_plan.csv` | 测试项定义（模板附 demo 行） |

---

*最后更新：2026-10-10 · 对应 xb 模板（--csv-test 功能）。*
