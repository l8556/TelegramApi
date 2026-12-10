# -*- coding: utf-8 -*-
"""
Checks of the files in .github: what Dependabot updates, the rights of the token in the workflows and
the versions of the tools that the workflows run. The files are read as text: the project has no YAML parser.
"""
import re
from pathlib import Path

import pytest

GITHUB_DIR = Path(__file__).resolve().parent.parent / '.github'
MAX_LINE_LENGTH = 80  # The default of the line-length rule of yamllint, which fails the Yamllint job
WORKFLOW_SUFFIXES = ('.yml', '.yaml')  # GitHub runs the files of .github/workflows with either extension


def get_workflows(directory: Path) -> list:
    """
    Returns the names of the workflow files of a directory, sorted: its files with the extension .yml
    or .yaml, written in letters of any case.
    """
    return sorted(
        path.name for path in directory.iterdir() if path.is_file() and path.suffix.lower() in WORKFLOW_SUFFIXES
    )


WORKFLOWS = get_workflows(GITHUB_DIR / 'workflows')


def read(*names: str) -> str:
    return GITHUB_DIR.joinpath(*names).read_text(encoding='utf-8')


def get_top_level_block(text: str, key: str) -> list:
    """
    Returns the lines of a top-level mapping of a YAML file, without the line of its key.
    """
    lines = text.splitlines()
    start = lines.index(f"{key}:") + 1
    end = next((number for number in range(start, len(lines)) if lines[number][:1].strip()), len(lines))
    return [line for line in lines[start:end] if line.strip()]


def get_updates() -> dict:
    """
    Returns the entries of dependabot.yml: {package ecosystem: the text of the entry}.
    """
    entries = re.split(r'^  - package-ecosystem: ', read('dependabot.yml'), flags=re.MULTILINE)[1:]
    return {entry.split()[0].strip('"\''): entry for entry in entries}


def test_workflows_are_the_three_known_ones():
    assert WORKFLOWS == ['json-lint.yml', 'linting.yml', 'tests.yml']


@pytest.mark.parametrize('name', ['release.yaml', 'release.yml', 'RELEASE.YAML', 'Release.Yml'])
def test_workflow_file_with_either_extension_is_seen(tmp_path, name):
    """
    GitHub runs the files of .github/workflows that end with .yml or with .yaml. A workflow that the checks
    of this module do not see is not checked at all, and is not counted with the known ones.
    The case of the extension is not looked at: a file that may be a workflow is better seen than missed.
    """
    for file_name in ('tests.yml', name, 'README.md', 'yml', 'notes.yml.txt'):
        (tmp_path / file_name).write_text('name: Release\n', encoding='utf-8')
    (tmp_path / 'actions.yaml').mkdir()

    assert get_workflows(tmp_path) == sorted([name, 'tests.yml'])


@pytest.mark.parametrize('name', WORKFLOWS)
def test_workflow_gives_its_token_only_the_right_to_read_the_code(name):
    assert get_top_level_block(read('workflows', name), 'permissions') == ['  contents: read']


@pytest.mark.parametrize('name', WORKFLOWS)
def test_workflow_has_no_permissions_of_a_job_that_widen_the_top_ones(name):
    assert len(re.findall(r'^\s*permissions:', read('workflows', name), flags=re.MULTILINE)) == 1


@pytest.mark.parametrize('name', WORKFLOWS)
def test_workflow_passes_no_secret_to_a_step(name):
    assert 'secrets.' not in read('workflows', name)
    assert 'github.token' not in read('workflows', name)


@pytest.mark.parametrize('name', WORKFLOWS)
def test_workflow_runs_actions_only_at_a_version_or_a_commit(name):
    """
    An action taken from a branch, like '@master', runs whatever its owner pushes there.
    """
    uses = re.findall(r'^\s*(?:- )?uses: (\S+)', read('workflows', name), flags=re.MULTILINE)
    versioned = re.compile(r'[\w.-]+/[\w./-]+@(v\d+(\.\d+)*|[0-9a-f]{40})')

    assert uses, 'the workflow checks out the code with an action'
    assert [action for action in uses if not versioned.fullmatch(action)] == []


def test_yamllint_runs_without_an_action():
    text = read('workflows', 'linting.yml')

    assert re.findall(r'^        run: (.*yamllint.*)$', text, flags=re.MULTILINE) == ['pipx run yamllint .']
    assert 'yamllint-github-action' not in text


def test_markdownlint_cli_is_pinned_to_a_version():
    installs = re.findall(r'npm install -g (\S+)', read('workflows', 'linting.yml'))

    assert len(installs) == 1
    assert re.fullmatch(r'markdownlint-cli@\d+\.\d+\.\d+', installs[0])


def test_dependabot_updates_the_packages_and_the_actions():
    assert list(get_updates()) == ['uv', 'github-actions']
    assert 'gitsubmodule' not in read('dependabot.yml')


def test_dependabot_looks_at_the_actions_every_week():
    entry = get_updates()['github-actions']

    assert re.search(r'^    directory: "/"$', entry, flags=re.MULTILINE)
    assert re.search(r'^    schedule:\n      interval: weekly$', entry, flags=re.MULTILINE)


@pytest.mark.parametrize('names', [('dependabot.yml',)] + [('workflows', name) for name in WORKFLOWS])
def test_yaml_lines_fit_the_line_length_of_yamllint(names):
    """
    yamllint lets a line pass the limit only if it is one word, like a long url in a comment.
    """
    too_long = [
        number for number, line in enumerate(read(*names).splitlines(), start=1)
        if len(line) > MAX_LINE_LENGTH and ' ' in re.sub(r'^\s*(#+ |- )?', '', line)
    ]

    assert too_long == []
