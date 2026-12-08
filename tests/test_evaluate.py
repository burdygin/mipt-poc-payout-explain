"""Проверка оценки размеченных выплат."""

from __future__ import annotations

import shutil
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
LABELED = ROOT / "examples" / "labeled"
LABEL_HEADER = "случай,площадка,с,по,ожидание\n"


def run_evaluate(root: Path) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        [sys.executable, str(ROOT / "evaluate.py"), str(root)],
        capture_output=True, encoding="utf-8", timeout=60,
    )


class Evaluate(unittest.TestCase):
    def test_labeled_payouts_meet_threshold(self) -> None:
        done = run_evaluate(LABELED)
        self.assertEqual(done.returncode, 0, done.stderr)
        self.assertEqual(done.stdout.count("| ✓   |"), 29)
        self.assertIn("Ожидание × ответ", done.stdout)
        self.assertIn("Верных ответов: 29 из 29 · ложных «ОБЪЯСНЕНО»: 0", done.stdout)
        # Исходный способ на тех же выплатах: ложные «объяснено» в L05, L09, L10, L14.
        self.assertIn("Исходный способ — простая сумма за период: 21 из 29 · ложных «ОБЪЯСНЕНО»: 4", done.stdout)

    def test_plain_sum_says_explained_where_program_stops(self) -> None:
        # Два периода одной площадки пересекаются: сумма сходится, но одна операция вошла бы в обе выплаты.
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            case = root / "case"
            case.mkdir()
            (case / "operations.csv").write_text(
                "площадка,дата,заказ,артикул,вид,сумма\nWB,2026-11-05,W-1,A-01,продажа,100.00\n", encoding="utf-8"
            )
            (case / "payouts.csv").write_text(
                "площадка,с,по,выплата\nWB,2026-11-02,2026-11-08,100.00\nWB,2026-11-05,2026-11-11,100.00\n",
                encoding="utf-8",
            )
            (root / "labels.csv").write_text(
                LABEL_HEADER + "case,WB,2026-11-02,2026-11-08,ОСТАНОВЛЕНО\ncase,WB,2026-11-05,2026-11-11,ОСТАНОВЛЕНО\n",
                encoding="utf-8",
            )
            done = run_evaluate(root)
        self.assertEqual(done.returncode, 0, done.stderr)
        self.assertIn("Верных ответов: 2 из 2 · ложных «ОБЪЯСНЕНО»: 0", done.stdout)
        self.assertIn("Исходный способ — простая сумма за период: 0 из 2 · ложных «ОБЪЯСНЕНО»: 2", done.stdout)

    def test_false_explained_counts_as_error(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            shutil.copytree(LABELED / "L01-база", root / "case")
            (root / "labels.csv").write_text(
                LABEL_HEADER + "case,WB,2026-11-02,2026-11-08,НЕ СХОДИТСЯ\n"
                "case,Ozon,2026-11-02,2026-11-08,НЕ СХОДИТСЯ\n",
                encoding="utf-8",
            )
            done = run_evaluate(root)
        self.assertEqual(done.returncode, 2, done.stderr)
        self.assertIn("Верных ответов: 1 из 2 · ложных «ОБЪЯСНЕНО»: 1", done.stdout)

    def test_missing_and_unlabeled_payouts_are_errors(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            shutil.copytree(LABELED / "L01-база", root / "case")
            (root / "labels.csv").write_text(
                LABEL_HEADER + "case,WB,2026-11-02,2026-11-08,ОБЪЯСНЕНО\n"
                "case,WB,2026-11-09,2026-11-15,НЕ СХОДИТСЯ\n",
                encoding="utf-8",
            )
            done = run_evaluate(root)
        self.assertEqual(done.returncode, 2, done.stderr)
        self.assertIn("нет выплаты", done.stdout)
        self.assertIn("нет разметки", done.stdout)
        self.assertIn("Верных ответов: 1 из 3 · ложных «ОБЪЯСНЕНО»: 0", done.stdout)

    def test_unreadable_input_exits_1(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            (root / "labels.csv").write_text(
                LABEL_HEADER + "missing,WB,2026-11-02,2026-11-08,ОБЪЯСНЕНО\n", encoding="utf-8"
            )
            done = run_evaluate(root)
        self.assertEqual(done.returncode, 1)
        self.assertIn("файл не открылся", done.stderr)
        self.assertEqual(done.stdout, "")
