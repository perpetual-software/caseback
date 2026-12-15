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
            prompt("[Request interrupted by user]", at=NOW - 30),
            prompt("[Request interrupted by user for tool use]", at=NOW - 25),
            prompt("This session is being continued…", at=NOW - 20, isCompactSummary=True),
            prompt("Summary", at=NOW - 10, isVisibleInTranscriptOnly=True),
        ],
    )
    assert tr.activity.last_prompt == "real prompt"
    assert tr.activity.last_prompt_at == NOW - 100
    assert [e.text for e in tr.activity.recent if e.kind == "prompt"] == ["real prompt"]


def test_text_pasted_over_several_lines_is_the_prompt_without_its_tags(tmp_path: Path) -> None:
    # Claude Code 2.1.345 wraps a paste of several lines in these tags
    pasted = (
        '\n\n<pasted_content id="727c">\nfirst line\n<b>second</b>\n</pasted_content id="727c">\n'
    )
    tr = parse(tmp_path / "t.jsonl", [prompt(pasted, at=NOW - 30), said("ok", at=NOW - 20)])
    a = tr.activity
    assert (a.last_prompt, a.last_prompt_at) == ("first line\n<b>second</b>", NOW - 30)
    assert [e.text for e in a.recent if e.kind == "prompt"] == ["first line\n<b>second</b>"]
    assert (a.last_response, a.last_response_at) == ("ok", NOW - 20)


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


def test_starts_again_when_the_file_is_rewritten_and_grows_past_where_it_was_read(
    tmp_path: Path,
) -> None:
    """Claude Code may tidy a transcript, rewriting it, and it can grow past where
    caseback had read before caseback looks again."""
    path = tmp_path / "t.jsonl"
    tr = parse(path, [tool_use("t1", "Read", {}), tool_use("t2", "Read", {})])
    tidied = [tool_use("t2", "Read", {}), *[tool_use(f"b{n}", "Bash", {}) for n in range(5)]]
    write_jsonl(path, tidied)  # rewritten in place, and longer than before
    tr.update(NOW)
    assert tr.activity.tools == {"Read": 1, "Bash": 5}

    other = tmp_path / "new.jsonl"  # replaced by another file, as an atomic rewrite does
    write_jsonl(other, [*tidied[:3], tool_use("e1", "Edit", {}), *tidied[3:]])
    other.replace(path)
    tr.update(NOW)
    assert tr.activity.tools == {"Read": 1, "Bash": 5, "Edit": 1}


def test_appending_still_reads_only_what_is_new(tmp_path: Path) -> None:
    path = tmp_path / "t.jsonl"
    tr = parse(path, [tool_use("t1", "Read", {})])
    with path.open("a") as fh:
        fh.write(json.dumps(tool_use("t2", "Bash", {})) + "\n")
        fh.write('{"type": "assistant", "mess')  # a line still being written
    tr.update(NOW)
    assert tr.activity.tools == {"Read": 1, "Bash": 1}
    with path.open("a") as fh:
        fh.write('age": {"content": []}}\n')
    tr.update(NOW)
    assert tr.activity.tools == {"Read": 1, "Bash": 1}  # nothing counted twice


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


# ── background agents ───────────────────────────────────────────────────────
LAUNCHED = "Async agent launched successfully.\nagentId: a1b2c3 (internal ID)"


def notice(tool_id: str, status: str = "completed") -> str:
    return (
        f"<task-notification>\n<task-id>a1b2c3</task-id>\n<tool-use-id>{tool_id}</tool-use-id>\n"
        f"<status>{status}</status>\n</task-notification>"
    )


def launch(tool_id: str = "bg1", at: float = NOW - 50) -> list[dict[str, object]]:
    return [
        tool_use(tool_id, "Agent", {"description": "survey the docs"}, at=at),
        tool_result(tool_id, content=LAUNCHED, at=at + 1),
    ]


def test_a_background_agent_counts_until_it_reports_back(tmp_path: Path) -> None:
    path = tmp_path / "t.jsonl"
    tr = parse(path, launch())
    assert (tr.activity.agents_running, tr.activity.background_agents) == (1, 1)
    assert tr.activity.waiting_on == ""  # nothing is waiting on the user

    write_jsonl(path, [prompt(notice("bg1"), at=NOW - 10)], append=True)
    tr.update(NOW)
    assert (tr.activity.agents_running, tr.activity.background_agents) == (0, 0)


