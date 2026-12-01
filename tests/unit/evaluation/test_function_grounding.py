from pathlib import Path

from codesense.lang.java.scanner import JavaDeclarationScanner
from evaluation.function_grounding import FunctionGrounder

JAVA_SOURCE = """package sample;
public final class Sample {
    private int field;
    public Sample() {}
    public void alpha() {
        Runnable task = new Runnable() {
            @Override
            public void run() {}
        };
    }
    public void beta() {}
}
"""


def _write_java(repo: Path) -> str:
    relative = "src/main/java/sample/Sample.java"
    path = repo / relative
    path.parent.mkdir(parents=True)
    path.write_text(JAVA_SOURCE, encoding="utf-8")
    return relative


def test_functions_in_range_finds_methods_and_constructor(tmp_path: Path) -> None:
    java_file = _write_java(tmp_path)
    grounder = FunctionGrounder(tmp_path)

    assert grounder.functions_in_range(java_file, 4, 4) == ("Sample",)
    assert grounder.functions_in_range(java_file, 5, 5) == ("alpha",)
    assert grounder.functions_in_range(java_file, 11, 11) == ("beta",)


def test_functions_in_range_returns_all_crossed_callables_in_source_order(
    tmp_path: Path,
) -> None:
    java_file = _write_java(tmp_path)

    assert FunctionGrounder(tmp_path).functions_in_range(java_file, 4, 11) == (
        "Sample",
        "alpha",
        "run",
        "beta",
    )


def test_functions_in_range_prefers_innermost_callable_for_one_line(tmp_path: Path) -> None:
    java_file = _write_java(tmp_path)

    assert FunctionGrounder(tmp_path).functions_in_range(java_file, 8, 8) == ("run",)


def test_functions_in_range_ignores_class_fields(tmp_path: Path) -> None:
    java_file = _write_java(tmp_path)

    assert FunctionGrounder(tmp_path).functions_in_range(java_file, 3, 3) == ()


def test_existing_functions_returns_normalized_declared_names(tmp_path: Path) -> None:
    java_file = _write_java(tmp_path)

    assert FunctionGrounder(tmp_path).existing_functions(
        java_file, ("Sample.alpha()", "missing", "beta")
    ) == ("alpha", "beta")


def test_grounder_rejects_paths_outside_repository(tmp_path: Path) -> None:
    outside = tmp_path.parent / "Outside.java"
    outside.write_text("public class Outside { void leaked() {} }", encoding="utf-8")

    assert FunctionGrounder(tmp_path).functions_in_range("../Outside.java", 1, 1) == ()


def test_grounder_degrades_for_missing_or_unparseable_files(tmp_path: Path) -> None:
    class BrokenScanner:
        def scan(self, source: str) -> object:
            raise ValueError("broken parser")

    java_file = _write_java(tmp_path)
    grounder = FunctionGrounder(tmp_path, scanner=BrokenScanner())  # type: ignore[arg-type]

    assert grounder.functions_in_range("src/main/java/Missing.java", 1, 2) == ()
    assert grounder.functions_in_range(java_file, 1, 12) == ()


def test_grounder_scans_each_file_once(tmp_path: Path) -> None:
    class CountingScanner:
        def __init__(self) -> None:
            self.delegate = JavaDeclarationScanner.for_java()
            self.calls = 0

        def scan(self, source: str) -> object:
            self.calls += 1
            return self.delegate.scan(source)

    java_file = _write_java(tmp_path)
    scanner = CountingScanner()
    grounder = FunctionGrounder(tmp_path, scanner=scanner)  # type: ignore[arg-type]

    assert grounder.functions_in_range(java_file, 5, 5) == ("alpha",)
    assert grounder.existing_functions(java_file, ("alpha", "missing")) == ("alpha",)
    assert grounder.classes_in_range(java_file, 2, 2) == ("Sample",)
    assert grounder.existing_classes(java_file, ("Sample", "Missing")) == ("Sample",)
    assert scanner.calls == 1


def test_classes_in_range_requires_declaration_line_and_class_kind(tmp_path: Path) -> None:
    relative = "src/main/java/sample/Outer.java"
    path = tmp_path / relative
    path.parent.mkdir(parents=True)
    path.write_text(
        "public class Outer {\n"
        "    class Duplicate {}\n"
        "    class Holder {\n"
        "        class Duplicate {}\n"
        "        void run() {}\n"
        "    }\n"
        "}\n"
        "interface Service {}\n"
        "enum Mode { ON }\n"
        "record Point(int x) {}\n",
        encoding="utf-8",
    )
    grounder = FunctionGrounder(tmp_path)

    assert grounder.classes_in_range(relative, 1, 1) == ("Outer",)
    assert grounder.classes_in_range(relative, 3, 3) == ("Holder",)
    assert grounder.classes_in_range(relative, 5, 5) == ()
    assert grounder.classes_in_range(relative, 8, 10) == ()
    assert grounder.existing_classes(relative, ("Outer", "Holder", "Duplicate", "Service")) == (
        "Outer",
        "Holder",
    )


def test_class_grounding_rejects_missing_or_external_paths(tmp_path: Path) -> None:
    grounder = FunctionGrounder(tmp_path)

    assert grounder.classes_in_range("src/main/java/Missing.java", 1, 2) == ()
    assert grounder.existing_classes("../Outside.java", ("Outside",)) == ()


def test_python_grounder_resolves_qualified_methods(tmp_path: Path) -> None:
    file = "config.py"
    (tmp_path / file).write_text(
        "class Loader:\n    def load(self):\n        pass\n\n"
        "class Fallback:\n    def load(self):\n        pass\n\n"
        "async def refresh():\n    pass\n",
        encoding="utf-8",
    )
    grounder = FunctionGrounder(tmp_path, language="python")
    assert grounder.functions_in_range(file, 2, 7) == ("Loader.load", "Fallback.load")
    assert grounder.functions_in_range(file, 3, 3) == ("Loader.load",)
    assert grounder.classes_in_range(file, 1, 1) == ("Loader",)
    assert grounder.classes_in_range(file, 2, 3) == ()
    assert grounder.existing_functions(
        file, ["load", "Loader.load", "refresh()", "Missing.refresh", "added_later"]
    ) == ("Loader.load", "refresh")
