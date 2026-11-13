"""deploy/standby/videopushbot-failover: when the standby may take over, and what start/stop do.
Runs the real script against a sandbox, with systemctl/journalctl/su faked. Linux only."""
import os
import platform
import shutil
import stat
import subprocess
import tarfile
import time
from pathlib import Path

import pytest

SCRIPT = Path(__file__).resolve().parent.parent / "deploy" / "standby" / "videopushbot-failover"
pytestmark = pytest.mark.skipif(platform.system() != "Linux" or not shutil.which("rsync"),
                                reason="the failover script targets Linux with rsync")

FAKE = {
    "systemctl": 'echo "systemctl $*" >> "$FAKE_LOG"; [ "$1" = is-active ] && { cat "$FAKE_STATE" 2>/dev/null || echo inactive; }; [ "$1" = start ] && echo active > "$FAKE_STATE"; [ "$1" = stop ] && echo inactive > "$FAKE_STATE"; exit 0',
    "journalctl": "exit 0",
    "su": 'echo "su $*" >> "$FAKE_LOG"; exit 0',
    "sleep": "exit 0",
    "id": 'echo 0',
}


@pytest.fixture
def box(tmp_path):
    bin_dir, app, incoming = tmp_path / "bin", tmp_path / "app", tmp_path / "incoming"
    for d in (bin_dir, app, incoming):
        d.mkdir()
    for name, body in FAKE.items():
        f = bin_dir / name
        f.write_text("#!/bin/bash\n" + body + "\n")
        f.chmod(0o755)
    env = dict(os.environ, PATH=f"{bin_dir}:{os.environ['PATH']}", VPB_APP=str(app), VPB_INCOMING=str(incoming),
               VPB_FORCE_FLAG=str(tmp_path / "force"), VPB_FAILBACK_TAR=str(tmp_path / "failback.tar"),
               FAKE_LOG=str(tmp_path / "calls.log"), FAKE_STATE=str(tmp_path / "svc.state"))

    def run(*args):
        r = subprocess.run(["bash", str(SCRIPT), *args], env=env, capture_output=True, text=True, timeout=60)
        return r.returncode, r.stdout + r.stderr

    def calls():
        log = tmp_path / "calls.log"
        return log.read_text() if log.exists() else ""
    return run, calls, app, incoming, tmp_path


def _heartbeat(incoming, minutes_ago, state="active", commit="abc1234"):
    (incoming / ".standby_heartbeat").write_text(f"{int(time.time()) - minutes_ago * 60} {state} {commit}\n")


def _session(app):
    (app / "notebooklm_session.session").write_bytes(b"s")


def test_no_telegram_session_means_no_start(box):
    run, calls, app, incoming, _ = box
    code, out = run("start")
    assert code == 1 and "login" in out and "systemctl start" not in calls()
    code, out = run("guard")
    assert code == 1 and "no Telegram session" in out


def test_refused_while_the_main_bot_reports_itself_alive(box):
    run, calls, app, incoming, _ = box
    _session(app)
    _heartbeat(incoming, minutes_ago=3)
    code, out = run("start")
    assert code == 1 and "Refused" in out and "systemctl start" not in calls()
    assert run("guard")[0] == 1                                          # an accidental "systemctl start" is refused too
    assert "ALIVE" in run("status")[1]


@pytest.mark.parametrize("minutes_ago,state", [(40, "active"), (3, "failed"), (3, "inactive"), (500, "active")])
def test_takes_over_when_the_main_bot_is_silent_or_down(box, minutes_ago, state):
    run, calls, app, incoming, _ = box
    _session(app)
    _heartbeat(incoming, minutes_ago, state)
    code, out = run("start")
    assert code == 0, out
    assert "systemctl start videopushbot-standby.service videopushbot-standby-cleanup.timer" in calls()
    assert run("guard")[0] == 0


def test_no_heartbeat_at_all_does_not_block_a_takeover(box):
    run, calls, app, incoming, _ = box
    _session(app)
    assert run("start")[0] == 0 and "systemctl start" in calls()


def test_force_overrides_a_fresh_heartbeat_until_stop(box):
    run, calls, app, incoming, tmp = box
    _session(app)
    _heartbeat(incoming, minutes_ago=1)
    code, _ = run("start", "--force")
    assert code == 0 and (tmp / "force").exists()
    assert run("guard")[0] == 0                                          # restarts of the service keep running
    run("stop")
    assert not (tmp / "force").exists() and run("guard")[0] == 1          # after stop, the guard is back


def test_start_brings_in_the_newest_state_owner_only_without_the_heartbeat(box):
    run, calls, app, incoming, _ = box
    _session(app)
    _heartbeat(incoming, minutes_ago=60)
    (app / "processed_arxiv_papers.json").write_text('{"en": [], "ru": []}')
    (incoming / "processed_arxiv_papers.json").write_text('{"en": ["2611.1"], "ru": []}')
    (incoming / "daily_publish_count.json").write_text("{}")
    code, out = run("start")
    assert code == 0, out
    assert "2611.1" in (app / "processed_arxiv_papers.json").read_text()
    assert stat.S_IMODE((app / "daily_publish_count.json").stat().st_mode) == 0o600
    assert not (app / ".standby_heartbeat").exists()


def test_stop_packs_the_state_to_hand_back(box):
    run, calls, app, incoming, tmp = box
    _session(app)
    for name in ("processed_coindesk_articles.json", "daily_publish_count.json", "deferred_publishes.json"):
        (app / name).write_text("{}")
    (app / ".env").write_text("SECRET=1")
    code, out = run("stop")
    assert code == 0 and "systemctl stop" in calls()
    names = tarfile.open(tmp / "failback.tar").getnames()
    assert {"processed_coindesk_articles.json", "daily_publish_count.json", "deferred_publishes.json"} <= set(names)
    assert ".env" not in names and "notebooklm_session.session" not in names        # no secrets, no session
    assert stat.S_IMODE((tmp / "failback.tar").stat().st_mode) == 0o600


@pytest.mark.skipif(not Path("/usr/bin/rrsync").exists(), reason="rrsync not installed")
def test_the_sync_key_can_only_write_into_the_incoming_folder(tmp_path):
    """sync-to-standby.sh pushes through `rrsync -wo`: writing works, reading back and escaping do not."""
    target, src = tmp_path / "incoming", tmp_path / "src"
    target.mkdir(); src.mkdir()
    (src / "processed_arxiv_papers.json").write_text("{}")
    (target / "secret.txt").write_text("not for the main server")
    rsh = tmp_path / "fake_ssh"                         # stands in for ssh + the authorized_keys command= line
    rsh.write_text(f'#!/bin/sh\nshift\nSSH_ORIGINAL_COMMAND="$*" exec /usr/bin/rrsync -wo {target}\n')
    rsh.chmod(0o755)
    ok = subprocess.run(["rsync", "-a", "-e", str(rsh), str(src / "processed_arxiv_papers.json"), "standby:./"],
                        capture_output=True, text=True)
    assert ok.returncode == 0 and (target / "processed_arxiv_papers.json").exists()
    read = subprocess.run(["rsync", "-a", "-e", str(rsh), "standby:./secret.txt", str(tmp_path / "got")],
                          capture_output=True, text=True)
    assert read.returncode != 0 and not (tmp_path / "got").exists()
    subprocess.run(["rsync", "-a", "-e", str(rsh), str(src / "processed_arxiv_papers.json"), "standby:../escaped"],
                   capture_output=True, text=True)
    assert not (tmp_path / "escaped").exists()
