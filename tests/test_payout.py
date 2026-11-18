"""Проверки фрагмента. Запуск из корня репозитория: python3 -m unittest -v"""

from __future__ import annotations

import subprocess
import sys
import tempfile
import unittest
from datetime import date
from decimal import Decimal
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

import payout  # noqa: E402
from payout import Marketplace, Operation, RowProblem, Verdict  # noqa: E402

EXAMPLES = ROOT / "examples"
OPS_HEADER = "площадка,дата,заказ,артикул,вид,сумма\n"
PAYOUT_HEADER = "площадка,с,по,выплата\n"


def run_cli(*args: str) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        [sys.executable, str(ROOT / "payout.py"), *args],
        capture_output=True,
        text=True,
        encoding="utf-8",
    )


def row(**cells: str) -> dict[str, str]:
    base = {
        "площадка": "WB",
        "дата": "2026-11-02",
        "заказ": "W-1",
        "артикул": "A-01",
        "вид": "продажа",
        "сумма": "100.00",
    }
    base.update(cells)
    return base


class Examples(unittest.TestCase):
    """Пример из README: вывод совпадает с файлом результата побайтно."""

    def check(self, folder: str) -> None:
        d = EXAMPLES / folder
        done = run_cli(str(d / "операции.csv"), str(d / "выплаты.csv"))
        self.assertEqual(done.returncode, 2, done.stderr)
        self.assertEqual(done.stdout, (d / "результат.txt").read_text(encoding="utf-8"))

    def test_week(self) -> None:
        self.check("неделя")

    def test_unparsed_row(self) -> None:
        self.check("строка_не_разобрана")


class RowRules(unittest.TestCase):
    """Когда строку можно взять в расчёт; иначе — остановка с причиной."""

    def problem(self, **cells: str) -> RowProblem:
        parsed = payout.parse_operation(7, row(**cells))
        self.assertIsInstance(parsed, RowProblem)
        assert isinstance(parsed, RowProblem)
        self.assertEqual(parsed.line, 7)
        return parsed

    def test_good_row(self) -> None:
        parsed = payout.parse_operation(2, row())
        self.assertEqual(
            parsed,
            Operation(2, Marketplace.WB, date(2026, 11, 2), "W-1", "A-01", payout.Kind.SALE, Decimal("100.00")),
        )

    def test_unknown_marketplace(self) -> None:
        self.assertIn("площадка «Маркет»", self.problem(площадка="Маркет").reason)

    def test_bad_date(self) -> None:
        p = self.problem(дата="02.11.2026")
        self.assertIn("ГГГГ-ММ-ДД", p.reason)
        self.assertIs(p.marketplace, Marketplace.WB)
        self.assertIsNone(p.day)

    def test_unknown_kind(self) -> None:
        self.assertIn("вид «эквайринг»", self.problem(вид="эквайринг").reason)

    def test_comma_decimal(self) -> None:
        self.assertIn("через точку", self.problem(сумма="100,50").reason)

    def test_fraction_of_kopeck(self) -> None:
        self.assertIn("с копейками", self.problem(сумма="100.005").reason)

    def test_income_with_minus(self) -> None:
        self.assertIn("продажа с минусом", self.problem(сумма="-100.00").reason)

    def test_deduction_with_plus(self) -> None:
        self.assertIn("комиссия с плюсом", self.problem(вид="комиссия", сумма="25.00").reason)

    def test_sale_without_order(self) -> None:
        self.assertIn("без номера заказа", self.problem(заказ="").reason)

    def test_storage_without_order_is_fine(self) -> None:
        parsed = payout.parse_operation(2, row(вид="хранение", заказ="", артикул="", сумма="-5.00"))
        self.assertIsInstance(parsed, Operation)

    def test_empty_amount(self) -> None:
        self.assertIn("не заполнены", self.problem(сумма="").reason)


