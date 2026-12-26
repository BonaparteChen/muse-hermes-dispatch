# 验收集与本机实测结果（2026-12-26）

结果格式：用例｜目标｜预期｜观察｜证据｜结论。

## T1 正向执行与真实投递 — PASS（10/10 目标）

每目标一张带唯一标记的无害单：写 REPLY（首行单号、次行标记）＋台账记 delivered。
- control-room / branding / love-match-ops（首批）：单程约 2 分钟内 DELIVERED，会话新增、REPLY 标记逐字、双账齐。
- v2/v3 复测（control-room）：T1R 约 78 秒、T1R2 约 90 秒、T1R3 约 80 秒 PC_COMPLETED → 带 chat_ref 结清 CHAT_DELIVERED。
- 扩席（ax-settlement / marketing / sales / qdaily-ops / community-ops / matchmaker-9141 / assistant-9142）：逐席约 90 秒 PC_COMPLETED，三探针全 ok，逐单结清。

## T2 失败必响 — PASS（三分支）

- 分支一 不可达目标：登记后版本门当场拦下、未落单、GATE_FAILED_VERSION 结清。
- 分支二 只落盘不拉起、分支三 已接单无产物：expected_by 01:18，巡查首告 01:21:51，时差 3 分 51 秒；后续各轮无重复告警（水位标记）。
- 门失败变体（v2/v3 复测，端口改错）：GATE_FAILED_VERSION、未落单、带 chat_ref 结清正常。

## T3 增量与恢复 — PASS

- 积压逐键对账：500 键，484 未变／16 有解释变化／0 未解释。
- 同号挡重派：已结与未结同号均 REFUSED_DUPLICATE（离线实测）。
- 落单分类矩阵 6/6、完工分类矩阵 10/10＋复判回归 8/8、探针解析加固 4/4、resolve 护栏 6/6（离线纯函数与登记对象实测）；Astra 复判离线复核 28 例探针失败组合全判未决。

## T4 连续性 — 观察中

168 小时巡查连续性观察至约 2027-01-02，未满期不标 PASS。

## 投递反例 — PASS

resolve 两路 chat_ref 为空/纯空白均 REFUSED_NO_CHAT_REF；非终态 failure_notified 拒绝；LAND_UNKNOWN 只许告警不许结清；已结条目重复 resolve 幂等。

## 未测项（明示）

真实 SSH 断连注入（分类逻辑由离线矩阵覆盖）；第二个独立安装的跨环境复现。
