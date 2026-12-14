"""Transcript capture: redaction, normalization, rendering, and reader contract.

No database required. The redaction tests matter most — an agent transcript is
exactly where a credential that was echoed once would live forever.
"""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from agentloom_runtime.session.readers import READERS, discover_transcripts, get_reader
from agentloom_runtime.session.readers.base import (
    MAX_TOOL_VALUE_CHARS,
    TranscriptReader,
    summarize_tool_input,
)
from agentloom_runtime.session.readers.claude_code import (
    ClaudeCodeTranscriptReader,
    project_slug,
)
from agentloom_runtime.session.readers.cursor import CursorTranscriptReader, workspace_slug
from agentloom_runtime.session.transcript import (
    TranscriptDocument,
    redact,
    render_markdown,
    render_text,
)


# --------------------------------------------------------------------------
# redaction
# --------------------------------------------------------------------------


@pytest.mark.parametrize(
    "secret, text",
    [
        ("sk-abcdefghijklmnopqrstuvwxyz123456", "the key is sk-abcdefghijklmnopqrstuvwxyz123456"),
        ("ghp_aBcDeFgHiJkLmNoPqRsTuVwXyZ012345", "token ghp_aBcDeFgHiJkLmNoPqRsTuVwXyZ012345"),
        ("AKIAIOSFODNN7EXAMPLE", "aws AKIAIOSFODNN7EXAMPLE here"),
        ("xoxb-1234567890-abcdefghij", "slack xoxb-1234567890-abcdefghij"),
    ],
)
def test_provider_tokens_are_removed(secret, text):
    cleaned, hits = redact(text)
    assert secret not in cleaned
    assert hits == 1
    assert "[redacted:" in cleaned


def test_secret_assignments_are_removed_but_key_names_survive():
    cleaned, hits = redact('AGENTLOOM_DB_PASSWORD="dP7xQ!aZ22mW-K"')
    assert "dP7xQ!aZ22mW-K" not in cleaned
    assert "AGENTLOOM_DB_PASSWORD" in cleaned
    assert hits == 1


def test_connection_string_password_is_removed_but_host_survives():
    cleaned, _ = redact("mysql://admin:sup3rSecret@db.example.org:3306/prod")
    assert "sup3rSecret" not in cleaned
    assert "db.example.org:3306/prod" in cleaned
    assert "admin" in cleaned


def test_bearer_token_is_removed():
    cleaned, _ = redact("Authorization: Bearer eyJhbGciOiJIUzI1NiIsInR5cCI6IkpXVCJ9")
    assert "eyJhbGciOiJIUzI1NiIsInR5cCI6IkpXVCJ9" not in cleaned


def test_private_key_block_is_removed_whole():
    text = "-----BEGIN RSA PRIVATE KEY-----\nMIIEow...\nabc\n-----END RSA PRIVATE KEY-----"
    cleaned, hits = redact(text)
    assert "MIIEow" not in cleaned
    assert hits == 1


def test_ordinary_prose_is_left_alone():
    text = "We decided to keep the password policy at MEDIUM and move on."
    cleaned, hits = redact(text)
    assert cleaned == text
    assert hits == 0


def test_empty_text_is_safe():
    assert redact("") == ("", 0)


def test_redaction_is_idempotent():
    """Re-redacting must be a no-op, so "redact again, expect zero" is a valid audit.

    Without this, a placeholder like ``[redacted:secret-assignment]`` re-matches
    the very pattern that produced it and every audit reports false positives.
    """
    once, first = redact('DB_PASSWORD="sup3rSecretValue"')
    twice, second = redact(once)
    assert first == 1
    assert second == 0
    assert twice == once


def test_json_escaped_newline_is_not_mistaken_for_a_secret():
    """Serialized transcripts contain literal ``\\n``; that is whitespace, not a value."""
    cleaned, hits = redact(r'{"text":"DB_PASSWORD=\nexport NEXT=1"}')
    assert hits == 0
    assert cleaned == r'{"text":"DB_PASSWORD=\nexport NEXT=1"}'


