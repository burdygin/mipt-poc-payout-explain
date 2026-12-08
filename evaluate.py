"""Сверить ответы PoC с заранее размеченными выплатами."""

from __future__ import annotations

import sys
from collections import Counter
from dataclasses import dataclass
from datetime import date
from decimal import Decimal, InvalidOperation
from pathlib import Path
from typing import Optional, Sequence

from payout import (
    OPERATION_COLUMNS,
    PAYOUT_COLUMNS,
    InputError,
    Malformed,
    Marketplace,
    PayoutProblem,
    Verdict,
    _parse_date,
    _read_rows,
    build_report,
)

LABEL_COLUMNS = ("случай", "площадка", "с", "по", "ожидание")
PayoutKey = tuple[Marketplace, date, date]


@dataclass(frozen=True)
class Comparison:
    case: str
    payout: PayoutKey | PayoutProblem
    expected: Optional[Verdict]
    actual: Optional[Verdict]
    baseline: Optional[Verdict] = None

    @property
    def correct(self) -> bool:
        return self.expected is not None and self.expected is self.actual

    @property
    def false_explained(self) -> bool:
        return self.actual is Verdict.EXPLAINED and self.expected in (Verdict.MISMATCH, Verdict.STOPPED)

    def row(self) -> tuple[str, ...]:
        if isinstance(self.payout, PayoutProblem):
            market, period = "—", f"строка {self.payout.line}: {self.payout.reason}"
        else:
            marketplace, start, end = self.payout
            market, period = marketplace.value, f"{start:%d.%m.%Y}–{end:%d.%m.%Y}"
        return (
            self.case,
            market,
            period,
            self.expected.value if self.expected else "нет разметки",
            self.actual.value if self.actual else "нет выплаты",
            "✓" if self.correct else "✗",
            self.baseline.value if self.baseline else "—",
        )


def read_labels(path: Path) -> dict[str, dict[PayoutKey, Verdict]]:
    cases: dict[str, dict[PayoutKey, Verdict]] = {}
    for line, row in _read_rows(path, LABEL_COLUMNS):
        if isinstance(row, Malformed):
            raise InputError(f"{path}, строка {line}: {row.reason}")
        case = row["случай"]
        if not case or case in (".", "..") or Path(case).name != case:
            raise InputError(f"{path}, строка {line}: укажите имя каталога случая")
        try:
            marketplace = Marketplace(row["площадка"])
            start = _parse_date(row["с"], "начало периода")
            end = _parse_date(row["по"], "конец периода")
            expected = Verdict(row["ожидание"])
        except ValueError as error:
            raise InputError(f"{path}, строка {line}: проверьте площадку, период и ожидание ({error})") from None
        key = (marketplace, start, end)
        payouts = cases.setdefault(case, {})
        if key in payouts:
            raise InputError(f"{path}, строка {line}: эта выплата уже размечена")
        payouts[key] = expected
    if not cases:
        raise InputError(f"{path}: нет размеченных выплат")
    return cases


def _loose_date(raw: str) -> Optional[date]:
    try:
        return _parse_date(raw, "дата")
    except ValueError:
        return None


def _loose_money(raw: str) -> Decimal:
    try:
        return Decimal(raw.replace(" ", "").replace("\u00a0", "").replace("\u202f", "").replace(",", "."))
    except InvalidOperation:
        return Decimal(0)


def plain_sum(folder: Path, key: PayoutKey) -> Verdict:
    """Исходный способ, как в таблице: сложить суммы строк площадки с датой в периоде и сравнить с выплатой.

    Файл читается так же, как в payout.py, но правил строки нет: вид, знак, число знаков после запятой
    и пересечение периодов не проверяются; нераспознанная дата в период не попадает. Ответов два.
    """
    marketplace, start, end = key
    paid = [
        _loose_money(r["выплата"]) for _, r in _read_rows(folder / "payouts.csv", PAYOUT_COLUMNS)
        if not isinstance(r, Malformed) and r["площадка"].casefold() == marketplace.value.casefold()
        and _loose_date(r["с"]) == start and _loose_date(r["по"]) == end
    ]
    total = Decimal(0)
    for _, r in _read_rows(folder / "operations.csv", OPERATION_COLUMNS):
        if isinstance(r, Malformed) or r["площадка"].casefold() != marketplace.value.casefold():
            continue
        day = _loose_date(r["дата"])
        if day is not None and start <= day <= end:
            total += _loose_money(r["сумма"])
    return Verdict.EXPLAINED if paid and total == paid[0] else Verdict.MISMATCH


