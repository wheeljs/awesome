#!/usr/bin/env bash
# playlist-scanner 环境安装脚本（WSL / Linux + NVIDIA GPU）
#
# 用法：
#   bash setup_env.sh                 # 默认装 GPU 版 paddle（CUDA 12.9 构建）
#   NO_GPU=1 bash setup_env.sh        # 只装 CPU 版
#   PADDLE_CUDA=cu126 bash setup_env.sh   # RTX 30/40 系可换体积更小的 cu126
#
# 为什么默认是 cu129 而不是 cu126：
#   cu126 的 wheel 里只有 sm_60~sm_90 的内核，RTX 50 系（Blackwell，sm_120）
#   一执行 kernel 就报 "no kernel image is available for execution on the device"。
#   这个错误跟驱动版本、CUDA Version 都无关，纯粹是 wheel 里没编你的架构。
#
# 为什么不用 `pip install -r requirements.txt`：
#   paddleocr 依赖 paddlex，paddlex 声明的依赖名是 CPU 版 paddlepaddle，
#   pip 只认包名，会把 CPU 版也装进来、覆盖 GPU 版的同名文件，
#   结果就是「装了 GPU 版却在跑 CPU」。本脚本用「先装 OCR、再卸 CPU 版、
#   最后重装 GPU 版」的顺序规避，并在结尾做一次真实校验。
set -euo pipefail

VENV_DIR="${VENV_DIR:-$HOME/venvs/playlist-scanner}"
PADDLE_CUDA="${PADDLE_CUDA:-cu129}"
PADDLE_VER="${PADDLE_VER:-3.3.0}"
OCR_VER="${OCR_VER:-3.7.2}"
PY="${PY:-python3}"
HERE="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"

echo "==> 检查 Python"
"$PY" --version
"$PY" -c 'import sys; assert sys.version_info[:2] >= (3, 9), "需要 Python 3.9 及以上"'

echo "==> 检查 pip 默认源"
PIP_INDEX="$(pip config get global.index-url 2>/dev/null || true)"
case "$PIP_INDEX" in
  *paddlepaddle.org.cn*)
    cat <<'MSG'
❌ pip 的默认源指向了 paddle 私有源，那个源里没有 scikit-learn 等第三方包，
   安装 paddlex[ocr] 会报 "from versions: none"。先执行：

     pip config unset global.index-url
     bash setup_env.sh
MSG
    exit 1
    ;;
esac

echo "==> 检查显卡驱动"
if command -v nvidia-smi >/dev/null 2>&1; then
  nvidia-smi --query-gpu=name,driver_version --format=csv,noheader || true
else
  echo "⚠️  未找到 nvidia-smi。若确认没有 GPU，请改用：NO_GPU=1 bash setup_env.sh"
fi

echo "==> 创建虚拟环境：$VENV_DIR"
if ! "$PY" -m venv --help >/dev/null 2>&1; then
  cat <<'MSG'
❌ 当前 Python 缺少 venv 模块（Ubuntu 24.04 默认不装）。
   先执行下面两行，再重新运行本脚本：

     sudo apt update && sudo apt install -y python3-venv python3-full
     bash setup_env.sh
MSG
  exit 1
fi
mkdir -p "$(dirname "$VENV_DIR")"
"$PY" -m venv "$VENV_DIR"
# shellcheck disable=SC1091
source "$VENV_DIR/bin/activate"

echo "==> 当前 python：$(which python)"

python -m pip install -U pip setuptools wheel

echo "==> 安装 OCR 与 Excel 依赖（这一步会顺带拖入 CPU 版 paddle）"
# paddlex[ocr] 是 PaddleOCR-VL 必需的附加依赖（scikit-learn 等），漏装会抛 DependencyError
pip install "paddleocr==${OCR_VER}" "paddlex[ocr]==${OCR_VER}" "openpyxl>=3.1.0"

echo "==> 移除可能被拖入的 CPU 版 paddlepaddle"
pip uninstall -y paddlepaddle >/dev/null 2>&1 || true

if [ "${NO_GPU:-0}" = "1" ]; then
  echo "==> 安装 CPU 版 paddle"
  pip install "paddlepaddle==${PADDLE_VER}" \
    -i https://www.paddlepaddle.org.cn/packages/stable/cpu/
else
  echo "==> 安装 GPU 版 paddle（${PADDLE_CUDA}）"
  pip install "paddlepaddle-gpu==${PADDLE_VER}" \
    -i "https://www.paddlepaddle.org.cn/packages/stable/${PADDLE_CUDA}/"
fi

echo "==> 校验"
PADDLE_CUDA="$PADDLE_CUDA" python - <<'PY'
import os
import paddle

print("paddle 版本 :", paddle.__version__)
print("是否 GPU 版 :", paddle.is_compiled_with_cuda())
if not paddle.is_compiled_with_cuda():
    print("⚠️  当前是 CPU 版。若期望 GPU，请检查 PADDLE_CUDA 与驱动是否匹配。")
    raise SystemExit(0)

print("可用显卡数 :", paddle.device.cuda.device_count())
try:
    print("显卡型号   :", paddle.device.cuda.get_device_name(0))
    major, minor = paddle.device.cuda.get_device_capability(0)
    print(f"计算能力   : sm_{major}{minor}")
    # sm_100 / sm_120 是 Blackwell（RTX 50 / B200），cu126 的 wheel 不含这些内核
    if major >= 10 and os.environ.get("PADDLE_CUDA") not in ("cu129", "cu130"):
        print(f"⚠️  这张卡是 sm_{major}{minor}，但装的是 {os.environ.get('PADDLE_CUDA')} 构建，")
        print("   运行时会报 no kernel image is available。重装：PADDLE_CUDA=cu129 bash setup_env.sh")
except Exception as e:
    print("显卡信息读取失败:", e)
PY

cat <<EOF

✅ 安装完成。

使用（每次新开终端都要先激活）：
  source $VENV_DIR/bin/activate
  cd $HERE
  python ocr_program.py --input "<图片目录或文件>"
EOF

echo "==> 依赖复核"
python -c "import paddleocr, openpyxl; print('paddleocr', paddleocr.__version__, '| openpyxl', openpyxl.__version__)" || true
python -c "from paddleocr import PaddleOCRVL; print('PaddleOCRVL 可用')" || true
