# playlist-scanner

德云社节目单图片 OCR 扫描器：批量识别节目单，筛出含 **高峰** 或 **栾云平** 的节目，汇总成一个 Excel。

## 环境要求

- WSL / Linux（Windows 原生也能跑，见文末）
- Python 3.9+（本机验证用 3.12.3）
- NVIDIA 显卡 + 驱动（可选，没有则自动回退 CPU）

## 安装

```bash
cd /mnt/c/Users/WheelJS/Documents/awesome/playlist-scanner
bash setup_env.sh
```

脚本会建好 venv（默认 `~/venvs/playlist-scanner`，放在 Linux 侧避免跨盘 I/O 拖慢），
并按「先装 paddleocr → 卸掉被拖入的 CPU 版 paddle → 再装 GPU 版」的顺序安装，
最后打印 `是否 GPU 版 : True` 才算成功。

常用变体：

```bash
NO_GPU=1 bash setup_env.sh          # 只装 CPU 版
PADDLE_CUDA=cu118 bash setup_env.sh # 驱动只支持 CUDA 11.8 时
VENV_DIR=./.venv bash setup_env.sh  # 虚拟环境放进项目内
```

## 使用

```bash
source ~/venvs/playlist-scanner/bin/activate
python ocr_program.py --input "/mnt/c/Users/WheelJS/Desktop/节目单"
```

跑完会自动打开生成的 Excel，同时在资源管理器里打开所在目录并选中该文件。

### 参数

| 参数 | 说明 |
|---|---|
| `--input`, `-i` | 图片文件或目录，可给多个；目录会递归扫描。单次最多 20 张 |
| `--out-dir` | 输出目录，默认 `./output` |
| `--no-open` | 生成后不自动打开 |
| `--cpu` | 强制 CPU |
| `--draw` | 额外输出命中框标注图到 `output/draw/` |
| `--dump-raw` | 把 OCR 原始框坐标存到 `output/raw/*.json` |
| `--replay DIR` | 用 `output/raw` 里的 JSON 重跑解析，不再调 OCR（调规则时很快） |
| `--limit N` | 限制处理张数 |
| `--no-dedupe` | 关闭跨图去重 |
| `--debug` | 打印逐行解析细节 |
| `--selftest` | 内置自测，不依赖 GPU 和模型 |

## 输出

每次生成新文件：`output/节目单_yyyymmdd_HHMMSS.xlsx`（不覆盖旧文件）。

| 列 | 含义 | 示例 |
|---|---|---|
| 日期 | `yyyy-MM-dd`，取自场次头的日期 | `2026-11-14` |
| 逗哏 | 演员列表第 1 位 | `高峰` |
| 捧哏 | 第 2 位 | `栾云平` |
| 泥缝 | 第 3 位及以后，**直接拼接无分隔符** | `栾云平` |
| 节目 | 节目名（去掉书名号） | `白吃猴` |
| 备注 | 午场填 `午`，晚场留空 | `午` |
| 是否已有 | 留空，供人工填写 | |
| 剧场 | 场地名去掉「德云社剧场」后缀 | `三里屯` |
| 空白列 | 留空 | |
| 自动生成的名称 | 留空，由使用方的公式生成 | |

低置信度（<0.9）或出现同姓干扰项的行会**标黄**。
单张图处理失败不会中断整体，错误记在 Excel 的「异常」页。

## 解析规则

1. 先按 x 坐标一维聚类切左右分栏，避免两栏串场；
2. 以**日期行**为锚点切分场次块，块数与每块节目数都不写死；
3. 场地名只用于填「剧场」列，**不参与任何定位**；
4. 页面顶部的日期范围（`2026年11月9日-11月15日`）含两个日期，会被识别为标题而非场次头；
5. 场地名与日期可能同行、也可能分两行，两种版式都支持；
6. 筛选为 `高峰 OR 栾云平`，命中即收录；`高筱贝`、`高玉凯` 用精确匹配排除；
7. 演员名做了少量 OCR 容错（`栗/奕云平` → 栾云平，`高锋/高风` → 高峰）。

## 常见问题

**`是否 GPU 版 : False`**
大概率是 CPU 版 paddle 覆盖了 GPU 版。执行：

```bash
pip uninstall -y paddlepaddle
pip install paddlepaddle-gpu==3.3.0 -i https://www.paddlepaddle.org.cn/packages/stable/cu126/
```

**报 `libcuda.so.1: cannot open shared object file`**
WSL 里 `libcuda` 由 Windows 驱动注入，别用 apt 装 CUDA 工具链，加环境变量即可：

```bash
export LD_LIBRARY_PATH=/usr/lib/wsl/lib:$LD_LIBRARY_PATH
```

**装 `paddlepaddle-gpu==3.3.0` 报 No matching distribution**
该 CUDA 源里可能只同步到 3.2.2，换成 `PADDLE_VER=3.2.2 bash setup_env.sh`，功能无差异。

**跑完没有自动打开 Excel**
WSL 下用的是 `explorer.exe /select,<Windows 路径>`，它成功时也返回 1，脚本已忽略。
如果仍打不开，检查是否在纯 Linux（无 WSL 互通）环境。

**首条告警是「跳过日期范围行」**
正常现象，指页面顶部那行 `2026年11月9日-11月15日`。

## Windows 原生运行

`ocr_program.py` 与平台无关，Windows 下直接 `python ocr_program.py --input xxx` 即可，
自动打开用 `os.startfile`。注意把 venv 建在 C 盘可避免每次重装。

## 已知限制

- 若 OCR 把整行的演员姓名**粘连**成一个框且原文没有顿号，演员拆分无法还原（会在 `--debug` 里可见）；
- 节目单版式若发生根本性改版（如改为表格线框、竖排），需要调整 `collect_blocks` 的锚点策略；
- 只处理「日期 + 场次」成块出现的版式，散列式排布不支持。
