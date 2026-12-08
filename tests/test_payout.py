"""Проверки фрагмента. Запуск из корня репозитория: python3 -m unittest -v"""

from __future__ import annotations

import os
import subprocess
import sys
import tempfile
import unittest
from datetime import date
from decimal import Decimal
from pathlib import Path
from typing import Optional

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

import payout  # noqa: E402
from payout import Marketplace, Operation, RowProblem, Verdict  # noqa: E402

EXAMPLES = ROOT / "examples"
OPS_HEADER = "площадка,дата,заказ,артикул,вид,сумма\n"
PAYOUT_HEADER = "площадка,с,по,выплата\n"


def run_cli(*args: str, env: Optional[dict[str, str]] = None) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        [sys.executable, str(ROOT / "payout.py"), *args],
        capture_output=True,
        text=True,
        encoding="utf-8",
        timeout=60,
        env={**os.environ, **(env or {})},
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
    """Примеры из README: вывод совпадает с expected.txt целиком; файл из Excel — с выводом обычного CSV побайтно."""

    def check(self, folder: str) -> None:
        d = EXAMPLES / folder
        done = run_cli(str(d / "operations.csv"), str(d / "payouts.csv"))
        self.assertEqual(done.returncode, 2, done.stderr)
        self.assertEqual(done.stdout, (d / "expected.txt").read_text(encoding="utf-8"))

    def test_week(self) -> None:
        self.check("week")

    def test_bad_row(self) -> None:
        self.check("bad_row")

    def test_week_excel(self) -> None:
        d = EXAMPLES / "week_excel"
        done = subprocess.run(
            [sys.executable, str(ROOT / "payout.py"), str(d / "operations.csv"), str(d / "payouts.csv")],
            capture_output=True,
        )
        self.assertEqual(done.returncode, 2, done.stderr.decode("utf-8"))
        self.assertEqual(done.stdout, (EXAMPLES / "week" / "expected.txt").read_bytes())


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
        p = self.problem(площадка="Маркет")
        self.assertIn("площадка «Маркет»", p.reason)
        self.assertIsNone(p.marketplace)

    def test_bad_date_keeps_marketplace(self) -> None:
        p = self.problem(дата="31.11.2026")
        self.assertIn("ГГГГ-ММ-ДД", p.reason)
        self.assertIn("ДД.ММ.ГГГГ", p.reason)
        self.assertIs(p.marketplace, Marketplace.WB)
        self.assertIsNone(p.day)

    def test_empty_amount_keeps_marketplace_and_date(self) -> None:
        p = self.problem(сумма="")
        self.assertEqual(p.reason, "не заполнена сумма")
        self.assertIs(p.marketplace, Marketplace.WB)
        self.assertEqual(p.day, date(2026, 11, 2))

    def test_empty_kind_keeps_marketplace_and_date(self) -> None:
        p = self.problem(вид="")
        self.assertEqual(p.reason, "не заполнен вид")
        self.assertEqual((p.marketplace, p.day), (Marketplace.WB, date(2026, 11, 2)))

    def test_unknown_kind(self) -> None:
        self.assertIn("вид «эквайринг»", self.problem(вид="эквайринг").reason)

    def test_amount_formats(self) -> None:
        for raw in ("100.005", "1e2", "+5.00", "1 88,63", "5 ₽", "сто"):
            with self.subTest(raw=raw):
                self.assertIn("не сумма", self.problem(сумма=raw).reason)
        for raw, kind in (("100", "продажа"), ("100.5", "продажа"), ("-0.01", "комиссия"), ("100,50", "продажа")):
            with self.subTest(raw=raw):
                self.assertIsInstance(payout.parse_operation(2, row(сумма=raw, вид=kind)), Operation)

    def test_amount_with_grouped_thousands(self) -> None:
        for raw in ("1 884,63", "1\u00a0884.63", "1\u202f884,63"):
            with self.subTest(raw=raw):
                operation = payout.parse_operation(2, row(сумма=raw))
                assert isinstance(operation, Operation)
                self.assertEqual(operation.amount, Decimal("1884.63"))

    def test_income_with_minus(self) -> None:
        self.assertIn("продажа с минусом", self.problem(сумма="-100.00").reason)

    def test_deduction_without_minus(self) -> None:
        self.assertIn("комиссия без минуса", self.problem(вид="комиссия", сумма="25.00").reason)

    def test_sale_without_order_or_sku(self) -> None:
        self.assertIn("без номера заказа", self.problem(заказ="").reason)
        self.assertIn("без артикула", self.problem(артикул="").reason)

    def test_storage_without_order_is_fine(self) -> None:
        parsed = payout.parse_operation(2, row(вид="хранение", заказ="", артикул="", сумма="-5.00"))
        self.assertIsInstance(parsed, Operation)


