import os
from pathlib import Path
from datetime import date

import pytest

from brainsong import secrets, pipeline, cli


def test_no_key_fails_before_state(monkeypatch, tmp_path):
    monkeypatch.setattr(pipeline, 'api_key', lambda: '')
    path = tmp_path / 'state.sqlite3'
    with pytest.raises(secrets.KeyConfigurationError, match='ZHIPU_API_KEY'):
        pipeline.run(Path(__file__).resolve().parents[1], date.today(), state_path=path, key_prompt=lambda: '')
    assert not path.exists()


def test_noninteractive_no_prompt(monkeypatch):
    monkeypatch.setattr(cli.sys, 'stdin', None)
    assert cli.prompt_key() == ''


@pytest.mark.skipif(os.name != 'nt', reason='Windows DPAPI')
def test_local_encrypted_key(monkeypatch, tmp_path):
    monkeypatch.setenv('LOCALAPPDATA', str(tmp_path))
    monkeypatch.delenv('REPO_LLM_API_KEY', raising=False)
    monkeypatch.setenv('ZHIPU_API_KEY', '   ')
    secrets.save_key('dummy-value-for-test')
    assert b'dummy-value-for-test' not in secrets.key_path().read_bytes()
    assert secrets.api_key() == 'dummy-value-for-test'
    monkeypatch.setenv('ZHIPU_API_KEY', 'override')
    assert secrets.api_key() == 'override'
