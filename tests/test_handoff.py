from argparse import Namespace
import subprocess

from agentloom_runtime.session.cli import _handoff_payload
from agentloom_runtime.session.store import ResumePack, SessionRecord, render_resume_pack
from agentloom_runtime.session.vcs import collect_vcs_state


def test_file_handoff_tracks_dirty_and_reported_push_without_guessing(tmp_path):
    repo = tmp_path / "checkout"
    repo.mkdir()
    def git(*args):
        return subprocess.check_output(["git", "-C", str(repo), "-c", "user.name=Fixture",
            "-c", "user.email=f@example.invalid", "-c", "commit.gpgSign=false", *args], text=True).strip()
    git("init", "-b", "main")
    (repo / "work.md").write_text("first")
    git("add", ".");git("commit", "-m", "first")
    remote = tmp_path / "remote.git"
    subprocess.run(["git", "init", "--bare", str(remote)], check=True, capture_output=True)
    git("remote", "add", "origin", remote.as_uri());git("push", "-u", "origin", "main")
    baseline = git("rev-parse", "HEAD")
    args = Namespace(auto=False, supersedes=None, published_head=None)
    assert _handoff_payload(args, collect_vcs_state(repo))["handoff"]["publication_state"] == "unknown"
    (repo / "work.md").write_text("changed")
    assert _handoff_payload(args, collect_vcs_state(repo))["handoff"]["publication_state"] == "unpublished"
    git("add", ".");git("commit", "-m", "second")
    state = collect_vcs_state(repo)
    assert state.upstream_head_cached == baseline and state.head != baseline
    assert _handoff_payload(args, state)["handoff"]["publication_state"] == "unknown"
    git("push", "origin", "main")
    args.published_head = git("rev-parse", "HEAD")
    assert _handoff_payload(args, collect_vcs_state(repo))["handoff"]["publication_state"] == "reported_published"


def test_unavailable_git_state_is_unknown(tmp_path):
    state = collect_vcs_state(tmp_path)
    assert state.status_summary == "unknown" and state.uncommitted_changes is None
    assert _handoff_payload(Namespace(auto=False, supersedes=None), state)["handoff"]["publication_state"] == "unknown"


def test_other_device_unpublished_and_unknown_work_have_explicit_notices():
    session = SessionRecord(session_id="s", agent_id="a", operator_id="o", workspace_key="w", status="open")
    checkpoint = {"created_at": "2026-12-13", "host_hint": "other-host",
                  "payload": {"handoff": {"publication_state": "unpublished"}}}
    pack = ResumePack(session=session, checkpoint=checkpoint, live_hosts=[])
    assert "Other host recorded unpublished work" in render_resume_pack(pack, current_host="this-host")
    checkpoint["payload"]["handoff"]["publication_state"] = "unknown"
    assert "publication status is unknown" in render_resume_pack(pack, current_host="this-host")