def test_documentation_ellipsis_is_not_a_secret():
    cleaned, hits = redact("AWS_ACCESS_KEY_ID=...")
    assert hits == 0
    assert cleaned == "AWS_ACCESS_KEY_ID=..."


# --------------------------------------------------------------------------
# tool input summarization
# --------------------------------------------------------------------------


def test_short_fields_survive_and_bulky_ones_are_capped():
    summary, _ = summarize_tool_input({"path": "docs/plan/x.md", "contents": "y" * 5000})
    assert "path=docs/plan/x.md" in summary
    assert "y" * (MAX_TOOL_VALUE_CHARS + 1) not in summary
    assert "chars)" in summary


def test_tool_input_is_redacted_and_the_hit_is_reported():
    summary, hits = summarize_tool_input(
        {"command": "export TOKEN=sk-abcdefghijklmnopqrstuvwxyz01"}
    )
    assert "sk-abcdefghijklmnopqrstuvwxyz01" not in summary
    assert hits == 1


def test_missing_tool_input_is_none():
    assert summarize_tool_input(None) == (None, 0)


def test_secrets_in_tool_arguments_count_toward_the_transcript_total(tmp_path):
    """A redaction total that ignores tool arguments would be misleading."""
    workspace = tmp_path / "repo"
    workspace.mkdir()
    root = tmp_path / "projects"
    _write_transcript(
        root,
        workspace_slug(workspace),
        "sec-1",
        [
            {
                "role": "assistant",
                "message": {
                    "content": [
                        {"type": "text", "text": "running it"},
                        {
                            "type": "tool_use",
                            "name": "Shell",
                            "input": {"command": "curl -H 'Authorization: Bearer abcdefghijklmnop'"},
                        },
                    ]
                },
            }
        ],
    )
    reader = CursorTranscriptReader(projects_root=root)
    doc = reader.read(reader.discover(workspace)[0])
    assert doc.redaction_count == 1
    assert "abcdefghijklmnop" not in json.dumps(doc.to_dict())


# --------------------------------------------------------------------------
# Cursor reader
# --------------------------------------------------------------------------


def test_workspace_slug_matches_the_observed_layout():
    assert workspace_slug(Path("C:/projects/widget")) == "c-projects-widget"
    assert workspace_slug(Path("/home/dev/my_repo")) == "home-dev-my-repo"


def _write_transcript(root: Path, slug: str, ref: str, lines: list[dict]) -> Path:
    folder = root / slug / "agent-transcripts" / ref
    folder.mkdir(parents=True)
    path = folder / f"{ref}.jsonl"
    path.write_text(
        "\n".join(json.dumps(line, ensure_ascii=False) for line in lines), encoding="utf-8"
    )
    return path


def _sample_lines() -> list[dict]:
    return [
        {
            "role": "user",
            "message": {
                "content": [
                    {"type": "text", "text": "<timestamp>x</timestamp>\n<user_query>\nWhy?\n</user_query>"}
                ]
            },
        },
        {
            "role": "assistant",
            "message": {
                "content": [
                    {"type": "text", "text": "Because of the remote."},
                    {"type": "tool_use", "name": "Read", "input": {"path": "a.py"}},
                ]
            },
        },
        {"type": "turn_ended", "status": "ok", "error": None},
        {"role": "assistant", "message": {"content": [{"type": "text", "text": "Done."}]}},
    ]


def test_reader_normalizes_roles_and_unwraps_the_user_query(tmp_path):
    workspace = tmp_path / "repo"
    workspace.mkdir()
    root = tmp_path / "projects"
    _write_transcript(root, workspace_slug(workspace), "abc-123", _sample_lines())

    reader = CursorTranscriptReader(projects_root=root)
    sources = reader.discover(workspace)
    assert [s.ref for s in sources] == ["abc-123"]

    doc = reader.read(sources[0])
    assert [t.role for t in doc.turns] == ["human", "agent", "agent"]
    assert doc.turns[0].text == "Why?"  # harness scaffolding stripped
    assert doc.turns[1].blocks[1].type == "tool_use"
    assert doc.turns[1].blocks[1].tool_name == "Read"


