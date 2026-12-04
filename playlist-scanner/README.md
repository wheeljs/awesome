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

变体：`NO_GPU=1` 装 CPU 版，`PADDLE_CUDA=cu118` 换 CUDA 11.8 构建。

如果手动装过依赖、遇到 `DependencyError: PaddleOCR-VL-1.6 requires additional dependencies`，
是 `paddlex` 的可选依赖没装，补一条（务必带版本号，别让它顺带升级 paddleocr）：

```bash
pip install "paddleocr==3.7.2" "paddlex[ocr]==3.7.2" openpyxl -i https://pypi.tuna.tsinghua.edu.cn/simple
python -c "import paddle; print(paddle.is_compiled_with_cuda())"   # 必须仍是 True
```

如果这一步报 `Could not find a version that satisfies the requirement scikit-learn ... (from versions: none)`，
是 pip 的默认源被指到了 paddle 私有源（那个源没有第三方包）。先 `pip config unset global.index-url`，
再用上面的 `-i` 指定 PyPI 镜像。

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

1. **取行**：遍历 `parsing_res_list`，跳过页眉页脚页码等块，把 `block_content` 按换行拆成行；
   若 VLM 把整段压成一行，再按行首序号 `1.` `2.` 补切。
2. **切场次块**：日期行（要求同时含「星期」或「午场/晚场」，据此排除页顶的日期范围）开启一个新块，块数不写死。
3. **场地**：从含「XX德云社剧场」的行里抠出前缀作剧场名，写在日期上方或下方都能接住；只用于填列，不参与定位。
4. **节目行**：行首序号可选，演员按 `、，,/` 拆分，节目名取 `《》【】[]` 里的内容。
5. **筛选**：演员做精确等值匹配，`高筱贝`、`高玉凯` 不会命中。

## 排错

| 现象 | 原因 |
|---|---|
| `没有解析出内容` | 图片路径不可读，或 VLM 没跑起来 |
| `命中 0 条` 但场次数正常 | 演员名被识别错，或节目名没被括号包住 |
| 场次数偏少 | 日期行被识别成不带「星期」的写法 |
| 左右栏的节目串了 | VLM 给出的阅读顺序不对，可试着在构造参数里关掉 `merge_layout_blocks` |

`--input` 里给多张图时全部合并到一个表，按日期排序，午场排在晚场前。
