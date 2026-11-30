"""Opt-in structural checks, never an automated semantic acceptance oracle."""
import hashlib
import json
from pathlib import Path

VERSION = "review-evidence/v1"
SKILL_ROOT = Path(__file__).resolve().parent / "instructions" / "review-evidence" / "skills"


def digest(data):
    return hashlib.sha256(data).hexdigest()


def require(condition, message):
    if not condition:
        raise ValueError("review evidence: " + message)


def text(value):
    return isinstance(value, str) and 0 < len(value.strip()) <= 2000


def target_applies(target, changed_paths):
    if "paths" not in target or changed_paths is None:
        return True
    return any(cp == p or (p.endswith("/") and cp.startswith(p))
               for cp in changed_paths for p in target["paths"])


def new_contract(project, issue, *, readme_only=False, changed_paths=None):
    """Called only when inserting a new durable claim, never on retries."""
    config = project.get("evidence_protocol")
    if config is None:
        return {}
    require(isinstance(config, dict) and config.get("version") == VERSION, "unsupported protocol")
    targets = config.get("targets")
    require(isinstance(targets, list) and targets, "name platform/account targets explicitly")
    seen = set()
    for target in targets:
        require(isinstance(target, dict) and target.get("kind") in ("platform", "account")
                and text(target.get("name")), "invalid target")
        if "paths" in target:
            paths = target["paths"]
            require(isinstance(paths, list) and bool(paths) and all(
                text(p) and not p.startswith("/") and ".." not in p.split("/") for p in paths),
                "invalid target paths")
        key = (target["kind"], target["name"])
        require(key not in seen, "duplicate target")
        seen.add(key)
    require({kind for kind, _ in seen} == {"platform", "account"}, "include platform and account scope")
    ordered = sorted(targets, key=lambda t: (t["kind"], t["name"]))
    selected = [] if readme_only else [
        {"kind": t["kind"], "name": t["name"]}
        for t in ordered if target_applies(t, changed_paths)
    ]
    sources = source_hashes(issue)
    skills = {p.stem: digest(p.read_bytes()) for p in sorted(SKILL_ROOT.glob("*.md"))}
    require(bool(skills), "missing candidate skill modules")
    return {"evidence_contract": {"version": VERSION, "sources": sources,
                                  "revision": issue["revision"],
                                  "targets": selected,
                                  "skills": skills}}


def source_hashes(issue):
    return {key: digest((issue.get(key) or "").encode()) for key in ("title", "description")}


def claim_sources(claim):
    """Use the durable binding, or verify a pre-upgrade legacy context snapshot."""
    if "evidence_contract" in claim:
        return claim["evidence_contract"]["sources"]
    if "issue_sources" in claim:
        return claim["issue_sources"]
    if "context_file" in claim:
        try:
            raw = Path(claim["context_file"]).read_bytes()
        except FileNotFoundError:
            # Archived v0 snapshots can be gone. This is unknown coverage, never
            # proof of a matching source or authority to merge an old approval.
            return None
        require(digest(raw) == claim["context_sha256"], "context checksum mismatch")
        context = json.loads(raw)
        require(context["claim"] == claim["claim"] and context["issue"]["id"] == claim["issue"],
                "context identity mismatch")
        return source_hashes(context["issue"])
    return None


def source_matches(issue, claim, *, preparing=False):
    sources = claim_sources(claim)
    if sources is not None:
        return sources == source_hashes(issue)
    # Only legacy preparation before its first snapshot may bind live text.
    # Completed history without proof is not a cache hit; active/unknown writes
    # are still guarded by the controller's existing durable states.
    return preparing and not any(key in claim for key in
                                 ("context_file", "evidence_contract", "issue_sources"))


def context_matches(context, claim):
    contract = claim["evidence_contract"]
    issue = context.get("issue", {})
    require(context.get("claim") == claim["claim"] and issue.get("id") == claim["issue"],
            "context identity mismatch")
    require(all(
        digest((issue.get(k) or "").encode()) == sha for k, sha in contract["sources"].items()),
        "original issue changed")


