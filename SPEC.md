# SPEC：派单通道规范 v1.0

## 1. 角色与前提

- 派单方（控制端）：唯一写入方，负责登记、派发、核验、结清。
- 执行端：本地 Bot，经 SSH 可达；每个目标有确定的 home/profile/可执行文件/状态库位置。
- 持久记录：期望登记（按 order_id 唯一）与巡查记录均落在控制端持久目录，统一带时区时间。

## 2. 派单流程（顺序不可换）

1. **先登记**：写入期望（order_id、target、dispatched_at、pickup_by、expected_by、期望产物名），登记失败不派。
2. **版本门**：查目标运行态版本与安装基线比对，并查网关存活；不过门记 GATE_FAILED_VERSION，不落单。
3. **备齐再落单**：prompt/runner 等辅助文件先上传并逐项验返回码，最后才上传正式订单文件。
4. **落单三分**：直传成功，或远端探针验到同尺寸文件 → 已落；明确失败且探针确证远端无文件 → WRITE_FAILED；其余 → LAND_UNKNOWN（未结，禁失败结清）。
5. **立即拉起**：落单后同一动作内启动执行；启动命令超时被捕获并转入证据分类，不抛未处理异常。

## 3. 证据与分类

- 三探针：执行会话（来源＋起始时间过滤）、回执文件（存在、非空、新鲜、首行含本单号）、台账（状态库与流水双账同号 delivered）。
- 探针三分：查到／确证查无／查询失败。解析必须容忍错误文本（返回查询失败，不抛异常）。**任一探针失败 → PROBE_FAILED_UNRESOLVED（未结），先于一切其他分类，包括非零退出码。**
- 探针全好时分类：退出码 3 → DETACHED_AWAITING_INPUT（未结）；非零码 → ONESHOT_FAILED；回执＋会话＋双账齐 → PC_COMPLETED；缺台账 → PC_COMPLETED_LEDGER_MISSING（未结）；有会话无回执 → 运行中/未核；有回执无会话 → EVIDENCE_INCOMPLETE（未结）；全无 → NO_PICKUP。
- 同一 order_id 无论已结未结，一律拒绝重复派单。

## 4. 结清规则

- `chat_delivered`：仅 PC_COMPLETED 可结清，须带非空 chat_ref（渠道消息引用），落盘保存。
- `failure_notified`：仅确证终态可结清——GATE_FAILED_VERSION、WRITE_FAILED、NO_PICKUP、ONESHOT_FAILED；须带非空 chat_ref。
- `alert_notified`：任何未结状态可记告警痕迹（时间＋引用），settled 保持 false，不退出巡查。
- 已结条目重复 resolve 幂等返回，不重复写入。

## 5. 巡查

- 周期扫描未结期望：产物已到则报新产物；超 expected_by 未到则告警一次并标记，后续轮次不重复告警。
- 巡查记录每轮一行（含 run 时间、检查数、逾期单、错误），空轮也写，区分「查完为空」与「没查成」。

## 6. 时限

时限分档由安装方设定（本机用接单 5 分钟、完工按单 10–15 分钟、巡查 5 分钟）；到期未交不滚动延期，须到期前说明并只给一个新时间。