class Invocation(unittest.TestCase):
    def test_missing_and_extra_arguments_exit_1(self) -> None:
        for args in ((), ("operations.csv",), ("a.csv", "b.csv", "--unknown")):
            with self.subTest(args=args):
                done = run_cli(*args)
                self.assertEqual(done.returncode, 1)
                self.assertEqual(done.stdout, "")
                self.assertIn("Не удалось запустить", done.stderr)
                self.assertIn("python3 payout.py examples/week/operations.csv examples/week/payouts.csv", done.stderr)

    def test_help_exit_0(self) -> None:
        done = run_cli("-h")
        self.assertEqual(done.returncode, 0, done.stderr)
        self.assertIn("Объяснить выплату маркетплейса", done.stdout)

    def test_swapped_files_exit_1(self) -> None:
        d = EXAMPLES / "week_excel"
        done = run_cli(str(d / "payouts.csv"), str(d / "operations.csv"))
        self.assertEqual(done.returncode, 1)
        self.assertIn("похоже, файлы перепутаны местами: первым — операции, вторым — выплаты", done.stderr)
        self.assertEqual(done.stdout, "")


class Verdicts(unittest.TestCase):
    """Три ответа, остановки и коды выхода на собранных в тесте файлах."""

    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.dir = Path(self.tmp.name)

    def tearDown(self) -> None:
        self.tmp.cleanup()

    def files(self, ops: str, payouts: str) -> tuple[Path, Path]:
        o, p = self.dir / "operations.csv", self.dir / "payouts.csv"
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

    def test_list_of_21_rows_is_plural(self) -> None:
        ops = "".join(f"WB,2026-11-{(i % 28) + 1:02d},W-{i},A-01,продажа,1.00\n" for i in range(21))
        o, p = self.files(ops, "")
        self.assertIn("Вне периодов выплат, в расчёт не вошли: строки 2, 3,", run_cli(str(o), str(p)).stdout)

    def test_row_list_cutoff(self) -> None:
        first_ten = "2, 3, 4, 5, 6, 7, 8, 9, 10, 11"
        self.assertEqual(payout.lines_ref(range(2, 14)), f"строки {first_ten}, 12, 13")
        self.assertEqual(payout.lines_ref(range(2, 15)), f"строки {first_ten} и ещё 3")

    def test_coincident_rows_warn_without_changing_verdict(self) -> None:
        same = "WB,2026-11-02,W-1,A-01,продажа,1000.00\n"
        other = "WB,2026-11-02,W-1,A-02,продажа,1000.00\n"
        for count, refs in ((2, "2 и 4"), (3, "2, 4 и 5")):
            with self.subTest(count=count):
                o, p = self.files(same + other + same * (count - 1),
                                  f"WB,2026-11-02,2026-11-08,{1000 * (count + 1)}.00\n")
                done = run_cli(str(o), str(p))
                self.assertEqual(done.returncode, 2, done.stderr)
                self.assertIn("ОБЪЯСНЕНО", done.stdout)
                self.assertIn(
                    f"  совпадают во всех полях: строки {refs} — проверьте, не дубль ли выгрузки",
                    done.stdout.splitlines()[-1],
                )
                self.assertIn("итого", done.stdout.splitlines()[-2])

    def test_duplicate_groups_do_not_cross_payouts(self) -> None:
        same = "WB,2026-11-02,W-1,A-01,продажа,1000.00\n"
        o, p = self.files(
            same * 2 + same.replace("WB", "Ozon") + same.replace("11-02", "11-09"),
            "WB,2026-11-02,2026-11-08,2000.00\nOzon,2026-11-02,2026-11-08,1000.00\n",
        )
        done = run_cli(str(o), str(p))
        self.assertEqual(done.returncode, 2, done.stderr)
        self.assertIn("совпадают во всех полях: строки 2 и 3", done.stdout)
        self.assertEqual(done.stdout.count("совпадают во всех полях"), 1)

    def test_100000_operations_have_short_output(self) -> None:
        ops = "".join(
            f"WB,2026-11-02,W-{i},A-01,продажа,2.00\nWB,2026-11-02,W-{i},A-01,комиссия,-1.00\n"
            for i in range(50_000)
        )
        o, p = self.files(ops, "WB,2026-11-02,2026-11-08,50000.00\n")
        done = run_cli(str(o), str(p))
        self.assertEqual(done.returncode, 0, done.stderr)
        self.assertIn("ОБЪЯСНЕНО: 100 000 операций", done.stdout)
        self.assertIn("строки 2, 4, 6, 8, 10, 12, 14, 16, 18, 20 и ещё 49 990", done.stdout)
        self.assertEqual(done.stdout.count("и ещё 49 990"), 2)
        self.assertLess(len(done.stdout.encode("utf-8")), 1024)

    def test_one_operation_singular(self) -> None:
        o, p = self.files("WB,2026-11-02,W-1,A-01,продажа,1000.00\n", "WB,2026-11-02,2026-11-08,1000.00\n")
        self.assertIn("ОБЪЯСНЕНО: 1 операция периода даёт ровно сумму выплаты.", run_cli(str(o), str(p)).stdout)

    def test_kopeck_gap_is_mismatch(self) -> None:
        o, p = self.files("WB,2026-11-02,W-1,A-01,продажа,1000.00\n", "WB,2026-11-02,2026-11-08,1000.01\n")
        report = payout.build_report(o, p)
        self.assertIs(report.explanations[0].verdict, Verdict.MISMATCH)
        self.assertIn("выплата больше на 0,01 ₽", payout.render(report))

    def test_empty_period_is_mismatch(self) -> None:
        o, p = self.files("", "Ozon,2026-11-02,2026-11-08,0.00\n")
        text = payout.render(payout.build_report(o, p))
        self.assertIn("НЕ СХОДИТСЯ: за период нет ни одной операции — ручной разбор.", text)

    def test_no_payouts_exit_2(self) -> None:
        o, p = self.files("WB,2026-11-02,W-1,A-01,продажа,1000.00\n", "")
        done = run_cli(str(o), str(p))
        self.assertEqual(done.returncode, 2)
        self.assertIn("В файле выплат нет ни одной выплаты", done.stdout)

    def test_unparsed_row_stops_only_its_payouts(self) -> None:
        o, p = self.files(
            "WB,вчера,W-1,A-01,продажа,1000.00\n"
            "Ozon,2026-11-02,O-1,B-10,продажа,500.00\n"
            "Ozon,2026-11-09,O-2,B-10,продажа,\n",
            "WB,2026-11-02,2026-11-08,0.00\nWB,2026-11-09,2026-11-15,0.00\n"
            "Ozon,2026-11-02,2026-11-08,500.00\nOzon,2026-11-09,2026-11-15,0.00\n",
        )
        verdicts = [e.verdict for e in payout.build_report(o, p).explanations]
        self.assertEqual(verdicts, [Verdict.STOPPED, Verdict.STOPPED, Verdict.EXPLAINED, Verdict.STOPPED])

    def test_unparsed_row_outside_periods_is_reported(self) -> None:
        o, p = self.files(
            "WB,2026-11-02,W-1,A-01,продажа,1000.00\nWB,2026-11-20,W-9,A-01,эквайринг,-1.00\n",
            "WB,2026-11-02,2026-11-08,1000.00\n",
        )
        report = payout.build_report(o, p)
        self.assertIs(report.explanations[0].verdict, Verdict.EXPLAINED)
        self.assertIn("Вне периодов выплат, не разобрана:\n  строка 3: вид «эквайринг»", payout.render(report))

    def test_overlapping_payouts_are_stopped_per_marketplace(self) -> None:
        o, p = self.files(
            "WB,2026-11-05,W-1,A-01,продажа,1000.00\nOzon,2026-11-05,O-1,B-10,продажа,1000.00\n",
            "WB,2026-11-02,2026-11-08,1000.00\nWB,2026-11-05,2026-11-12,1000.00\n"
            "Ozon,2026-11-02,2026-11-08,1000.00\nOzon,2026-11-05,2026-11-12,1000.00\n",
        )
        done = run_cli(str(o), str(p))
        self.assertEqual(done.returncode, 2)
        self.assertEqual(done.stdout.count("ОСТАНОВЛЕНО — сумму не считаю:"), 4)
        for other in (3, 2, 5, 4):
            self.assertIn(f"  период пересекается с выплатой в строке {other}\n", done.stdout)
        self.assertNotIn("ОБЪЯСНЕНО", done.stdout)
        self.assertNotIn("Вне периодов", done.stdout)

    def test_fewer_cells_than_columns(self) -> None:
        o, p = self.files("WB,2026-11-02,W-1,A-01,продажа\n", "WB,2026-11-02,2026-11-08,0.00\n")
        self.assertIn("строка 2: в строке меньше ячеек, чем столбцов", run_cli(str(o), str(p)).stdout)

    def test_not_utf8_exit_1(self) -> None:
        _, p = self.files("", "WB,2026-11-02,2026-11-08,0.00\n")
        o = self.dir / "cp1251.csv"
        o.write_bytes((OPS_HEADER + "WB,2026-11-02,W-1,A-01,продажа,1.00\n").encode("cp1251"))
        done = run_cli(str(o), str(p))
        self.assertEqual(done.returncode, 1)
        self.assertIn("не в кодировке UTF-8", done.stderr)

    def test_wrong_columns_exit_1(self) -> None:
        _, p = self.files("", "WB,2026-11-02,2026-11-08,0.00\n")
        o = self.dir / "no_columns.csv"
        o.write_text("дата,сумма,валюта\n2026-11-02,1.00,рубль\n", encoding="utf-8")
        done = run_cli(str(o), str(p))
        self.assertEqual(done.returncode, 1)
        self.assertIn("не хватает столбцов: площадка, заказ, артикул, вид", done.stderr)
        self.assertIn("Лишние столбцы: валюта", done.stderr)

    def test_header_case_spaces_and_trailing_empty_columns(self) -> None:
        o, p = self.files("", "WB,2026-11-02,2026-11-08,100.00\n")
        o.write_text(
            " Площадка ; ДАТА ;  Заказ;АРТИКУЛ;Вид;Сумма;;\n"
            "WB;02.11.2026;W-1;A-01;продажа;100,00; ;\n",
            encoding="utf-8",
        )
        done = run_cli(str(o), str(p))
        self.assertEqual(done.returncode, 0, done.stderr)
        self.assertIn("ОБЪЯСНЕНО", done.stdout)

    def test_marketplace_and_kind_ignore_letter_case(self) -> None:
        # Шапка регистр прощает — значения тоже: «wb» и «Продажа» из таблицы не останавливают выплату.
        o, p = self.files("wb,2026-11-02,W-1,A-01,Продажа,100.00\n", "Wb,2026-11-02,2026-11-08,100.00\n")
        done = run_cli(str(o), str(p))
        self.assertEqual(done.returncode, 0, done.stdout + done.stderr)
        self.assertIn("WB · 02.11.2026–08.11.2026", done.stdout)
        self.assertIn("ОБЪЯСНЕНО", done.stdout)

    def test_cell_under_empty_column_is_reported(self) -> None:
        o, p = self.files("", "WB,2026-11-02,2026-11-08,100.00\n")
        o.write_text(
            OPS_HEADER.rstrip() + ",\nWB,2026-11-02,W-1,A-01,продажа,100.00,текст\n",
            encoding="utf-8",
        )
        done = run_cli(str(o), str(p))
        self.assertEqual(done.returncode, 2, done.stderr)
        self.assertIn("строка 2: заполнена ячейка в столбце без названия", done.stdout)

    def test_missing_file_exit_1_on_non_utf8_console(self) -> None:
        # Как в консоли Windows: кодировка вывода не UTF-8, сообщение всё равно читается.
        missing = str(self.dir / "missing.csv")
        done = run_cli(missing, missing, env={"PYTHONIOENCODING": "cp1252"})
        self.assertEqual(done.returncode, 1)
        self.assertIn("файл не открылся", done.stderr)


