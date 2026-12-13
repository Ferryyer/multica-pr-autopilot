"""A paginated check snapshot must have one complete set of distinct IDs."""

import itertools
import unittest

from team_review import check_run_pages, review_checks

HEAD = "a" * 40
CHECKS = [{"app": "github-actions", "name": "ci"}]


def record(n, pr=5, conclusion="success"):
    return {
        "id": n,
        "app": {"slug": "github-actions"},
        "name": "ci",
        "head_sha": HEAD,
        "status": "completed",
        "conclusion": conclusion,
        "pull_requests": [{"number": pr, "head": {"sha": HEAD}}],
    }


class CheckIdentityTests(unittest.TestCase):
    def test_duplicate_ids_never_select_by_return_order(self):
        for conflict in [record(2), record(2, pr=6), record(2, conclusion="failure")]:
            for rows in itertools.permutations([record(1), record(2), conflict]):
                for proof in [None, [{"id": 1}]]:
                    with self.subTest(rows=[r["id"] for r in rows], proof=proof):
                        self.assertFalse(
                            review_checks(rows, CHECKS, HEAD, number=5, recorded=proof)
                        )

    def test_latest_result_for_another_pr_never_falls_back(self):
        for a, b, expected in [
            (5, 6, False),
            (6, 5, True),
            (6, 6, False),
            (5, 5, True),
        ]:
            for rows in itertools.permutations([record(1, pr=a), record(2, pr=b)]):
                with self.subTest(older=a, newer=b):
                    self.assertEqual(
                        review_checks(rows, CHECKS, HEAD, number=5), expected
                    )
                    self.assertEqual(
                        review_checks(
                            rows, CHECKS, HEAD, number=5, recorded=[{"id": 1}]
                        ),
                        expected and a == 5,
                    )

    def test_identifiers_cannot_be_booleans_or_fractions(self):
        for value in [True, 1.0, 0, -1, "1", None]:
            with self.subTest(value=value):
                self.assertFalse(review_checks([record(value)], CHECKS, HEAD, number=5))
                self.assertFalse(
                    review_checks(
                        [record(1)], CHECKS, HEAD, number=5, recorded=[{"id": value}]
                    )
                )
                self.assertFalse(
                    review_checks([record(1, pr=value)], CHECKS, HEAD, number=1)
                )

    def test_malformed_head_is_never_confirmation(self):
        for bad in [[], ["value"], "not a mapping", None]:
            check = record(1)
            check["pull_requests"][0]["head"] = bad
            self.assertFalse(review_checks([check], CHECKS, HEAD, number=5))


class PageIntegrityTests(unittest.TestCase):
    @staticmethod
    def pages(n):
        return [
            {
                "total_count": n,
                "check_runs": [
                    record(i + 1) for i in range(start, min(start + 100, n))
                ],
            }
            for start in range(0, max(n, 1), 100)
        ]

    def test_empty_and_full_last_pages_have_exact_counts(self):
        for n in (0, 1, 99, 100, 101, 200, 201, 1000):
            with self.subTest(count=n):
                rows = check_run_pages(self.pages(n))
                self.assertEqual([r["id"] for r in rows], list(range(1, n + 1)))

    def test_incomplete_or_shifted_result_sets_have_no_evidence(self):
        first, last = self.pages(101)
        for pages in [
            None,
            [],
            [None],
            [{}],
            [{"check_runs": []}],
            [{"total_count": 0}],
            [{"total_count": -1, "check_runs": []}],
            [{"total_count": False, "check_runs": []}],
            [first],
            [last, first],
            [first, last, last],
            [first, dict(last, total_count=102)],
            [first, dict(last, total_count=101.0)],
            [first, dict(last, check_runs=[record(1)])],
            [first, dict(last, check_runs=[record(1, pr=6)])],
            [first, dict(last, check_runs=[record(1, conclusion="failure")])],
            [first, dict(last, check_runs={})],
        ]:
            with self.subTest(page_count=len(pages or [])):
                self.assertIsNone(check_run_pages(pages))

    def test_bad_rows_never_become_an_empty_success(self):
        for row in [
            None,
            [],
            {},
            record(0),
            record(True),
            record(1.0),
            dict(record(1), name=""),
            dict(record(1), app=None),
            dict(record(1), head_sha=None),
            dict(record(1), status=None),
        ]:
            with self.subTest(row=row):
                self.assertIsNone(
                    check_run_pages([{"total_count": 1, "check_runs": [row]}])
                )
