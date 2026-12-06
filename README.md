# 桨向热账

用离线合成数据演练三叶片风机的变桨、偏航解缆和传动复起。每个场景独立模拟一台风机，所有数据和规则只用于本地教学。需要 Python 3.11 或更新版本，无需安装依赖。

## 建库、独立台架和联合演示

在仓库根运行以下命令。`--db` 放在子命令前，设置 SQLite 文件路径。`init` 可重复执行，`demo` 可初始化空库。

```sh
work=$(mktemp -d)
python3 -B -m wind_turbine --db "$work/wind.sqlite" init
python3 -B -m wind_turbine --db "$work/wind.sqlite" rotor --help
python3 -B -m wind_turbine --db "$work/wind.sqlite" yaw --help
python3 -B -m wind_turbine --db "$work/wind.sqlite" drive --help
python3 -B -m wind_turbine --db "$work/wind.sqlite" joint --help
for system in rotor yaw drive; do
  for case in normal failure; do
    python3 -B -m wind_turbine --db "$work/wind.sqlite" "$system" run --fixture "fixtures/$system-$case.json"
  done
  python3 -B -m wind_turbine --db "$work/wind.sqlite" "$system" show --scene "$system-failure" --beat 1
done
python3 -B -m wind_turbine --db "$work/wind.sqlite" demo > "$work/demo.json"
python3 -B -m wind_turbine --db "$work/wind.sqlite" joint show --scene joint-pump-failure --beat 6
python3 -B -m wind_turbine --db "$work/wind.sqlite" audit
python3 -B -m unittest discover -s tests -v
```

`run --fixture` 读取包含 `scene`、`create`、`events` 的 JSON 文件。`create` 使用下文创建格式。每条 `events` 元素由 `action` 与 `input` 组成。转子台步支持 `yaw_error`（0–180，默认 0）和 `brake`（默认 false）。偏航台步用 `direction`（缺失或 null 时无风向）和 `mode`。传动台步用 `aero`（0–32，默认 0）、`speed`（默认 2）和 `mode`。台架的 `mode` 为 `RUN`、`BRAKED` 或 `LIMITED`，默认 `RUN`。台架按事件顺序提交，返回第一个拒绝及之前的回执，可用原文件重试。三个 `show --scene` 都能查询相应台架与联合账。可选 `--beat N` 筛选实绩帧，当前投影仍是最新状态。

`demo` 用固定场景和事件标识运行六个台架及三组正常、故障与复起的联合演练。输出包含每拍实绩。空库演示结束后运行 `audit`，输出 `{"code":"OK","receipts":51}`。复起演练第 5 拍停驻交电为 `"0"`，第 6 拍受限交电为 `"2/3"`。

## 自建联合场景

四个写入子命令都需要 `--scene NAME --input PATH`。输入文件必须含非空 `event_id` 和非负整数 `version`。版本指提交前读到的场景版本。创建版本为 0，后续接受事件使版本增加 1，只有 `step` 推进拍号。

```sh
cat > "$work/create.json" <<'JSON'
{"event_id":"create","version":0,"initial":{"history":{"-1":{"speed":8,"direction":0},"0":{"speed":8,"direction":0}}}}
JSON
cat > "$work/observe.json" <<'JSON'
{"event_id":"wind-1","version":0,"beat":1,"observation":{"speed":"8.0","direction":0}}
JSON
cat > "$work/step.json" <<'JSON'
{"event_id":"settle-1","version":1,"beat":1,"observation_ref":"wind-1","request":8}
JSON
cat > "$work/service.json" <<'JSON'
{"event_id":"maintenance-1","version":2,"component":"pump","operation":"fault"}
JSON
python3 -B -m wind_turbine --db "$work/wind.sqlite" joint create --scene sample --input "$work/create.json"
python3 -B -m wind_turbine --db "$work/wind.sqlite" joint observe --scene sample --input "$work/observe.json"
python3 -B -m wind_turbine --db "$work/wind.sqlite" joint step --scene sample --input "$work/step.json"
python3 -B -m wind_turbine --db "$work/wind.sqlite" joint service --scene sample --input "$work/service.json"
python3 -B -m wind_turbine --db "$work/wind.sqlite" joint show --scene sample --beat 1
```

