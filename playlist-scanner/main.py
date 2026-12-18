#!/usr/bin/env python3
"""playlist-scanner — 从节目单图片里提取高峰/栾云平的节目，汇总为一个 Excel。

用法:
    python main.py --input 图片目录
    python main.py --input a.jpg b.jpg
    python main.py --input a.jpg --all        # 不过滤，全量导出（核对用）
    python main.py --input a.jpg --dump       # 另存原始 json 到 output/json/，排查用

输出:
    output/节目单_YYYYmmdd_HHMMSS.xlsx，生成后自动打开

识别走 PaddleOCR-VL 官方 Python 接口：
    pipeline = PaddleOCRVL()
    for res in pipeline.predict(input=图片路径):
        res.json  # {"res": {...parsing_res_list...}}
解析直接吃 res.json，不落盘。
"""

from __future__ import annotations

import argparse
import os
import re
import shutil
import subprocess
import sys
from collections import Counter
from dataclasses import dataclass, field
from datetime import datetime
from html.parser import HTMLParser
from pathlib import Path
from typing import Any, Sequence

TARGETS = {"高峰", "栾云平"}          # 精确匹配，「高筱贝」「高玉凯」自然落不进来
IMAGE_SUFFIXES = {".jpg", ".jpeg", ".png", ".bmp", ".webp", ".tif", ".tiff"}

# 这些块里没有正文。**不要**按 header/footer 跳过：版式模型常把最上面一场并进 header 块，
# 一跳过就是整场丢失；空内容已经在下面单独判掉了。
SKIP_LABELS = {"header_image", "footer_image", "image", "seal", "chart"}

# 日期行必须同时带「星期」或「午/晚场」才算数，用来排除页顶的「2026年12月7日-12月13日」
DATE_RE = re.compile(r"(20\d{2})\s*年\s*(\d{1,2})\s*月\s*(\d{1,2})\s*日")
WEEK_TOKEN = re.compile(r"[（(]\s*星期\s*[一二三四五六日天]\s*[)）]")
SESSION_TOKEN = re.compile(r"下午场|晚上场|午场|晚场")
SESSION_NOON = re.compile(r"下午场|午场")

# 场地必须含「剧场/戏院/会馆/书场」，否则「相声演出一队」会被当成场地
VENUE_KEY = re.compile(r"剧场|戏院|会馆|书场")
VENUE_TAIL = re.compile(r"(剧场|戏院|会馆|书场)$")

PROGRAM_RE = re.compile(r"[《【\[]([^》】\]]+)[》】\]]")
SEQ_HEAD = re.compile(r"^\s*(\d{1,2})\s*[.、．]")
ACTOR_SEP = re.compile(r"[、，,/／]")
SPACE_RE = re.compile(r"\s+")

HEADERS = ["日期", "逗哏", "捧哏", "泥缝", "节目", "备注", "是否已有", "剧场", "", "自动生成的名称"]
WIDTHS = [11, 9, 9, 10, 16, 6, 9, 9, 8, 24]

# openpyxl 默认写 Calibri + scheme="minor"，它自带的主题把东亚字体映射成宋体，
# 所以中文全是宋体。Excel 新建的工作簿主题里是等线，这里显式指定以保持一致。
FONT_NAME = "等线"


# --------------------------------------------------------------------------- #
# 数据结构
# --------------------------------------------------------------------------- #


@dataclass(slots=True)
class Block:
    """一个版面块。保留 bbox 是因为左右分栏只能靠 x 坐标判。"""

    index: int
    label: str
    content: str
    bbox: tuple[float, float, float, float]

    @property
    def center_x(self) -> float:
        return (self.bbox[0] + self.bbox[2]) / 2


@dataclass(slots=True)
class Item:
    """一条节目：序号（可能缺失）+ 演员 + 节目名。"""

    seq: int | None
    actors: list[str]
    program: str


@dataclass
class Slot:
    """一个场次（日期 + 午/晚场 + 场地 + 节目列表）。"""

    date: str
    session: str          # "午" 表示午场，晚场留空
    venue: str
    col: int
    items: list[Item] = field(default_factory=list)


@dataclass(frozen=True)
class DateEntry:
    date: str
    session: str
    end: int              # 这条日期信息在原文里的结束偏移，切掉它才能接着解析节目


