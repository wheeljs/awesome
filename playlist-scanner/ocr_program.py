#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""playlist-scanner — 德云社节目单图片 OCR 扫描器

用途:
    批量识别节目单图片，筛出含「高峰」或「栾云平」的节目，汇总成一个 Excel。

用法:
    python ocr_program.py --input ~/图片/ --out-dir ./output
    python ocr_program.py --input a.jpg b.jpg --no-open
    python ocr_program.py --selftest          # 不依赖 paddle，验证解析链路
    python ocr_program.py --replay ./output/raw   # 用上次的 OCR 原始结果重跑解析

设计要点:
    1. 版面按「日期行」锚点切块，不写死场次数与节目数；
    2. 先按 x 坐标聚类切左右分栏，避免左右两栏串场；
    3. 场地名只用于取「剧场」字段，绝不参与定位；
    4. 识别与解析分离，解析层可脱离 paddle 单独测试。
"""

from __future__ import annotations

import argparse
import json
import os
import platform
import re
import subprocess
import sys
import unicodedata
from dataclasses import dataclass, field
from datetime import datetime
from pathlib import Path
from typing import Iterable, Sequence

# --------------------------------------------------------------------------- #
# 常量
# --------------------------------------------------------------------------- #

TARGET_ACTORS = ("高峰", "栾云平")

# 名单以外的同姓干扰项（精确匹配本身已能排除，此处仅用于日志提示）
DISTRACTORS = ("高筱贝", "高玉凯")

IMAGE_SUFFIXES = {".jpg", ".jpeg", ".png", ".bmp", ".webp", ".tif", ".tiff"}

DATE_RE = re.compile(r"(20\d{2})\s*年\s*(\d{1,2})\s*月\s*(\d{1,2})\s*日")
WEEK_RE = re.compile(r"[（(]\s*星期\s*[一二三四五六日天]\s*[)）]")
SESSION_RE = re.compile(r"(下午场|午场|晚上场|晚场)")
PROGRAM_RE = re.compile(r"[《【\[〔「〈]([^》】\]〕」〉]{1,40})[》】\]〕」〉]")
SEQ_RE = re.compile(r"^[0-9]{1,2}(?![0-9])\s*[.、,，)）:：]?\s*")
SPACE_RE = re.compile(r"\s+")

# 场地名去掉这些后缀，得到「剧场」列
VENUE_TAIL_RE = re.compile(r"(德云社剧场|德云社|剧场|剧院|大戏院|会馆|书场)$")
VENUE_HINT_RE = re.compile(r"(剧场|剧院|德云社|会馆|书场|戏院)")

HEADERS = ["日期", "逗哏", "捧哏", "泥缝", "节目", "备注", "是否已有", "剧场", "", "自动生成的名称"]
COL_WIDTHS = [12, 10, 10, 10, 18, 6, 10, 10, 10, 30]


# --------------------------------------------------------------------------- #
# 数据结构
# --------------------------------------------------------------------------- #


@dataclass
class Box:
    """一个 OCR 文本框。"""

    text: str
    score: float
    x1: float
    y1: float
    x2: float
    y2: float

    @property
    def cx(self) -> float:
        return (self.x1 + self.x2) / 2

    @property
    def cy(self) -> float:
        return (self.y1 + self.y2) / 2

    @property
    def h(self) -> float:
        return self.y2 - self.y1


@dataclass
class Block:
    """一场演出（一个场次块）。"""

    date: str = ""          # yyyy-MM-dd
    session: str = ""       # 午场 / 晚场 / ""
    venue: str = ""         # 已去掉「德云社剧场」后缀
    rows: list[list[Box]] = field(default_factory=list)


@dataclass
class Hit:
    """一条命中记录，对应 Excel 的一行。"""

    date: str
    dougen: str
    penggen: str
    nifeng: str
    program: str
    session: str            # 午 / ""（晚场留空）
    venue: str
    seq: str                # 原图序号，仅用于排序
    score: float
    source: str
    warn: str = ""

    def sort_key(self) -> tuple:
        session_rank = 0 if self.session == "午" else 1
        try:
            seq = int(self.seq)
        except (TypeError, ValueError):
            seq = 99
        return (self.date, session_rank, seq, self.program)

    def dedupe_key(self) -> tuple:
        return (self.date, self.session, self.seq, self.program, self.dougen, self.penggen, self.nifeng)


# --------------------------------------------------------------------------- #
# 文本归一化
# --------------------------------------------------------------------------- #


def norm(text: str) -> str:
    """全角转半角 + 去掉所有空白（原文里「高 峰」中间带空格）。"""
    if not text:
        return ""
    return SPACE_RE.sub("", unicodedata.normalize("NFKC", text))


def canon_actor(name: str) -> str:
    """演员名归一化，容忍少量 OCR 近似错字，用于匹配目标演员。"""
    n = norm(name).replace("·", "").replace("・", "")
    # 栾云平：首字易被识别成 栗/奕/楽
    if len(n) == 3 and n.endswith("云平"):
        return "栾云平" if n[0] in "栾栗奕楽樂栾" else n
    # 高峰：末字易被识别成 锋/风
    if len(n) == 2 and n[0] == "高" and n[1] in "峰锋风豐":
        return "高峰"
    return n


def clean_venue(text: str) -> str:
    """「三里屯德云社剧场」->「三里屯」"""
    t = norm(text).strip("、，,。.:：-—")
    if not t:
        return ""
    stripped = VENUE_TAIL_RE.sub("", t)
    return stripped or t


def detect_session(text: str) -> str:
    t = norm(text)
    if "午场" in t or "下午场" in t:
        return "午"
    if "晚场" in t or "晚上场" in t:
        return "晚"
    return ""


def to_iso_date(text: str) -> str:
    m = DATE_RE.search(norm(text))
    if not m:
        return ""
    y, mo, d = (int(g) for g in m.groups())
    try:
        return f"{y:04d}-{mo:02d}-{d:02d}"
    except ValueError:
        return ""


# --------------------------------------------------------------------------- #
# 版面解析
# --------------------------------------------------------------------------- #


def _find_gutter(boxes: Sequence[Box], img_w: float, img_h: float) -> float | None:
    """找两栏之间的空白竖槽，返回槽的中心 x。

    只统计「窄框」且排除页眉（顶部 12%），否则居中的大标题会把槽填满。
    """
    cands = [b for b in boxes
             if (b.x2 - b.x1) <= img_w * 0.45
             and (img_h <= 0 or b.y2 >= img_h * 0.12)]
    if len(cands) < 4:
        cands = [b for b in boxes if (b.x2 - b.x1) <= img_w * 0.45]
    if len(cands) < 4:
        return None

    ivs = sorted((b.x1, b.x2) for b in cands)
    best_gap, best_mid = 0.0, None
    cur_right = ivs[0][1]
    for x1, x2 in ivs[1:]:
        gap = x1 - cur_right
        mid = (x1 + cur_right) / 2
        if gap > best_gap and img_w * 0.28 < mid < img_w * 0.72:
            best_gap, best_mid = gap, mid
        cur_right = max(cur_right, x2)

    if best_mid is None or best_gap < img_w * 0.025:
        return None
    return best_mid


def split_columns(boxes: Sequence[Box], img_w: float, img_h: float = 0.0,
                  warns: list[str] | None = None) -> list[list[Box]]:
    """切左右栏。

    只用「栏间空白槽」定位分割线，再按**框中心**归属——
    这样即使一行被 OCR 拆成「序号+演员」和「节目名」两个框，
    节目名也不会因为 x1 偏右而被误分到另一栏。

    找不到空白槽时**不强行分割**，按单栏处理：宁可少切，也不要把单栏误切成两栏。
    """
    if len(boxes) < 6 or img_w <= 0:
        return [list(boxes)]

    split = _find_gutter(boxes, img_w, img_h)
    if split is None:
        if warns is not None:
            warns.append("未检测到栏间空白槽，按单栏处理（若确实只有一栏可忽略）")
        return [list(boxes)]

    left = [b for b in boxes if b.cx < split]
    right = [b for b in boxes if b.cx >= split]
    if not left or not right:
        return [list(boxes)]
    return [left, right]


def group_rows(boxes: Sequence[Box]) -> list[list[Box]]:
    """按 y 中心做行聚类。"""
    if not boxes:
        return []
    heights = sorted(b.h for b in boxes)
    med_h = heights[len(heights) // 2] or 12.0
    tol = max(8.0, med_h * 0.55)

    rows: list[list[Box]] = []
    golden: list[float] = []
    for b in sorted(boxes, key=lambda x: (x.cy, x.x1)):
        if rows and abs(b.cy - golden[-1]) <= tol:
            rows[-1].append(b)
            golden[-1] = sum(x.cy for x in rows[-1]) / len(rows[-1])
        else:
            rows.append([b])
            golden.append(b.cy)

    for r in rows:
        r.sort(key=lambda x: x.x1)
    return rows


def row_text(row: Sequence[Box]) -> str:
    return norm("".join(b.text for b in row))


def is_venue_candidate(text: str) -> bool:
    t = norm(text)
    if not t or len(t) > 14:
        return False
    if DATE_RE.search(t) or "《" in t or "【" in t or re.search(r"\d", t):
        return False
    return bool(VENUE_HINT_RE.search(t))


def extract_venue(text: str) -> str:
    """从场次头里抠出场地名。"""
    t = norm(text)
    t = DATE_RE.sub("", t)
    t = WEEK_RE.sub("", t)
    t = SESSION_RE.sub("", t)
    return clean_venue(t)


def collect_blocks(rows: Sequence[Sequence[Box]], warns: list[str], source: str) -> list[Block]:
    """把一栏内的行切成若干场次块。"""
    blocks: list[Block] = []
    cur: Block | None = None

    for idx, row in enumerate(rows):
        text = row_text(row)

        # 页面顶部的日期范围（2026年11月9日-11月15日）会命中两个日期，必须排除
        if len(DATE_RE.findall(text)) >= 2:
            warns.append(f"[{source}] 跳过日期范围行: {text}")
            continue

        if DATE_RE.search(text):
            venue = extract_venue(text)
            session = detect_session(text)
            if not venue and idx > 0:
                prev = row_text(rows[idx - 1])
                if is_venue_candidate(prev):
                    venue = clean_venue(prev)
            if not venue and not session:
                warns.append(f"[{source}] 疑似非场次头，已跳过: {text}")
                continue
            cur = Block(date=to_iso_date(text), session=session, venue=venue)
            blocks.append(cur)
            continue

        if cur is None:
            continue        # 页眉、栏标题等，直接忽略
        cur.rows.append(list(row))

    return blocks


def parse_program_line(text: str) -> tuple[list[str], str] | None:
    """解析「6. 高峰、栾云平 《白吃猴》」-> ([高峰, 栾云平], 白吃猴)"""
    t = norm(text)
    if not t:
        return None
    t = SEQ_RE.sub("", t)

    m = PROGRAM_RE.search(t)
    if m:
        program = m.group(1).strip("、，,。.·")
        actors_part = t[: m.start()]
    else:
        parts = [p for p in re.split(r"[、，,]", t) if p]
        if len(parts) < 2:
            return None
        program = parts[-1]
        actors_part = "、".join(parts[:-1])

    actors = []
    for a in re.split(r"[、，,／/]", actors_part):
        a = a.strip("、，,。.:：·")
        if not a or len(a) > 8 or a in ("午场", "晚场"):
            continue
        actors.append(a)

    if not actors or not program:
        return None
    return actors, program


def diagnose(st: dict, n_boxes: int) -> list[str]:
    """0 命中时从结构层面给出判断，避免只看到「没有结果」无从下手。"""
    if n_boxes == 0:
        return ["❌ 没有识别出任何文本框，OCR 可能没真正执行"]
    if st.get("rows", 0) <= 3:
        return [f"⚠️  只切出 {st['rows']} 行，可能整页被识别成一个框（检测阶段异常），"
                "建议降低图片尺寸或换 PP-OCRv5_server_det"]
    if st.get("blocks", 0) == 0:
        return ["⚠️  没找到场次块：日期行没有被识别为锚点。",
                "   用 --dump-raw 看 output/raw/*.json 里的原始文本，确认日期行的实际写法"]
    if st.get("parsed_rows", 0) == 0:
        return ["⚠️  场次块已切出，但没有一行能解析成节目（演员/节目名结构不符）。",
                "   加 --debug 可看到每一行被忽略的原因"]
    if st.get("matched_rows", 0) == 0:
        return ["⚠️  节目行解析成功，但没有匹配到目标演员：多半是姓名被识别错了。",
                "   加 --debug 查看解析出的演员名，必要时扩充 canon_actor 的容错表"]
    return []


def scan_page(boxes: Sequence[Box], img_w: float, source: str = "<mem>",
              debug: bool = False, img_h: float = 0.0,
              single_column: bool = False,
              stats: dict | None = None) -> tuple[list[Hit], list[str]]:
    """一张图 -> 命中列表 + 告警列表。"""
    hits: list[Hit] = []
    warns: list[str] = []
    st = stats if stats is not None else {}
    st.update({"columns": 0, "rows": 0, "blocks": 0, "program_rows": 0,
               "parsed_rows": 0, "matched_rows": 0})

    columns = [list(boxes)] if single_column else split_columns(boxes, img_w, img_h, warns)
    st["columns"] = len(columns)
    for col in columns:
        rows = group_rows(col)
        st["rows"] += len(rows)
        for block in collect_blocks(rows, warns, source):
            if not block.date:
                warns.append(f"[{source}] 场次块缺少有效日期，已跳过（场地={block.venue}）")
                continue
            st["blocks"] += 1

            pending: list[Box] = []
            pending_text = ""

            for row in block.rows:
                text = row_text(row)
                if not text:
                    continue
                st["program_rows"] += 1

                # 折行续接：把上一段待续文本和当前行拼起来再解析
                parsed = parse_program_line(pending_text + text)

                if parsed is not None:
                    if pending:
                        row = pending + list(row)      # 序号取首段
                    pending, pending_text = [], ""
                elif SEQ_RE.match(text) or "《" in text or "【" in text:
                    # 看起来是新节目行的开头，先挂起，等下一行拼
                    if pending_text and debug:
                        print(f"  [debug] 续接失败，已丢弃: {pending_text}")
                    pending, pending_text = list(row), text
                    continue
                else:
                    if debug:
                        print(f"  [debug] 非节目行，已忽略: {text}")
                    pending, pending_text = [], ""
                    continue

                actors, program = parsed
                st["parsed_rows"] += 1
                seq = ""
                head = norm("".join(b.text for b in row))
                sm = re.match(r"^([0-9]{1,2})", head)
                if sm:
                    seq = sm.group(1)

                score = min((b.score for b in row), default=0.0)
                matched = [canon_actor(a) for a in actors]
                if not any(m in TARGET_ACTORS for m in matched):
                    continue
                st["matched_rows"] += 1

                warn = ""
                if score < 0.9:
                    warn = f"低置信度 {score:.2f}"
                if any(m in DISTRACTORS for m in matched):
                    warn = (warn + " " if warn else "") + "同姓干扰项"

                hits.append(
                    Hit(
                        date=block.date,
                        dougen=actors[0] if len(actors) > 0 else "",
                        penggen=actors[1] if len(actors) > 1 else "",
                        nifeng="".join(actors[2:]),      # 第 3 位及以后直接拼接，无分隔符
                        program=program,
                        session=block.session if block.session == "午" else "",
                        venue=block.venue,
                        seq=seq,
                        score=score,
                        source=source,
                        warn=warn,
                    )
                )
                pending = []
                pending_text = ""

    return hits, warns


# --------------------------------------------------------------------------- #
# OCR 引擎（兼容 paddleocr 2.x / 3.x）
# --------------------------------------------------------------------------- #


class OcrEngine:
    def __init__(self, use_gpu: bool = True):
        self.use_gpu = use_gpu
        self.major = 3
        self.ocr = None
        self._build()

    def _paddle_has_cuda(self) -> bool:
        try:
            import paddle

            return bool(paddle.is_compiled_with_cuda())
        except Exception:
            return False

    def _build(self) -> None:
        import paddleocr

        ver = str(getattr(paddleocr, "__version__", "3.0.0"))
        self.major = int(ver.split(".")[0]) if ver[:1].isdigit() else 3
        has_cuda = self._paddle_has_cuda()
        if self.use_gpu and not has_cuda:
            print("⚠️  当前 paddle 是 CPU 版本，已自动回退到 CPU。装 GPU 版请执行：")
            print("   python -m pip uninstall -y paddlepaddle")
            print("   python -m pip install paddlepaddle-gpu==3.3.0 "
                  "-i https://www.paddlepaddle.org.cn/packages/stable/cu126/")
            self.use_gpu = False

        device = "gpu" if self.use_gpu and has_cuda else "cpu"

        if self.major >= 3:
            attempts = [
                dict(
                    device=device,
                    use_doc_orientation_classify=False,
                    use_doc_unwarping=False,
                    use_textline_orientation=True,
                    text_detection_model_name="PP-OCRv5_server_det",
                    text_recognition_model_name="PP-OCRv5_server_rec",
                    # 关键：默认会把长边压到 736，本类节目单 1200x2764 压完文字只剩 6~8px，
                    # 整行会黏连成一片。这里放宽到 2560，基本保持原分辨率。
                    text_det_limit_type="max",
                    text_det_limit_side_len=2560,
                ),
                dict(
                    device=device,
                    use_doc_orientation_classify=False,
                    use_doc_unwarping=False,
                    use_textline_orientation=True,
                    text_detection_model_name="PP-OCRv5_server_det",
                    text_recognition_model_name="PP-OCRv5_server_rec",
                ),
                dict(device=device, use_doc_orientation_classify=False,
                     use_doc_unwarping=False, use_textline_orientation=True),
                dict(device=device),
                dict(),
            ]
        else:
            attempts = [
                dict(use_angle_cls=True, lang="ch", use_gpu=self.use_gpu, show_log=False),
                dict(use_angle_cls=True, lang="ch", use_gpu=self.use_gpu),
            ]

        last_err: Exception | None = None
        for kw in attempts:
            try:
                self.ocr = paddleocr.PaddleOCR(**kw)
                print(f"✅ PaddleOCR {ver} 初始化完成（device={device}）")
                return
            except (TypeError, ValueError) as e:      # 参数不被该版本支持
                last_err = e
                continue
        raise RuntimeError(f"PaddleOCR 初始化失败: {last_err}")

    def read(self, image_path: Path) -> tuple[list[Box], tuple[float, float]]:
        import cv2
        import numpy as np

        # 用 imdecode 绕开中文路径在 Windows 上的读取问题
        buf = np.fromfile(str(image_path), dtype=np.uint8)
        img = cv2.imdecode(buf, cv2.IMREAD_COLOR)
        if img is None:
            raise RuntimeError(f"图片无法解码: {image_path}")
        h, w = img.shape[:2]

        if self.major >= 3:
            raw = self.ocr.predict(img)
            boxes: list[Box] = []
            for res in raw:
                data = {}
                if hasattr(res, "json"):
                    data = res.json.get("res", res.json) if isinstance(res.json, dict) else {}
                elif isinstance(res, dict):
                    data = res.get("res", res)
                texts = data.get("rec_texts") or []
                scores = data.get("rec_scores") or []
                rects = data.get("rec_boxes")
                polys = data.get("rec_polys") or data.get("dt_polys")
                for i, text in enumerate(texts):
                    score = float(scores[i]) if i < len(scores) else 0.0
                    if rects is not None and len(rects) > i:
                        r = rects[i]
                        x1, y1, x2, y2 = float(r[0]), float(r[1]), float(r[2]), float(r[3])
                    elif polys is not None and len(polys) > i:
                        pts = polys[i]
                        xs = [float(p[0]) for p in pts]
                        ys = [float(p[1]) for p in pts]
                        x1, y1, x2, y2 = min(xs), min(ys), max(xs), max(ys)
                    else:
                        continue
                    boxes.append(Box(str(text), score, x1, y1, x2, y2))
            return boxes, (float(w), float(h))

        raw = self.ocr.ocr(img, cls=True)
        boxes = []
        for page in raw or []:
            for item in page or []:
                pts, (text, score) = item[0], item[1]
                xs = [float(p[0]) for p in pts]
                ys = [float(p[1]) for p in pts]
                boxes.append(Box(str(text), float(score), min(xs), min(ys), max(xs), max(ys)))
        return boxes, (float(w), float(h))


# --------------------------------------------------------------------------- #
# 输出
# --------------------------------------------------------------------------- #


def write_excel(hits: Sequence[Hit], errors: Sequence[str], out_path: Path) -> None:
    from openpyxl import Workbook
    from openpyxl.styles import Alignment, Border, Font, PatternFill, Side
    from openpyxl.utils import get_column_letter

    wb = Workbook()
    ws = wb.active
    ws.title = "节目单"

    head_font = Font(bold=True)
    head_fill = PatternFill("solid", fgColor="EFEFEF")
    warn_fill = PatternFill("solid", fgColor="FFF2CC")
    thin = Side(style="thin", color="BFBFBF")
    border = Border(left=thin, right=thin, top=thin, bottom=thin)

    for c, name in enumerate(HEADERS, start=1):
        cell = ws.cell(row=1, column=c)
        if name:                     # 第 9 列是空白列，表头不写
            cell.value = name
        cell.font = head_font
        cell.fill = head_fill
        cell.alignment = Alignment(horizontal="center", vertical="center")
        cell.border = border
        ws.column_dimensions[get_column_letter(c)].width = COL_WIDTHS[c - 1]

    ws.freeze_panes = "A2"

    for r, hit in enumerate(hits, start=2):
        values = [hit.date, hit.dougen, hit.penggen, hit.nifeng, hit.program,
                  hit.session, "", hit.venue, "", ""]
        for c, v in enumerate(values, start=1):
            cell = ws.cell(row=r, column=c, value=v if v != "" else None)
            cell.border = border
            cell.alignment = Alignment(horizontal="left", vertical="center")
            if hit.warn:
                cell.fill = warn_fill

    if errors:
        ws2 = wb.create_sheet("异常")
        ws2.cell(row=1, column=1, value="图片").font = head_font
        ws2.cell(row=1, column=2, value="说明").font = head_font
        ws2.column_dimensions["A"].width = 40
        ws2.column_dimensions["B"].width = 100
        for i, msg in enumerate(errors, start=2):
            ws2.cell(row=i, column=1, value=msg.split("]")[0].strip("[") if "]" in msg else "")
            ws2.cell(row=i, column=2, value=msg)

    wb.save(str(out_path))


def is_wsl() -> bool:
    if os.environ.get("WSL_DISTRO_NAME"):
        return True
    return "microsoft" in platform.uname().release.lower()


def open_result(path: Path, enabled: bool) -> None:
    """打开 Excel，并打开所在目录、选中该文件。"""
    if not enabled:
        return
    path = path.resolve()
    try:
        if is_wsl():
            win = subprocess.run(["wslpath", "-w", str(path)],
                                 capture_output=True, text=True, check=False)
            target = win.stdout.strip() or str(path)
            # explorer.exe 成功时也返回 1，不能当失败处理
            subprocess.run(["explorer.exe", f"/select,{target}"], check=False)
            subprocess.run(["explorer.exe", target], check=False)
        elif os.name == "nt":
            os.startfile(str(path))                      # type: ignore[attr-defined]
            subprocess.run(["explorer", f"/select,{path}"], check=False)
        else:
            subprocess.run(["xdg-open", str(path.parent)], check=False)
            subprocess.run(["xdg-open", str(path)], check=False)
    except Exception as e:                                # 打不开不影响结果
        print(f"⚠️  自动打开失败: {e}（文件已生成: {path}）")


# --------------------------------------------------------------------------- #
# 主流程
# --------------------------------------------------------------------------- #


def gather_images(inputs: Iterable[str]) -> list[Path]:
    files: list[Path] = []
    for item in inputs:
        p = Path(item).expanduser()
        if p.is_dir():
            files.extend(sorted(f for f in p.rglob("*") if f.suffix.lower() in IMAGE_SUFFIXES))
        elif p.is_file():
            files.append(p)
        else:
            print(f"⚠️  路径不存在，已跳过: {p}")
    # 去重并保持顺序
    seen, uniq = set(), []
    for f in files:
        rp = f.resolve()
        if rp in seen:
            continue
        seen.add(rp)
        uniq.append(f)
    return uniq


def run(args: argparse.Namespace) -> int:
    out_dir = Path(args.out_dir).expanduser().resolve()
    out_dir.mkdir(parents=True, exist_ok=True)
    raw_dir = out_dir / "raw"
    draw_dir = out_dir / "draw"

    all_hits: list[Hit] = []
    errors: list[str] = []
    engine: OcrEngine | None = None

    if args.replay:
        sources = sorted(Path(args.replay).glob("*.json"))
        print(f"📂 回放模式：{len(sources)} 个 OCR 原始结果")
        for js in sources[: args.limit or None]:
            data = json.loads(js.read_text(encoding="utf-8"))
            boxes = [Box(**b) for b in data["boxes"]]
            hits, warns = scan_page(boxes, data["width"], js.stem,
                                    debug=args.debug, img_h=data.get("height", 0.0),
                                    single_column=args.single_column)
            all_hits.extend(hits)
            errors.extend(warns)
            print(f"  - {js.stem}: {len(hits)} 条")
    else:
        images = gather_images(args.input or [])
        if not images:
            print("❌ 没有找到图片，请用 --input 指定文件或目录")
            return 2
        if len(images) > 20:
            print(f"⚠️  共 {len(images)} 张，超过 20 张，仅处理前 20 张（--limit 可调整）")
            images = images[:20]
        if args.limit:
            images = images[: args.limit]
        print(f"🖼  待处理 {len(images)} 张图片")

        try:
            engine = OcrEngine(use_gpu=not args.cpu)
        except ModuleNotFoundError as e:
            print(f"❌ 缺少依赖模块：{e.name}")
            print("   先看环境：python ocr_program.py --doctor")
            print("   确需安装：bash setup_env.sh（装完要在同一个 shell 里 activate）")
            return 3
        if args.dump_raw:
            raw_dir.mkdir(parents=True, exist_ok=True)
        if args.draw:
            draw_dir.mkdir(parents=True, exist_ok=True)

        for i, img in enumerate(images, start=1):
            print(f"[{i}/{len(images)}] {img.name}")
            try:
                boxes, (w, h) = engine.read(img)
                if args.dump_raw:
                    (raw_dir / f"{img.stem}.json").write_text(
                        json.dumps({"width": w, "height": h,
                                    "boxes": [b.__dict__ for b in boxes]},
                                   ensure_ascii=False, indent=1),
                        encoding="utf-8",
                    )
                st: dict = {}
                hits, warns = scan_page(boxes, w, img.name, debug=args.debug,
                                        img_h=h, single_column=args.single_column, stats=st)
                all_hits.extend(hits)
                errors.extend(warns)
                print(f"    文本框 {len(boxes)} | 分栏 {st['columns']} | 行 {st['rows']} | "
                      f"场次块 {st['blocks']} | 解析 {st['parsed_rows']}/{st['program_rows']} | "
                      f"命中 {len(hits)}")
                for tip in diagnose(st, len(boxes)):
                    print("    " + tip)
                if args.draw and hits:
                    draw_hits(img, boxes, hits, draw_dir / f"{img.stem}_hit.png")
            except Exception as e:
                msg = f"[{img.name}] 处理失败: {e}"
                print(f"    ❌ {msg}")
                errors.append(msg)

    # 跨图去重（同一场次被重复扫描时）
    if not args.no_dedupe:
        seen, uniq = set(), []
        for hit in all_hits:
            k = hit.dedupe_key()
            if k in seen:
                continue
            seen.add(k)
            uniq.append(hit)
        if len(uniq) != len(all_hits):
            print(f"♻️  去重 {len(all_hits) - len(uniq)} 条重复记录")
        all_hits = uniq

    all_hits.sort(key=lambda h: h.sort_key())

    stamp = datetime.now().strftime("%Y%m%d_%H%M%S")
    out_path = out_dir / f"节目单_{stamp}.xlsx"
    write_excel(all_hits, errors, out_path)

    # 控制台汇总
    print("\n" + "=" * 78)
    print(f"{'日期':12}{'午/晚':6}{'逗哏':8}{'捧哏':8}{'泥缝':8}{'节目':14}{'剧场'}")
    print("-" * 78)
    for h in all_hits:
        print(f"{h.date:12}{(h.session or '晚'):6}{h.dougen:8}{h.penggen:8}"
              f"{h.nifeng:8}{h.program:14}{h.venue}")
    print("=" * 78)
    print(f"共 {len(all_hits)} 条 → {out_path}")
    if errors:
        print(f"⚠️  {len(errors)} 条告警，见 Excel「异常」页")
        for e in errors[:5]:
            print("   " + e)

    open_result(out_path, enabled=not args.no_open)
    return 0


def draw_hits(img_path: Path, boxes: Sequence[Box], hits: Sequence[Hit], out_path: Path) -> None:
    """把命中行画出红框，便于人工复核（可选功能）。"""
    try:
        import cv2
        import numpy as np
    except ImportError:
        return
    buf = np.fromfile(str(img_path), dtype=np.uint8)
    img = cv2.imdecode(buf, cv2.IMREAD_COLOR)
    if img is None:
        return
    targets = {h.program for h in hits}
    for b in boxes:
        text = norm(b.text)
        if any(p and p in text for p in targets):
            cv2.rectangle(img, (int(b.x1), int(b.y1)), (int(b.x2), int(b.y2)), (0, 0, 255), 3)
    out_path.parent.mkdir(parents=True, exist_ok=True)
    cv2.imencode(".png", img)[1].tofile(str(out_path))


# --------------------------------------------------------------------------- #
# 自测：不依赖 paddle，验证「版面解析 + 表格输出」整条链路
# --------------------------------------------------------------------------- #


def _selftest_boxes() -> tuple[list[Box], float, float]:
    """构造一张与真实节目单同构的两栏 8 场页面（含 OCR 噪声）。"""
    pages = [
        ("2026-11-10", "晚场", [("金龙鸣", "翟国强", "拴娃娃"), ("邱昊辰", "张九林", "文昭关"),
                                ("王昊悦", "李昊洋", "六口人"), ("高筱贝", "侯筱楼", "规矩论"),
                                ("陶云圣", "李霄樵", "玉堂春"), ("高 峰", "王善勇", "偷论")]),
        ("2026-11-11", "晚场", [("王碧辉", "翟国强", "小孩论"), ("李霄樵", "倪九涛", "学满语"),
                                ("小龙", "杨进明", "酒色财气"), ("郎昊辰", "张九林", "汾河湾"),
                                ("陶云圣", "王昊悦", "四方诗"), ("高筱贝", "侯筱楼", "下象棋")]),
        ("2026-11-12", "晚场", [("王碧辉", "金龙鸣", "语言艺术"), ("高玉凯", "王善勇", "数来宝"),
                                ("王昊悦", "李昊洋", "论梦"), ("陶云圣", "张九林", "改行"),
                                ("高筱贝", "侯筱楼", "一阵惊人"), ("张九龄", "王九龙", "栾云平", "训徒")]),
        ("2026-11-13", "晚场", [("小龙", "姬霄桐", "哭的艺术"), ("倪九涛", "张九林", "打灯谜"),
                                ("高玉凯", "王善勇", "对春联"), ("王昊悦", "李昊洋", "铃铛谱"),
                                ("高筱贝", "侯筱楼", "三节拜花巷"), ("高峰", "栾云平", "卖布头")]),
        ("2026-11-14", "午场", [("小龙", "姬霄桐", "拔牙"), ("金龙鸣", "杨进明", "百兽图"),
                                ("倪九涛", "张九林", "舞台轶事"), ("高筱贝", "侯筱楼", "八扇屏"),
                                ("陶云圣", "李霄樵", "戏剧与方言"), ("高峰", "栾云平", "白吃猴")]),
        ("2026-11-14", "晚场", [("小龙", "姬霄桐", "写对子"), ("金龙鸣", "杨进明", "结巴论"),
                                ("倪九涛", "张九林", "当行论"), ("陶云圣", "李霄樵", "学评书"),
                                ("高筱贝", "侯筱楼", "相面"), ("高峰", "栾云平", "唐汉争")]),
        ("2026-11-15", "午场", [("李霄樵", "倪九涛", "铁甲将军"), ("小龙", "姬霄桐", "夫妻之间"),
                                ("高玉凯", "王善勇", "偷斧子"), ("陶云圣", "金龙鸣", "卖菜论"),
                                ("王昊悦", "李昊洋", "怯大鼓"), ("高峰", "栾云平", "学英语")]),
        ("2026-11-15", "晚场", [("李霄樵", "倪九涛", "造厨"), ("小龙", "姬霄桐", "八大吉祥"),
                                ("陶云圣", "金龙鸣", "学评戏"), ("王昊悦", "李昊洋", "宠物趣谈"),
                                ("高筱贝", "侯筱楼", "全德报"), ("高峰", "栾云平", "红事会")]),
    ]

    boxes: list[Box] = []
    width, height = 1200.0, 2764.0

    def add(text: str, x: float, y: float, score: float = 0.98, cw: float = 24.0) -> None:
        boxes.append(Box(text, score, x, y, x + max(60.0, cw * len(text)), y + 30.0))

    # 页面标题（含日期范围，必须被正确忽略）
    add("德云社演出节目单", 430, 80, cw=30)
    add("2026年11月9日-11月15日", 420, 150, cw=26)
    add("德云社相声演出队", 60, 230)
    add("德云社相声演出队", 640, 230)

    for col in (0, 1):
        x = 60.0 if col == 0 else 640.0
        y = 300.0
        for idx in range(col * 4, col * 4 + 4):
            date, session, programs = pages[idx]
            ymd = date.split("-")
            head = f"{ymd[0]}年{int(ymd[1])}月{int(ymd[2])}日（星期{'一二三四五六日'[idx % 7]}）{session}"
            # 与真实图片一致：场地单独一行，日期在下一行
            add("三里屯德云社剧场", x, y)
            y += 52
            add(head, x, y)
            y += 58

            for p_idx, prog in enumerate(programs, start=1):
                actors = "、".join(prog[:-1])
                name = prog[-1]
                # 每 3 行模拟一次「OCR 把一行拆成两个框」，验证按框中心归属
                if p_idx % 3 == 0:
                    add(f"{p_idx}. {actors}", x, y)
                    add(f"【{name}】", x + 300, y)
                elif p_idx % 2:
                    add(f"{p_idx}. {actors} 【{name}】", x, y)      # 书上用的是【】而非《》
                else:
                    add(f"{p_idx}. {actors} 《{name}》", x, y)
                y += 44
            y += 70

    return boxes, width, height


def _selftest_single_column() -> tuple[list[Box], float, float]:
    """单栏版式 + 场地与日期同一行，验证「找不到空白槽就不切栏」。"""
    boxes: list[Box] = []
    width, height = 1200.0, 1200.0

    def add(text: str, x: float, y: float, cw: float = 24.0) -> None:
        boxes.append(Box(text, 0.97, x, y, x + max(60.0, cw * len(text)), y + 30.0))

    add("三里屯德云社剧场", 60, 100, cw=22)
    add("2026年11月9日（星期一）晚场", 260, 100, cw=26)
    add("1. 甲、乙 《节目A》", 60, 200)
    add("2. 高峰、栾云平 《节目B》", 60, 250)
    return boxes, width, height


def selftest() -> int:
    boxes, width, height = _selftest_boxes()
    hits, warns = scan_page(boxes, width, "selftest", debug=True, img_h=height)
    hits.sort(key=lambda h: h.sort_key())

    print(f"\n解析到 {len(hits)} 条命中：")
    for h in hits:
        print(f"  {h.date} {h.session or '晚'} | {h.dougen}/{h.penggen}/{h.nifeng or '-'} | {h.program} | {h.venue}")

    expected = [
        ("2026-11-10", "高峰", "王善勇", "偷论"),
        ("2026-11-12", "张九龄", "王九龙", "训徒"),
        ("2026-11-13", "高峰", "栾云平", "卖布头"),
        ("2026-11-14", "高峰", "栾云平", "白吃猴"),
        ("2026-11-14", "高峰", "栾云平", "唐汉争"),
        ("2026-11-15", "高峰", "栾云平", "学英语"),
        ("2026-11-15", "高峰", "栾云平", "红事会"),
    ]
    got = [(h.date, h.dougen, h.penggen, h.program) for h in hits]

    ok = True
    for exp in expected:
        if exp not in got:
            print(f"❌ 缺失: {exp}")
            ok = False
    for g in got:
        if g not in expected:
            print(f"⚠️  多余: {g}")
            ok = False

    # 干扰项必须被排除
    for h in hits:
        if "高筱贝" in (h.dougen, h.penggen) or "高玉凯" in (h.dougen, h.penggen):
            print(f"❌ 干扰项未被排除: {h}")
            ok = False

    # 验证 3 人节目：泥缝应为栾云平且无分隔符
    trio = [h for h in hits if h.program == "训徒"]
    if not trio or trio[0].nifeng != "栾云平":
        print("❌ 三人节目泥缝字段错误")
        ok = False

    # 验证午场标记
    noon = [h for h in hits if h.session == "午"]
    if len(noon) != 2:
        print(f"❌ 午场标记数量错误: {len(noon)}")
        ok = False

    # 验证场地提取
    if any(h.venue != "三里屯" for h in hits):
        print("❌ 剧场字段提取错误")
        ok = False

    # 单栏版式 + 场地与日期同一行
    sb, sw, sh = _selftest_single_column()
    sc_hits, _ = scan_page(sb, sw, "single", img_h=sh)
    if len(sc_hits) != 1 or sc_hits[0].program != "节目B" or sc_hits[0].venue != "三里屯":
        print(f"❌ 单栏版式解析失败: {sc_hits}")
        ok = False
    else:
        print("✅ 单栏版式（场地与日期同行）解析正常")

    out = Path("selftest_output.xlsx")
    write_excel(hits, warns, out)
    print(f"\n✅ 自测通过，已生成 {out.resolve()}" if ok else "\n❌ 自测未通过")
    return 0 if ok else 1


REQUIRED_MODULES = ("numpy", "cv2", "openpyxl", "paddle", "paddleocr")


def _module_status(name: str) -> tuple[bool, str]:
    try:
        mod = __import__(name)
    except Exception as e:                     # 未安装 / 装坏了
        return False, f"❌ 不可用（{type(e).__name__}）"
    return True, f"✅ {getattr(mod, '__version__', '已安装')}"


def doctor() -> int:
    """环境自检：先搞清楚「跑脚本的到底是哪个 Python」。"""
    print("=" * 68)
    print("playlist-scanner 环境自检")
    print("=" * 68)
    print(f"python 版本 : {sys.version.split()[0]}")
    print(f"python 路径 : {sys.executable}")
    venv = os.environ.get("VIRTUAL_ENV")
    print(f"虚拟环境    : {venv or '（未激活）'}")
    print(f"工作目录    : {Path.cwd()}")
    print("-" * 68)

    missing: list[str] = []
    for name in REQUIRED_MODULES:
        ok, desc = _module_status(name)
        print(f"{name:<12}: {desc}")
        if not ok and name in ("paddle", "paddleocr", "openpyxl"):
            missing.append(name)

    print("-" * 68)
    try:
        import paddle

        has_cuda = bool(paddle.is_compiled_with_cuda())
        print(f"{'GPU 可用':<12}: {has_cuda}")
        if has_cuda:
            try:
                print(f"{'显卡数量':<12}: {paddle.device.cuda.device_count()}")
            except Exception:
                pass
    except Exception:
        print(f"{'GPU 可用':<12}: 无法判断（paddle 未安装）")

    print("=" * 68)
    if missing:
        print(f"❌ 缺少依赖：{', '.join(missing)}")
        print()
        print("按顺序排查：")
        print("  1) 装依赖          : bash setup_env.sh")
        print("  2) 激活虚拟环境    : source ~/venvs/playlist-scanner/bin/activate")
        print("  3) 确认指向 venv   : which python   # 应包含 venvs/playlist-scanner")
        print("  4) 再跑一次自检    : python ocr_program.py --doctor")
        return 3

    print("✅ 依赖齐全，可以直接跑：python ocr_program.py --input <图片目录>")
    return 0


def build_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(
        description="德云社节目单 OCR 扫描器：提取含「高峰」「栾云平」的节目并汇总为 Excel",
        formatter_class=argparse.RawDescriptionHelpFormatter,
    )
    p.add_argument("--input", "-i", nargs="+", help="图片文件或目录（可多个），最多 20 张")
    p.add_argument("--out-dir", default="./output", help="输出目录，默认 ./output")
    p.add_argument("--no-open", action="store_true", help="生成后不自动打开 Excel 与目录")
    p.add_argument("--cpu", action="store_true", help="强制使用 CPU")
    p.add_argument("--draw", action="store_true", help="额外输出命中框标注图")
    p.add_argument("--dump-raw", action="store_true", help="把 OCR 原始框坐标落盘到 output/raw")
    p.add_argument("--replay", help="用 output/raw 里的 JSON 重跑解析，不调用 OCR")
    p.add_argument("--limit", type=int, default=0, help="最多处理多少张（0=不限）")
    p.add_argument("--no-dedupe", action="store_true", help="关闭跨图去重")
    p.add_argument("--single-column", action="store_true", help="强制按单栏处理（不做左右切分）")
    p.add_argument("--debug", action="store_true", help="打印每行解析细节")
    p.add_argument("--selftest", action="store_true", help="运行内置自测（不依赖 paddle）")
    p.add_argument("--doctor", action="store_true", help="环境自检：看用的是哪个 Python、依赖是否齐全")
    return p


def main(argv: Sequence[str] | None = None) -> int:
    args = build_parser().parse_args(argv)
    if args.selftest:
        return selftest()
    if args.doctor:
        return doctor()
    try:
        return run(args)
    except KeyboardInterrupt:
        print("\n已中断")
        return 130


if __name__ == "__main__":
    sys.exit(main())
