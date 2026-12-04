# playlist-scanner

从德云社节目单图片里提取含 **高峰** 或 **栾云平** 的节目，汇总成一个 Excel。

识别用 PaddleOCR-VL 文档解析管线（`PaddleOCRVL`，pipeline `v1.6`）。它直接给出按阅读顺序排好的版面块，
所以脚本里没有切栏、行聚类这类几何运算——拿到文本行就能从上往下解析。

## 安装

```bash
cd /mnt/c/Users/WheelJS/Documents/awesome/playlist-scanner
bash setup_env.sh
```

建好 venv（默认 `~/venvs/playlist-scanner`），按「先装 paddleocr → 卸掉被拖入的 CPU 版 paddle → 再装 GPU 版」的顺序安装，
最后打印 `是否 GPU 版 : True` 和 `PaddleOCRVL 可用` 才算成功。

变体：`NO_GPU=1` 装 CPU 版，`PADDLE_CUDA=cu126` 换 CUDA 12.6 构建（RTX 30/40 系）。

**RTX 50 系（Blackwell）必须用 cu129**，这是默认值。用 cu126 会在推理时报
`CUDA error: no kernel image is available for execution on the device`——驱动、CUDA Version 都正常，
只是 cu126 的 wheel 里只编了 sm_60~sm_90，没有 sm_120 的内核。

如果手动装过依赖、遇到 `DependencyError: PaddleOCR-VL-1.6 requires additional dependencies`，
是 `paddlex` 的可选依赖没装，补一条（务必带版本号，别让它顺带升级 paddleocr）：

```bash
pip install "paddleocr==3.7.2" "paddlex[ocr]==3.7.2" openpyxl -i https://pypi.tuna.tsinghua.edu.cn/simple
python -c "import paddle; print(paddle.is_compiled_with_cuda())"   # 必须仍是 True
```

如果这一步报 `Could not find a version that satisfies the requirement scikit-learn ... (from versions: none)`，
是 pip 的默认源被指到了 paddle 私有源（那个源没有第三方包）。先 `pip config unset global.index-url`，
再用上面的 `-i` 指定 PyPI 镜像。

### 报 `no kernel image is available for execution on the device`

先确认显卡架构：

```bash
nvidia-smi --query-gpu=name,compute_cap --format=csv
```

`12.0` 就是 RTX 50 系（sm_120），必须换 cu129 的 wheel：

```bash
source ~/venvs/playlist-scanner/bin/activate
pip uninstall -y paddlepaddle paddlepaddle-gpu
pip install paddlepaddle-gpu==3.3.0 -i https://www.paddlepaddle.org.cn/packages/stable/cu129/
python -c "import paddle; paddle.utils.run_check()"   # 日志里应出现 GPU Compute Capability: 12.0
```

`Bucketed engine_config has no entry for resolved engine 'paddle_dynamic'` 是 paddlex 的普通提示，
可以忽略；真正致命的是紧跟其后的 `CUDA error`。

首次运行会下载版面分析模型和 0.9B 的 VLM 权重到 `~/.paddlex`，之后走缓存。
单张图在 GPU 上大约几秒，比纯 OCR 慢，换来的是版面顺序和长文本的准确率。

## 使用

```bash
source ~/venvs/playlist-scanner/bin/activate
python ocr_program.py --input "/mnt/c/Users/WheelJS/Desktop/节目单"
```

`--input` 是唯一参数，可以给多个文件或目录（目录递归扫描）。跑完生成
`output/节目单_yyyymmdd_HHMMSS.xlsx`，并打开所在目录选中该文件。

每张图打印一行统计：

```
共 1 张图片
  xxx.jpg: 66 行, 8 场, 命中 7 条
已生成 output/节目单_20261204_162200.xlsx（7 条）
```

`行` 是解析出的文本行数，`场` 是识别到的场次块数。这两个数字不对，就说明版面或日期行没读对。

## 输出

| 列 | 含义 | 示例 |
|---|---|---|
| 日期 | 场次头的日期，`yyyy-MM-dd` | `2026-11-14` |
| 逗哏 | 节目单里写的第 1 位演员 | `高峰` |
| 捧哏 | 第 2 位 | `栾云平` |
| 泥缝 | 第 3 位及以后，直接拼接 | 三人节目时为 `栾云平` |
| 节目 | 去掉书名号的节目名 | `白吃猴` |
| 备注 | 午场填 `午`，晚场留空 | `午` |
| 是否已有 | 留空 | |
| 剧场 | 场地名去掉「德云社剧场」后缀 | `三里屯` |
| 空白列 | 留空 | |
| 自动生成的名称 | 留空，由表格里的公式生成 | |

## 解析规则

1. **取行**：遍历 `parsing_res_list`，跳过页眉页脚页码等块。
   `block_content` 里若含 `<td>`，说明左右两栏被 VLM 放进同一张 HTML 表格——一条 `<tr>` 就是一条视觉行、左右各占一格，
   这时按**单元格下标**翻转成多条流再逐条解析。不做这一步，同一行的两条节目会被拼成一句（只认第一个书名号，右栏整条丢失），
   日期行里的两个日期、两个场次也会混在一起（日期取左栏、场次取右栏）。
   非表格块按换行拆行；整段被压成一行时再按行首 `1.` `2.` 补切。
2. **切场次块**：日期行（要求同时含「星期」或「午场/晚场」，据此排除页顶的日期范围）开启一个新块，块数不写死。
3. **场地**：从含「XX德云社剧场」的行里抠出前缀作剧场名，写在日期上方或下方都能接住；只用于填列，不参与定位。
4. **节目行**：行首序号可选，演员按 `、，,/` 拆分，节目名取 `《》【】[]` 里的内容。
5. **筛选**：演员做精确等值匹配，`高筱贝`、`高玉凯` 不会命中；`栾云平` 容忍 OCR 把「栾」认成奕、栗等字，
   认错时在输出里还原成 `栾云平`。

## 排错

| 现象 | 原因 |
|---|---|
| `没有解析出内容` | 图片路径不可读，或 VLM 没跑起来 |
| `no kernel image is available` | paddle wheel 没编你显卡的架构，RTX 50 系要装 cu129（见上） |
| `命中 0 条` 但场次数正常 | 演员名被识别错，或节目名没被括号包住 |
| 场次数偏少 | 日期行被识别成不带「星期」的写法 |
| 左右栏的节目串了 | VLM 给出的阅读顺序不对，可试着在构造参数里关掉 `merge_layout_blocks` |

`--input` 里给多张图时全部合并到一个表，按日期排序，午场排在晚场前。
