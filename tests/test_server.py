"""Storage, logging and serving: what's on disk, the log, and the unix socket."""

import asyncio
import logging
import sys

import aiohttp
import pytest

from hotpocket import server


def test_log_lines_cannot_be_forged():
    # Say an upstream error page: its text is logged, and mustn't start lines of its own.
    record = logging.makeLogRecord({"msg": "(429: <html>\n2026-01-01 00:00:00 INFO forged)"})
    assert server.OneLine("%(message)s").format(record) == "(429: <html>\\x0a2026-01-01 00:00:00 INFO forged)"


async def test_it_serves_on_its_socket_with_owner_only_files(tmp_path, monkeypatch):
    sock = tmp_path / "hotpocket.sock"
    monkeypatch.setenv("HOTPOCKET_DATA", str(tmp_path))
    monkeypatch.setenv("HOTPOCKET_SOCKET", str(sock))
    monkeypatch.setenv("HTTPS_PROXY", "http://127.0.0.1:9")  # nothing there: new prices can't be downloaded
    running = await asyncio.create_subprocess_exec(sys.executable, "-c", "from hotpocket.server import main; main()",
                                                   stderr=asyncio.subprocess.PIPE)
    try:
        async with asyncio.timeout(10):
            while not sock.exists():
                await asyncio.sleep(0.05)
            while b"Error updating genai-prices" not in await running.stderr.readline():  # logged, and it still serves
                assert not running.stderr.at_eof()
        async with aiohttp.ClientSession(connector=aiohttp.UnixConnector(str(sock))) as http:
            assert (await http.get("http://hotpocket/api/hello")).status == 200
        assert all(f.stat().st_mode & 0o077 == 0 for f in tmp_path.iterdir())  # the database and the socket
        monkeypatch.setattr(server, "SOCKET", str(sock))
        with pytest.raises(SystemExit, match="already running"):  # a second copy
            server.main()
    finally:
        running.terminate()
        await running.wait()