- `create` 的 `initial` 可选字段为 `pitches`（三个 0）、`heading`（0）、`twist`（0）、`speed`（2）、`oil`（40）、`bearing`（40）、`mode`（`RUN`，也可设 `BRAKED`）、`locked`（false）、`jammed`（卡滞叶片编号数组，默认空）、`pump_failed`、`cooler_failed`（均默认 false）和 `history`（初始观测对象，默认空）。`history` 的键只允许 `"-1"` 和 `"0"`。
- `observe` 需要 `beat`（当前待结算拍）和 `observation`，观测用 `speed` 与 `direction`，也可用 `{"missing":true}`。修订使用新事件标识，最新修订生效，旧记录留账。
- `step` 需要 `beat`（当前待结算拍），可选内联 `observation` 或最新补录事件标识 `observation_ref`。两者都缺席且未补录时按缺测结算。可选 `request`（默认 8）、`stop`、`unwind`、`restart`（均默认 false）。`restart:true` 要求 `incident` 为当前事故代次，且不能同时 `stop`。提前申请的拍照常结算，回执码为 `RESTART_NOT_READY`。
- `service` 需要 `component`（`blade1`、`blade2`、`blade3`、`pump`、`cooler`）和 `operation`（`fault` 或 `repair`）。维修须在停车时提交并带部件当前 `generation`；登记故障会增加该部件代次。服务不会推进拍号。

上述 `sample` 首拍结果的 `frames.drive` 字段节选为 `{"pressure":"4","speed":"3","torque":"8","energy":"24"}`。这组实绩即使在下一个服务事件之后仍可查到。每个写入回执附场景、事件标识、版本及拍号。完全相同的事件返还原回执，包括拒绝回执。同一标识改载荷触发 `EVENT_CONFLICT`。退出码 0 表示读取或提交成功，2 表示业务拒绝，3 表示输入错误，4 表示存储或审计错误。审计按回执顺序在新临时库重算，差异显示表及主键或回执序号。

## 轴系疲劳查询与试拍办理

`wind_turbine/fatigue.py` 只使用合成载荷指标，不需要材料参数或外部工具。每个已结算的联合拍按同一场景、同一结算拍配对转子与传动实绩，取一个有符号载荷点：

```
load = rotor_frames.aero - drive_frames.torque - drive_frames.brake_torque
```

即转子实绩气动转矩减去传动实绩的实际发电转矩与实际制动转矩。请求转矩不能代替实际转矩；制动拍交电为零但 `brake_torque=64`，载荷为负，仍留在序列里。查询直接读已落账的成对帧，关库重开或老场景都能回查；观测补录、维修和重送回执不产生新点。

记账用四点雨流法：按拍取转折点（连续相等值合并，单调段只留端点）；四个连续转折点中中间一段幅值不大于两侧各自幅值时，中间一段计一个整循环（损伤为幅值平方），移除中间两点后继续检查；残余相邻转折各按半循环计幅值平方的一半。查询分别返回 `closed_damage`（已闭合损伤）与 `half_damage`（当前半循环折算量），均为精确有理数（JSON 中为约分字符串）。半循环只反映查账当时的未闭合序列，后续办拍时整段重算，旧半循环仍可参与闭合。

```sh
python3 -B -m wind_turbine --db "$work/wind.sqlite" fatigue query --scene sample
cat > "$work/trial.json" <<'JSON'
{"event_id":"trial-beat-4","version":3,"beat":4,"observation":{"speed":8,"direction":0},"request":2}
JSON
python3 -B -m wind_turbine --db "$work/wind.sqlite" fatigue trial --scene sample --input "$work/trial.json" --cap 30
python3 -B -m wind_turbine --db "$work/wind.sqlite" fatigue trial --scene sample --input "$work/trial.json" --cap 24 --method bound
```

`fatigue trial` 接收一笔与 `joint step` 同形的待结算输入和教员给出的累计损伤上限。它先在不落库的穿透试算中调用同一段 `joint.step` 生产逻辑取得试拍载荷，把它接在已结算序列后核定；只有核定在上限内才经原 `joint step` 入口过账，过账在写事务内复核版本、拍号与事件标识。超限时返回 `TRIAL_DAMAGE_LIMIT`（精确办法）或 `TRIAL_BOUND_HOLD`（上界办法），退出码 2，不推进拍号、不留试算实绩；核定后若有中间报送改变版本，旧输入过账得到 `VERSION_CONFLICT`。同一事件重送取回原回执。

