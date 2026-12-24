"""Run and project Claude Code CLI headless dispatches."""
from contextlib import nullcontext
import math
import os
from pathlib import Path
import json
import queue
import stat
import subprocess
import tempfile
import time

from monitor_language import localize
import dsh_control
import dsh_file_changes
import dispatch_workspace
import executables
from interaction_io import stdout_queue
import routing


WRITE_TOOLS = ("Edit", "MultiEdit", "Write", "NotebookEdit")
MAX_SNAPSHOT_BYTES = 256 * 1024
MAX_OUTPUT_CHARS = 4000
MAX_DIFF_CHARS = 16000


def claude_command(cli, job, sandbox):
    args = [*executables.claude_command(cli), "-p", "--output-format", "stream-json", "--verbose", "--effort", job["effort"]]
    model = job.get("requested_claude_model") or os.environ.get("ANTIGRAVITY_MONITOR_CLAUDE_MODEL", "").strip()
    if model:
        args += ["--model", model]
    if job.get("resume"):
        args += ["--resume", job["resume"]]
    if job.get("mode") == "read-only":
        args += [
            "--permission-mode", "plan",
            "--disallowedTools", ",".join(WRITE_TOOLS),
            "--permission-prompts", "none",
        ]
    elif sandbox == "full-access":
        args += ["--permission-mode", "bypassPermissions", "--allow-dangerously-skip-permissions"]
    else:
        args += [
            "--permission-mode", "acceptEdits",
            "--allowedTools", "Read,Edit,Write,MultiEdit,NotebookEdit,Glob,Grep,Bash,WebFetch,WebSearch",
            "--permission-prompts", "none",
        ]
    return args


def _tool_summary(name, args):
    if name in ("Bash", "PowerShell"):
        cmd = args.get("command")
        return (str(cmd) if cmd else name), True
    for key in ("file_path", "notebook_path", "path", "pattern", "url", "query", "description"):
        value = args.get(key)
        if isinstance(value, str) and value.strip():
            return f"{name} {value.strip()}", False
    return name, False


def _tool_result_text(content):
    if content is None:
        return ""
    if isinstance(content, str):
        return content
    if isinstance(content, list):
        parts = []
        for item in content:
            if isinstance(item, dict) and item.get("type") == "text":
                parts.append(str(item.get("text") or ""))
            elif isinstance(item, str):
                parts.append(item)
            else:
                parts.append(json.dumps(item, ensure_ascii=False))
        return "\n".join(part for part in parts if part)
    return json.dumps(content, ensure_ascii=False)


def _snapshot_existing(file_path, workdir):
    if not isinstance(file_path, str) or not file_path:
        return False, False, ""
    candidate = Path(file_path)
    if not candidate.is_absolute() and workdir:
        candidate = Path(workdir) / candidate
    try:
        st = candidate.stat()
    except OSError:
        return False, False, ""
    if not stat.S_ISREG(st.st_mode) or st.st_size > MAX_SNAPSHOT_BYTES:
        return True, False, ""
    try:
        with candidate.open("rb") as stream:
            data = stream.read(MAX_SNAPSHOT_BYTES + 1)
    except OSError:
        return True, False, ""
    if len(data) > MAX_SNAPSHOT_BYTES:
        return True, False, ""
    return True, True, data.decode("utf-8", errors="replace").replace("\r\n", "\n").replace("\r", "\n")


def _snapshot_notebook_cell(notebook_path, cell_id, workdir):
    if not isinstance(cell_id, str) or not cell_id:
        return None
    _, readable, contents = _snapshot_existing(notebook_path, workdir)
    if not readable:
        return None
    try:
        notebook = json.loads(contents)
    except (ValueError, RecursionError):
        return None
    cells = notebook.get("cells") if isinstance(notebook, dict) else None
    if not isinstance(cells, list):
        return None
    for cell in cells:
        if isinstance(cell, dict) and cell.get("id") == cell_id:
            source = cell.get("source")
            if isinstance(source, str):
                return source
            if isinstance(source, list) and all(isinstance(line, str) for line in source):
                return "".join(source)
            return None
    return None


