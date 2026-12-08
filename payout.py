#!/usr/bin/env python3
"""Объяснить выплату маркетплейса за период: вход → обработка → результат.

Вход: операции площадок за период (CSV) и выплаты, которые пришли продавцу (CSV).
Обработка: каждая строка проверяется по правилам; операции периода складываются
по видам; сумма сравнивается с выплатой.
Результат: по каждой выплате один из трёх ответов —
  ОБЪЯСНЕНО     операции дают ровно сумму выплаты; видно, из каких строк она сложилась;
  НЕ СХОДИТСЯ   операций файла не хватает, чтобы объяснить выплату, — ручной разбор;
  ОСТАНОВЛЕНО   строку или выплату не удалось разобрать, сумма не считается.

Код выхода: 0 — все выплаты объяснены без замечаний; 2 — есть что проверить;
1 — запустить не удалось (аргументы, файл, столбцы или кодировка).

Только стандартная библиотека Python 3.9+.
"""

from __future__ import annotations

import argparse
import csv
import re
import sys
from dataclasses import dataclass
from datetime import date
from decimal import Decimal
from enum import Enum
from pathlib import Path
from typing import Iterator, Optional, Sequence, TypeVar

E = TypeVar("E", bound=Enum)
KOPECK = Decimal("0.01")
MONEY = re.compile(r"-?(?:\d+|\d{1,3}(?:[ \u00a0\u202f]\d{3})+)(?:[.,]\d{1,2})?")
MONEY_NORMALIZATION = str.maketrans({",": ".", " ": None, "\u00a0": None, "\u202f": None})
ISO_DATE = re.compile(r"[0-9]{4}-[0-9]{2}-[0-9]{2}")
RU_DATE = re.compile(r"([0-9]{2})\.([0-9]{2})\.([0-9]{4})")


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
# Операции, которые без заказа и артикула не к чему привязать.
NEEDS_ORDER = frozenset({Kind.SALE, Kind.RETURN, Kind.COMMISSION, Kind.LOGISTICS})

OPERATION_COLUMNS = ("площадка", "дата", "заказ", "артикул", "вид", "сумма")
PAYOUT_COLUMNS = ("площадка", "с", "по", "выплата")


class Verdict(Enum):
    EXPLAINED = "ОБЪЯСНЕНО"
    MISMATCH = "НЕ СХОДИТСЯ"
    STOPPED = "ОСТАНОВЛЕНО"


class InputError(Exception):
    """Файл нельзя прочитать как вход: его нет, в нём не те столбцы или не та кодировка."""


class ColumnsError(InputError):
    def __init__(self, path: Path, header: tuple[str, ...], columns: Sequence[str]) -> None:
        super().__init__(f"{path}: {_columns_problem(header, columns)}")
        self.header = header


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

    def overlaps(self, other: Payout) -> bool:
        return (
            self.marketplace is other.marketplace
            and self.start <= other.end
            and other.start <= self.end
        )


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
    stops: tuple[str, ...]  # причины остановки, по одной на строку отчёта
    coincident_lines: tuple[tuple[int, ...], ...] = ()


@dataclass(frozen=True)
class Report:
    explanations: tuple[Explanation, ...]
    payout_problems: tuple[PayoutProblem, ...]
    outside: tuple[int, ...]  # разобранные строки вне всех периодов
    unparsed_outside: tuple[RowProblem, ...]  # неразобранные строки, не задевшие ни одну выплату

    @property
    def all_explained(self) -> bool:
        return (
            bool(self.explanations)
            and not self.payout_problems
            and all(e.verdict is Verdict.EXPLAINED and not e.coincident_lines for e in self.explanations)
        )


# ---------- вход ----------


class Malformed:
    """Строка CSV, в которой ячеек больше или меньше, чем столбцов в заголовке."""

    def __init__(self, reason: str) -> None:
        self.reason = reason


def _parse_enum(enum: type[E], raw: str, what: str) -> E:
    """Значение из списка без учёта регистра: «wb» и «WB», «Продажа» и «продажа» — одно и то же."""
    for member in enum:
        if member.value.casefold() == raw.casefold():
            return member
    allowed = ", ".join(m.value for m in enum)
    raise ValueError(f"{what} «{raw}» не из списка: {allowed}")