class LessonTask(unittest.TestCase):
    """Задача на занятие 18.11 (README, «Задача на занятие»).

    Снять оба @unittest.skip, когда проверка ставки готова: тесты должны пройти.
    """

    def section(self, text: str, header: str) -> list[str]:
        """Строки отчёта от заголовка выплаты до пустой строки."""
        lines = text.splitlines()
        start = next(i for i, s in enumerate(lines) if s.startswith(header))
        end = next((i for i in range(start, len(lines)) if not lines[i]), len(lines))
        return lines[start:end]

    @unittest.skip("задача на занятие: сверка комиссии со ставкой артикула")
    def test_commission_not_at_rate(self) -> None:
        d = EXAMPLES / "week"
        done = run_cli(str(d / "operations.csv"), str(d / "payouts.csv"), "--rates", str(d / "rates.csv"))
        self.assertEqual(done.returncode, 2, done.stderr)
        wb = self.section(done.stdout, "WB ·")
        self.assertEqual(wb[1], "ОБЪЯСНЕНО: 13 операций периода дают ровно сумму выплаты.")
        self.assertEqual(
            wb[-1],
            "  комиссия не по ставке: строка 12, заказ W-1003 — ожидалось −322,50 ₽, удержано −387,00 ₽, разница 64,50 ₽",
        )
        self.assertEqual(done.stdout.count("  комиссия не "), 1)

    @unittest.skip("задача на занятие: комиссия без ставки — не проверена")
    def test_commission_without_rate_is_not_checked(self) -> None:
        d = EXAMPLES / "week"
        with tempfile.TemporaryDirectory() as tmp:
            rates = Path(tmp) / "rates.csv"
            kept = [s for s in (d / "rates.csv").read_text(encoding="utf-8").splitlines() if ",A-02," not in s]
            rates.write_text("\n".join(kept) + "\n", encoding="utf-8")
            done = run_cli(str(d / "operations.csv"), str(d / "payouts.csv"), "--rates", str(rates))
        wb = self.section(done.stdout, "WB ·")
        self.assertIn("  комиссия не проверена: строка 6, заказ W-1002 — нет ставки для артикула A-02", wb)
        self.assertEqual([s for s in wb if s.startswith("  комиссия") and "строка 6" in s and "не проверена" not in s], [])


if __name__ == "__main__":
    unittest.main()
