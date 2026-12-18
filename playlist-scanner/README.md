# playlist-scanner

从节目单图片里提取含 **高峰** 或 **栾云平** 的节目，汇总成一个 Excel。

识别用 PaddleOCR-VL 文档解析管线，走官方 Python 接口：

```python
pipeline = PaddleOCRVL()
for res in pipeline.predict(input=图片路径):
    res.json   # {"res": {...parsing_res_list...}}
```

解析直接吃 `res.json`，不落盘 json。

## 使用

```bash
python main.py --input 图片目录
python main.py --input a.jpg b.jpg
python main.py --input a.jpg --all        # 不过滤，全量导出（核对用）
python main.py --input a.jpg --dump       # 另存原始 json 到 output/json/，排查用
```

`--input` 可以给多个文件或目录（目录递归扫描图片后缀）。输出 `output/节目单_YYYYmmdd_HHMMSS.xlsx`，
生成后用 `explorer /select` 打开所在目录并选中该文件（不用 `os.startfile`：那是「用默认程序打开文件」，
既不会打开目录，机器上没装 Excel/WPS 时还会抛 WinError 1155）。

## 解析要处理的三种版面结构

节目单是左右两栏并排，模型给出的版面块有三种「不干净」的形态：

1. **日期行合并**：一个 text 块里塞两个日期（`2026年12月8日（星期二） 晚场 2026年12月12日（星期六） 午场`），
   按出现顺序定左右栏；必须带「星期」或「午/晚场」才算数，页顶的日期范围行靠这条排除。
2. **节目表压成单单元格**：13 条节目全在一个块里，按「左1 右1 左2 右2 …」交错。
   **按位置切分**还原——交错（奇偶位）和先左后右（前后对半）两种切法都算一遍，
   选「每栏序号最自洽」的那个；序号只当验证信号，不直接拿来分组
   （OCR 最容易认错序号，右栏第 1 条的「1」曾被认成「7」，按序号分组会把左栏第 7 条挤到右栏）。
   序号全缺失时两种切法等价，退回交错。
3. **日期行被识别成 table**：`<td>日期</td><td>晚场</td><td>日期</td><td>午场</td>`。
   4 列对半切成左右两栏；**同一行里的多个日期只收尾一次**，否则左栏场次会被提前收尾、节目全跑到右栏。

节目条目靠「节目名的括号」切分而不是行首序号——合并单元格里既没有换行、序号也可能被吞掉，
但每条节目一定以书名号收尾。所有空白先去掉（识别结果里「小 龙」「学 小 曲」都带空格）。

左右分栏线用场地标题（`XX剧场`）的 x 中心确定，找不到成对的场地标题时退回页宽中线。

## 安装

```bash
python -m venv .venv && source .venv/bin/activate     # Windows: .venv\Scripts\activate
pip install -r requirements.txt
python -c "import paddle; print(paddle.is_compiled_with_cuda())"   # 必须是 True
```

两步就够：先飞桨框架、再 paddleocr。`paddleocr` 和 `paddlex` 都已经不依赖 CPU 版 `paddlepaddle`，
不会再出现「装完 OCR，GPU 版被 CPU 版覆盖」。

**RTX 50 系（Blackwell）必须用 cu129**，`requirements.txt` 里已经锁好。用 cu126 会在推理时报
`CUDA error: no kernel image is available for execution on the device`——驱动、CUDA Version 都正常，
只是 cu126 的 wheel 里只编了 sm_60~sm_90，没有 sm_120 的内核。RTX 30/40 系可以把源换成 cu126 省体积。

如果报 `Could not find a version that satisfies the requirement scikit-learn ... (from versions: none)`，
是 pip 的默认源被指到了 paddle 私有源（那个源没有第三方包）。先 `pip config unset global.index-url` 再装。

### 报 `no kernel image is available for execution on the device`

先确认显卡架构：

```bash
nvidia-smi --query-gpu=name,compute_cap --format=csv
```

`12.0` 就是 RTX 50 系（sm_120），必须换 cu129 的 wheel：

```bash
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
source .venv/bin/activate                           # Windows: .venv\Scripts\activate
python main.py --input "/mnt/c/Users/WheelJS/Desktop/节目单"
python main.py --input a.jpg --all            # 全量导出，核对用
python main.py --input a.jpg --dump           # 另存原始识别结果
```

`--dump` 会在识别的同时用官方的 `res.save_to_json()` 把每页原始结果写到 `output/json/{图片名}_res.json`。
解析结果不对时把这个 json 发出来，不用再靠猜。

生成并打开 Excel、打开 `output` 目录之后程序不会直接结束，会在终端里问两句——先问源图，再问生成的 Excel：

```
⚠️  即将删除本次识别用的图片（移入回收站，可从回收站恢复）：
    E:\...\节目单\a.jpg
是否删除这 1 个文件？ [y/N]

⚠️  即将删除刚生成的 Excel（移入回收站，可从回收站恢复）：
    E:\...\playlist-scanner\output\节目单_20261213_164800.xlsx
是否删除这 1 个文件？ [Y/n]
```

