# 06 · 通过 ssh 控制一台 Linux 服务器

> 这份配置通过了 `expf validate`，但还没有在一台真实服务器上完整跑过；下面的命令和说明依据框架的设计与文档，不是某次运行的输出。

**做什么**：用 `ssh` 传输控制远端的 Linux 服务器（物理机或虚拟机），只读采样 60 秒。设备标识写 `user@host`（或 `~/.ssh/config` 里的别名）。
**为什么**：内核实验常常是"在一台编译机 / 测试机上跑"，不是手机。传输和平台是分开的：平台说"这是什么设备"（`linux`），传输说"怎么到达它"（`ssh`）。

```bash
# 0. 准备密码文件（或用 ssh 密钥，那就不需要 password_file）：权限必须 600，密码本身绝不进配置
mkdir -p ~/.expf && printf '%s\n' '你的ssh密码' > ~/.expf/ssh_pw && chmod 600 ~/.expf/ssh_pw

# 1. 把 user@host 换成你的，先离线看
expf validate examples/06_ssh_linux/ssh_linux.json

# 2. 只读自检：登录一次，确认连得上、有没有 root / 免密 sudo（不改任何东西）
#    UI 里的"测试连接"按钮做的是同一件事

# 3. 跑
expf run examples/06_ssh_linux/ssh_linux.json --serial user@host
```

## 要点

- `"transport": {"name": "ssh", "password_file": "~/.expf/ssh_pw"}`：配置里**只存密码文件的路径**。文件权限不是 600 会被拒绝并告诉你 `chmod 600`。
  用密钥登录就不写 `password_file`；服务器只收密码而你没配，会很快失败并指向 `password_file`，不会卡在输入密码的提示上。
- 连接复用（OpenSSH 的 ControlMaster）：第一次登录之后，同一设备的后续命令不再重新握手，开销通常是几十毫秒的量级。
- **特权**：这份配置是只读采样且把 `linux` 平台的 CPU 调频置空，所以不需要 root。要写内核节点（见 [05](../05_kernel_switches/)）才需要，
  那时会按"root → 免密 sudo → 用 `password_file` 的密码给 `sudo -S`"的顺序试，都不行才报错，并在改任何东西之前停下。
- 其它 ssh 参数（端口、密钥、超时、暂存目录）：`expf explain ssh`。长实验可以把 `scratch_dir` 指到持久盘。
