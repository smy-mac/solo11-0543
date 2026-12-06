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

## 恒风交电核定与凭证核销

`rating` 子命令为恒风试验核定交电保证：风速在申报闭区间内时，连续两拍每拍至少交多少焦耳。核定在 `wind_turbine/rating.py`，只覆盖健康、对风且正常运行的联合场景：三片桨从零度起步，四条风速观测（期初两条与试验两拍各一条）取同一未知值，风向均为零。

```sh
cat > "$work/cert.json" <<'JSON'
{"application":"cert-1","interval":["8","12"],"requests":["8","8"],"bound":"22"}
JSON
python3 -B -m wind_turbine --db "$work/wind.sqlite" rating apply --input "$work/cert.json"
python3 -B -m wind_turbine --db "$work/wind.sqlite" rating show --voucher cert-1
python3 -B -m wind_turbine --db "$work/wind.sqlite" rating redeem --voucher cert-1 --scene sample
```

- `apply` 的申请含 `application`（标识）、`interval`（有理数风速闭区间，0–25）、`requests`（两拍各自固定的转矩请求，0–8）、`bound`（统一的每拍交电下限，0–32），可选 `initial` 的 `speed`、`oil`、`bearing`（值域同 `create`，默认 2、40、40）。凭证冻结核定使用的规则与期初条件。提交申请只核算和存证，不替任何联合场景结算；相同标识改载荷触发 `APPLICATION_CONFLICT`。
- 回执 `verdict`：`ISSUED` 表示区间内每个风速两拍都没有制动且各自达到下限；`REFUTED` 的 `evidence` 带能在联合入口重现的风速、失败拍和实交量（`delivered`）或制动原因（`braking`、`reasons`）；`PENDING` 表示证明不了，可收窄范围再报。核定逐段保留风速、桨距和转矩的关系，恰好贴在验收线上的边界也能签发。
- `show` 查询凭证，`usable` 为真时才能据此开展带凭证的试验。
- `redeem` 按联合账真正采信的观测和已结算的实绩核销：场景须按凭证所载期初条件和规则新建，教员仍用 `joint step` 报送。前两拍须在同一恒风下（四条观测同值且在区间内）、请求一致、无制动且各自过线。每拍核对结果单独保留；两拍风速不同则整次试验判 `NOT_REDEEMABLE`，再办第三拍也不能补成凭证指定的前两拍。

## 数值约定

每拍 1 s。单位为 °、m/s、rad/s、N·m、°C、合成 kPa、合成 mPa·s、W、J。输入有理量使用 JSON 整数、十进制字符串或分数字符串。输出和存储使用约分字符串。风速域 0–25，方位和风向为 [0,360)，桨距 0–30，期初扭角 −30–30，转速 0–4，温度 20–80，请求转矩 0–8。场景冻结 `wind_turbine/rules.json` 的版本、内容和摘要。查表精确线性插值，域内超出节点区间取端值。

- 风窗均值取最近三拍，峰值 ≥14 当拍制动。桨距按目标每拍最多变动 10°，卡滞桨保持，差值 >8° 联锁。气动转矩为基准、三叶片平均系数和实际对风折减的乘积。
- 方位按 360° 取模，180° 平局选 −180°。普通偏航每拍最多走 10°，扭角用有符号累加，越过绝对值 30° 时整次移动阻断。停车解缆向零走，绝对值降到 15° 时清锁。
- 健康泵压为旧油温黏度的两倍，低于 3 联锁。健康冷却器在压力足够时每拍冷却 2°C。候选转矩取请求、气动供给、两份旧温度帽及模式帽的最小值。油温候选为 `T+G/4−C`，轴承温度候选为 `(B+T)/2+G/4+低压附加`，两者约束在 20–80°C。旧温或候选温达到 60°C 联锁，随后按实交转矩 0 重算拍末温度。转速为 `clip(w+(A−G−b)/8,0,4)`，制动时 `b=64`，每拍电量取 `G×步末转速×1 s`。
- 联锁开启或延续事故。停驻拍满足风窗、桨距、对风、油路和实温条件时累计资格，不计解缆拍。连续两拍合格且申请后进入 `LIMITED`。下一拍帽值为 4，成功才进入 `RUN` 并结案；再次联锁仍归同一事故。

轴承起温 59°C 的传动台采用规则表和明确公式。其帽值为 `21/5 N·m`，候选末温为 `1011/20°C`。验收描述中的 `103/2°C` 对应按 `8 N·m` 温升，与同一描述要求应用的轴承温度帽不相符。起温 60°C 仍触发 `HOT`，实温为 50°C。
