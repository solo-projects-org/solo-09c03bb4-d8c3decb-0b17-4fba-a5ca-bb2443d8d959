"""换账交割：用两张旧账余额表核准新期初。

新旧账并行期间，财务先后取两个已入账批号，各导出一份**全店累计净退款表**
（每店一行，整数分；未列出的门店在该批视为零）。对每张表，把“截至该批的
已入账变动”从表内累计额中扣掉，逐店推回期初：

    期初(门店) = 表内累计净退款(门店) − Σ 已入账变动(门店, 批号 1..交割批号)

两张表推得的期初**完全一致**时，才把这套期初保存为新的期初版本并立即启用；
任何一家门店不一致，或文件本身有误，都保持原期初不变。推算期间补账与核查
照常进行：交割只读取“已入账”批次，补账中/失败的批次不参与推算。

期初版本保存后不可变。每次核查在开始取数时固定使用当时的期初版本与已入账
水位；旧核查仍按原记录（原期初版本）查看。
"""

from __future__ import annotations

import csv
import io
from dataclasses import dataclass

from .ledger import posted_watermark
from .reconcile import LedgerIntegrityError
from .util import ValidationError, parse_amount, parse_store, utcnow

MAX_FILE_BYTES = 4 * 1024 * 1024
MAX_ROWS = 50_000
# 不一致时页面最多列出的门店条数，避免超大文件撑爆页面。
MAX_MISMATCH_ROWS = 500

# 列名别名，比较前统一小写并去掉首尾空白。
STORE_ALIASES = ("store", "store_code", "门店", "门店编号")
AMOUNT_ALIASES = (
    "net_refund",
    "amount",
    "net_refund_cents",
    "cumulative_net_refund",
    "累计净退款",
    "累计净退款(分)",
    "净退款额",
    "净退款额(分)",
)


@dataclass(frozen=True)
class Opening:
    """一个已启用的期初版本；balances 只存非零门店，按门店编码排序。"""

    id: int
    seq_a: int
    seq_b: int
    created_at: str
    balances: tuple[tuple[str, int], ...]

    @property
    def balances_dict(self) -> dict[str, int]:
        return dict(self.balances)


@dataclass(frozen=True)
class Mismatch:
    store: str
    opening_a: int
    opening_b: int


@dataclass(frozen=True)
class HandoverEvaluation:
    seq_a: int
    seq_b: int
    opening_a: dict[str, int]
    opening_b: dict[str, int]
    mismatches: tuple[Mismatch, ...]

    @property
    def consistent(self) -> bool:
        return not self.mismatches


def _pick_column(header: list[str], aliases: tuple[str, ...], label: str) -> int:
    normalized = [h.strip().lower() for h in header]
    hits = sorted({normalized.index(alias) for alias in aliases if alias in normalized})
    if not hits:
        raise ValidationError(
            f"CSV 缺少“{label}”列；可接受的列名：{'、'.join(aliases)}"
        )
    if len(hits) > 1:
        names = "、".join(header[i].strip() for i in hits)
        raise ValidationError(
            f"CSV 中有多列都可作为“{label}”列（{names}），请只保留一列"
        )
    return hits[0]


def parse_balance_csv(data: bytes) -> dict[str, int]:
    """解析一份全店累计净退款表：每店一行，金额为整数分。

    UTF-8（可带 BOM）。必须含门店列与累计净退款列；同一门店不可重复出现。
    返回 {门店: 累计净退款分}。
    """
    if not data:
        raise ValidationError("上传的文件为空")
    if len(data) > MAX_FILE_BYTES:
        raise ValidationError(
            f"文件超过 {MAX_FILE_BYTES // (1024 * 1024)} MiB 上限"
        )

    try:
        text = data.decode("utf-8-sig")
    except UnicodeDecodeError as exc:
        raise ValidationError("文件必须是 UTF-8 编码的 CSV") from exc

    try:
        rows = list(csv.reader(io.StringIO(text)))
    except csv.Error as exc:
        raise ValidationError(f"CSV 解析失败：{exc}") from exc

    while rows and not any(cell.strip() for cell in rows[-1]):
        rows.pop()
    if not rows:
        raise ValidationError("CSV 中没有数据")

    header = rows[0]
    store_col = _pick_column(header, STORE_ALIASES, "门店")
    amount_col = _pick_column(header, AMOUNT_ALIASES, "累计净退款")
    width = max(store_col, amount_col) + 1

    table: dict[str, int] = {}
    for line_no, row in enumerate(rows[1:], start=2):
        if not row or not any(cell.strip() for cell in row):
            continue
        if len(row) < width:
            row = row + [""] * (width - len(row))
        store = parse_store(row[store_col], f"第 {line_no} 行门店")
        amount = parse_amount(row[amount_col], f"第 {line_no} 行累计净退款")
        if store in table:
            raise ValidationError(f"第 {line_no} 行：门店 {store!r} 在表中重复出现")
        table[store] = amount
        if len(table) > MAX_ROWS:
            raise ValidationError(f"数据行数超过上限 {MAX_ROWS}")

    if not table:
        raise ValidationError("CSV 中没有任何数据行")
    return table


