"""Small personal-event report used to verify the complete delivery chain."""


def summarize(events):
    """Summarize unique event IDs, rejecting invalid or conflicting events."""
    if not isinstance(events, list):
        raise ValueError("events must be a list of dictionaries")

    aliases = {
        "critical": "critical",
        "error": "critical",
        "warning": "warning",
        "warn": "warning",
        "info": "info",
    }
    severities = {}
    counts = {"critical": 0, "warning": 0, "info": 0}
    for event in events:
        if not isinstance(event, dict):
            raise ValueError("each event must be a dictionary")
        event_id = event.get("id")
        severity = event.get("severity")
        if not isinstance(event_id, str) or not event_id:
            raise ValueError("event id must be a non-empty string")
        if not isinstance(severity, str) or severity not in aliases:
            raise ValueError("event severity must be a supported string")
        normalized = aliases[severity]
        if event_id in severities:
            if severities[event_id] != normalized:
                raise ValueError("events with the same id must have the same severity")
            continue
        severities[event_id] = normalized
        counts[normalized] += 1

    return {"total": len(severities), "counts": counts, "ids": sorted(severities)}


def to_markdown(events):
    """Render validated, deduplicated event statistics as Markdown."""
    report = summarize(events)
    lines = [
        "# 个人事件简报",
        "",
        f"总计：{report['total']}",
        "",
        "| 严重性 | 数量 |",
        "| --- | ---: |",
    ]
    for severity in ("critical", "warning", "info"):
        lines.append(f"| {severity} | {report['counts'][severity]} |")
    lines.extend(["", "事件 ID：" + "、".join(report["ids"])])
    return "\n".join(lines) + "\n"