# --------------------------------------------------------------------------- #
# 识别
# --------------------------------------------------------------------------- #


def collect_images(inputs: Sequence[str]) -> list[Path]:
    """展开 --input：文件直接收，目录递归扫描并按后缀过滤。

    Args:
        inputs: 命令行给的路径列表。

    Returns:
        图片路径列表，按路径排序。
    """
    images: list[Path] = []
    for item in inputs:
        path = Path(item)
        found = path.rglob("*") if path.is_dir() else [path]
        images += sorted(p for p in found if p.suffix.lower() in IMAGE_SUFFIXES)
    return images


def blocks_from_dict(data: Any) -> tuple[list[Block], float]:
    """PaddleOCR-VL 的 res.json -> (版面块列表, 页宽)。

    外层可能是 {"res": {...}}，也可能已经剥掉，两种都吃。

    Args:
        data: res.json 或等价的落盘 json 内容。

    Returns:
        块列表（保持阅读顺序）和页面宽度。

    Raises:
        ValueError: 数据里没有 parsing_res_list。
    """
    res = data.get("res", data) if isinstance(data, dict) else data
    raw = res.get("parsing_res_list")
    if raw is None:
        raise ValueError("数据里没有 parsing_res_list，不是 PaddleOCR-VL 的结果")

    blocks: list[Block] = []
    for index, entry in enumerate(raw):
        # 内存里的 block_bbox 是 numpy.ndarray，不能用 `or`（多元素数组的真值会抛异常）
        bbox = entry.get("block_bbox")
        values = [0.0, 0.0, 0.0, 0.0] if bbox is None else [float(v) for v in bbox]
        blocks.append(
            Block(
                index=index,
                label=entry.get("block_label", "") or "",
                content=entry.get("block_content", "") or "",
                bbox=(values[0], values[1], values[2], values[3]),
            )
        )

    width = float(res.get("width") or 0)
    if width <= 0 and blocks:                     # 页宽缺失时用最右边界兜底
        width = max(block.bbox[2] for block in blocks)
    return blocks, width


def predict_blocks(
    pipeline: Any, image: Path, dump_dir: Path | None = None
) -> list[tuple[list[Block], float]]:
    """识别一张图，返回每一页的 (版面块列表, 页宽)。

    predict 返回的是生成器，必须遍历才真正推理；图片 1 页，PDF 每页一个结果。

    Args:
        pipeline: PaddleOCRVL 实例。
        image: 图片路径。
        dump_dir: 给了就把每页原始结果用官方 save_to_json 另存到该目录（排查用）。

    Returns:
        每页一个 (blocks, width) 元组。

    Raises:
        RuntimeError: predict 没有产出任何结果。
    """
    pages: list[tuple[list[Block], float]] = []
    for res in pipeline.predict(input=str(image)):
        if dump_dir is not None:
            res.save_to_json(save_path=str(dump_dir))
        pages.append(blocks_from_dict(res.json))
    if not pages:
        raise RuntimeError(f"没有解析出内容：{image}")
    return pages


# --------------------------------------------------------------------------- #
# 版面：分栏、表格、场地
# --------------------------------------------------------------------------- #


def detect_split_x(blocks: Sequence[Block], width: float) -> float:
    """用场地标题的 x 中心定左右分栏线。

    场地标题是版面上最稳的锚点：每组左右各一个，x 差得很开。
    找不到成对的场地标题就退回页宽中线。

    Args:
        blocks: 版面块。
        width: 页宽。

    Returns:
        分栏线的 x 坐标。
    """
    centers = [
        block.center_x
        for block in blocks
        if block.content.strip() and VENUE_KEY.search(block.content)
    ]
    if len(centers) >= 2:
        low, high = min(centers), max(centers)
        if high - low > width * 0.15:
            return (low + high) / 2
    return width / 2


class _Grid(HTMLParser):
    """把 block_content 里的 HTML 表格拉成 行×单元格 的文本网格。"""

    def __init__(self) -> None:
        super().__init__(convert_charrefs=True)
        self.rows: list[list[str]] = []
        self._open = False
        self._buf: list[str] = []

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        if tag == "tr":
            self.rows.append([])
        elif tag in ("td", "th"):
            if not self.rows:
                self.rows.append([])
            self._open, self._buf = True, []
        elif tag in ("br", "p", "div") and self._open:
            self._buf.append("\n")

    def handle_endtag(self, tag: str) -> None:
        if tag in ("td", "th") and self._open:
            self.rows[-1].append("".join(self._buf))
            self._open = False

    def handle_data(self, data: str) -> None:
        if self._open:
            self._buf.append(data)


