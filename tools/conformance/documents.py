"""適合テスト文書に記載された件数・版番号の集計、同期、整合検査を行う。"""

import re

from manifest import VERSION, read_json

MANIFEST_VERSION_PATTERN = re.compile(r'^VERSION = "([^"]+)"$', re.M)

# 場面のファイルの置き場所（conformance/ からの相対ディレクトリ）と、文書の内訳の名前。
SCENARIO_GROUPS = {
    "scenarios/core": "common",
    "dynamodb": "dynamodb",
    "memory": "memory",
    "sqlite": "sqlite",
    "spanner": "spanner",
    "bigtable": "bigtable",
    "scenarios/stores": "shared",
}

JAPANESE_COUNTS = (
    re.compile(
        r"値(\d+)件、操作場面(\d+)件（共通(\d+)件・DynamoDB固有(\d+)件・メモリ固有(\d+)件・SQLite固有(\d+)件・"
        r"Spanner固有(\d+)件・Bigtable固有(\d+)件・SQLite・Spanner・Bigtable に共通の共有(\d+)件）、配置(\d+)件の計(\d+)件で、"
        r"(\d+)規則を対象とする。7つの仕様の文書が定義する(\d+)規則"
    ),
    (
        "values",
        "scenarios",
        "common",
        "dynamodb",
        "memory",
        "sqlite",
        "spanner",
        "bigtable",
        "shared",
        "layout",
        "total",
        "covered_rules",
        "defined_rules",
    ),
)

ENGLISH_COUNTS = (
    re.compile(
        r"It has (\d+) cases in total: (\d+) values, (\d+) operation scenarios \((\d+) common, (\d+) DynamoDB-specific, "
        r"(\d+) memory-specific, (\d+) SQLite-specific, (\d+) Spanner-specific, (\d+) Bigtable-specific, and (\d+) shared "
        r"scenario common to SQLite, Spanner, and Bigtable\), and (\d+) layout, covering (\d+) rules\. Of the (\d+) rules"
    ),
    (
        "total",
        "values",
        "scenarios",
        "common",
        "dynamodb",
        "memory",
        "sqlite",
        "spanner",
        "bigtable",
        "shared",
        "layout",
        "covered_rules",
        "defined_rules",
    ),
)

# 手で書いた件数の文を持つ文書（リポジトリのルートからの相対パス）。
DOCUMENT_COUNTS = {
    "conformance/README.md": JAPANESE_COUNTS,
    "docs/conformance-guide.ja.md": JAPANESE_COUNTS,
    "docs/conformance-guide.md": ENGLISH_COUNTS,
}

# 現行の版番号を記載する文書と抽出パターン（各パターンは文書内にちょうど 1 回現れる）。
DOCUMENT_VERSIONS = {
    "conformance/README.md": (re.compile(r"データの版は `(\d+\.\d+\.\d+)` である。"),),
    "docs/conformance-guide.ja.md": (
        re.compile(r"データの版は `(\d+\.\d+\.\d+)` である。"),
        re.compile(r"配布物の版（`(\d+\.\d+\.\d+)`）"),
    ),
    "docs/conformance-guide.md": (
        re.compile(r"The version of the data is `(\d+\.\d+\.\d+)`\."),
        re.compile(r"pinned to the version of the distribution \(`(\d+\.\d+\.\d+)`\)"),
    ),
    "docs/spec/README.md": (re.compile(r"\(v(\d+\.\d+\.\d+), \d{4}-\d{2}-\d{2}; "),),
    "docs/spec/README.ja.md": (re.compile(r"（v(\d+\.\d+\.\d+)、\d{4}-\d{2}-\d{2}。"),),
}

DOCUMENT_FILES = tuple(sorted(set(DOCUMENT_COUNTS) | set(DOCUMENT_VERSIONS)))


def read_manifest_version(repository_root):
    text = (repository_root / "tools/conformance/manifest.py").read_text(
        encoding="utf-8"
    )
    found = MANIFEST_VERSION_PATTERN.findall(text)
    if len(found) != 1:
        raise ValueError(
            f"tools/conformance/manifest.py: VERSION の行が 1 つではない（{len(found)} 個）"
        )
    return found[0]


def manifest_version(document_root):
    manifest_script = document_root / "tools/conformance/manifest.py"
    if manifest_script.is_file():
        return read_manifest_version(document_root)
    return VERSION


