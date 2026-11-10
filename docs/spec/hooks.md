# 生命周期 hook

hook 让你在实验的固定时点跑一条命令：发飞书、写审计、给监控打点。
坐标沿用 opencode 插件钩子的写法（`tool.execute.before` 这类）：**对象 + 动作 + 阶段**，
不是给每个点单独发明一个名字。

## 命名

```text
<scope>.<action>.<phase>

scope    queue | run | round | backend_round
action   enqueue | prepare | reboot | apply | sample | execute | finish | cleanup
phase    before | after（没有两面的点不带）
```

| 事件 | 时机 | v1 |
|---|---|---|
| `queue.enqueue.before` / `.after` | 入队校验前 / 入队成功（拿到 exp_id） | 只实现 after |
| `run.prepare.before` / `.after` | bring-up + 平台 prepare | 未实现 |
| `run.reboot.before` / `.after` | precondition 重启 | 未实现 |
| `run.apply.before` / `.after` | vendor_hooks → zram → sysctl_nodes | 未实现 |
| `run.sample.before` / `.after` | 采样器启停 | 未实现 |
| `run.execute.before` / `.after` | `backend.run()` 前后 | 已实现 |
| `round.execute.before` / `.after` | 一个框架轮整体 | 已实现 |
| `backend_round.execute.after` | 后端自己打印的第 i/N 轮 | 已实现 |
| `run.finish.before` / `.after` | 终态写盘 | 只实现 after |
| `run.cleanup.before` / `.after` | teardown / cleanup | 未实现 |

未实现的事件名保留在词汇里，写进配置不会报错，只是不会触发。

## 配置

```json
"hooks": {
  "run.finish.after": [
    {"command": "lark-cli im +messages-send --user-id ou_xxx --text \"$EXPF_EXP_ID $EXPF_HOOK\""}
  ],
  "backend_round.execute.after": [
    {"command": "notify-round.sh", "when": {"valid": "False"}, "timeout_s": 10}
  ],
  "*.after": [
    {"command": "audit-append.sh"}
  ]
}
```

- 键可以是精确事件名，也可以是通配（`*.after`、`run.*`、`backend_round.*`）。
  精确和通配**都会触发**，按配置书写顺序执行；没有去重。
- `when` 按 payload 字段过滤，值按字符串比较。
- `command` 必填；`timeout_s` 默认 30 秒。

## 执行约定

```text
运行位置   expf 所在的 host（不是被测设备）
cwd        run_dir
stdin      一行 JSON payload
环境变量   EXPF_HOOK / EXPF_HOOK_PATTERN / EXPF_EXP_ID / EXPF_SERIAL /
           EXPF_RUN_DIR / EXPF_PAYLOAD
超时       只杀 hook 进程，不影响实验
失败       退出码非 0 或超时 → 记进 manifest.hook_errors，实验照常结束
日志       <run_dir>/hooks.log（命令、stdout、stderr）
```

payload 示例（`backend_round.execute.after`）：

```json
{"ts": 1794350928, "hook": "backend_round.execute.after",
 "exp_id": "kb74_..._dr0", "serial": "test@203.0.113.10",
 "run_dir": "/home/user/.worklog/kb74_..._dr0",
 "round": 2, "of": 3, "valid": false, "wall": "131.0s", "rc": "2",
 "framework_round": 1}
```

## 事件流

每次触发（无论有没有订阅者）都会往 `events.jsonl` 追加一行，形状与 payload 相同。
后续的 `expf watch --until ...` 直接读这个文件，不用再解析 runner.log。

## 与 opencode 钩子的区别

opencode 的钩子可以改数据（`output.args`、`output.headers`）；expf 的钩子是**只读观察**，
不能改实验。要影响流程只能用退出码之外的手段——v1 没有 blocking 语义。
