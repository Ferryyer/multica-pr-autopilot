import copy
import itertools
import unittest

from demo.brief import summarize, to_markdown


class SummarizeTest(unittest.TestCase):
    def test_empty_input(self):
        self.assertEqual(
            summarize([]),
            {"total": 0, "counts": {"critical": 0, "warning": 0, "info": 0}, "ids": []},
        )

    def test_all_aliases_and_sorted_ids(self):
        self.assertEqual(
            summarize([
                {"id": "z", "severity": "critical"},
                {"id": "10", "severity": "error"},
                {"id": "2", "severity": "warning"},
                {"id": "A", "severity": "warn"},
                {"id": "a", "severity": "info"},
            ]),
            {
                "total": 5,
                "counts": {"critical": 2, "warning": 2, "info": 1},
                "ids": ["10", "2", "A", "a", "z"],
            },
        )

    def test_deduplicates_matching_normalized_severities(self):
        events = [
            {"id": "a", "severity": "error"},
            {"id": "b", "severity": "warn"},
            {"id": "a", "severity": "critical"},
            {"id": "c", "severity": "info"},
            {"id": "b", "severity": "warning"},
            {"id": "c", "severity": "info"},
        ]
        expected = {
            "total": 3,
            "counts": {"critical": 1, "warning": 1, "info": 1},
            "ids": ["a", "b", "c"],
        }
        for order in (events, list(reversed(events)), events[2:] + events[:2]):
            with self.subTest(order=order):
                self.assertEqual(summarize(order), expected)

    def test_conflicting_severities_in_either_order(self):
        groups = [("critical", "error"), ("warning", "warn"), ("info",)]
        for first_group, second_group in itertools.permutations(groups, 2):
            for first, second in itertools.product(first_group, second_group):
                with self.subTest(first=first, second=second):
                    with self.assertRaises(ValueError):
                        summarize([
                            {"id": "same", "severity": first},
                            {"id": "other", "severity": "info"},
                            {"id": "same", "severity": second},
                        ])

    def test_rejects_invalid_outer_types(self):
        for events in (None, True, 1, 1.5, "events", b"events", {}, (), set()):
            with self.subTest(events=events):
                with self.assertRaises(ValueError):
                    summarize(events)

    def test_rejects_invalid_event_types(self):
        for event in (None, True, 1, 1.5, "event", b"event", [], (), set()):
            with self.subTest(event=event):
                with self.assertRaises(ValueError):
                    summarize([event])

    def test_rejects_missing_fields(self):
        for event in ({}, {"id": "a"}, {"severity": "info"}):
            with self.subTest(event=event):
                with self.assertRaises(ValueError):
                    summarize([event])

    def test_rejects_invalid_ids(self):
        for event_id in ("", None, True, 0, 1.5, b"a", [], {}, ()):
            with self.subTest(event_id=event_id):
                with self.assertRaises(ValueError):
                    summarize([{"id": event_id, "severity": "info"}])

    def test_rejects_invalid_severities_even_on_duplicate_ids(self):
        for severity in ("", "debug", "INFO", " info ", None, True, 0, 1.5, b"info", [], {}, ()):
            with self.subTest(severity=severity):
                with self.assertRaises(ValueError):
                    summarize([
                        {"id": "a", "severity": "info"},
                        {"id": "a", "severity": severity},
                    ])

    def test_preserves_input_and_returns_independent_results(self):
        events = [
            {"id": "z", "severity": "error", "extra": {"tags": ["x"]}},
            {"id": "a", "severity": "warn"},
            {"id": "z", "severity": "critical"},
        ]
        original = copy.deepcopy(events)
        first = summarize(events)
        expected = copy.deepcopy(first)
        first["ids"].append("new")
        first["counts"]["critical"] = 99
        self.assertEqual(summarize(events), expected)
        self.assertEqual(events, original)

    def test_preserves_input_on_validation_failure(self):
        for last in ({"id": "a", "severity": "warning"}, {"id": "b", "severity": []}):
            events = [{"id": "a", "severity": "error"}, last]
            original = copy.deepcopy(events)
            with self.subTest(last=last):
                with self.assertRaises(ValueError):
                    summarize(events)
                self.assertEqual(events, original)

    def test_preserves_exact_nonempty_string_ids(self):
        self.assertEqual(
            summarize([
                {"id": "事件", "severity": "info"},
                {"id": " a", "severity": "info"},
                {"id": "a", "severity": "info"},
                {"id": " ", "severity": "info"},
            ]),
            {
                "total": 4,
                "counts": {"critical": 0, "warning": 0, "info": 4},
                "ids": [" ", " a", "a", "事件"],
            },
        )


