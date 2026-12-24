import shutil
import subprocess
from pathlib import Path

import pytest

from web import bot_state, server


def test_incremental_log_poll_handles_bursts_gaps_and_resets():
    bot_state.reset()
    client = server.create_app().test_client()
    initial = client.get('/api/logs').get_json()['cursor']
    try:
        for i in range(150):
            bot_state.append_log(f'line {i}')
        data = client.get('/api/logs/changes', query_string={'after': initial}).get_json()
        assert data['lines'] == [f'line {i}' for i in range(150)]
        assert not data['gap'] and not data['reset']
        assert client.get('/api/logs/changes', query_string={'after': data['cursor']}).get_json()['lines'] == []

        for i in range(bot_state.LOG_BUFFER_LINES + 1):
            bot_state.append_log(f'burst {i}')
        overflow = client.get('/api/logs/changes', query_string={'after': data['cursor']}).get_json()
        assert overflow['gap'] and len(overflow['lines']) == bot_state.LOG_BUFFER_LINES
        assert overflow['lines'][0] == 'burst 1'

        bot_state.reset()
        assert client.get('/api/logs/changes', query_string={'after': data['cursor']}).get_json()['reset']
        assert client.get('/api/logs/changes', query_string={'after': 'invalid'}).status_code == 400
    finally:
        bot_state.reset()


def test_browser_fallback_polling_logic():
    node = shutil.which('node')
    if not node:
        pytest.skip('Node.js is required for the JavaScript fallback test')
    script = Path(__file__).with_name('test_log_fallback.js')
    result = subprocess.run([node, str(script)], capture_output=True, text=True, timeout=15)
    assert result.returncode == 0, result.stdout + result.stderr