def _parse_date(raw: str, what: str) -> date:
    try:
        if ISO_DATE.fullmatch(raw):
            return date.fromisoformat(raw)
        russian = RU_DATE.fullmatch(raw)
        if russian:
            day, month, year = russian.groups()
            return date(int(year), int(month), int(day))
    except ValueError:
        pass
    raise ValueError(f"{what} «{raw}» не дата в формате ГГГГ-ММ-ДД или ДД.ММ.ГГГГ")


def _parse_money(raw: str, what: str) -> Decimal:
    if not MONEY.fullmatch(raw):
        raise ValueError(
            f"{what} «{raw}» не сумма: например, 1884,63, 1 884.63 или -747,50. "
            "После точки или запятой до двух цифр, пробелы только между группами по три цифры"
        )
    return Decimal(raw.translate(MONEY_NORMALIZATION))


def _required(row: dict[str, str], key: str, missing: str) -> str:
    if not row[key]:
        raise ValueError(missing)
    return row[key]


def _csv_header(first_line: str) -> tuple[str, tuple[str, ...], int]:
    # Только шапка определяет разделитель: запятая в сумме на выбор не влияет.
    tokens = re.finditer(r'"(?:[^"]|"")*"|([;,])', first_line)
    delimiter = next((token[1] for token in tokens if token[1]), ",")
    cells = next(csv.reader([first_line], delimiter=delimiter))
    header = tuple(cell.strip().casefold() for cell in cells)
    end = len(header)
    while end and not header[end - 1]:
        end -= 1
    return delimiter, header[:end], len(header)


def _columns_problem(header: tuple[str, ...], columns: Sequence[str]) -> str:
    missing = [column for column in columns if column not in header]
    extra: list[str] = []
    seen: set[str] = set()
    for column in header:
        if column not in columns or column in seen:
            extra.append(column or "(без названия)")
        seen.add(column)
    if missing or extra:
        return (
            f"не хватает столбцов: {', '.join(missing) or 'нет'}. "
            f"Лишние столбцы: {', '.join(extra) or 'нет'}"
        )
    return f"поставьте столбцы в таком порядке: {', '.join(columns)}"


def _read_rows(path: Path, columns: Sequence[str]) -> Iterator[tuple[int, dict[str, str] | Malformed]]:
    try:
        handle = path.open(encoding="utf-8-sig", newline="")
    except OSError as error:
        raise InputError(f"{path}: файл не открылся ({error.strerror})") from None
    try:
        with handle:
            delimiter, header, width = _csv_header(handle.readline())
            if header != tuple(columns):
                raise ColumnsError(path, header, columns)
            reader = csv.reader(handle, delimiter=delimiter)
            for cells in reader:
                line = reader.line_num + 1
                if not cells:
                    continue
                if len(cells) > width:
                    yield line, Malformed("в строке больше ячеек, чем столбцов")
                elif len(cells) < len(header):
                    yield line, Malformed("в строке меньше ячеек, чем столбцов")
                elif any(cell.strip() for cell in cells[len(header):]):
                    yield line, Malformed("заполнена ячейка в столбце без названия")
                else:
                    yield line, {key: value.strip() for key, value in zip(header, cells)}
    except UnicodeDecodeError:
        raise InputError(f"{path}: файл не в кодировке UTF-8 — сохраните его как «CSV UTF-8»") from None
    except csv.Error as error:
        raise InputError(f"{path}: CSV не разобран ({error})") from None


def parse_operation(line: int, row: dict[str, str] | Malformed) -> Operation | RowProblem:
    """Правила строки операций. Первое нарушенное правило — причина остановки.

    Поля читаются по порядку: площадка, дата, вид, сумма. Всё, что прочитано до
    нарушения, сохраняется в RowProblem — так строка останавливает только свои выплаты.
    """
    if isinstance(row, Malformed):
        return RowProblem(line, row.reason)
    marketplace: Optional[Marketplace] = None
    day: Optional[date] = None
    try:
        marketplace = _parse_enum(Marketplace, _required(row, "площадка", "не заполнена площадка"), "площадка")
        day = _parse_date(_required(row, "дата", "не заполнена дата"), "дата")
        kind = _parse_enum(Kind, _required(row, "вид", "не заполнен вид"), "вид")
        amount = _parse_money(_required(row, "сумма", "не заполнена сумма"), "сумма")
    except ValueError as error:
        return RowProblem(line, str(error), marketplace, day)
    if kind in INCOME and amount < 0:
        return RowProblem(line, f"{kind.value} с минусом: начисление не бывает удержанием", marketplace, day)
    if kind not in INCOME and amount > 0:
        return RowProblem(line, f"{kind.value} без минуса: удержание не бывает начислением", marketplace, day)
    if kind in NEEDS_ORDER and not row["заказ"]:
        return RowProblem(line, f"{kind.value} без номера заказа", marketplace, day)
    if kind in NEEDS_ORDER and not row["артикул"]:
        return RowProblem(line, f"{kind.value} без артикула", marketplace, day)
    return Operation(line, marketplace, day, row["заказ"], row["артикул"], kind, amount)