def compare(root: Path) -> list[Comparison]:
    cases = read_labels(root / "labels.csv")
    for folder in sorted(root.iterdir()):
        if folder.is_dir() and ((folder / "operations.csv").is_file() or (folder / "payouts.csv").is_file()):
            cases.setdefault(folder.name, {})
    comparisons: list[Comparison] = []
    for case, expected in cases.items():
        folder = root / case
        report = build_report(folder / "operations.csv", folder / "payouts.csv")
        pending = expected.copy()
        for explanation in report.explanations:
            p = explanation.payout
            key = (p.marketplace, p.start, p.end)
            comparisons.append(Comparison(case, key, pending.pop(key, None), explanation.verdict, plain_sum(folder, key)))
        for key, verdict in pending.items():
            comparisons.append(Comparison(case, key, verdict, None, plain_sum(folder, key)))
        for problem in report.payout_problems:
            comparisons.append(Comparison(case, problem, None, Verdict.STOPPED))
    return comparisons


def print_table(rows: Sequence[tuple[str, ...]]) -> None:
    widths = [max(map(len, column)) for column in zip(*rows)]
    for row in rows:
        print(" | ".join(cell.ljust(width) for cell, width in zip(row, widths)).rstrip())


def main(argv: Optional[Sequence[str]] = None) -> int:
    args = list(sys.argv[1:] if argv is None else argv)
    if len(args) != 1 or args[0] in ("-h", "--help"):
        help_requested = args in (["-h"], ["--help"])
        print("Запуск: python3 evaluate.py examples/labeled", file=sys.stdout if help_requested else sys.stderr)
        return 0 if help_requested else 1
    try:
        comparisons = compare(Path(args[0]))
    except (InputError, OSError) as error:
        print(f"Не удалось: {error}", file=sys.stderr)
        return 1

    rows = [comparison.row() for comparison in comparisons]
    print_table([("Случай", "Площадка", "Период", "Ожидание", "Ответ", "✓/✗", "Простая сумма"), *rows])
    matrix = Counter((c.expected, c.actual) for c in comparisons)
    print("\nОжидание × ответ")
    matrix_rows = [("Ожидание", *(verdict.value for verdict in Verdict))]
    for expected in Verdict:
        counts = tuple(str(matrix[expected, actual]) for actual in Verdict)
        matrix_rows.append((expected.value, *counts))
    print_table(matrix_rows)
    correct = sum(c.correct for c in comparisons)
    false_explained = sum(c.false_explained for c in comparisons)
    print(f"\nВерных ответов: {correct} из {len(comparisons)} · ложных «ОБЪЯСНЕНО»: {false_explained}")
    labeled = [c for c in comparisons if c.expected is not None and c.baseline is not None]
    plain_correct = sum(c.baseline is c.expected for c in labeled)
    plain_false = sum(c.baseline is Verdict.EXPLAINED and c.expected is not Verdict.EXPLAINED for c in labeled)
    print(f"Исходный способ — простая сумма за период: {plain_correct} из {len(labeled)} · ложных «ОБЪЯСНЕНО»: {plain_false}")
    return 0 if correct == len(comparisons) and false_explained == 0 else 2


if __name__ == "__main__":
    for stream in (sys.stdout, sys.stderr):
        if hasattr(stream, "reconfigure"):
            stream.reconfigure(encoding="utf-8")
    sys.exit(main())