def table_rows(content: str) -> list[list[str]] | None:
    """表格块 -> 行×单元格；不是表格返回 None。

    兼容 HTML 表格和 Markdown 表格两种 block_content。

    Args:
        content: block_content 原文。

    Returns:
        行×单元格的二维列表；解析不出表格时为 None。
    """
    lowered = content.lower()
    if "<td" in lowered or "<th" in lowered:
        grid = _Grid()
        grid.feed(content)
        return grid.rows or None

    rows: list[list[str]] = []
    for line in content.splitlines():
        line = line.strip()
        if not line.startswith("|"):
            continue
        cells = [cell.strip() for cell in line.strip("|").split("|")]
        if all(re.fullmatch(r":?-{2,}:?", cell) for cell in cells):   # 跳过 |---| 分隔行
            continue
        rows.append(cells)
    return rows or None


def row_columns(row: Sequence[str]) -> list[list[str]] | None:
    """把一条 <tr> 的单元格切成「栏」。

    版面是左右两栏并排，模型给出的列数不固定：
        4 列 = 左(演员/节目) + 右(演员/节目)，或 左(日期/场次) + 右(日期/场次)  → 对半切
        2 列 = 左右各一个日期 / 各一条节目                                     → 按内容判
        1 列 = 两栏被压进同一个单元格                                          → 返回 None

    Args:
        row: 一条 <tr> 的单元格文本。

    Returns:
        每栏的单元格列表；单单元格（合并）时为 None，交给上层按序号拆分。
    """
    count = len(row)
    if count == 1:
        return None
    if count >= 4 and count % 2 == 0:
        half = count // 2
        return [list(row[:half]), list(row[half:])]
    if count == 2:
        # 两个单元格都以日期或序号开头 → 左右各一条；否则是同一栏的两格（演员 + 节目）
        def starts_item(cell: str) -> bool:
            stripped = cell.strip()
            return bool(DATE_RE.search(stripped) or SEQ_HEAD.match(stripped))

        if starts_item(row[0]) and starts_item(row[1]):
            return [[row[0]], [row[1]]]
    return [list(row)]


def venue_name(text: str) -> str:
    """从一行里抠出场地名：「三里屯剧场」-> 「三里屯」。

    日期和场次可能和场地混在同一行，先剥掉再取前缀。

    Args:
        text: 一行文本。

    Returns:
        场地名；没有场地关键词时返回空串。
    """
    for pattern in (DATE_RE, WEEK_TOKEN, SESSION_TOKEN):
        text = pattern.sub("", text)
    match = VENUE_KEY.search(text)
    if not match:
        return ""
    return VENUE_TAIL.sub("", text[: match.end()].replace("德云社", "")).strip()


# --------------------------------------------------------------------------- #
# 解析：日期 / 节目
# --------------------------------------------------------------------------- #


def scan_dates(text: str) -> list[DateEntry]:
    """扫出文本里的所有日期行。

    一行里可能压着两个日期（左右栏被并成一句），按出现顺序返回。
    只有同时带「星期」或「午/晚场」的才算数——页顶的日期范围行没有这两个词。

    Args:
        text: 待扫文本。

    Returns:
        日期条目列表，按出现顺序；end 是该条目在原文中的结束偏移。
    """
    matches = list(DATE_RE.finditer(text))
    entries: list[DateEntry] = []
    for position, match in enumerate(matches):
        stop = matches[position + 1].start() if position + 1 < len(matches) else len(text)
        tail = text[match.end(): stop]

        week = WEEK_TOKEN.search(tail)
        session = SESSION_TOKEN.search(tail)
        if not week and not session:
            continue

        entries.append(
            DateEntry(
                date=f"{match.group(1)}-{int(match.group(2)):02d}-{int(match.group(3)):02d}",
                session="午" if SESSION_NOON.search(tail) else "",
                end=match.end() + max(week.end() if week else 0, session.end() if session else 0),
            )
        )
    return entries