def test_bookkeeping_lines_do_not_become_turns(tmp_path):
    workspace = tmp_path / "repo"
    workspace.mkdir()
    root = tmp_path / "projects"
    _write_transcript(root, workspace_slug(workspace), "abc-123", _sample_lines())
    doc = CursorTranscriptReader(projects_root=root).read(
        CursorTranscriptReader(projects_root=root).discover(workspace)[0]
    )
    assert doc.turn_count == 3


def test_malformed_lines_are_skipped_not_fatal(tmp_path):
    workspace = tmp_path / "repo"
    workspace.mkdir()
    root = tmp_path / "projects"
    slug = workspace_slug(workspace)
    path = _write_transcript(root, slug, "abc-123", _sample_lines())
    path.write_text(
        path.read_text(encoding="utf-8") + "\nnot json at all\n{\"role\": 42}\n",
        encoding="utf-8",
    )
    reader = CursorTranscriptReader(projects_root=root)
    assert reader.read(reader.discover(workspace)[0]).turn_count == 3


# --------------------------------------------------------------------------
# claude code reader — the second host, which is what proves the seam is a seam
# --------------------------------------------------------------------------


def _write_claude_transcript(root, slug: str, ref: str, lines: list[dict]):
    project = root / slug
    project.mkdir(parents=True, exist_ok=True)
    path = project / f"{ref}.jsonl"
    path.write_text(
        "\n".join(json.dumps(line, ensure_ascii=False) for line in lines),
        encoding="utf-8",
    )
    return path


def _claude_lines() -> list[dict]:
    """Shaped after a transcript Claude Code actually wrote."""
    return [
        {"type": "mode", "mode": "default"},
        {"type": "file-history-snapshot", "snapshot": {}},
        {"type": "ai-title", "aiTitle": "Fix the retry backoff"},
        {"type": "user", "message": {"role": "user", "content": "why is it retrying?"}},
        {
            "type": "assistant",
            "message": {
                "role": "assistant",
                "content": [
                    {"type": "thinking", "thinking": "internal reasoning, not archived"},
                    {"type": "text", "text": "The backoff resets on every attempt."},
                    {"type": "tool_use", "name": "Read", "input": {"path": "retry.py"}},
                ],
            },
        },
        # A sub-agent's own conversation, interleaved into the same file.
        {
            "type": "assistant",
            "isSidechain": True,
            "message": {"role": "assistant", "content": [{"type": "text", "text": "subagent noise"}]},
        },
        {
            "type": "user",
            "message": {
                "role": "user",
                "content": [{"type": "tool_result", "content": "big tool output"}],
            },
        },
    ]


def test_claude_code_slug_maps_each_separator_to_one_dash():
    assert project_slug(Path("C:/Users/dev")) == "C--Users-dev"
    assert project_slug(Path("/home/dev/widget")) == "-home-dev-widget"


def test_claude_code_reader_parses_a_real_shaped_transcript(tmp_path):
    workspace = tmp_path / "widget"
    workspace.mkdir()
    root = tmp_path / "claude-projects"
    _write_claude_transcript(root, project_slug(workspace.resolve()), "sess-1", _claude_lines())

    reader = ClaudeCodeTranscriptReader(projects_root=root)
    sources = reader.discover(workspace)
    assert [s.ref for s in sources] == ["sess-1"]

    doc = reader.read(sources[0])
    assert doc.source_host == "claude-code"
    # user (string content) + assistant (text + tool_use). Bookkeeping lines,
    # the sidechain turn, and the tool_result-only turn all produce nothing.
    assert [t.role for t in doc.turns] == ["human", "agent"]
    assert doc.turns[0].text == "why is it retrying?"
    assert [b.type for b in doc.turns[1].blocks] == ["text", "tool_use"]
    assert doc.turns[1].blocks[1].tool_name == "Read"


