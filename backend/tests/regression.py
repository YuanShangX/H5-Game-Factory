"""Cross-check pytest's collection against its own JUnit XML, without importing pytest."""

from xml.etree import ElementTree


def collected_names(raw: bytes) -> set[str]:
    names = set()
    for line in raw.decode("utf-8-sig").splitlines():
        module, sep, case = line.partition("::")
        if not sep or not module.endswith(".py") or not case:
            raise ValueError(f"测试清单格式错误，{line}")
        # JUnit replaces path and class separators, keeping parameter IDs intact.
        case, bracket, params = case.partition("[")
        name = module[:-3].replace("/", ".") + "." + case.replace("::", ".") + bracket + params
        if name in names:
            raise ValueError(f"测试清单重复，{name}")
        names.add(name)
    if not names:
        raise ValueError("测试清单为空")
    return names


def read_junit(raw: bytes, filename: str) -> tuple[dict, set[str]]:
    try:
        root = ElementTree.fromstring(raw)
    except ElementTree.ParseError as exc:
        raise ValueError(f"无法解析测试报告，{filename}") from exc
    if root.tag != "testsuites" or len(root) != 1 or root[0].tag != "testsuite":
        raise ValueError(f"需要一份完整的 pytest 报告，{filename}")
    suite = root[0]
    passed = set()
    skipped = {}
    for test in suite.findall("testcase"):
        name = test.attrib["classname"] + "." + test.attrib["name"]
        if name in passed or name in skipped:
            raise ValueError(f"报告内测试重复，{filename}，{name}")
        if test.find("failure") is not None or test.find("error") is not None:
            raise ValueError(f"测试未通过，{filename}，{name}")
        skip = test.find("skipped")
        if skip is None:
            passed.add(name)
        else:
            skipped[name] = skip.get("message", "")
    counts = {
        "tests": len(passed) + len(skipped),
        "skipped": len(skipped),
        "errors": 0,
        "failures": 0,
    }
    if not passed or any(int(suite.attrib[k]) != value for k, value in counts.items()):
        raise ValueError(f"测试数量或结论与明细不符，{filename}")
    return {
        **counts,
        "passed": len(passed),
        "skipped_reasons": skipped,
        "seconds": float(suite.attrib["time"]),
        "when": suite.attrib["timestamp"],
    }, passed


def verify_regression(snapshot: dict, collected: bytes, read_record) -> tuple[int, int]:
    expected = collected_names(collected)
    passed = set()
    primary = set()
    for index, record in enumerate([snapshot["regression"], *snapshot["additional_runs"]]):
        summary, successes = read_junit(read_record(record), record["path"])
        for field, value in summary.items():
            if value != record[field]:
                raise ValueError(f"测试汇总不符，{record['path']} 的 {field}")
        seen = successes | summary["skipped_reasons"].keys()
        if index == 0:
            if expected != seen:
                raise ValueError(f"测试清单与主报告不符，{sorted(expected ^ seen)[:5]}")
            primary = successes
        elif not seen <= expected:
            raise ValueError(f"补充报告中有清单外测试，{sorted(seen - expected)[:5]}")
        passed.update(successes)
    if sorted(passed - primary) != sorted(snapshot["additional_unique_checks"]):
        raise ValueError("补充回归的独立通过项不符")
    if len(passed) != snapshot["passed_distinct_tests"]:
        raise ValueError("去重后的测试通过数量不符")
    return len(passed), len(expected - passed)
