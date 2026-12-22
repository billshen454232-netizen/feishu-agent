"""Check collection policy and eval entry points without running other suites."""
import ast
import configparser
import fnmatch
import py_compile
import tempfile
from pathlib import Path

from .checks import ROOT, check, credential_lines, guarded

SUITES = {'failure_replayer', 'security_fuzz', 'concurrency_contracts', 'team_kb_eval', 'drift_gate'}


def pytest_settings():
    ini = configparser.ConfigParser(interpolation=None)
    ini.read_string((ROOT / 'pytest.ini').read_text(encoding='utf-8-sig'))
    return ini['pytest']


def isolates_tmp(settings):
    paths = settings.get('testpaths', '').split()
    exclude = settings.get('norecursedirs', '').split()
    roots = [p.replace('\\', '/').removeprefix('./').split('/')[0] for p in paths]
    return (bool(roots) and 'tests' in roots and all(r not in ('', '.', '..') and
            not fnmatch.fnmatch('tmp_test', r) for r in roots) and not any('..' in Path(p).parts for p in paths)
            or any(fnmatch.fnmatch('tmp_test', p.rstrip('/')) for p in exclude))


def pytest_probe():
    settings = pytest_settings()
    issue = {} if isolates_tmp(settings) else {
        'testpaths': settings.get('testpaths', '').split(),
        'norecursedirs': settings.get('norecursedirs', '').split(),
        'tmp_test_present': (ROOT / 'tmp_test').is_dir(),
    }
    yield check('pytest.tmp_test', ['pytest.ini:1 [pytest].testpaths,norecursedirs', 'tmp_test/'], {}, issue,
                '在 [pytest] 下添加 testpaths = tests，复跑 python -m eval.drift_gate --probes。'
                '本次直接隔离可运行 python -m pytest -o testpaths=tests -p no:cacheprovider')


def suite_checks(folder):
    rel = folder.relative_to(ROOT).as_posix()
    paths = [f'{rel}/{name}.py' for name in ('__init__', '__main__', 'runner')]
    issues = [p for p in paths if not (ROOT / p).is_file()]
    if not issues:
        entry, runner = [ast.parse((ROOT / p).read_text(encoding='utf-8-sig')) for p in paths[1:]]
        if not any(isinstance(n, ast.ImportFrom) and (n.module or '').split('.')[-1] == 'runner'
                   and any(a.name == 'main' for a in n.names) for n in ast.walk(entry)):
            issues.append('runner import')
        if not any(isinstance(n, ast.Call) and isinstance(n.func, ast.Name) and n.func.id == 'main'
                   for n in ast.walk(entry)):
            issues.append('main call')
        if not any(isinstance(n, ast.FunctionDef) and n.name == 'main' for n in runner.body):
            issues.append('main definition')
    yield check(folder.name + '.entry', paths, [], issues, '恢复包、模块入口和 runner.main 调用。')
    hits = []
    for path in sorted(folder.rglob('*')):
        if path.is_symlink() or not path.is_file():
            continue
        sample = 'samples' in path.parts or path.name.endswith('_schema.json')
        if path.suffix not in {'.py', '.md', '.mjs'} and not (sample and path.suffix in {'.json', '.jsonl'}):
            continue
        hits.extend(f'{path.relative_to(ROOT).as_posix()}:{i}' for i in credential_lines(path.read_text(encoding='utf-8-sig')))
    yield check(folder.name + '.credentials', [rel + '/**'], [], hits, '清除命中位置的明文凭据，使用运行时注入或短占位符。')


def hygiene_checks():
    settings = pytest_settings()
    yield check('pytest.targeted', ['pytest.ini::[pytest]', 'tests/test_drift_gate.py'], True,
                (ROOT / 'tests/test_drift_gate.py').is_file() and any(
                    fnmatch.fnmatch('test_drift_gate.py', pattern)
                    for pattern in settings.get('python_files', 'test_*.py *_test.py').split()) and not any(
                    fnmatch.fnmatch('tests', p) for p in settings.get('norecursedirs', '').split()),
                '恢复 tests/ 定向收集。根目录误收集由 --probes 独立检测。')
    folders = SUITES | {p.name for p in (ROOT / 'eval').iterdir() if p.is_dir() and not p.name.startswith(('.', '__'))}
    for name in sorted(folders):
        yield from guarded(name, ['eval/' + name], suite_checks, ROOT / 'eval' / name)
    with tempfile.TemporaryDirectory(prefix='d6-compile-') as tmp:
        for base in ('src', 'eval'):
            errors = []
            files = sorted((ROOT / base).rglob('*.py'))
            for path in files:
                try:
                    py_compile.compile(str(path), cfile=str(Path(tmp) / 'code.pyc'), doraise=True)
                except py_compile.PyCompileError as exc:
                    errors.append(f"{path.relative_to(ROOT).as_posix()}:{getattr(exc.exc_value, 'lineno', '?')}")
            yield check(base + '.compile', [base + '/**/*.py'], {'nonempty': True, 'errors': []},
                        {'nonempty': bool(files), 'errors': errors}, '修复报错行后复跑 repo_hygiene。')