def test_claude_code_thinking_blocks_are_not_archived(tmp_path):
    workspace = tmp_path / "widget"
    workspace.mkdir()
    root = tmp_path / "claude-projects"
    _write_claude_transcript(root, project_slug(workspace.resolve()), "sess-1", _claude_lines())
    reader = ClaudeCodeTranscriptReader(projects_root=root)
    doc = reader.read(reader.discover(workspace)[0])
    assert "internal reasoning" not in json.dumps(doc.to_dict(), ensure_ascii=False)


def test_claude_code_host_title_wins_over_the_derived_one(tmp_path):
    workspace = tmp_path / "widget"
    workspace.mkdir()
    root = tmp_path / "claude-projects"
    _write_claude_transcript(root, project_slug(workspace.resolve()), "sess-1", _claude_lines())
    reader = ClaudeCodeTranscriptReader(projects_root=root)
    doc = reader.read(reader.discover(workspace)[0])

    assert doc.title_hint == "Fix the retry backoff"
    assert doc.title == "Fix the retry backoff"
    # And it survives being stored and loaded back.
    assert TranscriptDocument.from_dict(doc.to_dict()).title == "Fix the retry backoff"


def test_claude_code_absent_host_yields_no_sources(tmp_path):
    reader = ClaudeCodeTranscriptReader(projects_root=tmp_path / "nope")
    assert reader.discover(tmp_path) == []


def test_absent_host_yields_no_sources_rather_than_an_error(tmp_path):
    reader = CursorTranscriptReader(projects_root=tmp_path / "does-not-exist")
    assert reader.discover(tmp_path) == []
    assert discover_transcripts(tmp_path, host="nonexistent-host") == []


def test_registered_readers_satisfy_the_protocol():
    for reader in READERS:
        assert isinstance(reader, TranscriptReader)
        assert reader.host
        assert get_reader(reader.host) is reader


def test_cursor_selection_rejects_a_colliding_slug_and_a_symlink(tmp_path):
    left = tmp_path / "a-b"
    right = tmp_path / "a" / "b"
    left.mkdir()
    right.mkdir(parents=True)
    ref = "same-ref"
    root = tmp_path / "projects"
    reader = CursorTranscriptReader(projects_root=root)
    assert workspace_slug(left) == workspace_slug(right)
    path = _write_transcript(root, workspace_slug(left), ref, _sample_lines())
    context = {"conversation_id": ref, "workspace_roots": [str(left)], "transcript_path": str(path)}
    assert reader.read_selected(left, ref, context)[1].turns[0].text == "Why?"
    with pytest.raises(ValueError, match="different source workspace"):
        reader.read_selected(right, ref, context)
    with pytest.raises(ValueError, match="exactly one"):
        reader.read_selected(left, ref, dict(context, workspace_roots=[str(left), str(right)]))
    outside = tmp_path / "unrelated.jsonl"
    path.rename(outside)
    try:
        path.symlink_to(outside)
    except OSError:
        pytest.skip("symlinks are unavailable")
    with pytest.raises(ValueError, match="resolves outside"):
        reader.read_selected(left, ref, context)


def test_claude_selection_reads_only_the_matching_workspace(tmp_path):
    left, right = tmp_path / "left" / "repo", tmp_path / "right" / "repo"
    for workspace in (left, right):
        workspace.mkdir(parents=True)
    root = tmp_path / "projects"
    ref = "same-ref"
    reader = ClaudeCodeTranscriptReader(projects_root=root)
    for workspace, body in ((left, "left only"), (right, "right only")):
        _write_claude_transcript(root, project_slug(workspace), ref, [
            {"type": "user", "sessionId": ref, "cwd": str(workspace), "message": {"content": body}},
        ])
    assert reader.read_selected(left, ref, None)[1].turns[0].text == "left only"
    assert reader.read_selected(right, ref, None)[1].turns[0].text == "right only"
    _write_claude_transcript(root, project_slug(left), ref, [
        {"type": "user", "sessionId": ref, "cwd": str(right), "message": {"content": "wrong workspace"}},
    ])
    with pytest.raises(ValueError, match="different working directory"):
        reader.read_selected(left, ref, None)
    with pytest.raises(ValueError, match="single host conversation ID"):
        reader.read_selected(left, "../same-ref", None)