| 问的是 | 默认 | 怎么取消 |
|---|---|---|
| 本次识别用的图片 | **不删** `[y/N]` | 输入 `n` 或直接回车 |
| 刚生成的 Excel | **删** `[Y/n]` | 输入 `n` |

删的都是**这次真正用到的文件**（图片去重，目录不动），文件进系统回收站，随时能恢复。
回收站不可用（找不到 `powershell` / 没有 `gio`、`trash-put`）时会再确认一次，这一步**永远默认否**，必须显式输入 `y` 才永久删除。
管道、Ctrl-C 等拿不到输入的情况一律当「不删」，不会因为默认是删就自动动手。

> Excel 已经用 `os.startfile` 打开了，如果它还被 Excel/WPS 占用着，回收站操作会失败，
> 这时会打印失败原因和「先关掉再试」的提示。

`--input` 可以给多个文件或目录（目录递归扫描图片后缀）。跑完生成
`output/节目单_yyyymmdd_HHMMSS.xlsx` 并打开。

每张图打印一行汇总，解析告警跟在下面：

```
共 1 张图片
  xxx.jpg: 24 块 -> 8 场, 48 条节目
    ⚠️  合并单元格按位置「交错」切分后序号仍有 1 处不自洽（13 条），序号可能被识别错，请核对左右栏
已生成 output/节目单_20261213_141000.xlsx（7 条）
```

`场` 应该等于节目单上的场数，每场应为 6 条（或该场实际节目数）。
场数偏少说明有个日期行没被当成锚点；某场条数偏少说明那一栏的节目被吞了——都看告警。

## 输出

| 列 | 含义 | 示例 |
|---|---|---|
| 日期 | 场次头的日期，`yyyy-MM-dd`；日期行没识别出来时留空 | `2026-11-14` |
| 逗哏 | 节目单里写的第 1 位演员 | `高峰` |
| 捧哏 | 第 2 位 | `栾云平` |
| 泥缝 | 第 3 位及以后，直接拼接 | 三人节目时为 `栾云平` |
| 节目 | 去掉书名号的节目名 | `白吃猴` |
| 备注 | 午场填 `午`，晚场留空 | `午` |
| 是否已有 | 留空 | |
| 剧场 | 场地名去掉「剧场」后缀 | `三里屯` |
| 空白列 | 留空 | |
| 自动生成的名称 | 留空，由表格里的公式生成 | |

## 解析规则

1. **读块**：遍历 `parsing_res_list`（保持阅读顺序），跳过空内容。
   图片类块（`image`/`header_image`/`footer_image`/`seal`/`chart`）只在**既没有日期行、也没有节目条目**时才跳——
   版式模型常把最上面一场的场地/日期并进这类块，按标签一刀切就是整场丢失。
   含「XX剧场」的块记完场地后**不跳过**，继续当正文解析：场地行经常和日期行并进同一个块，
   一 `continue` 就把整组日期吞掉，后面的节目全变成「前面没有日期行」被丢弃。
2. **切栏**：`block_content` 含 `<td>` 说明两栏被放进同一张 HTML 表格，按 `row_columns` 切；
   单单元格（两栏被压成一行）交给 `assign_columns` 按位置切分还原（见上文第 2 种结构）。
3. **日期**：必须带「星期」或「午/晚场」，据此排除页顶的日期范围行；一行两个日期按出现顺序定左右栏。
4. **场地**：从含「XX剧场」的块里抠前缀，用块的 x 中心归到左/右栏；整页只有一个场地时用出现最多的兜底。
5. **节目**：靠书名号切条目，行首序号可选，演员按 `、，,/` 拆分。
6. **筛选**：演员精确匹配，`高筱贝`、`高玉凯` 不会命中；`X云平` 容忍 OCR 把「栾」认成同形字并还原成 `栾云平`。

## 排错

| 现象 | 原因 |
|---|---|
| `没有解析出内容` | `predict` 没产出结果：图片路径不可读，或 VLM 没跑起来 |
| `no kernel image is available` | paddle wheel 没编你显卡的架构，RTX 50 系要装 cu129（见上） |
| `命中 0 条` 但场次数正常 | 演员名被识别错，或节目名没被括号包住 |
| 场次数偏少 | 日期行没带「星期」或「午/晚场」，或那一组的日期行压根没被识别出来 |
| 告警「有 N 条节目但前面没有日期行」 | 这一组的日期行没被识别出来。**数据不会丢**，节目照常导出、日期列留空；告警里带块序号和标签，配合 `--dump` 看原文 |
| 某场条数明显偏少 | 那一栏的节目被吞了，看告警 |
| 告警「按位置切分后序号仍有 N 处不自洽」 | 分栏是对的，但序号本身被 OCR 认错了（如右栏第 1 条的「1」认成「7」），不影响日期归属，核对节目顺序即可 |
| 左右栏的节目串了 | 合并单元格既不是交错也不是先左后右，可试着在构造参数里关掉 `merge_layout_blocks` |

`--input` 里给多张图时全部合并到一个表，按日期排序，午场排在晚场前。
