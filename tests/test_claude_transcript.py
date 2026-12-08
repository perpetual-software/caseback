from __future__ import annotations

import json
from pathlib import Path

from caseback.agents.claude.transcript import Transcript, short_model, short_tool, summarize_tool

from conftest import NOW, iso, prompt, said, tool_result, tool_use, write_jsonl


def parse(path: Path, records: list[dict[str, object]]) -> Transcript:
    write_jsonl(path, records)
    tr = Transcript(path)
    tr.update(NOW)
    return tr


def test_counts_tools_errors_and_edited_files(tmp_path: Path) -> None:
    tr = parse(
        tmp_path / "t.jsonl",
        [
            prompt("fix the bug"),
            tool_use("t1", "Read", {"file_path": "/w/a.py"}),
            tool_result("t1"),
            tool_use("t2", "Edit", {"file_path": "/w/a.py"}),
            tool_result("t2", error=True, content="old_string not found"),
            tool_use("t3", "Edit", {"file_path": "/w/b.py"}),
            tool_result("t3"),
            tool_use("t4", "Edit", {"file_path": "/w/a.py"}),
            tool_result("t4"),
        ],
    )
    a = tr.activity
    assert a.tools == {"Read": 1, "Edit": 3}
    assert a.errors == 1
    assert list(a.files) == ["/w/b.py", "/w/a.py"]  # most recent edit last
    assert [e.kind for e in a.recent].count("error") == 1
    assert a.waiting_on == ""


def test_usage_repeated_across_content_blocks_is_counted_once(tmp_path: Path) -> None:
    usage = {"input_tokens": 3, "output_tokens": 400, "cache_read_input_tokens": 50_000}
    tr = parse(
        tmp_path / "t.jsonl",
        [
            tool_use("t1", "Read", {"file_path": "/a"}, msg_id="msg_1", usage=usage),
            tool_use("t2", "Read", {"file_path": "/b"}, msg_id="msg_1", usage=usage),
            tool_use("t3", "Read", {"file_path": "/c"}, msg_id="msg_2", usage=usage),
        ],
    )
    assert tr.activity.tokens.output == 800
    assert tr.activity.tokens.cache_read == 100_000
    assert tr.activity.context_tokens == 50_003


def test_unanswered_tool_call_is_what_the_session_waits_on(tmp_path: Path) -> None:
    tr = parse(
        tmp_path / "t.jsonl",
        [
            tool_use("t1", "Agent", {"description": "search the codebase"}),
            tool_use("t2", "Bash", {"command": "rm -rf build"}),
        ],
    )
    assert tr.activity.waiting_on == "Bash: rm -rf build"
    assert tr.activity.agents_running == 1


def test_subagent_records_do_not_count_as_the_sessions_own_tools(tmp_path: Path) -> None:
    tr = parse(
        tmp_path / "t.jsonl",
        [
            tool_use("t1", "Grep", {"pattern": "x"}, isSidechain=True),
            tool_result("t1"),
            tool_use("t2", "Read", {"file_path": "/a"}),
        ],
    )
    assert tr.activity.tools == {"Read": 1}
    assert tr.activity.tokens.output == 200  # tokens are spent either way


def test_session_details(tmp_path: Path) -> None:
    tr = parse(
        tmp_path / "t.jsonl",
        [
            {"type": "ai-title", "aiTitle": "Fix the login bug"},
            {"type": "permission-mode", "permissionMode": "plan"},
            prompt("why does login fail?", gitBranch="fix/login"),
            said("Looking now."),
            {
                "type": "system",
                "subtype": "turn_duration",
                "durationMs": 61_000,
                "timestamp": iso(NOW - 30),
            },
            {
                "type": "system",
                "subtype": "away_summary",
                "content": "Found it. (disable recaps in /config)",
                "timestamp": iso(NOW - 29),
            },
        ],
    )
    a = tr.activity
    assert tr.display_title == "Fix the login bug"
    assert a.permission_mode == "plan"
    assert a.git_branch == "fix/login"
    assert a.last_prompt == "why does login fail?"
    assert a.last_prompt_at == NOW - 60
    assert a.last_action == "said: Looking now."
    assert a.turn_durations_ms == [61_000]
    assert a.recap == "Found it."