def test_archive_cli_uploads_only_the_redacted_selection(monkeypatch, tmp_path, capsys):
    from agentloom_runtime.session import cli, store

    workspace = tmp_path / "repo"
    workspace.mkdir()
    root = tmp_path / "projects"
    ref = "selected"
    reader = ClaudeCodeTranscriptReader(projects_root=root)
    monkeypatch.setattr(cli, "get_reader", lambda host: reader)
    monkeypatch.delenv("AGENTLOOM_SESSION_URL", raising=False)
    monkeypatch.setattr(cli, "_identity", lambda args: ("agent", "operator", "memory-workspace"))
    fake = "sk-abcdefghijklmnopqrstuvwxyz123456"
    _write_claude_transcript(root, project_slug(workspace), ref, [
        {"type": "ai-title", "aiTitle": f"Synthetic title {fake}"},
        {"type": "user", "sessionId": ref, "cwd": str(workspace), "message": {"content": f"Synthetic {fake}"}},
    ])
    _write_claude_transcript(root, project_slug(workspace), "other", _claude_lines())
    sent = []

    def archive(**kwargs):
        sent.append(kwargs)
        return {"transcript_id": "test-id", "archive_state": "stored", "search_state": "pending"}

    monkeypatch.setattr(store, "archive_transcript", archive)
    with pytest.raises(SystemExit) as exit_info:
        cli.main(["archive", "--all"])
    assert exit_info.value.code == 2 and sent == []
    capsys.readouterr()
    args = ["archive", "--host", "claude-code", "--ref", ref, "--source-path", str(workspace), "--json"]
    assert cli.main(args) == 0
    assert json.loads(capsys.readouterr().out)["redactions"] == 2
    uploaded, = sent
    assert uploaded["workspace_key"] == "memory-workspace"
    assert uploaded["doc"].source_ref == ref
    assert fake not in json.dumps(uploaded["doc"].to_dict())


def test_readers_never_open_host_storage_for_writing():
    """A reader that writes can corrupt someone's editor. None may."""
    package = Path(__file__).resolve().parents[1] / "src" / "agentloom_runtime" / "session" / "readers"
    for path in package.glob("*.py"):
        source = path.read_text(encoding="utf-8")
        for forbidden in ("write_text(", "open(\"w", "'w'", "unlink(", "rmtree("):
            assert forbidden not in source, f"{path.name} may modify host storage: {forbidden}"


# --------------------------------------------------------------------------
# document + rendering
# --------------------------------------------------------------------------


def _doc(tmp_path) -> TranscriptDocument:
    workspace = tmp_path / "repo"
    workspace.mkdir()
    root = tmp_path / "projects"
    _write_transcript(root, workspace_slug(workspace), "abc-123", _sample_lines())
    reader = CursorTranscriptReader(projects_root=root)
    return reader.read(reader.discover(workspace)[0])


def test_document_survives_a_json_round_trip(tmp_path):
    doc = _doc(tmp_path)
    restored = TranscriptDocument.from_dict(json.loads(json.dumps(doc.to_dict())))
    assert restored.to_dict() == doc.to_dict()


def test_tail_keeps_the_most_recent_turns(tmp_path):
    doc = _doc(tmp_path)
    assert [t.seq for t in doc.tail(2).turns] == [2, 3]
    assert doc.tail(0).turn_count == 3
    assert doc.tail(99).turn_count == 3


def test_around_is_inclusive_of_the_centre_seq(tmp_path):
    from agentloom_runtime.session.transcript import TranscriptBlock, TranscriptDocument, TranscriptTurn

    turns = [
        TranscriptTurn(seq=i, role="human", blocks=[TranscriptBlock(type="text", text=f"t{i}")])
        for i in range(1, 8)
    ]
    doc = TranscriptDocument(source_host="cursor", source_ref="x", turns=turns)
    assert [t.seq for t in doc.around(4, radius=1).turns] == [3, 4, 5]