class ToMarkdownTest(unittest.TestCase):
    def test_exact_requested_format(self):
        self.assertEqual(
            to_markdown([
                {"id": "3", "severity": "info"},
                {"id": "1", "severity": "critical"},
                {"id": "2", "severity": "warning"},
            ]),
            "# 个人事件简报\n\n总计：3\n\n"
            "| 严重性 | 数量 |\n| --- | ---: |\n"
            "| critical | 1 |\n| warning | 1 |\n| info | 1 |\n"
            "\n事件 ID：1、2、3\n",
        )

    def test_empty_input_keeps_zero_counts_and_empty_ids(self):
        self.assertEqual(
            to_markdown([]),
            "# 个人事件简报\n\n总计：0\n\n"
            "| 严重性 | 数量 |\n| --- | ---: |\n"
            "| critical | 0 |\n| warning | 0 |\n| info | 0 |\n"
            "\n事件 ID：\n",
        )

    def test_aliases_deduplication_and_lexicographic_order(self):
        events = [
            {"id": "z", "severity": "critical"},
            {"id": "10", "severity": "error"},
            {"id": "2", "severity": "warning"},
            {"id": "A", "severity": "warn"},
            {"id": "a", "severity": "info"},
            {"id": "10", "severity": "critical"},
            {"id": "A", "severity": "warning"},
            {"id": "a", "severity": "info"},
        ]
        expected = (
            "# 个人事件简报\n\n总计：5\n\n"
            "| 严重性 | 数量 |\n| --- | ---: |\n"
            "| critical | 2 |\n| warning | 2 |\n| info | 1 |\n"
            "\n事件 ID：10、2、A、a、z\n"
        )
        for order in (events, list(reversed(events)), events[2:] + events[:2]):
            with self.subTest(order=order):
                self.assertEqual(to_markdown(order), expected)

    def test_preserves_input_and_json_behavior_and_omits_event_details(self):
        events = [
            {"id": "z", "severity": "error", "extra": {"tags": ["private-detail"]}},
            {"id": "a", "severity": "warn"},
            {"id": "z", "severity": "critical"},
        ]
        original = copy.deepcopy(events)
        expected_json = {
            "total": 2,
            "counts": {"critical": 1, "warning": 1, "info": 0},
            "ids": ["a", "z"],
        }
        self.assertEqual(summarize(events), expected_json)
        markdown = to_markdown(events)
        self.assertEqual(to_markdown(events), markdown)
        self.assertNotIn("private-detail", markdown)
        self.assertEqual(summarize(events), expected_json)
        self.assertEqual(events, original)

    def test_rejects_invalid_inputs_without_mutation(self):
        cases = [None, True, 1, "events", b"events", {}, (), set()]
        cases.extend([[event] for event in (None, True, 1, "event", [], (), set())])
        cases.extend([[event] for event in ({}, {"id": "a"}, {"severity": "info"})])
        cases.extend([
            [{"id": event_id, "severity": "info"}]
            for event_id in ("", None, True, 0, [], {})
        ])
        cases.extend([
            [{"id": "a", "severity": "info"}, {"id": "a", "severity": severity}]
            for severity in ("", "debug", "INFO", " info ", None, True, 0, [], {})
        ])
        for events in cases:
            with self.subTest(events=events):
                original = copy.deepcopy(events)
                with self.assertRaises(ValueError) as summary_error:
                    summarize(events)
                with self.assertRaises(ValueError) as markdown_error:
                    to_markdown(events)
                self.assertEqual(str(markdown_error.exception), str(summary_error.exception))
                self.assertEqual(events, original)

    def test_rejects_conflicting_severities_in_either_order(self):
        groups = [("critical", "error"), ("warning", "warn"), ("info",)]
        for first_group, second_group in itertools.permutations(groups, 2):
            for first, second in itertools.product(first_group, second_group):
                events = [
                    {"id": "same", "severity": first},
                    {"id": "same", "severity": second},
                ]
                original = copy.deepcopy(events)
                with self.subTest(first=first, second=second):
                    with self.assertRaisesRegex(ValueError, "same id must have the same severity"):
                        to_markdown(events)
                    self.assertEqual(events, original)

    def test_preserves_exact_ids(self):
        self.assertEqual(
            to_markdown([
                {"id": "事件", "severity": "info"},
                {"id": " a", "severity": "info"},
                {"id": "a|b", "severity": "info"},
            ]),
            "# 个人事件简报\n\n总计：3\n\n"
            "| 严重性 | 数量 |\n| --- | ---: |\n"
            "| critical | 0 |\n| warning | 0 |\n| info | 3 |\n"
            "\n事件 ID： a、a|b、事件\n",
        )


if __name__ == '__main__':
    unittest.main()
