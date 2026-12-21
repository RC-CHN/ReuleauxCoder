"""Enforce downward layer dependencies and acyclic runtime imports."""

import ast
from importlib.util import resolve_name
from pathlib import Path

import pytest


ROOT = Path(__file__).resolve().parents[2]
PACKAGE = ROOT / "reuleauxcoder"
ALLOWED = {
    "domain": {"domain"},
    "compat": {"compat"},
    "presentation": {"presentation", "domain"},
    "infrastructure": {"infrastructure", "domain", "compat"},
    "services": {"services", "infrastructure", "domain", "compat"},
    "extensions": {"extensions", "services", "infrastructure", "domain", "compat"},
    "app": {"app", "extensions", "services", "infrastructure", "domain", "compat", "root"},
    "root": {"infrastructure"},  # Package version metadata.
}
ALLOWED["interfaces"] = set(ALLOWED) | {"interfaces"}


def _layer(module: str) -> str:
    if module == "reuleauxcoder":
        return "root"
    if module == "reuleauxcoder.__main__":
        return "interfaces"
    return module.split(".")[1]


class _RuntimeImports(ast.NodeVisitor):
    def __init__(self, package, modules):
        self.package = package
        self.modules = modules
        self.imports = []

    def visit_If(self, node):
        if ast.unparse(node.test) in {"TYPE_CHECKING", "typing.TYPE_CHECKING"}:
            for child in node.orelse:
                self.visit(child)
        else:
            self.generic_visit(node)

    def visit_Import(self, node):
        for alias in node.names:
            self.imports.append((node.lineno, alias.name))

    def visit_ImportFrom(self, node):
        module = resolve_name("." * node.level + (node.module or ""), self.package)
        self.imports.append((node.lineno, module))
        # "from package import child" can also load a submodule.
        for alias in node.names:
            child = f"{module}.{alias.name}"
            if child in self.modules:
                self.imports.append((node.lineno, child))


@pytest.fixture(scope="module")
def runtime_imports():
    modules = {}
    for path in sorted(PACKAGE.rglob("*.py")):
        if "_tui" in path.parts:
            continue
        name = ".".join(path.relative_to(ROOT).with_suffix("").parts)
        modules[name.removesuffix(".__init__")] = path

    imports = {}
    for name, path in modules.items():
        package = name if path.name == "__init__.py" else name.rpartition(".")[0]
        visitor = _RuntimeImports(package, modules)
        visitor.visit(ast.parse(path.read_text(encoding="utf-8"), filename=str(path)))
        imports[name] = [
            (path.relative_to(ROOT), line, target)
            for line, target in visitor.imports
            if target == "reuleauxcoder" or target.startswith("reuleauxcoder.")
        ]
    return imports


def test_top_level_layer_dependencies_flow_downward(runtime_imports):
    violations = []
    for module, imports in runtime_imports.items():
        source = _layer(module)
        for path, line, target in imports:
            destination = _layer(target)
            if destination not in ALLOWED.get(source, set()):
                violations.append(f"{path}:{line}: {source} -> {destination} ({target})")
    assert not violations, "\n".join(violations)


def _assert_downward_imports(package: str, forbidden: dict[str, set[str]]) -> None:
    directory = ROOT.joinpath(*package.split("."))
    for name, blocked in forbidden.items():
        path = directory / f"{name}.py"
        targets = {f"{package}.{item}" for item in blocked}
        visitor = _RuntimeImports(package, targets)
        # Visit import statements directly so TYPE_CHECKING branches count too.
        for node in ast.walk(ast.parse(path.read_text(encoding="utf-8"))):
            if isinstance(node, (ast.Import, ast.ImportFrom)):
                visitor.visit(node)
        for line, target in visitor.imports:
            assert target not in targets, f"{path}:{line}: {name} -> {target}"