def test_renderers_show_both_prose_and_tool_calls(tmp_path):
    doc = _doc(tmp_path)
    for rendered in (render_text(doc), render_markdown(doc)):
        assert "Why?" in rendered
        assert "Because of the remote." in rendered
        assert "Read" in rendered


def test_transcript_document_title_derivation():
    from agentloom_runtime.session.transcript import TranscriptBlock, TranscriptDocument, TranscriptTurn

    # Simple prompt
    doc1 = TranscriptDocument(
        source_host="cursor",
        source_ref="ref-123456",
        turns=[
            TranscriptTurn(seq=1, role="human", blocks=[TranscriptBlock(type="text", text="@agents/BOOTSTRAP.md\n\nFix database connection leak in worker")]),
        ],
    )
    assert doc1.title == "Fix database connection leak in worker"

    # Generic onboarding preamble + second substantive prompt
    doc2 = TranscriptDocument(
        source_host="cursor",
        source_ref="ref-789012",
        turns=[
            TranscriptTurn(seq=1, role="human", blocks=[TranscriptBlock(type="text", text="来，onboarding一下的")]),
            TranscriptTurn(seq=2, role="agent", blocks=[TranscriptBlock(type="text", text="Ready!")]),
            TranscriptTurn(seq=3, role="human", blocks=[TranscriptBlock(type="text", text="好的，看一下这个plan并迁移MySQL schema")]),
        ],
    )
    assert doc2.title == "来，onboarding一下的 → 好的，看一下这个plan并迁移MySQL schema"

    # Empty turns fallback
    doc3 = TranscriptDocument(source_host="cursor", source_ref="abc-12345678", turns=[])
    assert doc3.title == "abc-1234"


def test_user_title_survives_the_next_archive_write():
    from agentloom_runtime.session.store import next_archive_title

    assert next_archive_title("first sentence", "My name", "user") == ("My name", "user")
    assert next_archive_title("first sentence", "old derived", "derived") == (
        "first sentence",
        "derived",
    )
    assert next_archive_title("first sentence", None, None) == ("first sentence", "derived")


def test_empty_title_normalizes_to_reset():
    from agentloom_runtime.session.store import normalize_transcript_title

    assert normalize_transcript_title("  Cross-machine session sync  ") == "Cross-machine session sync"
    assert normalize_transcript_title("   ") is None
    assert normalize_transcript_title("x" * 300) == "x" * 255


def test_normalize_presentation_keeps_locales_and_turns():
    from agentloom_runtime.session.store import normalize_presentation

    pack = normalize_presentation(
        {
            "title": {"original": "  预算  ", "en": "Budget", "es": "Presupuesto", "fr": "drop"},
            "description": {"en": "A short note."},
            "turns": {
                "en": {"1": ["Hello"], "2": ["Tool stays original"]},
                "es": {"1": ["Hola"]},
                "de": {"1": ["ignored"]},
            },
        }
    )
    assert pack["title"] == {"original": "预算", "en": "Budget", "es": "Presupuesto"}
    assert pack["description"] == {"en": "A short note."}
    assert pack["turns"]["en"]["1"] == ["Hello"]
    assert "de" not in pack["turns"]


def test_normalize_presentation_rejects_empty():
    from agentloom_runtime.session.store import normalize_presentation

    with pytest.raises(ValueError):
        normalize_presentation({})


def test_host_mtime_becomes_naive_local_datetime():
    from datetime import datetime

    from agentloom_runtime.session.store import as_naive_datetime

    ts = datetime(2026, 8, 25, 15, 48, 33).timestamp()
    got = as_naive_datetime(ts)
    assert got is not None
    assert got.year == 2026 and got.month == 8 and got.day == 25
    assert as_naive_datetime(None) is None