def test_reports_are_recognised_however_they_arrive(tmp_path: Path) -> None:
    """Claude Code delivers the notice as a message, a queued command or a queue record."""
    shapes: list[dict[str, object]] = [
        {"type": "queue-operation", "operation": "enqueue", "content": notice("bg1")},
        {"type": "attachment", "attachment": {"type": "queued_command", "prompt": notice("bg2")}},
        prompt(notice("bg3"), origin={"kind": "task-notification"}),
    ]
    tr = parse(tmp_path / "t.jsonl", [*launch("bg1"), *launch("bg2"), *launch("bg3"), *shapes])
    assert tr.activity.background_agents == 0


def test_a_stopped_background_agent_stops_counting(tmp_path: Path) -> None:
    stop = tool_use("s1", "TaskStop", {"task_id": "a1b2c3"}, at=NOW - 20)
    tr = parse(tmp_path / "t.jsonl", [*launch(), stop])
    assert tr.activity.background_agents == 0


def test_background_agents_from_an_earlier_process_or_long_silent_are_ignored(
    tmp_path: Path,
) -> None:
    path = tmp_path / "t.jsonl"
    write_jsonl(path, [*launch("old", at=NOW - 3600), *launch("new", at=NOW - 60)])
    tr = Transcript(path)
    tr.update(NOW, process_started=NOW - 600)  # resumed ten minutes ago
    assert tr.activity.background_agents == 1
    tr.update(NOW + 7 * 3600, process_started=NOW - 600)  # no word for hours
    assert tr.activity.background_agents == 0


def test_a_quoted_notice_cannot_add_or_misfire(tmp_path: Path) -> None:
    quoted = said("The format is <task-notification><tool-use-id>(.*?)</tool-use-id>")
    tr = parse(tmp_path / "t.jsonl", [*launch(), quoted, prompt(notice("someone-else"))])
    assert tr.activity.background_agents == 1


def test_an_agent_that_answered_in_its_turn_is_not_in_the_background(tmp_path: Path) -> None:
    tr = parse(
        tmp_path / "t.jsonl",
        [
            tool_use("t1", "Agent", {"description": "search"}),
            tool_result("t1", content="Found three callers of applyDiscount."),
        ],
    )
    assert (tr.activity.agents_running, tr.activity.background_agents) == (0, 0)


# ── what the session waits on ───────────────────────────────────────────────
def test_a_question_is_waited_on_by_its_text(tmp_path: Path) -> None:
    ask = {"questions": [{"question": "Tea or coffee?", "header": "Drink", "options": []}]}
    tr = parse(tmp_path / "t.jsonl", [tool_use("q1", "AskUserQuestion", ask)])
    assert tr.waiting_tool == "AskUserQuestion"
    assert tr.activity.waiting_on == "Tea or coffee?"
    assert tr.activity.last_action == "asked: Tea or coffee?"


def test_a_plan_is_waited_on_by_its_first_line(tmp_path: Path) -> None:
    plan = {"plan": "\n# Rate limiting\n\n1. Add the middleware\n2. Roll out"}
    tr = parse(tmp_path / "t.jsonl", [tool_use("p1", "ExitPlanMode", plan)])
    assert tr.waiting_tool == "ExitPlanMode"
    assert tr.activity.waiting_on == "Rate limiting"


def test_odd_question_and_plan_inputs_fall_back_to_the_tool_name() -> None:
    assert summarize_tool("AskUserQuestion", {"questions": "?"}) == "AskUserQuestion"
    assert summarize_tool("ExitPlanMode", {"plan": 3}) == "ExitPlanMode"


def test_the_same_call_failing_again_and_again_is_flagged(tmp_path: Path) -> None:
    records: list[dict[str, object]] = []
    for n, at in enumerate((NOW - 500, NOW - 300, NOW - 100)):
        records += [
            tool_use(f"b{n}", "Bash", {"command": "make test"}, at=at),
            tool_result(f"b{n}", error=True, content="exit 2", at=at + 5),
        ]
    records += [
        tool_use("r1", "Read", {"file_path": "/w/a.py"}, at=NOW - 90),
        tool_result("r1", error=True, content="no such file", at=NOW - 89),
    ]
    a = parse(tmp_path / "t.jsonl", records).activity
    assert a.errors == 4
    call, times = a.failing_again(NOW)
    assert (times, call.startswith("Bash")) == (3, True)
    assert "make test" in call
    assert a.failing_again(NOW + 200) == ("", 0)  # the first has gone out of the ten minutes


def test_compactions_are_counted_and_logged(tmp_path: Path) -> None:
    boundary: dict[str, object] = {
        "type": "system", "subtype": "compact_boundary", "timestamp": iso(NOW - 60),
        "compactMetadata": {"trigger": "auto", "preTokens": 412_300, "postTokens": 48_700},
    }  # fmt: skip
    manual: dict[str, object] = {
        "type": "system",
        "subtype": "compact_boundary",
        "timestamp": iso(NOW - 30),
    }
    a = parse(tmp_path / "t.jsonl", [prompt("go", at=NOW - 90), boundary, manual]).activity
    assert a.compactions == 2
    assert [e.text for e in a.recent if e.kind == "compact"] == [
        "compacted automatically: 412k → 49k",
        "compacted",
    ]