def test_session_persistence_imports_flow_downward_even_for_type_checking():
    _assert_downward_imports(
        "reuleauxcoder.infrastructure.persistence",
        {
            "session_io": {"session_store", "session_directory", "session_inventory"},
            "session_directory": {"session_store", "session_inventory"},
            "session_inventory": {"session_store", "session_directory"},
        },
    )


def test_llm_modules_import_downward_even_for_type_checking():
    # The package also re-exports LLM from client.py.
    blocked = {"client", "LLM"}
    _assert_downward_imports(
        "reuleauxcoder.services.llm",
        {"streaming": blocked, "providers": blocked, "diagnostics": blocked},
    )


def test_tool_stages_import_downward_even_for_type_checking():
    # The package also exposes Agent through a lazy import of agent.py.
    blocked = {"agent", "Agent", "tool_execution"}
    _assert_downward_imports(
        "reuleauxcoder.domain.agent",
        {"tool_approval_stage": blocked, "tool_outcome_validation": blocked},
    )


def test_agent_input_modules_import_downward_even_for_type_checking():
    blocked = {"agent", "Agent", "loop", "tool_execution"}
    _assert_downward_imports(
        "reuleauxcoder.domain.agent",
        {
            "steering": blocked | {"subagent_injection"},
            "subagent_injection": blocked | {"steering"},
        },
    )


def test_subagent_modules_import_downward_even_for_type_checking():
    _assert_downward_imports(
        "reuleauxcoder.extensions.subagent",
        {
            "execution": {"manager", "mailbox", "restore"},
            "mailbox": {"manager", "restore", "execution"},
            "restore": {"manager", "execution"},
        },
    )


def test_lsp_modules_import_downward_even_for_type_checking():
    above_client = {"status", "diagnostics_store", "transport_pool", "manager"}
    _assert_downward_imports(
        "reuleauxcoder.extensions.lsp",
        {
            "errors": above_client | {"client", "protocol"},
            "protocol": above_client | {"client"},
            "client": above_client,
            "status": {"manager", "diagnostics_store", "transport_pool"},
            "diagnostics_store": {"manager", "transport_pool"},
            "transport_pool": {"manager", "diagnostics_store"},
        },
    )


def test_remote_exec_modules_import_downward_even_for_type_checking():
    blocked = {"backend", "http_service", "chat_session"}
    _assert_downward_imports(
        "reuleauxcoder.extensions.remote_exec",
        {
            "workspace_port": blocked | {"process_port"},
            "process_port": blocked | {"workspace_port"},
            "chat_session": {"http_service", "backend"},
        },
    )


def test_builtin_web_and_shell_tools_import_downward_even_for_type_checking():
    _assert_downward_imports(
        "reuleauxcoder.extensions.tools.builtin",
        {
            "_web_extract": {"web", "_web_search"},
            "_web_search": {"web"},
            "_shell_common": {"shell", "shell_session"},
            "shell_session": {"shell"},
        },
    )


def test_no_runtime_module_import_cycles(runtime_imports):
    graph = {
        module: {target for _, _, target in imports if target in runtime_imports}
        for module, imports in runtime_imports.items()
    }

    # Tarjan's algorithm keeps unfinished components on the stack.
    indices = {}
    lowlinks = {}
    stack = []
    on_stack = set()
    cycles = []

    def visit(module):
        indices[module] = lowlinks[module] = len(indices)
        stack.append(module)
        on_stack.add(module)
        for target in graph[module]:
            if target not in indices:
                visit(target)
                lowlinks[module] = min(lowlinks[module], lowlinks[target])
            elif target in on_stack:
                lowlinks[module] = min(lowlinks[module], indices[target])

        if lowlinks[module] == indices[module]:
            component = []
            while True:
                member = stack.pop()
                on_stack.remove(member)
                component.append(member)
                if member == module:
                    break
            if len(component) > 1:
                cycles.append(sorted(component))

    for module in graph:
        if module not in indices:
            visit(module)
    assert cycles == [], "\n".join(", ".join(group) for group in sorted(cycles))
