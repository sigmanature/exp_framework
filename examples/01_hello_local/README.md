# 01 · 本机 hello：没有设备、没有 root，一条命令跑完一次实验

**做什么**：在你自己的 Linux 机器上，用本机传输（`local`）只读采样 10 秒，每 2 秒读一次 `/proc/vmstat` 和 `/proc/buddyinfo`。
**为什么先看它**：它不需要手机、服务器、root 或免密 sudo，能让你在 1 分钟内看到一次完整的"配置 → 排队 → 运行 → 产物"。

```bash
expf validate examples/01_hello_local/hello.json     # 离线看这份配置会做什么（不连设备、不入队）
expf run examples/01_hello_local/hello.json          # 入队并在前台跟着看；结束时打印产物目录
```

## 你会看到

`validate` 会告诉你**这份配置需要 root 吗、为什么**：

```
需要 root: 否（只读采样；本机 / ssh 没有 root 或免密 sudo 也能跑）
```

`run` 结束时：

```
[hello_local_20261101_153614] 终态 done  reason=ok  ok
manifest: status=finished samples=6 rounds_done=1 ...
```

产物目录里（`expf run` 打印了路径）：

| 文件 | 是什么 |
|---|---|
| `vmstat_samples.csv` | 你声明的 4 个键，每 2 秒一行（`host_ts` 是采样时的主机时间戳） |
| `vmstat_raw.txt` | `/proc/vmstat` **原文**，每个采样点一份，事后想换指标不用重跑 |
| `vmstat_filtered.txt` | 同样的采样点，只留你声明的键 |
| `buddyinfo_samples.csv` | 各 zone 各阶空闲块数 |
| `run_manifest.json` | 这次运行的完整配置和结果摘要 |
| `artifacts.json` | 目录里每个文件是什么、谁产出的 |

## 配置里每一行的意思

- `"platform": {"cpu_governor": "", "no_turbo": ""}`：`linux` 平台默认每轮把 CPU 调频固定成 `performance` 并关 turbo——那要写 sysfs，需要 root。
  这里置成空串 = "不碰 CPU"，整份配置才不需要 root。想知道每个键的含义：`expf explain linux`。
- `"vmstat": {"keys": [...]}`：只采你关心的 4 个键。写了 `keys` 就是**整表替换**默认的 343 项；只想在默认基础上多采几个，用 `extra_keys`。
- 采样器的键**存在就启用**（`"buddyinfo": {}` 就是用默认参数启用它）；不写就不采。

## 想换成自己的

- 采别的：`expf explain` 看全部采样器，`expf explain vmstat` 看某一个的参数。
- 跑久一点：`backend.config.duration_s`。
- 想让它改内核开关？看 [05](../05_kernel_switches/)——那就需要 root 了，`validate` 会明说。