def _build_file_change(pending, workdir):
    tool = pending["tool"]
    args = pending["input"]
    path = args.get("file_path") or args.get("notebook_path")
    if not isinstance(path, str) or not path:
        return []
    diff = ""
    if tool == "Edit":
        kind = "update"
        diff = dsh_file_changes.diff_text(args.get("old_string"), args.get("new_string"))
    elif tool == "MultiEdit":
        kind = "update"
        edits = args.get("edits") if isinstance(args.get("edits"), list) else []
        chunks = [dsh_file_changes.diff_text(e.get("old_string"), e.get("new_string"))
                  for e in edits if isinstance(e, dict)]
        diff = "\n".join(c for c in chunks if c)
    elif tool == "Write":
        existed = bool(pending.get("existed"))
        kind = "update" if existed else "add"
        before = pending.get("before", "")
        after = args.get("content")
        if isinstance(after, str) and (not existed or pending["readable"]):
            diff = dsh_file_changes.diff_text(before, after)
    elif tool == "NotebookEdit":
        kind = "update"
        edit_mode = args.get("edit_mode") or "replace"
        before = pending.get("before")
        if before is None:
            before = args.get("old_source")
        after = "" if edit_mode == "delete" else args.get("new_source") or ""
        diff = dsh_file_changes.diff_text("" if edit_mode == "insert" else before or "", after)
    else:
        return []
    if len(diff) > MAX_DIFF_CHARS:
        diff = diff[:MAX_DIFF_CHARS] + "\n... (truncated)"
    return [{"path": dsh_file_changes.display_path(path, workdir), "kind": kind, "diff": diff}]


def _extract_tokens(usage):
    if not isinstance(usage, dict):
        return None
    uncached = usage.get("input_tokens")
    output = usage.get("output_tokens")
    if type(uncached) is not int or uncached < 0 or type(output) is not int or output < 0:
        return None
    cached = usage.get("cache_read_input_tokens", 0)
    created = usage.get("cache_creation_input_tokens", 0)
    cached_ok = type(cached) is int and cached >= 0
    created_ok = type(created) is int and created >= 0
    input_total = uncached + (cached if cached_ok else 0) + (created if created_ok else 0)
    tokens = {"scope": "turn", "input": input_total, "output": output, "total": input_total + output}
    if cached_ok:
        tokens["cached"] = cached
    return tokens


def _question_items(items):
    questions = []
    if not isinstance(items, list):
        return questions
    for item in items:
        if not isinstance(item, dict) or not isinstance(item.get("question"), str) or not item["question"].strip():
            continue
        options = item.get("options")
        questions.append({
            "id": str(len(questions) + 1),
            "question": item["question"],
            "header": item["header"] if isinstance(item.get("header"), str) else "",
            "options": [
                {"label": opt["label"], "description": opt["description"] if isinstance(opt.get("description"), str) else ""}
                for opt in (options if isinstance(options, list) else [])
                if isinstance(opt, dict) and isinstance(opt.get("label"), str) and opt["label"].strip()
            ],
            "multiSelect": item.get("multiSelect") is True,
            "allow_free_text": True,
        })
    return questions


