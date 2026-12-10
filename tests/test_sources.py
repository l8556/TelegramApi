# -*- coding: utf-8 -*-
"""
Checks of the sources of the whole package: only telegram/utils/log.py prints, and every module imports
its package relatively.
"""
import ast
import pathlib
import re

import pytest

import telegram

PACKAGE_DIR = pathlib.Path(telegram.__file__).resolve().parent
SOURCES = sorted(path.relative_to(PACKAGE_DIR).as_posix() for path in PACKAGE_DIR.glob('**/*.py'))
LOG_MODULE = 'utils/log.py'
RICH_MARKUP = re.compile(r'\[/?(?:bold |italic )?(?:red|green|cyan|yellow|blue|magenta|bold|italic)\]')


def parse(source: str) -> ast.Module:
    return ast.parse((PACKAGE_DIR / source).read_text(encoding='utf-8'))


def get_prints(tree: ast.Module) -> list:
    """
    Returns what prints in a module or lets it print: the calls of print (the builtin one, builtins.print,
    the print of a rich console) and the imports of rich, as 'line: text'.
    """
    found = []

    for node in ast.walk(tree):
        if isinstance(node, ast.Call):
            function = node.func
            name = function.id if isinstance(function, ast.Name) else getattr(function, 'attr', None)

            if name == 'print':
                found.append(f"{node.lineno}: a call of print")
        elif isinstance(node, ast.Import):
            modules = [alias.name for alias in node.names]

            if any(module.split('.')[0] == 'rich' for module in modules):
                found.append(f"{node.lineno}: import of rich")
        elif isinstance(node, ast.ImportFrom):
            if (node.module or '').split('.')[0] == 'rich' or any(alias.name == 'print' for alias in node.names):
                found.append(f"{node.lineno}: import from {node.module}")

    return found


def test_sources_of_the_package_are_found():
    assert set(SOURCES) >= {
        '__init__.py', 'config.py', 'telegram.py', LOG_MODULE, 'utils/File.py', 'utils/Str.py', 'Auth/Auth.py',
        'Proxy/Proxy.py', 'Proxy/ProxyFile.py', 'Proxy/ProxyChecker.py', 'Send/Send.py', 'Send/Message.py',
        'Send/Document.py', 'Send/MediaGroup.py', 'Send/tools/Caption.py', 'Send/tools/telegram_request.py',
    }


def test_the_log_module_is_the_one_that_prints():
    assert get_prints(parse(LOG_MODULE)) != []


@pytest.mark.parametrize('source', [source for source in SOURCES if source != LOG_MODULE])
def test_module_does_not_print_itself(source):
    """
    Every line of the package goes through telegram.utils.log: a print of its own would raise with a closed
    stdout and would not reach the handler of set_log_handler.
    """
    assert get_prints(parse(source)) == []


@pytest.mark.parametrize('source', SOURCES)
def test_module_has_no_rich_markup_in_its_texts(source):
    """
    The lines are printed as they are: a '[red]' in a text would be shown to the reader.
    """
    texts = [
        node.value for node in ast.walk(parse(source)) if isinstance(node, ast.Constant) and isinstance(node.value, str)
    ]

    assert [text for text in texts if RICH_MARKUP.search(text)] == []


@pytest.mark.parametrize('source', SOURCES)
def test_module_imports_its_package_relatively(source):
    tree = parse(source)
    absolute = [
        node.lineno for node in ast.walk(tree)
        if (isinstance(node, ast.ImportFrom) and node.level == 0 and (node.module or '').split('.')[0] == 'telegram')
        or (isinstance(node, ast.Import) and any(alias.name.split('.')[0] == 'telegram' for alias in node.names))
    ]

    assert absolute == []
