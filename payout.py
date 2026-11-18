#!/usr/bin/env python3
"""Объяснить выплату маркетплейса за период: вход → обработка → результат.

Вход: операции площадок за период (CSV) и выплаты, которые пришли продавцу (CSV).
Обработка: каждая строка проверяется по правилам; операции периода складываются
по видам; сумма сравнивается с выплатой.
Результат: по каждой выплате один из трёх ответов —
  ОБЪЯСНЕНО     операции дают ровно сумму выплаты; видно, из каких строк она сложилась;
  НЕ СХОДИТСЯ   операций файла не хватает, чтобы объяснить выплату, — ручной разбор;
  ОСТАНОВЛЕНО   строку не удалось разобрать, сумму не считаем.

Код выхода: 0 — все выплаты объяснены; 2 — есть необъяснённые или остановленные
(это честный ответ, а не сбой); 1 — запустить не удалось (нет файла, не те столбцы).

Только стандартная библиотека Python 3.9+.
"""

from __future__ import annotations

import argparse
import csv
import sys
from dataclasses import dataclass
from datetime import date
from decimal import Decimal, InvalidOperation
from enum import Enum
from pathlib import Path
from typing import Iterable, Optional, Sequence

KOPECK = Decimal("0.01")


class Marketplace(Enum):
    WB = "WB"
    OZON = "Ozon"


class Kind(Enum):
    """Вид операции. Порядок членов — порядок строк в отчёте."""

    SALE = "продажа"
    RETURN = "возврат"
    COMMISSION = "комиссия"
    LOGISTICS = "логистика"
    STORAGE = "хранение"
    PENALTY = "штраф"
    COMPENSATION = "компенсация"


# Начисления продавцу не бывают отрицательными, удержания — положительными.
INCOME = frozenset({Kind.SALE, Kind.COMPENSATION})
# Операции, которые без номера заказа не к чему привязать.
NEEDS_ORDER = frozenset({Kind.SALE, Kind.RETURN, Kind.COMMISSION, Kind.LOGISTICS})

OPERATION_COLUMNS = ("площадка", "дата", "заказ", "артикул", "вид", "сумма")
PAYOUT_COLUMNS = ("площадка", "с", "по", "выплата")


class Verdict(Enum):
    EXPLAINED = "ОБЪЯСНЕНО"
    MISMATCH = "НЕ СХОДИТСЯ"
    STOPPED = "ОСТАНОВЛЕНО"


class InputError(Exception):
    """Файл нельзя прочитать как вход: его нет или в нём не те столбцы."""


@dataclass(frozen=True)
class Operation:
    line: int
    marketplace: Marketplace
    day: date
    order: str
    sku: str
    kind: Kind
    amount: Decimal


@dataclass(frozen=True)
class Payout:
    line: int
    marketplace: Marketplace
    start: date
    end: date
    amount: Decimal

    def covers(self, marketplace: Marketplace, day: date) -> bool:
        return self.marketplace is marketplace and self.start <= day <= self.end


@dataclass(frozen=True)
class RowProblem:
    """Строка операций, которую не удалось разобрать.

    Площадка и дата заполнены, если их удалось прочитать: по ним видно, какую
    выплату строка останавливает. Не прочитаны — строка останавливает все
    выплаты, к которым могла относиться.
    """

    line: int
    reason: str
    marketplace: Optional[Marketplace] = None
    day: Optional[date] = None

    def blocks(self, payout: Payout) -> bool:
        if self.marketplace is not None and self.marketplace is not payout.marketplace:
            return False
        if self.day is not None and not payout.start <= self.day <= payout.end:
            return False
        return True


@dataclass(frozen=True)
class PayoutProblem:
    line: int
    reason: str


@dataclass(frozen=True)
class KindTotal:
    kind: Kind
    total: Decimal
    lines: tuple[int, ...]


@dataclass(frozen=True)
class Explanation:
    payout: Payout
    verdict: Verdict
    breakdown: tuple[KindTotal, ...]
    computed: Decimal
    problems: tuple[RowProblem, ...]


@dataclass(frozen=True)
class Report:
    explanations: tuple[Explanation, ...]
    payout_problems: tuple[PayoutProblem, ...]
    outside: tuple[Operation, ...]

    @property
    def all_explained(self) -> bool:
        return not self.payout_problems and all(
            e.verdict is Verdict.EXPLAINED for e in self.explanations
        )


# ---------- вход ----------


def _parse_enum(enum: type[Enum], raw: str, what: str):
    for member in enum:
        if member.value == raw:
            return member
    allowed = ", ".join(m.value for m in enum)
    raise ValueError(f"{what} «{raw}» не из списка: {allowed}")


def _parse_date(raw: str, what: str) -> date:
    try:
        return date.fromisoformat(raw)
    except ValueError:
        raise ValueError(f"{what} «{raw}» не в виде ГГГГ-ММ-ДД") from None


