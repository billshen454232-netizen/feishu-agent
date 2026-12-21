"""Keep temporary knowledge-base uploads out of the developer's Git repository."""
import os
from pathlib import Path
import subprocess

import pytest


@pytest.fixture(scope='session', autouse=True)
def isolate_test_git_discovery(tmp_path_factory):
    # --basetemp may be inside a checkout. Only explicitly initialized fixture
    # repositories below this boundary should ever be visible to Git.
    ceiling = str(Path(tmp_path_factory.getbasetemp()).resolve())
    existing = os.environ.get('GIT_CEILING_DIRECTORIES')
    with pytest.MonkeyPatch.context() as patch:
        patch.setenv('GIT_CEILING_DIRECTORIES', os.pathsep.join(filter(None, (ceiling, existing))))
        if os.environ.get('PYTEST_NO_GIT_WRITES'):
            patch.setattr(subprocess, 'run', _without_git_writes)
        yield


_run = subprocess.run


def _without_git_writes(command, *args, **kwargs):
    if isinstance(command, (tuple, list)) and command[0] == 'git':
        if 'push' in command:
            raise AssertionError('Unexpected Git push during unit tests')
        if 'add' in command or 'commit' in command:
            raise subprocess.CalledProcessError(1, command, stderr=b'Git writes disabled for unit tests')
    return _run(command, *args, **kwargs)