def project_claude_event(trace, record, stamp, *, detect_final=True, edit_event=None, capture_final=None):
    kind = record.get("type")
    is_top = not record.get("parent_tool_use_id")
    changed = False
    if kind == "system":
        subtype = record.get("subtype")
        if subtype == "init" and is_top:
            if isinstance(record.get("session_id"), str) and record["session_id"]:
                trace.setdefault("session_id", record["session_id"])
            if isinstance(record.get("model"), str) and record["model"]:
                trace["model"] = record["model"]
            return True
        return False

    if kind == "assistant":
        message = record.get("message")
        if not isinstance(message, dict):
            return False
        if isinstance(message.get("model"), str) and message["model"] and is_top:
            trace["model"] = message["model"]
        content = message.get("content")
        if not isinstance(content, list):
            return False
        for block in content:
            if not isinstance(block, dict):
                continue
            btype = block.get("type")
            if btype == "text":
                text = str(block.get("text") or "")
                if text:
                    events = trace["events"]
                    if not (events and events[-1].get("kind") == "commentary" and events[-1].get("text") == text):
                        events.append({"kind": "commentary", "ts": "", "text": text})
                    if is_top:
                        trace["_last_assistant_text"] = text
                    changed = True
            elif btype == "tool_use":
                call_id = block.get("id")
                if call_id and any(ev.get("call_id") == call_id for ev in trace["events"]):
                    continue
                name = str(block.get("name") or "tool")
                args = block.get("input") if isinstance(block.get("input"), dict) else {}
                if is_top and name == "AskUserQuestion" and (questions := _question_items(args.get("questions"))):
                    trace["_claude_questions"] = questions
                    trace["_claude_question_call_id"] = call_id
                    trace.pop("_text_question", None)
                    changed = True
                if not call_id:
                    continue
                cmd, is_shell = _tool_summary(name, args)
                if name in WRITE_TOOLS:
                    pending = {"tool": name, "input": args}
                    if name == "Write":
                        existed, readable, before = _snapshot_existing(args.get("file_path"), trace.get("workdir"))
                        pending.update(existed=existed, readable=readable, before=before)
                    elif name == "NotebookEdit":
                        pending["before"] = _snapshot_notebook_cell(
                            args.get("notebook_path"), args.get("cell_id"), trace.get("workdir"))
                    trace.setdefault("pending_files", {})[call_id] = pending
                trace["events"].append({
                    "kind": "command", "call_id": call_id, "tool": name,
                    "cmd": cmd, "is_shell": is_shell, "started_ms": stamp,
                    "phase": "waiting", "ts": "", "exit_code": None, "duration_s": None, "output": "",
                })
                changed = True
        if changed:
            trace["last_event_ms"] = stamp
        return changed

    if kind == "user":
        message = record.get("message")
        if not isinstance(message, dict):
            return False
        content = message.get("content")
        if not isinstance(content, list):
            return False
        events = trace["events"]
        for block in content:
            if not isinstance(block, dict) or block.get("type") != "tool_result":
                continue
            call_id = block.get("tool_use_id")
            if not call_id:
                continue
            match = None
            for idx in range(len(events) - 1, -1, -1):
                if events[idx].get("call_id") == call_id and events[idx].get("phase") == "waiting":
                    match = edit_event(events, idx) if edit_event else events[idx]
                    break
            if match is None:
                continue
            raw_output = _tool_result_text(block.get("content"))
            output = raw_output[:MAX_OUTPUT_CHARS] + ("\n... (truncated)" if len(raw_output) > MAX_OUTPUT_CHARS else "")
            failed = bool(block.get("is_error"))
            if not failed and call_id == trace.get("_claude_question_call_id"):
                trace.pop("_claude_questions", None)
                trace.pop("_claude_question_call_id", None)
            match.update(
                output=output,
                exit_code=1 if failed else 0,
                phase="error" if failed else "returned",
                duration_s=round(max(0, stamp - match["started_ms"]) / 1000, 1),
            )
            pending = trace.get("pending_files", {}).pop(call_id, None)
            if pending and not failed:
                changes = _build_file_change(pending, trace.get("workdir"))
                if changes:
                    trace["events"].append({"kind": "file_change", "ts": "", "changes": changes})
                    trace.setdefault("files", []).extend({"path": row["path"], "kind": row["kind"]} for row in changes)
            changed = True
        if changed:
            trace["last_event_ms"] = stamp
        return changed

    if kind == "result":
        final_text = record.get("result")
        if not isinstance(final_text, str) or not final_text:
            final_text = trace.get("_last_assistant_text", "")
        trace["final_message"] = final_text
        if trace["events"] and trace["events"][-1].get("kind") == "commentary" and trace["events"][-1].get("text") == final_text:
            trace["events"].pop()
        if not trace.get("model") and isinstance(record.get("modelUsage"), dict):
            for model_id in record["modelUsage"]:
                if isinstance(model_id, str) and model_id:
                    trace["model"] = model_id
                    break
        tokens = _extract_tokens(record.get("usage"))
        if tokens is not None:
            trace["tokens"] = tokens
        failed = bool(record.get("is_error")) or record.get("subtype") != "success"
        trace["reason"] = "error" if failed else "completed"
        if failed and (errs := record.get("errors") or record.get("error")):
            text = "\n".join(map(str, errs)) if isinstance(errs, list) else str(errs)
            trace["events"].append({"kind": "commentary", "ts": "", "text": text})
        if detect_final and capture_final is not None and not failed and not trace.get("_claude_questions"):
            capture_final(trace, record)
        trace["last_event_ms"] = stamp
        return True

    return False


def _read_stdout(stream):
    # The reader owns the pipe. Closing it from the worker can block on a
    # buffered read while a descendant still has the write end open.
    with stream:
        yield from stream