def parse_handover_seqs(conn, raw_a: str, raw_b: str) -> tuple[int, int]:
    """校验先后两个交割批号：都是已入账批号且严格先后有序。"""
    def _parse(raw: str, label: str) -> int:
        text = (str(raw) if raw is not None else "").strip()
        if not text.isdigit():
            raise ValidationError(f"{label}必须是正整数批号，收到：{raw!r}")
        return int(text)

    seq_a = _parse(raw_a, "先交割批号")
    seq_b = _parse(raw_b, "后交割批号")
    if seq_a < 1 or seq_b < 1:
        raise ValidationError("交割批号必须不小于 1（第 0 批是期初，不是已入账批次）")
    if seq_a >= seq_b:
        raise ValidationError(
            f"两个交割批号必须先后有序（先 {seq_a} 应小于后 {seq_b}）"
        )
    watermark = posted_watermark(conn)
    if seq_b > watermark:
        raise ValidationError(
            f"交割批号 {seq_b} 超出当前已入账水位 {watermark}，请刷新后重选"
        )
    return seq_a, seq_b


def _check_contiguous(conn, seq: int) -> None:
    row = conn.execute(
        "SELECT COUNT(*) AS n FROM batches "
        "WHERE status = 'posted' AND seq IS NOT NULL AND seq <= ?",
        (seq,),
    ).fetchone()
    if int(row["n"]) != seq:
        raise LedgerIntegrityError(f"已入账批号在 1–{seq} 内不连续，无法推算期初")


def _posted_delta_sums(conn, seq: int) -> dict[str, int]:
    rows = conn.execute(
        """
        SELECT d.store_code, SUM(d.delta_cents) AS total
          FROM batches b
          JOIN batch_deltas d ON d.batch_id = b.id
         WHERE b.status = 'posted' AND b.seq IS NOT NULL AND b.seq <= ?
         GROUP BY d.store_code
        """,
        (seq,),
    ).fetchall()
    return {row["store_code"]: int(row["total"]) for row in rows}


def derive_opening(conn, seq: int, table: dict[str, int]) -> dict[str, int]:
    """用一张截至第 ``seq`` 批的累计表推回期初。

    期初(门店) = 表内累计(门店) − 截至该批的已入账变动合计；表内未列出的门店
    在该批视为零。返回覆盖全部门店（含推算为 0 的）的期初字典。
    """
    _check_contiguous(conn, seq)
    deltas = _posted_delta_sums(conn, seq)
    return {
        store: table.get(store, 0) - deltas.get(store, 0)
        for store in set(table) | set(deltas)
    }


def evaluate_handover(
    conn, seq_a: int, seq_b: int, table_a: dict[str, int], table_b: dict[str, int]
) -> HandoverEvaluation:
    """分别推回期初并逐店比对；不一致的门店按编码排序列出。"""
    opening_a = derive_opening(conn, seq_a, table_a)
    opening_b = derive_opening(conn, seq_b, table_b)
    mismatches = tuple(
        Mismatch(store, opening_a.get(store, 0), opening_b.get(store, 0))
        for store in sorted(set(opening_a) | set(opening_b))
        if opening_a.get(store, 0) != opening_b.get(store, 0)
    )
    return HandoverEvaluation(seq_a, seq_b, opening_a, opening_b, mismatches)


def create_opening(conn, seq_a: int, seq_b: int, opening: dict[str, int]) -> Opening:
    """把推算一致的期初保存为新版本并启用（只落库非零门店）。"""
    nonzero = sorted((store, amount) for store, amount in opening.items() if amount != 0)
    conn.execute("BEGIN IMMEDIATE")
    try:
        cur = conn.execute(
            "INSERT INTO openings(created_at, seq_a, seq_b, store_count, total_cents) "
            "VALUES (?, ?, ?, ?, ?)",
            (
                utcnow(),
                seq_a,
                seq_b,
                len(nonzero),
                sum(amount for _, amount in nonzero),
            ),
        )
        opening_id = int(cur.lastrowid)
        conn.executemany(
            "INSERT INTO opening_balances(opening_id, store_code, amount_cents) "
            "VALUES (?, ?, ?)",
            [(opening_id, store, amount) for store, amount in nonzero],
        )
    except BaseException:
        conn.rollback()
        raise
    else:
        conn.commit()
    saved = get_opening(conn, opening_id)
    assert saved is not None
    return saved


def _row_to_opening(conn, row) -> Opening:
    balances = conn.execute(
        "SELECT store_code, amount_cents FROM opening_balances "
        "WHERE opening_id = ? ORDER BY store_code",
        (int(row["id"]),),
    ).fetchall()
    return Opening(
        id=int(row["id"]),
        seq_a=int(row["seq_a"]),
        seq_b=int(row["seq_b"]),
        created_at=row["created_at"],
        balances=tuple((r["store_code"], int(r["amount_cents"])) for r in balances),
    )


def active_opening(conn) -> Opening | None:
    """当前启用的期初版本（最新一个）；从未交割过时为 None（零期初）。"""
    row = conn.execute("SELECT * FROM openings ORDER BY id DESC LIMIT 1").fetchone()
    return None if row is None else _row_to_opening(conn, row)


def get_opening(conn, opening_id: int) -> Opening | None:
    row = conn.execute(
        "SELECT * FROM openings WHERE id = ?", (opening_id,)
    ).fetchone()
    return None if row is None else _row_to_opening(conn, row)