def parse_items(text: str) -> list[Item]:
    """把一段文本切成节目条目。

    切分靠「节目名的括号」而不是行首序号——合并单元格里的内容既没有换行，
    序号也可能被吞掉，但每条节目一定以一个书名号收尾。
    所有空白先去掉：识别结果里「小 龙」「学 小 曲」都带空格。

    Args:
        text: 待解析文本。

    Returns:
        节目条目列表，按出现顺序。
    """
    text = SPACE_RE.sub("", text)
    chunks: list[str] = []
    cursor = 0
    for match in PROGRAM_RE.finditer(text):
        chunks.append(text[cursor: match.end()])
        cursor = match.end()

    items: list[Item] = []
    for chunk in chunks:
        match = PROGRAM_RE.search(chunk)
        if not match:
            continue
        head = chunk[: match.start()]
        seq: int | None = None
        head_seq = SEQ_HEAD.match(head)
        if head_seq:
            seq = int(head_seq.group(1))
            head = head[head_seq.end():]
        actors = [actor for actor in ACTOR_SEP.split(head) if actor]
        if not actors:
            continue
        items.append(Item(seq=seq, actors=actors, program=match.group(1).strip()))
    return items


def _column_penalty(column: Sequence[Item]) -> int:
    """一栏里的序号有多不自洽：重复算 2 分，逆序算 1 分，序号缺失不计。

    序号只是用来「验证切分对不对」的信号，不能直接拿它做切分依据——
    OCR 最容易认错的就是序号（右栏第 1 条的「1」曾被认成「7」，
    于是序号 7 出现两次，按序号分组会把左栏第 7 条挤到右栏去）。

    Args:
        column: 一栏的节目条目。

    Returns:
        惩罚分，越小说明这一栏的序号越自洽。
    """
    seqs = [item.seq for item in column if item.seq is not None]
    if not seqs:
        return 0
    duplicates = len(seqs) - len(set(seqs))
    inversions = sum(1 for prev, curr in zip(seqs, seqs[1:]) if prev > curr)
    return duplicates * 2 + inversions


def assign_columns(items: Sequence[Item], slots: int, warn: Any) -> list[list[Item]]:
    """把合并单元格里的节目分到左右栏。

    合并单元格里两栏有两种排法：
        交错     左1 右1 左2 右2 …        → 按位置奇偶切
        先左后右 左1..左6 再 右1..右6      → 按前后对半切

    **不用序号直接分组**：序号是 OCR 最容易认错的部分，一旦认错就会把
    左栏的条目挤到右栏（表现为「某天多了场没有的节目、另一天少了一场」）。
    改成把两种位置切法都算一遍，选「每栏序号最自洽」的那个——
    位置是版面给的硬信息，序号只当验证信号。
    序号全缺失时两种切法等价，退回交错（与旧行为一致）。

    Args:
        items: 合并单元格里的节目条目。
        slots: 当前这一组有几个场次（栏数）。
        warn: 告警回调，接收一条消息。

    Returns:
        长度为 slots 的列表，第 i 项是第 i 栏的节目。
    """
    if slots <= 1:
        return [list(items)]

    if slots == 2:
        half = (len(items) + 1) // 2
        candidates = {
            "交错": [list(items[0::2]), list(items[1::2])],
            "先左后右": [list(items[:half]), list(items[half:])],
        }
        penalties = {
            name: sum(_column_penalty(column) for column in columns)
            for name, columns in candidates.items()
        }
        # 惩罚分相同时取交错：与旧的「按出现顺序轮转」行为一致
        name = min(penalties, key=lambda key: (penalties[key], key != "交错"))
        columns = candidates[name]

        best = penalties[name]
        if best:
            warn(
                f"合并单元格按位置「{name}」切分后序号仍有 {best} 处不自洽"
                f"（{len(items)} 条），序号可能被识别错，请核对左右栏"
            )
        return columns

    # 栏目数不是 2 的版面极少见，保留原有的序号分组逻辑
    groups: dict[int | None, list[Item]] = {}
    for item in items:
        groups.setdefault(item.seq, []).append(item)

    healthy = None not in groups and all(len(group) <= slots for group in groups.values())
    if not healthy:
        warn(f"合并单元格里序号不完整（{len(items)} 条），按出现顺序轮转分栏，结果可能串栏")
        columns = [[] for _ in range(slots)]
        for index, item in enumerate(items):
            columns[index % slots].append(item)
        return columns

    columns = [[] for _ in range(slots)]
    for group in groups.values():          # dict 保序，组的顺序即首次出现顺序
        for index, item in enumerate(group):
            columns[index].append(item)
    return columns


