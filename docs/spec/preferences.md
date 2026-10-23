# 共享偏好 `~/.config/expf/preferences.json`

expf CLI、expf UI、log_view 读**同一份**偏好文件。目前只有编辑器命令；以后加偏好也走这套：一个 schema
（`src/exp_framework/utils/preferences.py` 的 `SCHEMA`，词汇与插件 `params` 相同）同时驱动取值校验、
`expf config` 的帮助与报错、UI 对话框的说明。

## 1. 偏好项

| 键 | 环境变量 | 含义 |
|---|---|---|
| `editor.command` | `EXPF_EDITOR` | 用编辑器**打开文件**的命令模板（见 §3）。不设置时回退 `$VISUAL` → `$EDITOR` → `code` |
| `editor.dir_command` | `EXPF_EDITOR_DIR` | 用编辑器**打开目录**的命令模板。不设置时取 `editor.command` 的程序名 + `{dir}`（`code --goto {file}:{line}` → `code {dir}`） |

## 2. 分层与来源

后者覆盖前者：

```
默认  <  用户文件（preferences.json）  <  环境变量  <  命令行 expf -c KEY=VALUE
```

`expf config list --show-origin` 逐项告诉你每个值来自哪一层，并说明**实际**用来打开文件/目录的命令是什么、从哪来
（包括回退到 `$VISUAL`/`$EDITOR`/内置默认的情形）。空的环境变量视为没设置。

`-c KEY=VALUE` 是全局选项（可重复），只对这一次命令生效，不写任何文件：

```bash
expf -c editor.command='subl {file}:{line}' config test-open
```

用户文件位置默认 `~/.config/expf/preferences.json`，环境变量 `EXPF_PREFERENCES` 可改（多套环境/测试）。
文件格式是平铺的点号键（和 VS Code 的 settings.json 一样）：

```json
{
  "editor.command": "code --goto {file}:{line}"
}
```

**文件有问题不会静默回退到默认值**：JSON 坏了、有未知键（会提示“是不是 xxx？”）、类型不对、命令模板不合法，
`expf config *`、UI 和 log_view 都会明说并指向该文件。

## 3. 编辑器命令模板

模板**不经 shell**：按 shell 的引号规则切成参数列表，然后每个参数里的占位符被原样替换。

| 占位符 | 值 |
|---|---|
| `{file}` | 要打开的文件（目录目标时就是那个目录） |
| `{line}` | 行号，没有就是 `1` |
| `{dir}` | 文件所在目录（目录目标时就是那个目录） |

- 路径里有空格、引号、`;`、`$(...)` 都只是普通字符，不会被执行。
- 模板里 `{file}` 和 `{dir}` 都没写时，路径追加成最后一个参数（`vim -p` → `vim -p /path/file`）。
- 程序名（第一个词）里不能有占位符；未知占位符、引号不配对、空模板，设置时就报错。
- 例子：`code --goto {file}:{line}`、`subl {file}:{line}`、`emacsclient -n +{line} {file}`。
- **终端编辑器**（`vim`、`nano`…）从图形界面或网页（没有终端）启动会卡住或立刻退出，所以 UI/log_view 里
  会拒绝并提示设置一个图形编辑器；`expf config test-open` 用的就是 UI/log_view 同样的非交互方式。

## 4. `expf config`

| 命令 | 作用 |
|---|---|
| `expf config list [--show-origin] [--json]` | 全部偏好 + 实际生效的编辑器命令及来源 |
| `expf config get KEY [--show-origin]` | 只打印值（脚本友好）；`--show-origin` 追加来源 |
| `expf config set KEY VALUE` | 校验后原子写入用户文件，打印 `旧值 → 新值`；若更高一层（环境变量/`-c`）仍会覆盖它，明说 |
| `expf config unset KEY` | 从用户文件删除该键（回到更低一层的值） |
| `expf config test-open [路径[:行号]] [--dir] [--dry-run]` | **测试打开**：真的用配置的命令打开一个文件（缺省用 `~/.cache/expf/open_test/expf_open_test.txt`——固定位置、每次覆盖重写，不会越攒越多；光标落在第 3 行）或目录，打印运行的命令、来源和结果（命令立刻失败会带回退出码和 stderr 末尾）；`--dry-run` 只显示命令不启动 |

退出码：成功 0；`test-open` 命令失败 1；用法/校验错误 2。

## 5. 各处怎么用

- **expf UI**：菜单 **设置 → 首选项…**（`Ctrl+,`，工具栏上也有“首选项…”）里编辑 `editor.command` / `editor.dir_command`——输入时实时显示“保存后实际使用什么、来自哪”
  和模板问题；有环境变量/`-c` 会覆盖你输入的值时给出警告；每个字段旁有“测试打开”按钮，用**对话框里当前输入**
  （未保存也行）真的打开一次，并显示运行的命令与结果。留空保存 = 从文件删除该键。模板目录、默认输出目录仍是
  界面私有设置（QSettings），不在共享文件里。
- **log_view**：读同一份文件，用同一个实现展开命令（见 log_view 的 SKILL）。