def _parse_money(raw: str, what: str) -> Decimal:
    try:
        value = Decimal(raw)
    except InvalidOperation:
        raise ValueError(f"{what} «{raw}» не число; дробная часть — через точку") from None
    if not value.is_finite() or value != value.quantize(KOPECK):
        raise ValueError(f"{what} «{raw}» — не сумма в рублях с копейками")
    return value


def _read_rows(path: Path, columns: Sequence[str]) -> Iterable[tuple[int, dict[str, str]]]:
    try:
        handle = path.open(encoding="utf-8-sig", newline="")
    except OSError as error:
        raise InputError(f"{path}: файл не открылся ({error.strerror})") from None
    with handle:
        reader = csv.DictReader(handle)
        header = tuple(reader.fieldnames or ())
        if header != tuple(columns):
            raise InputError(
                f"{path}: столбцы {', '.join(header) or '—'}; нужны {', '.join(columns)}"
            )
        for row in reader:
            if None in row:  # лишние ячейки в строке
                yield reader.line_num, {"__extra__": "1"}
                continue
            yield reader.line_num, {k: (v or "").strip() for k, v in row.items()}


def parse_operation(line: int, row: dict[str, str]) -> Operation | RowProblem:
    """Правила строки операций. Первое нарушенное правило — причина остановки."""
    if "__extra__" in row:
        return RowProblem(line, "в строке больше ячеек, чем столбцов")
    if any(v == "" for k, v in row.items() if k not in ("заказ", "артикул")):
        return RowProblem(line, "не заполнены площадка, дата, вид или сумма")
    try:
        marketplace = _parse_enum(Marketplace, row["площадка"], "площадка")
    except ValueError as error:
        return RowProblem(line, str(error))
    try:
        day = _parse_date(row["дата"], "дата")
    except ValueError as error:
        return RowProblem(line, str(error), marketplace)
    try:
        kind = _parse_enum(Kind, row["вид"], "вид")
        amount = _parse_money(row["сумма"], "сумма")
    except ValueError as error:
        return RowProblem(line, str(error), marketplace, day)
    if kind in INCOME and amount < 0:
        return RowProblem(line, f"{kind.value} с минусом: начисление не бывает удержанием", marketplace, day)
    if kind not in INCOME and amount > 0:
        return RowProblem(line, f"{kind.value} с плюсом: удержание не бывает начислением", marketplace, day)
    if kind in NEEDS_ORDER and not row["заказ"]:
        return RowProblem(line, f"{kind.value} без номера заказа", marketplace, day)
    return Operation(line, marketplace, day, row["заказ"], row["артикул"], kind, amount)


def parse_payout(line: int, row: dict[str, str]) -> Payout | PayoutProblem:
    if "__extra__" in row:
        return PayoutProblem(line, "в строке больше ячеек, чем столбцов")
    try:
        marketplace = _parse_enum(Marketplace, row["площадка"], "площадка")
        start = _parse_date(row["с"], "начало периода")
        end = _parse_date(row["по"], "конец периода")
        amount = _parse_money(row["выплата"], "выплата")
    except ValueError as error:
        return PayoutProblem(line, str(error))
    if start > end:
        return PayoutProblem(line, "период начинается позже, чем заканчивается")
    return Payout(line, marketplace, start, end, amount)


def read_operations(path: Path) -> tuple[list[Operation], list[RowProblem]]:
    operations: list[Operation] = []
    problems: list[RowProblem] = []
    for line, row in _read_rows(path, OPERATION_COLUMNS):
        parsed = parse_operation(line, row)
        (operations if isinstance(parsed, Operation) else problems).append(parsed)
    return operations, problems


def read_payouts(path: Path) -> tuple[list[Payout], list[PayoutProblem]]:
    payouts: list[Payout] = []
    problems: list[PayoutProblem] = []
    for line, row in _read_rows(path, PAYOUT_COLUMNS):
        parsed = parse_payout(line, row)
        (payouts if isinstance(parsed, Payout) else problems).append(parsed)
    # Пересекающиеся периоды одной площадки посчитали бы одну операцию дважды.
    overlapping: set[int] = set()
    for i, a in enumerate(payouts):
        for b in payouts[i + 1 :]:
            if a.marketplace is b.marketplace and a.start <= b.end and b.start <= a.end:
                overlapping.update((a.line, b.line))
    for p in payouts:
        if p.line in overlapping:
            others = sorted(overlapping - {p.line})
            problems.append(PayoutProblem(p.line, f"период пересекается с выплатой в строке {', '.join(map(str, others))}"))
    payouts = [p for p in payouts if p.line not in overlapping]
    problems.sort(key=lambda p: p.line)
    return payouts, problems


# ---------- обработка ----------