def orphan_columns(items: Sequence[Item]) -> int:
    """没有日期行时，合并单元格里的节目该分成几栏。

    靠序号推断：同一个序号出现几次就是几栏（序号 1~7 各两条 → 左右两栏）。
    节目单固定两栏，所以封顶 2；序号全缺失时无法判断，按一栏保留，不猜。

    Args:
        items: 合并单元格里的节目条目。

    Returns:
        栏数（1 或 2）。
    """
    counts = Counter(item.seq for item in items if item.seq is not None)
    return min(2, max(counts.values(), default=1))


def has_payload(content: str) -> bool:
    """块里有没有「日期行」或「节目条目」。

    版式模型常把最上面一场的场地/日期并进 header_image、image 这类块里，
    按标签一刀切跳掉就是整场丢失，所以要先看内容再决定跳不跳。

    Args:
        content: block_content 原文。

    Returns:
        True 表示块里有值得解析的正文。
    """
    return bool(scan_dates(content)) or bool(PROGRAM_RE.search(content))


# --------------------------------------------------------------------------- #
# 主流程：版面块 -> 场次
# --------------------------------------------------------------------------- #


def build_sessions(blocks: Sequence[Block], width: float) -> tuple[list[Slot], list[str]]:
    """把版面块还原成场次列表。

    状态机：日期行开启一组新场次（1~N 栏），后续节目按栏归入；
    遇到新的日期行就把上一组收尾。场地标题单独成块，用 x 坐标记到对应栏。

    Args:
        blocks: 版面块（保持阅读顺序）。
        width: 页宽。

    Returns:
        (场次列表, 告警列表)。
    """
    warnings: list[str] = []
    split_x = detect_split_x(blocks, width)
    venue_by_col: dict[int, str] = {}
    sessions: list[Slot] = []
    slots: list[Slot] = []

    def warn(message: str) -> None:
        warnings.append(message)

    def flush() -> None:
        nonlocal slots
        sessions.extend(slots)
        slots = []

    def slot_of(col: int) -> Slot | None:
        for slot in slots:
            if slot.col == col:
                return slot
        return None

    def consume_row(units: Sequence[tuple[str, int | None]], origin: str = "") -> None:
        """吃掉一条 <tr>（或一个文本块）里的所有栏。

        关键点：**同一行里的多个日期属于同一组**，只能收尾一次。
        12月10日那组的日期行被识别成了 4 列表格（左日期/左场次/右日期/右场次），
        逐栏处理时如果每栏都 flush 一次，左栏场次会被提前收尾、节目全跑到右栏去。

        Args:
            units: (该栏文本, 栏号)；栏号为 None 表示两栏被压进同一格，需按序号再分。
            origin: 出处（块序号 + 标签），只用于告警定位。
        """
        nonlocal slots
        scanned = [(scan_dates(text), text, col) for text, col in units]

        if any(entries for entries, _, _ in scanned):
            flush()
            for entries, _text, col in scanned:
                for order, entry in enumerate(entries):
                    # 合并单元格里的两个日期按出现顺序定栏（左前右后）
                    slot_col = order if col is None else col
                    slots.append(
                        Slot(entry.date, entry.session, venue_by_col.get(slot_col, ""), slot_col)
                    )

        for entries, text, col in scanned:
            body = text[entries[-1].end:] if entries else text   # 日期信息切掉，剩下的才可能是节目
            items = parse_items(body)
            if not items:
                continue

            if col is not None:
                slot = slot_of(col)
                if slot is None:
                    if slots and any(existing.date for existing in slots):
                        slot = slots[0]
                        warn(f"{slot.date} 这一组只识别出 1 个日期，栏 {col} 的节目已并入")
                    else:
                        # 整组都没有日期行：补一个占位场次把数据留下，日期单元格留空
                        slot = Slot("", "", "", col)
                        slots.append(slot)
                        warn(
                            f"有 {len(items)} 条节目但前面没有日期行，已保留（日期留空）："
                            f"{items[0].program} …（{origin}）"
                        )
                slot.items += items
                continue

            if not slots:
                # 两栏被压进同一格、又没日期行：按序号推断栏数，补占位场次把数据留下
                for index in range(orphan_columns(items)):
                    slots.append(Slot("", "", "", index))
                warn(
                    f"有 {len(items)} 条节目但前面没有日期行，已保留（日期留空）："
                    f"{items[0].program} …（{origin}）"
                )

            if len(slots) == 1 and len(items) > 1 and items[0].seq == items[-1].seq:
                warn(f"{slots[0].date} 的节目序号重复，可能两栏被并成了单栏")
            for index, column_items in enumerate(assign_columns(items, len(slots), warn)):
                slots[index].items += column_items

    for block in blocks:
        content = block.content.strip()
        if not content:
            continue
        # 带标签的块也可能混进正文（见 has_payload），只有既没日期行也没节目条目时才真跳过
        if block.label in SKIP_LABELS and not has_payload(content):
            continue

        if block.label != "table" and VENUE_KEY.search(content):
            venue_by_col[0 if block.center_x < split_x else 1] = venue_name(content)
            # 注意这里不能 continue：场地行经常和日期行（甚至节目）并进同一个块，
            # 一 continue 就把整组的日期吞掉，后面的节目全部变成「前面没有日期行」被丢弃。

        rows = table_rows(content) if block.label == "table" else None
        origin = f"块 #{block.index} {block.label}"
        for row in rows or [[content]]:
            columns = row_columns(row)
            if columns is None:
                consume_row([(row[0], None)], origin)
            else:
                consume_row([("".join(cells), col) for col, cells in enumerate(columns)], origin)

    flush()

    # 场地兜底：整页通常只有一个场地，个别场次没带场地就用出现最多的那个
    venues = [slot.venue for slot in sessions if slot.venue]
    default_venue = Counter(venues).most_common(1)[0][0] if venues else ""
    for slot in sessions:
        if not slot.venue:
            slot.venue = default_venue

    for slot in sessions:
        seqs = [item.seq for item in slot.items if item.seq is not None]
        if seqs and seqs != sorted(seqs):
            warn(f"{slot.date} {slot.venue} 的节目序号乱序：{seqs}")
    return sessions, warnings


