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

四个写入子命令都需要 `--scene NAME --input PATH`。输入文件必须含非空 `event_id` 和非负整数 `version`。版本指提交前读到的场景版本。创建版本为 0，后续接受事件使版本增加 1，`step` 与 `support` 推进拍号。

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

## 惯量支援

`joint support` 受理电网向一台正常运行（`RUN`）联合风机调用的一拍惯量支援。每台机同时只办一笔；支援占一拍，随后最多四拍回补。输入需要 `beat`（当前待结算拍）与 `application`，后者包含：

- `baseline_requests`：不参加支援时每拍的基准转矩请求，数组长度即办理总拍数（支援拍加回补拍）。
- `support_request`：支援拍的转矩请求。
- `min_extra_energy`：支援拍必须实交的最低额外电量。
- `payback_requests`：每个回补拍可选的转矩档数组，元素个数比 `baseline_requests` 少一。
- `payback_shortfall_limit`：每个回补拍相对同拍基准允许少交的电量上限。
- `weather`：各拍预计风况（`speed` 与 `direction`），长度与 `baseline_requests` 一致。

支援拍与普通 `step` 一样可带内联 `observation` 或 `observation_ref`。办理时从支援前的同一场景状态起算实办与基准两条独立轨迹，两条轨迹都复用 `rotor`、`yaw`、`drive` 的同一套物理，且各从自己的出拍状态续算；试算帧只写入支援账，不混入正式实绩帧。支援拍必须实交到 `min_extra_energy` 且末速严格低于同拍基准，否则退件（`SUPPORT_ENERGY_NOT_DELIVERED`、`SUPPORT_SPEED_NOT_BORROWED`），退件不留任何实绩。受理前还须找到至少一个在各拍少交限额内、最迟于约定末拍让实办转速达到基准的完整安排，否则 `SUPPORT_NO_COMPLETABLE_PLAN`。

默认取舍按稳定次序在可行安排中挑选：优先最早恢复转速（最早重新具备调用资格），其次取回补期间最小的单拍最大少交，最后取字典序最小的请求序列。回执的 `plan` 给出该安排的请求、各拍缺口、预计结清拍和 `eligible_beat`（下一笔申请最早可受理的拍）。

支援拍过账后，后续 `step` 自动按回补办理：请求必须落在当拍 `payback_requests` 档位内（`REQUEST_NOT_IN_PAYBACK_OPTIONS`），实办少交不得超过单上限（`PAYBACK_SHORTFALL_EXCEEDED`，该拍不推进、可换请求重试）。待办拍若经 `joint observe` 补录了新风况，两条轨迹都改用同一份实际采信的观测，剩余拍按新观测重排，已入账的支援拍和已算过的基准拍不回头改；若重排后已无可完成安排，本笔支援记为 `DEFAULTED`（未履约），保留原始实绩并交回普通办理。操作员在回补拍停车时实绩照常写入联合帧，该笔同样记 `DEFAULTED`。首次达到或超过同拍基准转速的拍即 `SETTLED` 结清。

`joint show` 的 `supports` 字段列出每笔支援账：申请内容、状态（`OPEN`/`SETTLED`/`DEFAULTED`）、结清或未履约拍、恢复调用资格的 `eligible_beat`、逐拍 `delivered`（请求、基准与实办电量、缺口）以及 `tracks` 下两条轨迹各自的完整试算帧。`support_available` 表示当前是否可受理新申请。支援未结清时普通 `step` 不能绕开回补，`service` 与新的 `support` 也会被挡下（`SUPPORT_STILL_OPEN`、`SUPPORT_ALREADY_OPEN`）。未参加支援的联合场景仍按原方式办理。


## 数值约定

每拍 1 s。单位为 °、m/s、rad/s、N·m、°C、合成 kPa、合成 mPa·s、W、J。输入有理量使用 JSON 整数、十进制字符串或分数字符串。输出和存储使用约分字符串。风速域 0–25，方位和风向为 [0,360)，桨距 0–30，期初扭角 −30–30，转速 0–4，温度 20–80，请求转矩 0–8。场景冻结 `wind_turbine/rules.json` 的版本、内容和摘要。查表精确线性插值，域内超出节点区间取端值。

- 风窗均值取最近三拍，峰值 ≥14 当拍制动。桨距按目标每拍最多变动 10°，卡滞桨保持，差值 >8° 联锁。气动转矩为基准、三叶片平均系数和实际对风折减的乘积。
- 方位按 360° 取模，180° 平局选 −180°。普通偏航每拍最多走 10°，扭角用有符号累加，越过绝对值 30° 时整次移动阻断。停车解缆向零走，绝对值降到 15° 时清锁。
- 健康泵压为旧油温黏度的两倍，低于 3 联锁。健康冷却器在压力足够时每拍冷却 2°C。候选转矩取请求、气动供给、两份旧温度帽及模式帽的最小值。油温候选为 `T+G/4−C`，轴承温度候选为 `(B+T)/2+G/4+低压附加`，两者约束在 20–80°C。旧温或候选温达到 60°C 联锁，随后按实交转矩 0 重算拍末温度。转速为 `clip(w+(A−G−b)/8,0,4)`，制动时 `b=64`，每拍电量取 `G×步末转速×1 s`。
- 联锁开启或延续事故。停驻拍满足风窗、桨距、对风、油路和实温条件时累计资格，不计解缆拍。连续两拍合格且申请后进入 `LIMITED`。下一拍帽值为 4，成功才进入 `RUN` 并结案；再次联锁仍归同一事故。

轴承起温 59°C 的传动台采用规则表和明确公式。其帽值为 `21/5 N·m`，候选末温为 `1011/20°C`。验收描述中的 `103/2°C` 对应按 `8 N·m` 温升，与同一描述要求应用的轴承温度帽不相符。起温 60°C 仍触发 `HOT`，实温为 50°C。