class Verdicts(unittest.TestCase):
    """Три ответа и коды выхода на собранных в тесте файлах."""

    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.dir = Path(self.tmp.name)

    def tearDown(self) -> None:
        self.tmp.cleanup()

    def files(self, ops: str, payouts: str) -> tuple[Path, Path]:
        o, p = self.dir / "операции.csv", self.dir / "выплаты.csv"
        o.write_text(OPS_HEADER + ops, encoding="utf-8")
        p.write_text(PAYOUT_HEADER + payouts, encoding="utf-8")
        return o, p

    def test_all_explained_exit_0(self) -> None:
        o, p = self.files(
            "WB,2026-11-02,W-1,A-01,продажа,1000.00\nWB,2026-11-02,W-1,A-01,комиссия,-250.00\n",
            "WB,2026-11-02,2026-11-08,750.00\n",
        )
        done = run_cli(str(o), str(p))
        self.assertEqual(done.returncode, 0, done.stderr)
        self.assertIn("ОБЪЯСНЕНО: 2 операции периода дают ровно сумму выплаты.", done.stdout)

    def test_kopeck_gap_is_mismatch(self) -> None:
        o, p = self.files("WB,2026-11-02,W-1,A-01,продажа,1000.00\n", "WB,2026-11-02,2026-11-08,1000.01\n")
        report = payout.build_report(o, p)
        self.assertIs(report.explanations[0].verdict, Verdict.MISMATCH)
        self.assertIn("выплата больше на 0,01 ₽", payout.render(report))

    def test_empty_period_is_mismatch(self) -> None:
        o, p = self.files("", "Ozon,2026-11-02,2026-11-08,0.00\n")
        text = payout.render(payout.build_report(o, p))
        self.assertIn("НЕ СХОДИТСЯ: за период нет ни одной операции — ручной разбор.", text)

    def test_row_without_date_stops_every_payout_of_its_marketplace(self) -> None:
        o, p = self.files(
            "WB,вчера,W-1,A-01,продажа,1000.00\nOzon,2026-11-02,O-1,B-10,продажа,500.00\n",
            "WB,2026-11-02,2026-11-08,0.00\nWB,2026-11-09,2026-11-15,0.00\nOzon,2026-11-02,2026-11-08,500.00\n",
        )
        verdicts = [e.verdict for e in payout.build_report(o, p).explanations]
        self.assertEqual(verdicts, [Verdict.STOPPED, Verdict.STOPPED, Verdict.EXPLAINED])

    def test_bad_row_outside_period_does_not_stop(self) -> None:
        o, p = self.files(
            "WB,2026-11-02,W-1,A-01,продажа,1000.00\nWB,2026-11-20,W-9,A-01,эквайринг,-1.00\n",
            "WB,2026-11-02,2026-11-08,1000.00\n",
        )
        self.assertIs(payout.build_report(o, p).explanations[0].verdict, Verdict.EXPLAINED)

    def test_overlapping_payouts_are_stopped(self) -> None:
        o, p = self.files(
            "WB,2026-11-05,W-1,A-01,продажа,1000.00\n",
            "WB,2026-11-02,2026-11-08,1000.00\nWB,2026-11-05,2026-11-12,1000.00\n",
        )
        done = run_cli(str(o), str(p))
        self.assertEqual(done.returncode, 2)
        self.assertIn("выплата в строке 2 не разобрана — период пересекается с выплатой в строке 3", done.stdout)
        self.assertIn("выплата в строке 3 не разобрана — период пересекается с выплатой в строке 2", done.stdout)
        self.assertNotIn("ОБЪЯСНЕНО", done.stdout)

    def test_wrong_columns_exit_1(self) -> None:
        _, p = self.files("", "WB,2026-11-02,2026-11-08,0.00\n")
        o = self.dir / "без_столбцов.csv"
        o.write_text("дата,сумма\n2026-11-02,1.00\n", encoding="utf-8")
        done = run_cli(str(o), str(p))
        self.assertEqual(done.returncode, 1)
        self.assertIn("нужны площадка, дата, заказ, артикул, вид, сумма", done.stderr)

    def test_missing_file_exit_1(self) -> None:
        done = run_cli(str(self.dir / "нет.csv"), str(self.dir / "нет.csv"))
        self.assertEqual(done.returncode, 1)
        self.assertIn("файл не открылся", done.stderr)


class LessonTask(unittest.TestCase):
    """Задача на занятие 18.11 (README, «Задача на занятие»).

    Снять @unittest.skip, когда проверка ставки готова: тест должен пройти.
    """

    @unittest.skip("задача на занятие: сверка комиссии со ставкой артикула")
    def test_commission_not_at_rate(self) -> None:
        d = EXAMPLES / "неделя"
        done = run_cli(str(d / "операции.csv"), str(d / "выплаты.csv"), "--ставки", str(d / "ставки.csv"))
        flagged = [s for s in done.stdout.splitlines() if "комиссия не по ставке" in s]
        self.assertEqual(
            flagged,
            ["  комиссия не по ставке: строка 12, заказ W-1003 — ожидалось −322,50 ₽, удержано −387,00 ₽, разница 64,50 ₽"],
        )
        self.assertIn("ОБЪЯСНЕНО", done.stdout)


if __name__ == "__main__":
    unittest.main()