核签办法二选一，**实际入口默认采用 `exact` 精确四点雨流核签**（裁决依据：它与查询口径完全一致，用 Fraction 对整段序列重算 `closed_damage + half_damage`，`<= cap` 才办理，等于上限可办，旧半循环可继续闭合）。另提供 `--method bound` 保守上界筛查，上界为 `整段最大载荷跨度 × 转折序列总变差 / 2`，便于复核员手工重算安全证据；上界超限只返回 `TRIAL_BOUND_HOLD` 并给出上界，不声称精确损伤已证实超限。无论用哪种办法办拍，`fatigue query` 与试拍结果中的 `exact_*` 字段都报告精确损伤。

验收数值（默认健康机，期初两条观测及之后各拍均为风速 8、风向 0）：原入口依次请求 8、4、6，载荷为 `8、12、10`，查询得 `closed_damage=0`、`half_damage=10`；第四拍请求 2 的试拍载荷为 `14`，整段闭合 `12→10` 整循环（损伤 4）并留下 `8→14` 半循环（折算 18），合计 22，故上限 21 拒办；该笔的保守上界为 `6 × 10 / 2 = 30`，上限 24 时精确办法核签、上界办法暂缓；上限 30 时两种办法都办成第四拍，查询为闭合 4、半循环 18。关库重开并以原事件重送第四拍后损伤仍为 22；再按原入口报操作员停车，实绩载荷 `-48`，查询闭合仍为 4，残余 `8→14`（半循环 18）与 `14→-48`（半循环 1922）合计 1940。这些从试拍办理到实绩回查的回归用例在 `tests/test_fatigue.py`：

```sh
python3 -B -m unittest tests.test_fatigue -v
python3 -B -m unittest discover -s tests -v
```

## 数值约定

每拍 1 s。单位为 °、m/s、rad/s、N·m、°C、合成 kPa、合成 mPa·s、W、J。输入有理量使用 JSON 整数、十进制字符串或分数字符串。输出和存储使用约分字符串。风速域 0–25，方位和风向为 [0,360)，桨距 0–30，期初扭角 −30–30，转速 0–4，温度 20–80，请求转矩 0–8。场景冻结 `wind_turbine/rules.json` 的版本、内容和摘要。查表精确线性插值，域内超出节点区间取端值。

- 风窗均值取最近三拍，峰值 ≥14 当拍制动。桨距按目标每拍最多变动 10°，卡滞桨保持，差值 >8° 联锁。气动转矩为基准、三叶片平均系数和实际对风折减的乘积。
- 方位按 360° 取模，180° 平局选 −180°。普通偏航每拍最多走 10°，扭角用有符号累加，越过绝对值 30° 时整次移动阻断。停车解缆向零走，绝对值降到 15° 时清锁。
- 健康泵压为旧油温黏度的两倍，低于 3 联锁。健康冷却器在压力足够时每拍冷却 2°C。候选转矩取请求、气动供给、两份旧温度帽及模式帽的最小值。油温候选为 `T+G/4−C`，轴承温度候选为 `(B+T)/2+G/4+低压附加`，两者约束在 20–80°C。旧温或候选温达到 60°C 联锁，随后按实交转矩 0 重算拍末温度。转速为 `clip(w+(A−G−b)/8,0,4)`，制动时 `b=64`，每拍电量取 `G×步末转速×1 s`。
- 联锁开启或延续事故。停驻拍满足风窗、桨距、对风、油路和实温条件时累计资格，不计解缆拍。连续两拍合格且申请后进入 `LIMITED`。下一拍帽值为 4，成功才进入 `RUN` 并结案；再次联锁仍归同一事故。

轴承起温 59°C 的传动台采用规则表和明确公式。其帽值为 `21/5 N·m`，候选末温为 `1011/20°C`。验收描述中的 `103/2°C` 对应按 `8 N·m` 温升，与同一描述要求应用的轴承温度帽不相符。起温 60°C 仍触发 `HOT`，实温为 50°C。