def test_custom_title_wins_and_permission_mode_on_messages_is_read(tmp_path: Path) -> None:
    tr = parse(
        tmp_path / "t.jsonl",
        [
            {"type": "ai-title", "aiTitle": "Generated"},
            {"type": "custom-title", "customTitle": "Mine"},
            prompt("go", permissionMode="acceptEdits"),
        ],
    )
    assert tr.display_title == "Mine"
    assert tr.activity.permission_mode == "acceptEdits"


def test_injected_and_meta_messages_are_not_prompts(tmp_path: Path) -> None:
    tr = parse(
        tmp_path / "t.jsonl",
        [
            prompt("real prompt", at=NOW - 100),
            prompt("<command-name>/clear</command-name>", at=NOW - 50),
            prompt("caveat", at=NOW - 40, isMeta=True),
        ],
    )
    assert tr.activity.last_prompt == "real prompt"
    assert tr.activity.last_prompt_at == NOW - 100


def test_reading_in_pieces_matches_reading_at_once(tmp_path: Path) -> None:
    records = [
        prompt("one"),
        tool_use("t1", "Bash", {"command": "ls"}),
        tool_result("t1"),
        tool_use("t2", "Edit", {"file_path": "/x"}),
        tool_result("t2", error=True),
        said("done"),
    ]
    whole = parse(tmp_path / "whole.jsonl", records)

    path = tmp_path / "pieces.jsonl"
    path.write_text("")
    pieces = Transcript(path)
    for record in records:
        write_jsonl(path, [record], append=True)
        pieces.update(NOW)

    assert pieces.activity == whole.activity


def test_waits_for_a_partly_written_line(tmp_path: Path) -> None:
    path = tmp_path / "t.jsonl"
    line = json.dumps(tool_use("t1", "Read", {"file_path": "/a"}))
    path.write_text(line[:20])
    tr = Transcript(path)
    tr.update(NOW)
    assert tr.activity.tools == {}
    path.write_text(line + "\n")
    tr.update(NOW)
    assert tr.activity.tools == {"Read": 1}


def test_starts_again_when_the_file_shrinks(tmp_path: Path) -> None:
    path = tmp_path / "t.jsonl"
    tr = parse(path, [tool_use("t1", "Read", {}), tool_use("t2", "Read", {})])
    assert tr.activity.tools == {"Read": 2}
    write_jsonl(path, [tool_use("t3", "Bash", {})])
    tr.update(NOW)
    assert tr.activity.tools == {"Bash": 1}


def test_ignores_junk(tmp_path: Path) -> None:
    path = tmp_path / "t.jsonl"
    path.write_text(
        "not json\n[1, 2]\n"
        '{"type": "assistant", "message": "not a dict"}\n'
        '{"type": "assistant", "message": {"content": [1, null, {"type": "tool_use"}]}}\n'
        '{"type": "system", "subtype": "turn_duration", "durationMs": "soon"}\n'
        '{"type": "something-new", "x": 1}\n'
    )
    tr = Transcript(path)
    tr.update(NOW)
    assert tr.activity.tools == {"tool": 1}


def test_missing_file_is_not_an_error(tmp_path: Path) -> None:
    tr = Transcript(tmp_path / "gone.jsonl")
    tr.update(NOW)
    assert tr.activity.tools == {}


def test_model_names() -> None:
    assert short_model("claude-opus-5-5") == "opus-5-5"
    assert short_model("something-else") == "something-else"


def test_model_id_and_display_name(tmp_path: Path) -> None:
    tr = parse(tmp_path / "t.jsonl", [tool_use("t1", "Read", {}, model="claude-sonnet-5-5")])
    assert (tr.activity.model_id, tr.activity.model) == ("claude-sonnet-5-5", "sonnet-5-5")


def test_tool_names_and_summaries() -> None:
    assert short_tool("mcp__claude_ai_Gmail__search_threads") == "Gmail"
    assert short_tool("mcp__github__create_issue") == "github"
    assert short_tool("Bash") == "Bash"
    assert summarize_tool("Bash", {"command": "make test", "description": "run tests"}) == (
        "Bash: make test"
    )
    assert summarize_tool("TodoWrite", {"todos": []}) == "TodoWrite"
    assert summarize_tool("Read", None) == "Read"