def validate(value, claim):
    contract = claim["evidence_contract"]
    require(isinstance(contract, dict) and contract.get("version") == VERSION, "unsupported claim protocol")
    raw = Path(claim["context_file"]).read_bytes()
    require(digest(raw) == claim["context_sha256"], "context checksum mismatch")
    context = json.loads(raw)
    context_matches(context, claim)
    evidence = value.get("evidence")
    require(isinstance(evidence, dict) and evidence.get("version") == VERSION
            and evidence.get("context_sha256") == claim["context_sha256"], "missing or unbound receipt")
    sources = {k: context["issue"].get(k) or "" for k in ("title", "description")}
    comments = {"comment:" + c["id"]: c["content"] for c in context["comments"]}

    def span(ref, available):
        require(isinstance(ref, dict), "invalid source span")
        source, start, end = ref.get("source"), ref.get("start"), ref.get("end")
        require(isinstance(source, str) and source in available and type(start) is int and type(end) is int
                and 0 <= start < end <= len(available[source]), "invalid source span")
        require(text(ref.get("quote")) and ref["quote"] == available[source][start:end], "fabricated source quote")
        return source

    def references(refs, observation=False):
        require(isinstance(refs, list), "missing references")
        for ref in refs:
            require(isinstance(ref, dict) and ref.get("head") == claim["head"], "reference targets another head")
            if ref.get("kind") == "code" and not observation:
                path = ref.get("path")
                require(text(path) and not path.startswith("/") and ".." not in path.split("/")
                        and type(ref.get("line")) is int and ref["line"] > 0, "invalid code location")
            elif ref.get("kind") == "observation":
                span(ref, comments)
                require(claim["head"] in ref["quote"], "observation lacks exact head")
            elif ref.get("kind") == "context" and not observation:
                span(ref, {**sources, **comments})
            else:
                raise ValueError("review evidence: unsupported reference (attachment names are metadata)")

    requirements = evidence.get("requirements")
    require(isinstance(requirements, list) and requirements, "missing original requirements")
    seen, represented = set(), set()
    for item in requirements:
        require(isinstance(item, dict) and text(item.get("id")) and item["id"] not in seen
                and item.get("status") in ("covered", "partial", "missing", "unverified")
                and text(item.get("reason")), "invalid requirement")
        seen.add(item["id"])
        represented.add(span(item.get("origin"), sources))
        references(item.get("references"))
        if item["status"] == "covered":
            require(any(ref["kind"] == "code" for ref in item["references"]), "coverage needs code citation")
    require(represented == {k for k, v in sources.items() if v.strip()}, "original source field omitted")
    static = evidence.get("static")
    require(isinstance(static, dict) and static.get("status") in ("complete", "incomplete")
            and text(static.get("reason")), "invalid static stage")
    if value["outcome"] == "pass":
        require(static["status"] == "complete", "pass needs complete static review")
    tests = evidence.get("tests")
    require(isinstance(tests, dict) and tests.get("status") in ("verified", "unverified")
            and text(tests.get("reason")) and tests.get("head") == claim["head"]
            and isinstance(tests.get("check_ids"), list), "invalid test stage")
    ids = tests["check_ids"]
    require(all(type(i) is int for i in ids) and len(set(ids)) == len(ids), "invalid check IDs")
    checks = claim["checks"]
    if tests["status"] == "verified":
        require(claim.get("ci_status", "verified") == "verified" and bool(checks)
                and set(ids) == {c["id"] for c in checks}
                and all(c["head_sha"] == claim["head"] and c["conclusion"] == "success" for c in checks),
                "tests lack trusted exact-head checks")
    else:
        require(not ids, "unverified tests cannot cite successful checks")
    targets = evidence.get("targets")
    require(isinstance(targets, list), "missing platform/account gaps")
    expected = {(t["kind"], t["name"]) for t in contract["targets"]}
    seen = set()
    for target in targets:
        require(isinstance(target, dict) and text(target.get("name"))
                and target.get("kind") in ("platform", "account"), "invalid target")
        key = (target["kind"], target["name"])
        require(key in expected and key not in seen and target.get("status") in ("verified", "unverified")
                and text(target.get("reason")), "invalid target status")
        seen.add(key)
        references(target.get("references"), observation=True)
        if target["status"] == "verified":
            require(bool(target["references"]), "verified target needs observed evidence")
        else:
            require(not target["references"], "unverified target must report a gap")
    require(seen == expected, "platform/account scope omitted")
    skills = evidence.get("skills")
    require(isinstance(skills, list), "missing actual skill usage")
    seen = set()
    for skill in skills:
        require(isinstance(skill, dict) and text(skill.get("name"))
                and skill["name"] not in seen and skill["name"] in contract["skills"]
                and skill.get("sha256") == contract["skills"][skill["name"]]
                and text(skill.get("reason")), "invalid loaded skill or selection reason")
        seen.add(skill["name"])
    require(evidence.get("readiness") in ("ready", "gaps"), "missing verification readiness")
    if evidence["readiness"] == "ready":
        require(value["outcome"] == "pass" and static["status"] == "complete"
                and all(r["status"] == "covered" for r in requirements)
                and tests["status"] == "verified" and all(t["status"] == "verified" for t in targets),
                "readiness contradicts evidence gaps")