# --------------------------------------------------------------------------- #
# 筛选与输出
# --------------------------------------------------------------------------- #


def normalize(name: str) -> str:
    """把认错的「X云平」还原成栾云平，免得表里出现奕云平。

    高峰原样返回；其余 3 字且以「云平」结尾的一律当作栾云平（OCR 常把「栾」认成奕、栗、桨）。

    Args:
        name: 演员名。

    Returns:
        规范化后的演员名。
    """
    if name == "高峰":
        return name
    return "栾云平" if len(name) == 3 and name.endswith("云平") else name


def to_records(sessions: Sequence[Slot], only_targets: bool) -> list[list[str]]:
    """场次 -> Excel 行。

    Args:
        sessions: 场次列表。
        only_targets: 只保留含高峰/栾云平的节目。

    Returns:
        行列表，列顺序同 HEADERS；日期升序，同日午场在前。
    """
    records: list[list[str]] = []
    for slot in sessions:
        for item in slot.items:
            actors = [normalize(actor) for actor in item.actors]
            if only_targets and not TARGETS.intersection(actors):
                continue
            records.append([
                slot.date,
                actors[0],
                actors[1] if len(actors) > 1 else "",
                "".join(actors[2:]),
                item.program,
                slot.session,
                "",
                slot.venue,
                "",
                "",
            ])
    records.sort(key=lambda record: (record[0], record[5] != "午"))
    return records


def write_excel(records: Sequence[Sequence[str]], path: Path) -> None:
    """写 Excel：统一等线字体、表头加粗、首行冻结、列宽固定。

    Args:
        records: 行列表。
        path: 输出路径（父目录必须已存在）。
    """
    from openpyxl import Workbook
    from openpyxl.styles import Font
    from openpyxl.utils import get_column_letter

    workbook = Workbook()
    sheet = workbook.active
    sheet.title = "节目单"
    sheet.append(HEADERS)
    for record in records:
        sheet.append(list(record))

    for row in sheet.iter_rows():
        for cell in row:
            cell.font = Font(name=FONT_NAME, bold=cell.row == 1)

    sheet.freeze_panes = "A2"
    for index, width in enumerate(WIDTHS, start=1):
        sheet.column_dimensions[get_column_letter(index)].width = width
    workbook.save(path)