def parse_payout(line: int, row: dict[str, str] | Malformed) -> Payout | PayoutProblem:
    if isinstance(row, Malformed):
        return PayoutProblem(line, row.reason)
    try:
        marketplace = _parse_enum(Marketplace, _required(row, "площадка", "не заполнена площадка"), "площадка")
        start = _parse_date(_required(row, "с", "не заполнено начало периода"), "начало периода")
        end = _parse_date(_required(row, "по", "не заполнен конец периода"), "конец периода")
        amount = _parse_money(_required(row, "выплата", "не заполнена выплата"), "выплата")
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
        if isinstance(parsed, Operation):
            operations.append(parsed)
        else:
            problems.append(parsed)
    return operations, problems


def read_payouts(path: Path) -> tuple[list[Payout], list[PayoutProblem]]:
    payouts: list[Payout] = []
    problems: list[PayoutProblem] = []
    for line, row in _read_rows(path, PAYOUT_COLUMNS):
        parsed = parse_payout(line, row)
        if isinstance(parsed, Payout):
            payouts.append(parsed)
        else:
            problems.append(parsed)
    return payouts, problems


# ---------- обработка ----------


def _coincident_lines(operations: Sequence[Operation]) -> tuple[tuple[int, ...], ...]:
    groups: dict[tuple[Marketplace, date, str, str, Kind, Decimal], list[int]] = {}
    for op in operations:
        fields = (op.marketplace, op.day, op.order, op.sku, op.kind, op.amount)
        groups.setdefault(fields, []).append(op.line)
    return tuple(tuple(lines) for lines in groups.values() if len(lines) > 1)


def explain(
    payout: Payout,
    payouts: Sequence[Payout],
    operations: Sequence[Operation],
    problems: Sequence[RowProblem],
) -> Explanation:
    stops: list[str] = []
    # Пересекающиеся периоды одной площадки посчитали бы одну операцию дважды.
    others = [p.line for p in payouts if p is not payout and p.overlaps(payout)]
    if others:
        whom = "выплатой в строке" if len(others) == 1 else "выплатами в строках"
        stops.append(f"период пересекается с {whom} {line_numbers(others)}")
    stops += [f"строка {pr.line}: {pr.reason}" for pr in problems if pr.blocks(payout)]
    if stops:
        return Explanation(payout, Verdict.STOPPED, (), Decimal(0), tuple(stops))
    mine = [op for op in operations if payout.covers(op.marketplace, op.day)]
    breakdown = tuple(
        KindTotal(kind, sum((op.amount for op in ops), Decimal(0)), tuple(op.line for op in ops))
        for kind in Kind
        for ops in [[op for op in mine if op.kind is kind]]
        if ops
    )
    computed = sum((k.total for k in breakdown), Decimal(0))
    verdict = Verdict.EXPLAINED if mine and computed == payout.amount else Verdict.MISMATCH
    return Explanation(payout, verdict, breakdown, computed, (), _coincident_lines(mine))


def build_report(operations_path: Path, payouts_path: Path) -> Report:
    try:
        operations, row_problems = read_operations(operations_path)
    except ColumnsError as error:
        if error.header == PAYOUT_COLUMNS and _has_operations_header(payouts_path):
            raise InputError("похоже, файлы перепутаны местами: первым — операции, вторым — выплаты") from None
        raise
    payouts, payout_problems = read_payouts(payouts_path)
    explanations = tuple(explain(p, payouts, operations, row_problems) for p in payouts)
    outside = tuple(
        op.line for op in operations if not any(p.covers(op.marketplace, op.day) for p in payouts)
    )
    unparsed_outside = tuple(pr for pr in row_problems if not any(pr.blocks(p) for p in payouts))
    return Report(explanations, tuple(payout_problems), outside, unparsed_outside)