def test_transcripts_keep_the_latest_assistant_response_bounded(tmp_path: Path) -> None:
    from caseback.agents.antigravity.transcript import Transcript as AgyTranscript
    from caseback.agents.codex.rollout import Rollout
    from caseback.model import MAX_RESPONSE_CHARS

    a = parse(
        tmp_path / "c.jsonl",
        [said("First answer", msg_id="m1"), said("Final\n\nanswer", msg_id="m2")],
    ).activity
    assert a.last_response == "Final\n\nanswer"

    rollout = Rollout(tmp_path / "r.jsonl")
    rollout.feed(
        [
            json.dumps(
                {
                    "type": "event_msg",
                    "timestamp": iso(NOW),
                    "payload": {"type": "agent_message", "message": "Codex reply"},
                }
            ).encode()
        ]
    )
    assert rollout.activity.last_response == "Codex reply"

    agy = AgyTranscript(tmp_path / "a.jsonl")
    write_jsonl(
        tmp_path / "a.jsonl",
        [
            {
                "type": "PLANNER_RESPONSE",
                "created_at": iso(NOW),
                "content": "x" * (MAX_RESPONSE_CHARS + 50),
            }
        ],
    )
    agy.update(NOW)
    assert len(agy.activity.last_response) == MAX_RESPONSE_CHARS


def test_claude_plan_tool_populates_last_response_and_synthetic_api_errors_do_not(
    tmp_path: Path,
) -> None:
    plan_call = tool_use("p1", "ExitPlanMode", {"plan": "# Plan\n\n1. Fix bug"}, at=NOW - 20)
    a = parse(tmp_path / "plan.jsonl", [prompt("make a plan"), plan_call]).activity
    assert a.last_response == "# Plan\n\n1. Fix bug"
    assert a.last_error == ""

    api_err = {
        "type": "assistant",
        "timestamp": iso(NOW - 5),
        "isApiErrorMessage": True,
        "message": {
            "id": "msg_err",
            "model": "<synthetic>",
            "content": [{"type": "text", "text": "API Error: 529 Overloaded"}],
        },
    }
    b = parse(tmp_path / "err.jsonl", [prompt("hi"), said("Earlier"), api_err]).activity
    assert b.last_response == ""
    assert b.last_error == "API Error: 529 Overloaded"


def test_a_new_prompt_clears_the_error_of_the_turn_before(tmp_path: Path) -> None:
    api_err = {
        "type": "assistant",
        "timestamp": iso(NOW - 50),
        "isApiErrorMessage": True,
        "message": {
            "id": "msg_err",
            "model": "<synthetic>",
            "content": [{"type": "text", "text": "API Error: 529 Overloaded"}],
        },
    }
    records = [prompt("hi", at=NOW - 60), api_err, prompt("try again", at=NOW - 30)]
    a = parse(tmp_path / "again.jsonl", records).activity
    assert a.last_error == ""


def test_split_chunk_end_turn_marks_response_final_and_synthetic_error_clears_it(
    tmp_path: Path,
) -> None:
    text_chunk: dict[str, object] = {
        "type": "assistant",
        "timestamp": iso(NOW - 20),
        "message": {
            "id": "msg_split",
            "model": "claude-opus-5-5",
            "stop_reason": None,
            "content": [{"type": "text", "text": "Done and verified."}],
        },
    }
    end_chunk: dict[str, object] = {
        "type": "assistant",
        "timestamp": iso(NOW - 19),
        "message": {
            "id": "msg_split",
            "model": "claude-opus-5-5",
            "stop_reason": "end_turn",
            "content": [],
        },
    }
    a = parse(tmp_path / "split.jsonl", [prompt("go", at=NOW - 30), text_chunk, end_chunk]).activity
    assert a.last_response == "Done and verified."
    assert a.response_final is True

    api_err = {
        "type": "assistant",
        "timestamp": iso(NOW - 10),
        "isApiErrorMessage": True,
        "message": {
            "id": "msg_err",
            "model": "<synthetic>",
            "content": [{"type": "text", "text": "API Error: 529 Overloaded"}],
        },
    }
    b = parse(
        tmp_path / "err_after.jsonl", [prompt("go", at=NOW - 30), text_chunk, end_chunk, api_err]
    ).activity
    assert b.last_response == ""
    assert b.response_final is False