def open_result(path: Path) -> None:
    """用 Windows 资源管理器打开 Excel 所在目录并选中它。

    用 explorer /select 而不是 os.startfile：后者是「用默认程序打开这个文件」，
    既不会打开目录，机器上没装 Excel/WPS 时还会直接抛 WinError 1155。

    Args:
        path: 生成的 Excel 路径。
    """
    # explorer 要绝对路径，且 /select, 后面必须紧跟引号包住的路径（路径含空格也能用）
    os.startfile(path)
    subprocess.run(f'explorer /select,"{path.resolve()}"', check=False)


# --------------------------------------------------------------------------- #
# 收尾：询问是否删除本次识别用的图片
# --------------------------------------------------------------------------- #


class TrashUnavailable(OSError):
    """系统里没有可用的回收站机制，只能永久删除。"""


def confirmed(question: str, default: bool = False) -> bool:
    """问一句 yes/no，直接回车就按默认值走。

    拿不到输入（管道、Ctrl-C）时**一律当否**——哪怕 default=True：
    没有人在场确认，就不该动文件。

    Args:
        question: 问题文本（不含提示符）。
        default: 直接回车时的答案。False 显示 [y/N]（输入 y/Y 才删）；
            True 显示 [Y/n]（输入 n/N 才取消）。

    Returns:
        True 表示确认删除。
    """
    try:
        answer = input(f"{question} {'[Y/n]' if default else '[y/N]'} ").strip()
    except (EOFError, KeyboardInterrupt):
        print()
        return False
    if not answer:
        return default
    return answer not in ("n", "N") if default else answer in ("y", "Y")


def trash_file(path: Path) -> None:
    """把一个文件移入系统回收站（可恢复），而不是直接删掉。

    Args:
        path: 要删的文件。

    Raises:
        TrashUnavailable: 系统里没有可用的回收站机制。
        OSError: 文件没能被移走。
    """
    target = str(path.resolve())
    if sys.platform == "win32":
        if shutil.which("powershell") is None:
            raise TrashUnavailable("找不到 powershell，无法调用回收站")
        # 路径走环境变量传进去：中文、空格、引号都不会被 PowerShell 命令行二次解析
        command = (
            "Add-Type -AssemblyName Microsoft.VisualBasic; "
            "[Microsoft.VisualBasic.FileIO.FileSystem]::DeleteFile("
            "$env:PLAYLIST_TRASH_TARGET, 'OnlyErrorDialogs', 'SendToRecycleBin')"
        )
        result = subprocess.run(
            ["powershell", "-NoProfile", "-NonInteractive", "-Command", command],
            env={**os.environ, "PLAYLIST_TRASH_TARGET": target},
            capture_output=True,
            text=True,
        )
    else:
        tool = next((name for name in ("gio", "trash-put") if shutil.which(name)), None)
        if tool is None:
            raise TrashUnavailable("系统里没有回收站命令（gio / trash-put）")
        result = subprocess.run(
            [tool, "trash", target] if tool == "gio" else [tool, target],
            capture_output=True,
            text=True,
        )
    if path.exists():
        raise OSError(result.stderr.strip() or "移入回收站失败")