def run_claude(job, trace, diagnostics, control, worker_mod):
    cli = routing.executable("claude")
    if not cli:
        raise ValueError(localize("找不到 Claude Code 启动程序"))
    cwd = dispatch_workspace.workspace_path(job["cwd"])
    env = routing.codex_environment()
    sandbox = routing.dispatch_sandbox(job["mode"])
    args = claude_command(cli, job, sandbox)
    try:
        timeout = float(env.get("ANTIGRAVITY_MONITOR_CLAUDE_TIMEOUT_S", "0"))
    except ValueError:
        timeout = 0

    with (tempfile.TemporaryFile() as task,
          (nullcontext(control) if control else dsh_control.live_run()) as (_, flag)):
        trace["transport_kind"] = "claude_stream_json"
        trace["effort"] = job["effort"]
        worker_mod.save(job, trace)
        task.write(job["prompt"].encode("utf-8"))
        task.seek(0)
        if flag.stat().st_size:
            return "aborted"
        trace["sending_prompt"] = True
        worker_mod.save(job, trace)
        with subprocess.Popen(
            dsh_control.command(args, flag),
            stdin=task,
            stdout=subprocess.PIPE,
            stderr=diagnostics,
            cwd=cwd,
            env=env,
            start_new_session=os.name != "nt",
            encoding="utf-8",
            errors="replace",
            creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
        ) as child, dsh_control.watch(child, flag) as stopped:
            lines = stdout_queue(_read_stdout(child.stdout))
            child.stdout = None
            deadline = time.monotonic() + timeout if 0 < timeout and math.isfinite(timeout) else math.inf
            next_poll = 0
            cancelled = False
            timed_out = False
            published_session = False
            init_seen = False
            exited_at = None
            last_output_at = None
            stdout_finished = False
            question_call_id = None
            while True:
                now = time.monotonic()
                if exited_at is None and child.poll() is not None:
                    exited_at = last_output_at = now
                if exited_at is None and now >= deadline:
                    dsh_control.stop_tree(child)
                    trace["events"].append({"kind": "commentary", "ts": "",
                                            "text": localize("Claude Code 运行超过 {0} 秒，已中止。", timeout)})
                    timed_out = True
                    break
                if now >= next_poll:
                    next_poll = now + 0.12
                    if job.get("attempt_id") and routing.attempt_cancelled(job["id"], job["attempt_id"]):
                        cancelled = True
                        dsh_control.stop_tree(child)
                        break
                if exited_at is None:
                    wait_s = min(0.12, deadline - now)
                else:
                    # A descendant can hold the pipe open or keep writing after the CLI exits.
                    if stdout_finished or time.monotonic() - exited_at >= 2.0:
                        break
                    wait_s = min(0.12, exited_at + 2.0 - now)
                try:
                    line = lines.get(timeout=wait_s)
                except queue.Empty:
                    now = time.monotonic()
                    if exited_at is not None and (trace.get("reason") is not None
                            or now - last_output_at >= 0.5 or now - exited_at >= 2.0):
                        break
                    continue
                if line is None:
                    stdout_finished = True
                    if exited_at is not None:
                        break
                    continue
                last_output_at = time.monotonic()
                if not line.lstrip().startswith("{"):
                    continue
                try:
                    record = json.loads(line)
                except ValueError:
                    continue
                if not isinstance(record, dict):
                    continue
                if not record.get("parent_tool_use_id"):
                    if not init_seen and record.get("type") == "system" and record.get("subtype") == "init":
                        init_seen = True
                        actual = record.get("cwd")
                        try:
                            correct = isinstance(actual, str) and cwd.samefile(actual)
                        except (OSError, ValueError):
                            correct = False
                        if not correct:
                            raise ValueError(localize("Claude Code 启动目录与派单不符：期望 {0}，实际 {1}", cwd, actual))
                    session = record.get("session_id")
                    if isinstance(session, str) and session:
                        if job.get("resume") and session != job["resume"]:
                            raise ValueError(localize("Claude Code 返回的原生会话与派单不符"))
                        if not published_session:
                            worker_mod.publish_session(job, trace, session)
                            published_session = True
                # Keep the call ID available to the projector and out of saved traces.
                if question_call_id is not None:
                    trace["_claude_question_call_id"] = question_call_id
                try:
                    changed = project_claude_event(
                        trace,
                        record,
                        routing.now_ms(),
                        edit_event=worker_mod.edit_event,
                        capture_final=worker_mod.capture_final_question,
                    )
                finally:
                    question_call_id = trace.pop("_claude_question_call_id", None)
                if changed:
                    if record.get("type") in ("assistant", "result") and not trace.get("prompt_received"):
                        trace.update(prompt_received=True, _ack_forwarded=True)
                    worker_mod.save(job, trace)
            code = child.wait()
            questions = trace.pop("_claude_questions", None)
            if job.get("attempt_id"):
                question = trace.pop("_text_question", None)
                if questions:
                    routing.record_question(
                        job["conversation"], job["id"], attempt_id=job["attempt_id"],
                        kind="user_input", source="text", source_event_key="ask-user-question",
                        reply_route="continue_session", questions=questions,
                        native_session_id=trace.get("session_id"),
                    )
                elif question:
                    routing.record_question(
                        job["conversation"], job["id"], attempt_id=job["attempt_id"],
                        kind="text_question", source="text", source_event_key="final-text",
                        reply_route="continue_session", questions=[question],
                        native_session_id=trace.get("session_id"),
                    )
                routing.close_open_questions_for_attempt(job["id"], job["attempt_id"], keep_text_for_continue=True)
    if cancelled or stopped.is_set() or trace.get("reason") in ("aborted", "cancelled"):
        return "aborted"
    if timed_out:
        return "failed"
    if code in (130, 137, 143, -1073741510, 3221225786) or code < 0:
        return "aborted"
    return "completed" if code == 0 and trace.get("reason") == "completed" else "failed"