def explain(payout: Payout, operations: Sequence[Operation], problems: Sequence[RowProblem]) -> Explanation:
    blocking = tuple(p for p in problems if p.blocks(payout))
    if blocking:
        return Explanation(payout, Verdict.STOPPED, (), Decimal(0), blocking)
    mine = [op for op in operations if payout.covers(op.marketplace, op.day)]
    breakdown = tuple(
        KindTotal(kind, sum((op.amount for op in ops), Decimal(0)), tuple(op.line for op in ops))
        for kind in Kind
        for ops in [[op for op in mine if op.kind is kind]]
        if ops
    )
    computed = sum((k.total for k in breakdown), Decimal(0))
    verdict = Verdict.EXPLAINED if mine and computed == payout.amount else Verdict.MISMATCH
    return Explanation(payout, verdict, breakdown, computed, ())


def build_report(operations_path: Path, payouts_path: Path) -> Report:
    operations, row_problems = read_operations(operations_path)
    payouts, payout_problems = read_payouts(payouts_path)
    explanations = tuple(explain(p, operations, row_problems) for p in payouts)
    outside = tuple(
        op for op in operations if not any(p.covers(op.marketplace, op.day) for p in payouts)
    )
    return Report(explanations, tuple(payout_problems), outside)


# ---------- результат ----------


def money(value: Decimal, signed: bool = False) -> str:
    sign = "−" if value < 0 else ("+" if signed and value > 0 else "")
    whole, frac = f"{abs(value).quantize(KOPECK):.2f}".split(".")
    groups = []
    while len(whole) > 3:
        groups.insert(0, whole[-3:])
        whole = whole[:-3]
    groups.insert(0, whole)
    return f"{sign}{' '.join(groups)},{frac} ₽"


def lines_ref(lines: Sequence[int]) -> str:
    word = "строка" if len(lines) == 1 else "строки"
    return f"{word} {', '.join(map(str, lines))}"


def plural_rows(n: int) -> str:
    if n % 10 == 1 and n % 100 != 11:
        return f"{n} строка"
    if n % 10 in (2, 3, 4) and n % 100 not in (12, 13, 14):
        return f"{n} строки"
    return f"{n} строк"


def plural_ops(n: int) -> str:
    if n % 10 == 1 and n % 100 != 11:
        return f"{n} операция"
    if n % 10 in (2, 3, 4) and n % 100 not in (12, 13, 14):
        return f"{n} операции"
    return f"{n} операций"


def render(report: Report) -> str:
    out: list[str] = []
    for e in report.explanations:
        p = e.payout
        out.append(
            f"{p.marketplace.value} · {p.start:%d.%m.%Y}–{p.end:%d.%m.%Y} · выплата {money(p.amount)}"
        )
        if e.verdict is Verdict.STOPPED:
            out.append(f"{e.verdict.value}: не разобрано строк — {len(e.problems)}, сумму не считаю.")
            out.extend(f"  строка {pr.line}: {pr.reason}" for pr in e.problems)
            out.append("")
            continue
        count = sum(len(k.lines) for k in e.breakdown)
        if e.verdict is Verdict.EXPLAINED:
            out.append(f"{e.verdict.value}: {plural_ops(count)} периода дают ровно сумму выплаты.")
        elif count == 0:
            out.append(f"{e.verdict.value}: за период нет ни одной операции — ручной разбор.")
        else:
            gap = p.amount - e.computed
            side = "больше" if gap > 0 else "меньше"
            out.append(
                f"{e.verdict.value}: операции дают {money(e.computed)}, выплата {side} на {money(abs(gap))}."
            )
            out.append("  Причину по этим строкам назвать нельзя — ручной разбор.")
        for k in e.breakdown:
            out.append(f"  {k.kind.value:<12}{money(k.total, signed=True):>14}   {lines_ref(k.lines)}")
        if e.breakdown:
            out.append(f"  {'итого':<12}{money(e.computed):>14}")
        out.append("")
    for pp in report.payout_problems:
        out.append(f"{Verdict.STOPPED.value}: выплата в строке {pp.line} не разобрана — {pp.reason}.")
        out.append("")
    if report.outside:
        lines = sorted(op.line for op in report.outside)
        out.append(f"Вне периодов выплат: {plural_rows(len(lines))} ({', '.join(map(str, lines))}) — в расчёт не вошли.")
    return "\n".join(out).rstrip() + "\n"


def main(argv: Optional[Sequence[str]] = None) -> int:
    parser = argparse.ArgumentParser(
        description="Объяснить выплату маркетплейса за период по операциям площадки."
    )
    parser.add_argument("operations", type=Path, help="CSV операций: " + ",".join(OPERATION_COLUMNS))
    parser.add_argument("payouts", type=Path, help="CSV выплат: " + ",".join(PAYOUT_COLUMNS))
    args = parser.parse_args(argv)
    try:
        report = build_report(args.operations, args.payouts)
    except InputError as error:
        print(f"Не удалось: {error}", file=sys.stderr)
        return 1
    sys.stdout.write(render(report))
    return 0 if report.all_explained else 2


if __name__ == "__main__":
    if hasattr(sys.stdout, "reconfigure"):
        sys.stdout.reconfigure(encoding="utf-8")
    sys.exit(main())