def _has_operations_header(path: Path) -> bool:
    try:
        with path.open(encoding="utf-8-sig", newline="") as handle:
            _, header, _ = _csv_header(handle.readline())
    except (OSError, UnicodeDecodeError, csv.Error):
        return False
    return header == OPERATION_COLUMNS


# ---------- результат ----------


def plural(n: int, one: str, few: str, many: str) -> str:
    if n % 10 == 1 and n % 100 != 11:
        return one
    if n % 10 in (2, 3, 4) and n % 100 not in (12, 13, 14):
        return few
    return many


def money(value: Decimal, signed: bool = False) -> str:
    sign = "−" if value < 0 else ("+" if signed and value > 0 else "")
    whole, frac = f"{abs(value).quantize(KOPECK):.2f}".split(".")
    groups = []
    while len(whole) > 3:
        groups.insert(0, whole[-3:])
        whole = whole[:-3]
    groups.insert(0, whole)
    return f"{sign}{' '.join(groups)},{frac} ₽"


def line_numbers(lines: Sequence[int], *, last_with_and: bool = False) -> str:
    if len(lines) > 12:
        remaining = f"{len(lines) - 10:,}".replace(",", " ")
        return f"{', '.join(map(str, lines[:10]))} и ещё {remaining}"
    if last_with_and and len(lines) > 1:
        return f"{', '.join(map(str, lines[:-1]))} и {lines[-1]}"
    return ", ".join(map(str, lines))


def lines_ref(lines: Sequence[int]) -> str:
    # Перед списком номеров нет числа, поэтому форма зависит только от того, один номер или больше.
    return f"{'строка' if len(lines) == 1 else 'строки'} {line_numbers(lines)}"


def render(report: Report) -> str:
    out: list[str] = []
    if not report.explanations and not report.payout_problems:
        out += ["В файле выплат нет ни одной выплаты — объяснять нечего.", ""]
    for e in report.explanations:
        p = e.payout
        out.append(
            f"{p.marketplace.value} · {p.start:%d.%m.%Y}–{p.end:%d.%m.%Y} · выплата {money(p.amount)}"
        )
        if e.verdict is Verdict.STOPPED:
            out.append(f"{e.verdict.value} — сумму не считаю:")
            out.extend(f"  {reason}" for reason in e.stops)
            out.append("")
            continue
        n = sum(len(k.lines) for k in e.breakdown)
        if e.verdict is Verdict.EXPLAINED:
            ops = plural(n, "операция периода даёт", "операции периода дают", "операций периода дают")
            out.append(f"{e.verdict.value}: {f'{n:,}'.replace(',', ' ')} {ops} ровно сумму выплаты.")
        elif n == 0:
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
        for lines in e.coincident_lines:
            out.append(
                f"  совпадают во всех полях: строки {line_numbers(lines, last_with_and=True)}"
                " — проверьте, не дубль ли выгрузки"
            )
        out.append("")
    for pp in report.payout_problems:
        out.append(f"{Verdict.STOPPED.value} — выплата в строке {pp.line} не разобрана: {pp.reason}.")
        out.append("")
    if report.outside:
        verb = "не вошла" if len(report.outside) == 1 else "не вошли"
        out.append(f"Вне периодов выплат, в расчёт {verb}: {lines_ref(report.outside)}.")
    if report.unparsed_outside:
        verb = "не разобрана" if len(report.unparsed_outside) == 1 else "не разобраны"
        out.append(f"Вне периодов выплат, {verb}:")
        out.extend(f"  строка {pr.line}: {pr.reason}" for pr in report.unparsed_outside)
    return "\n".join(out).rstrip() + "\n"


class PayoutArgumentParser(argparse.ArgumentParser):
    def error(self, message: str) -> None:
        self.exit(1, (
            "Не удалось запустить: укажите два файла CSV, первым — операции, вторым — выплаты.\n"
            "Запуск: python3 payout.py ОПЕРАЦИИ ВЫПЛАТЫ\n"
            "Пример: python3 payout.py examples/week/operations.csv examples/week/payouts.csv\n"
        ))


def main(argv: Optional[Sequence[str]] = None) -> int:
    parser = PayoutArgumentParser(description="Объяснить выплату маркетплейса за период по операциям площадки.")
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
    # Консоль Windows по умолчанию не в UTF-8: без этого кириллица в выводе ломается.
    for stream in (sys.stdout, sys.stderr):
        if hasattr(stream, "reconfigure"):
            stream.reconfigure(encoding="utf-8")
    sys.exit(main())