def specification_rules(spec_root):
    core = (spec_root / "core-contract.md").read_text(encoding="utf-8")
    dynamo = (spec_root / "storage" / "dynamodb.md").read_text(encoding="utf-8")
    memory = (spec_root / "storage" / "memory.md").read_text(encoding="utf-8")
    hash_spec = (spec_root / "storage" / "hash.md").read_text(encoding="utf-8")
    sqlite = (spec_root / "storage" / "sqlite.md").read_text(encoding="utf-8")
    spanner = (spec_root / "storage" / "spanner.md").read_text(encoding="utf-8")
    bigtable = (spec_root / "storage" / "bigtable.md").read_text(encoding="utf-8")
    texts = "\n".join([core, dynamo, memory, hash_spec, sqlite, spanner, bigtable])
    # defined は 7 つの仕様の文書が定義の行で定める規則（区分は日本語の必須・推奨・任意と英語の MUST・SHOULD・MAY）。判断番号 D-n・MEM-D・SQ-D・SPN-D・BT-D と草案の規則は含めない。
    defined = set(
        re.findall(
            r"^- \*\*(?:必須|推奨|任意|MUST|SHOULD|MAY) ([A-Z]+-\d+)\*\*", texts, re.M
        )
    )
    # 判断番号のうち、DynamoDB の D-n と Bigtable の BT-D6a（封筒の値の表の rules）だけは網羅の対象にする。
    active = (
        defined
        | set(re.findall(r"^\| (D-\d+) \|", dynamo, re.M))
        | set(re.findall(r"^\| (BT-D6a) \|", bigtable, re.M))
    )
    mentioned = set(
        re.findall(
            r"\b(?:K|T|H|W|R|E|S|SP|DY|D|F|L|MEM|SQ|SPN|BT)-\d+\b|\bBT-D6a\b", texts
        )
    )
    return active, mentioned, defined


def count_facts(documents, covered, defined):
    facts = {
        "values": 0,
        "scenarios": 0,
        "layout": 0,
        "covered_rules": len(covered),
        "defined_rules": len(defined),
    }
    facts.update({group: 0 for group in SCENARIO_GROUPS.values()})
    for relative, document in documents.items():
        cases = len(document.get("cases", []))
        if document["format"] in {"values", "layout"}:
            facts[document["format"]] += cases
        elif document["format"] == "scenarios":
            group = SCENARIO_GROUPS.get(relative.rsplit("/", 1)[0])
            if group is None:
                raise ValueError(f"{relative}: 件数の内訳の分類がない場面のファイル")
            facts["scenarios"] += cases
            facts[group] += cases
    facts["total"] = facts["values"] + facts["scenarios"] + facts["layout"]
    return facts


def collect_facts(conformance_root, spec_root):
    _, _, defined = specification_rules(spec_root)
    documents = {}
    for path in sorted(conformance_root.rglob("*.json")):
        if (
            path.parent == conformance_root / "schema"
            or path == conformance_root / "manifest.json"
        ):
            continue
        documents[path.relative_to(conformance_root).as_posix()] = read_json(path)
    covered = {
        rule
        for document in documents.values()
        for case in document.get("cases", [])
        for rule in case["rules"]
    }
    return count_facts(documents, covered, defined)


def format_counts_sentence(relative, facts):
    if DOCUMENT_COUNTS[relative] is ENGLISH_COUNTS:
        return (
            f"It has {facts['total']} cases in total: {facts['values']} values, "
            f"{facts['scenarios']} operation scenarios ({facts['common']} common, "
            f"{facts['dynamodb']} DynamoDB-specific, {facts['memory']} memory-specific, "
            f"{facts['sqlite']} SQLite-specific, {facts['spanner']} Spanner-specific, "
            f"{facts['bigtable']} Bigtable-specific, and {facts['shared']} shared scenario "
            f"common to SQLite, Spanner, and Bigtable), and {facts['layout']} layout, "
            f"covering {facts['covered_rules']} rules. Of the {facts['defined_rules']} rules"
        )
    return (
        f"値{facts['values']}件、操作場面{facts['scenarios']}件（共通{facts['common']}件・"
        f"DynamoDB固有{facts['dynamodb']}件・メモリ固有{facts['memory']}件・SQLite固有{facts['sqlite']}件・"
        f"Spanner固有{facts['spanner']}件・Bigtable固有{facts['bigtable']}件・"
        f"SQLite・Spanner・Bigtable に共通の共有{facts['shared']}件）、配置{facts['layout']}件の計"
        f"{facts['total']}件で、{facts['covered_rules']}規則を対象とする。7つの仕様の文書が定義する"
        f"{facts['defined_rules']}規則"
    )


def sync_document_counts(relative, text, facts):
    pattern, _ = DOCUMENT_COUNTS[relative]
    updated, found = pattern.subn(format_counts_sentence(relative, facts), text)
    if found != 1:
        raise ValueError(f"{relative}: 件数の文が 1 つではない（{found} 個）")
    return updated


def check_document_counts(document_root, facts):
    for relative, (pattern, names) in DOCUMENT_COUNTS.items():
        matches = pattern.findall(
            (document_root / relative).read_text(encoding="utf-8")
        )
        if len(matches) != 1:
            raise ValueError(
                f"{relative}: 件数の文が 1 つではない（{len(matches)} 個）"
            )
        wrong = [
            f"{name} は文書で {written}、実数は {facts[name]}"
            for name, written in zip(names, matches[0])
            if int(written) != facts[name]
        ]
        if wrong:
            raise ValueError(f"{relative}: 文書の数が実数と違う: " + "; ".join(wrong))


def check_document_versions(document_root, expected_version):
    for relative, patterns in DOCUMENT_VERSIONS.items():
        text = (document_root / relative).read_text(encoding="utf-8")
        for pattern in patterns:
            matches = pattern.findall(text)
            if len(matches) != 1:
                raise ValueError(
                    f"{relative}: 版の記述が 1 つではない（{len(matches)} 個）: {pattern.pattern}"
                )
            if matches[0] != expected_version:
                raise ValueError(
                    f"{relative}: 文書の版が実データと違う: 文書で {matches[0]}、期待は {expected_version}"
                )