def remove_files(paths: Sequence[Path], *, subject: str, default: bool = False) -> None:
    """列出待删文件、问一句、然后移入回收站——input 和 output 共用这一套交互与删除逻辑。

    每批最多 10 个，逐个核对结果；回收站不可用时必须**显式输入 y** 才允许永久删除
    （这一步永远默认否，哪怕 default=True）。

    Args:
        paths: 待删文件路径（重复的会去重，已不存在的会跳过）。
        subject: 这些文件是什么，只用于提示文案，例如「本次识别用的图片」。
        default: 直接回车时的答案，False=默认不删，True=默认删。
    """
    targets = [path for path in dict.fromkeys(paths) if path.exists()]
    if not targets:
        return

    print()
    print(f"⚠️  即将删除{subject}（移入回收站，可从回收站恢复）：")
    for path in targets:
        print(f"    {path}")
    if not confirmed(f"是否删除这 {len(targets)} 个文件？", default=default):
        print("已取消，未删除任何文件。")
        return

    removed: list[Path] = []
    failed: list[tuple[Path, OSError]] = []
    for start in range(0, len(targets), 10):
        for path in targets[start: start + 10]:
            try:
                trash_file(path)
                removed.append(path)
            except OSError as error:
                failed.append((path, error))

    if failed and all(isinstance(error, TrashUnavailable) for _, error in failed):
        print()
        print("⚠️  系统没有可用的回收站，删除后无法恢复：")
        for path, _ in failed:
            print(f"    {path}")
        if confirmed("是否改为永久删除？"):          # 永久删除永远默认否
            still: list[tuple[Path, OSError]] = []
            for path, _ in failed:
                try:
                    os.remove(path)
                    removed.append(path)
                except OSError as error:
                    still.append((path, error))
            failed = still
        else:
            print("已取消，未删除这些文件。")
            failed = []

    if removed:
        print(f"已删除 {len(removed)} 个文件。")
    for path, error in failed:
        print(f"  删除失败：{path}（{error}）")
    if failed:
        print("  提示：文件正被别的程序占用时删不掉（比如 Excel 还开着它），关掉再试。")


def remove_inputs(images: Sequence[Path]) -> None:
    """问一句要不要删掉本次识别用的图片。**默认不删**，只有输入 y/Y 才动手。

    只处理这次识别真正用到的图片文件，目录不动。

    Args:
        images: 本次识别用到的图片路径。
    """
    remove_files(images, subject="本次识别用的图片", default=False)


def remove_output(path: Path) -> None:
    """问一句要不要删掉刚生成的 Excel。**默认删**，只有输入 n/N 才保留。

    Args:
        path: 刚生成的 Excel 路径。
    """
    remove_files([path], subject="刚生成的 Excel", default=True)


# --------------------------------------------------------------------------- #
# 入口
# --------------------------------------------------------------------------- #


def main() -> None:
    parser = argparse.ArgumentParser(description="提取节目单里含高峰/栾云平的节目")
    parser.add_argument("--input", nargs="+", required=True, help="图片文件或目录，可给多个")
    parser.add_argument("--all", action="store_true", help="不过滤，全量导出（核对用）")
    parser.add_argument(
        "--dump", action="store_true", help="把每页原始识别结果另存为 output/json/*_res.json（排查用）"
    )
    args = parser.parse_args()

    images = collect_images(args.input)
    if not images:
        sys.exit(f"没有找到图片：{args.input}")
    print(f"脚本: {Path(__file__).resolve()}")      # 先确认跑的是哪一份文件
    print(f"共 {len(images)} 张图片")

    dump_dir: Path | None = None
    if args.dump:
        dump_dir = Path(__file__).parent / "output" / "json"
        dump_dir.mkdir(parents=True, exist_ok=True)

    from paddleocr import PaddleOCRVL

    pipeline = PaddleOCRVL()                       # 官方默认：自动选设备 + 默认 pipeline 版本

    sessions: list[Slot] = []
    for image in images:
        image_sessions: list[Slot] = []
        block_count = 0
        messages: list[str] = []
        for blocks, width in predict_blocks(pipeline, image, dump_dir):
            block_count += len(blocks)
            page_sessions, page_warnings = build_sessions(blocks, width)
            image_sessions += page_sessions
            messages += page_warnings
        total = sum(len(slot.items) for slot in image_sessions)
        print(f"  {image.name}: {block_count} 块 -> {len(image_sessions)} 场, {total} 条节目")
        for message in messages:
            print(f"    ⚠️  {message}")
        sessions += image_sessions

    if dump_dir is not None:
        print(f"原始识别结果已保存到 {dump_dir}")

    records = to_records(sessions, only_targets=not args.all)
    if not records:
        sys.exit("没有匹配到含高峰或栾云平的节目，未生成 Excel")

    out_dir = Path(__file__).parent / "output"
    out_dir.mkdir(exist_ok=True)
    out_path = out_dir / f"节目单_{datetime.now():%Y%m%d_%H%M%S}.xlsx"
    write_excel(records, out_path)

    print(f"已生成 {out_path}（{len(records)} 条）")
    open_result(out_path)

    # 打开 Excel 和目录之后不结束：先问源图（默认不删），再问生成的 Excel（默认删）
    remove_inputs(images)
    remove_output(out_path)


if __name__ == "__main__":
    main()
