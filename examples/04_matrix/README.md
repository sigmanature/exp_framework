# 04 · 矩阵：以几个基础模板为起点，批量生成实验配置

**做什么**：madvise 微基准要测"3 种模式 × 3 种压缩算法 = 9 格"。手写 9 份 JSON 容易抄错，也看不出每份到底差在哪。
`expf matrix` 以基础模板为起点乘上若干个轴，**逐格校验、整批合格才写出 / 入队**。
**为什么用多个基础模板**：madvise 的"模式"一个名字要同时改好几个值（THP 16K 开关、zram bypass），用一个基础模板代表一种模式，
既不用学新的变体语法，每个基础本身也是完整、可校验、可 `expf diff` 的配置。

```bash
cd examples/04_matrix
# 1. 先预览（不写文件）
expf matrix --base mode_4k.json mode_16k_bypass.json mode_16k_no_bypass.json \
            --axis zram.comp_algorithm=lzo-rle,lz4,zstd \
            --serial SERIAL_PLACEHOLDER --exp-name "madvise_{base}_{comp_algorithm}"

# 2. 写出（目录不许在 /tmp 下——配置和数据要保留）；--batch 起的批次名记进 manifest，入队时记在队列项的 session 里
expf matrix --base mode_4k.json mode_16k_bypass.json mode_16k_no_bypass.json \
            --axis zram.comp_algorithm=lzo-rle,lz4,zstd \
            --serial SERIAL_PLACEHOLDER --exp-name "madvise_{base}_{comp_algorithm}" \
            --out ~/exp_runs/zram_sweep --batch zram_sweep

# 3. 确认无误后再加 --enqueue，整批入队（先全部校验通过才排）
```

## 你会看到（第 1 条）

```
9 格（基础 × comp_algorithm(3)），已逐格校验通过
    #  基础                      comp_algorithm
    1  mode_4k                 lzo-rle
    2  mode_4k                 lz4
    3  mode_4k                 zstd
    4  mode_16k_bypass         lzo-rle
    ...
    9  mode_16k_no_bypass      zstd
未写出（预览）：加 --out 目录 写文件，再加 --enqueue 入队
```

写出后目录里是 `configs/01_mode_4k_lzo-rle.json` … 和 `matrix_manifest.json`。manifest 记每一格的坐标、与基础的差异、框架 commit、
基础模板的哈希和完整参数，所以 **`expf matrix --from ~/exp_runs/zram_sweep/matrix_manifest.json --out 新目录` 能原样复现**。

## 几个要点

- **基础模板在最外层，其后各轴按给出的顺序，最后一个轴变化最快**。
- **整批原子**：任何一格不合格（比如轴取值 `zram.reset=sometimes`），一份都不写、一份都不入队，并告诉你是第几格、什么原因。
- **公共设置** `--set rounds=3` 对所有格子生效；**排除组合** `--skip comp_algorithm=zstd`（轴用路径的最后一段键名）；
  路径写法和 [03](../03_edit_and_diff/) 的 `expf edit` 完全一样（因为用的是同一个引擎）。
- 想让某一格和基线对着看差异：`expf diff configs/01_*.json configs/04_*.json`。
- 入队后：`expf list --all` 看进度；批次名记在队列项的 `session` 里。
