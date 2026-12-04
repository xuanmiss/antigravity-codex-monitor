"""Deliver dispatch receipts on a native Antigravity timer wake."""
from contextlib import nullcontext
import hashlib
import json
import os
from pathlib import Path
import re
import sqlite3
import sys
import tempfile
import time

from codex_paths import codex_home, dsh_home, monitor_env
from dispatch_log import locked, retry_sharing
from dispatch_workspace import LANE_TOKEN
import routing
import run_models


IDENTITY = re.compile(r"[A-Za-z0-9][A-Za-z0-9._:-]{0,127}")
TERMINAL = {"completed", "aborted", "failed"}
MAX_BATCH_ITEMS = 20
MAX_BATCH_NOTICE_BYTES = 8192
ROOT = Path(__file__).resolve().parent


def save(path, data):
    fd, tmp = tempfile.mkstemp(dir=path.parent)
    try:
        with os.fdopen(fd, mode="w", encoding="utf-8") as f:
            json.dump(data, f, ensure_ascii=False)
        retry_sharing(os.replace, tmp, path)
    finally:
        Path(tmp).unlink(missing_ok=True)


def timer_dispatch(event):
    return next(iter(timer_dispatches(event)), None)


def timer_dispatches(event):
    call = event.get("toolCall") or {}
    args = call.get("args") or {}
    if event.get("error") or call.get("name") != "schedule" or not args.get("DurationSeconds") or args.get("CronExpression"):
        return []
    return prompt_dispatches(args.get("Prompt"))


def prompt_dispatch(prompt):
    return next(iter(prompt_dispatches(prompt)), None)


def prompt_dispatches(prompt, *, max_items=MAX_BATCH_ITEMS):
    if not isinstance(prompt, str) or not prompt:
        return []
    if prompt.startswith('"'):  # Some hosts serialize individual arguments as JSON.
        try:
            prompt = json.loads(prompt)
        except ValueError:
            return []
    if isinstance(prompt, str) and prompt:
        line = prompt.splitlines()[0].strip()
        single = re.fullmatch(r"Monitor-Dispatch: (" + IDENTITY.pattern + ")", line)
        if single:
            return [single[1]] if max_items > 0 else []
        if line.startswith("Monitor-Dispatches: "):
            dispatches = {}
            for token in line.removeprefix("Monitor-Dispatches: ").split(","):
                dispatch = token.strip()
                if not IDENTITY.fullmatch(dispatch):
                    return []
                dispatches[dispatch] = None
                if len(dispatches) > max_items:
                    return []
            return list(dispatches)
    return []


def key(dispatch):
    return hashlib.sha256(dispatch.encode("ascii")).hexdigest()[:32]


def receipt_filename(dispatch):
    return "monitor-result-" + key(dispatch) + ".json"


def has_directory_index(db):
    return db.execute("SELECT 1 FROM sqlite_master WHERE name='followup_directories'").fetchone()


def register_directory(db, conversation, directory):
    db.execute("""CREATE TABLE IF NOT EXISTS followup_directories (
        conversation TEXT, directory TEXT, PRIMARY KEY(conversation,directory))""")
    db.execute("INSERT OR IGNORE INTO followup_directories VALUES (?,?)", (conversation, str(directory)))


def remember_existing_directory(conversation, directory):
    # An older hook may already have consumed the last marker in a custom host directory.
    with routing.connection() as db:
        if db is None or not db.execute("SELECT 1 FROM jobs WHERE conversation=? LIMIT 1", (conversation,)).fetchone():
            return
        if has_directory_index(db) and db.execute(
                "SELECT 1 FROM followup_directories WHERE conversation=? AND directory=?",
                (conversation, str(directory))).fetchone():
            return
    with routing.connection(True) as db:
        if db.execute("SELECT 1 FROM jobs WHERE conversation=? LIMIT 1", (conversation,)).fetchone():
            register_directory(db, conversation, directory)


def remove_owned_json(path, field, dispatch):
    if path.is_symlink() or not path.is_file() or path.stat().st_size > 128 * 1024:
        return
    try:
        document = json.loads(path.read_text(encoding="utf-8"))
    except (ValueError, UnicodeError):
        return
    if isinstance(document, dict) and document.get(field) == dispatch:
        path.unlink(missing_ok=True)


def remove_receipts(db, group):
    # Called under the job writer lock. Take the watch lock in the same order as timer registration.
    roots = set(run_models.brain_roots())
    if tuple(ROOT.parts[-4:]) == (".gemini", "config", "plugins", "antigravity-codex-monitor"):
        roots.update(ROOT.parents[2] / product / "brain" for product in ("antigravity", "antigravity-cli"))
    by_owner = {}
    for dispatch, entry in group.items():
        if IDENTITY.fullmatch(entry.owner) and IDENTITY.fullmatch(dispatch):
            by_owner.setdefault(entry.owner, []).append(dispatch)
    indexed = has_directory_index(db)
    for owner, dispatches in by_owner.items():
        directories = {root.resolve() / owner for root in roots}
        if indexed:
            directories.update(Path(row[0]) for row in db.execute(
                "SELECT directory FROM followup_directories WHERE conversation=?", (owner,)))
        for directory in directories:
            if not directory.is_absolute() or directory.name != owner or directory.resolve() != directory:
                continue
            watches = directory / ".monitor-followup"
            if not watches.exists() and not watches.is_symlink():
                for dispatch in dispatches:
                    remove_owned_json(directory / receipt_filename(dispatch), "dispatch_id", dispatch)
                continue
            if not watches.is_dir() or watches.resolve() != watches or (watches / ".lock").is_symlink():
                continue
            with locked(watches / ".lock"):
                for dispatch in dispatches:
                    remove_owned_json(directory / receipt_filename(dispatch), "dispatch_id", dispatch)
                    remove_owned_json(watches / (key(dispatch) + ".json"), "id", dispatch)


def use_server_home():
    # Expand artifact paths in the host profile, and worker data in the MCP profile.
    config = ROOT / "mcp_config.json"
    if config.is_file():
        entry = json.loads(config.read_text(encoding="utf-8-sig"))["mcpServers"]["monitor"]
        env = monitor_env(entry, ROOT)
        os.environ["CODEX_HOME"] = str(codex_home(env, cwd=ROOT))
        os.environ["DSH_HOME"] = str(dsh_home(env, cwd=ROOT))


def deliver(event, emit=None):
    conversation = event.get("conversationId")
    if not isinstance(conversation, str) or not IDENTITY.fullmatch(conversation):
        return {}
    artifacts = Path(event.get("artifactDirectoryPath") or "").expanduser()
    if not artifacts.is_absolute() or artifacts.name != conversation or not artifacts.is_dir():
        return {}
    artifacts = artifacts.resolve()
    if artifacts.name != conversation:
        return {}
    watches = artifacts / ".monitor-followup"
    phase = event.get("hookEventName")
    safe_watches = watches.resolve() == artifacts / watches.name
    if phase == "PostToolUse" and safe_watches:
        dispatches = timer_dispatches(event)
        if dispatches:
            use_server_home()
            with routing.connection(True) as db:
                owned = [dispatch for dispatch in dispatches if db.execute(
                    "SELECT 1 FROM jobs WHERE id=? AND conversation=?", (dispatch, conversation)).fetchone()]
                if owned:  # A late timer cannot recreate artifacts after deletion.
                    register_directory(db, conversation, artifacts)
                    watches.mkdir(mode=0o700, exist_ok=True)
                    with locked(watches / ".lock"):
                        for dispatch in owned:
                            marker = watches / (key(dispatch) + ".json")
                            if marker.is_file() and not marker.is_symlink():
                                marker.touch()  # Re-arming a timer preserves the last delivered status.
                            else:
                                save(marker, {"id": dispatch})
        return {}
    if phase != "PreInvocation":
        return {}
    use_server_home()
    response = {}
    routing.reap_interrupted()
    if safe_watches and watches.is_dir():
        remember_existing_directory(conversation, artifacts)
        with locked(watches / ".lock"):
            response = read_watches(artifacts, watches, conversation, prompt_dispatches(event.get("lastUserInput")))
    with routing.connection() as db:
        version = db.execute("PRAGMA user_version").fetchone()[0] if db else 0
        pending = ((version >= 8 and db.execute("SELECT 1 FROM jobs WHERE conversation=? AND origin='panel' AND panel_notified=0 LIMIT 1", (conversation,)).fetchone())
                   or (version >= 9 and db.execute("SELECT 1 FROM question_notifications WHERE conversation_id=? AND state='pending' LIMIT 1", (conversation,)).fetchone()))
    if pending:
        with routing.connection(True) as db:
            steps = question_notifications(conversation, artifacts, db) + panel_notifications(conversation, artifacts, db)
            if steps:
                response.setdefault("injectSteps", []).extend(steps)
            if emit:
                emit(response)  # Flush stdout before committing the notification acknowledgements.
        return None if emit else response
    return response


def question_notifications(conversation, artifacts, transaction=None):
    pending = """FROM question_notifications n JOIN questions q USING(conversation_id,dispatch_id,question_id)
        JOIN jobs j ON j.id=q.dispatch_id AND j.conversation=q.conversation_id
        WHERE n.conversation_id=? AND n.state='pending' AND q.state='open'
        AND coalesce(j.attempt_id,'')=q.attempt_id"""
    with routing.connection() as db:
        if (db is None or db.execute("PRAGMA user_version").fetchone()[0] < 9 or
                not db.execute("SELECT 1 " + pending + " LIMIT 1", (conversation,)).fetchone()):
            return []
    import dispatch_status
    steps = []
    with (nullcontext(transaction) if transaction is not None else routing.connection(True)) as db:
        rows = db.execute("SELECT q.dispatch_id,q.question_id,q.executor " + pending +
                          " ORDER BY n.created_ms,n.rowid", (conversation,)).fetchall()
        dispatches = set()
        for dispatch, qid, executor in rows:
            if executor not in routing.EXECUTORS or not all(routing.is_identity(v) for v in (dispatch, qid)):
                continue
            db.execute("""UPDATE question_notifications SET state='notified',channel='pre_invocation',notified_ms=?
                          WHERE conversation_id=? AND dispatch_id=? AND question_id=?""",
                       (routing.now_ms(), conversation, dispatch, qid))
            routing._touch_interaction(db, dispatch)
            dispatches.add(dispatch)
            name = {"codex": "Codex", "dsh": "DSH", "claude": "Claude"}.get(executor, executor)
            notice = (f"{name} 等你回复。派单 ID {dispatch}，问题 ID {qid}。回执文件 {receipt_filename(dispatch)}。"
                      "选项和审批由用户本人决定，请立即提醒用户在面板回复。")
            steps.append({"systemMessage": {"systemMessage": notice}})
        for dispatch in dispatches:
            save_receipt(artifacts, dispatch, dispatch_status.summary(conversation, dispatch, db=db))
        if dispatches:
            register_directory(db, conversation, artifacts)
    return steps


def panel_notifications(conversation, artifacts, transaction=None):
    pending = "FROM jobs WHERE conversation=? AND origin='panel' AND panel_notified=0"
    with routing.connection() as db:
        if (db is None or db.execute("PRAGMA user_version").fetchone()[0] < 8
                or not db.execute("SELECT 1 " + pending + " LIMIT 1", (conversation,)).fetchone()):
            return []
    import dispatch_status
    steps = []
    # Recheck under the writer lock. Another invocation or chat deletion can win the race.
    with (nullcontext(transaction) if transaction is not None else routing.connection(True)) as db:
        for dispatch, parent in db.execute("SELECT id,parent_dispatch_id " + pending + " ORDER BY rowid",
                                           (conversation,)).fetchall():
            if not (parent and IDENTITY.fullmatch(parent) and IDENTITY.fullmatch(dispatch)):
                continue
            receipt = dispatch_status.summary(conversation, dispatch, db=db)
            if receipt["status"] not in TERMINAL | {"running", "pending"} or receipt["executor"] not in routing.EXECUTORS:
                continue
            filename = receipt_filename(dispatch)
            save_receipt(artifacts, dispatch, receipt)
            register_directory(db, conversation, artifacts)
            db.execute("UPDATE jobs SET panel_notified=1 WHERE id=?", (dispatch,))
            notice = (f"Panel reply started dispatch {dispatch} from parent {parent}. "
                      f"Status: {receipt['status']}. Executor: {receipt['executor']}. "
                      f"Read {filename} to follow this dispatch. Avoid submitting the reply again.")
            steps.append({"systemMessage": {"systemMessage": notice}})
    return steps


def save_receipt(artifacts, dispatch, receipt):
    result = artifacts / receipt_filename(dispatch)
    watches = artifacts / ".monitor-followup"
    if watches.resolve() == watches and watches.is_dir():
        with locked(watches / ".lock"):
            prior = load_receipt(result, dispatch)
            if same_terminal(prior, receipt):
                receipt = {**receipt, **{flag: True for flag in ("timer_pending", "timer_delivered") if prior.get(flag)}}
                if prior.get("revision") == receipt.get("revision") and "timer_revision" in prior:
                    receipt["timer_revision"] = prior["timer_revision"]
            save(result, receipt)
    else:
        save(result, receipt)


def load_receipt(path, dispatch):
    try:
        prior = json.loads(path.read_bytes())
    except (ValueError, OSError):
        return {}
    return prior if isinstance(prior, dict) and prior.get("dispatch_id") == dispatch else {}


def same_terminal(prior, receipt):
    return (receipt["status"] in TERMINAL and prior.get("status") == receipt["status"]
            and prior.get("attempt_id") == receipt["attempt_id"])


def refresh_terminal(result, prior, overview, addressed, db, *, reuse_cached):
    import dispatch_status
    same_attempt = same_terminal(prior, overview)
    # Terminal watches are removed, so overlapping timers share state in the receipt.
    if same_attempt and prior.get("timer_delivered"):
        return
    if reuse_cached and same_attempt and prior.get("timer_revision") == overview["revision"]:
        receipt = dict(prior)
    else:
        receipt = dispatch_status.summary(overview["conversation_id"], overview["dispatch_id"], db=db, reconcile=False)
    receipt.pop("timer_pending", None)
    receipt.update(timer_revision=overview["revision"])
    receipt["timer_delivered" if addressed else "timer_pending"] = True
    save(result, receipt)
    if addressed:
        return overview


def refresh_watch(marker, artifacts, conversation, targets, db):
    import dispatch_status
    stamp = marker.lstat()
    if marker.is_symlink() or not marker.is_file() or stamp.st_size > 1024:
        return
    if stamp.st_mtime < time.time() - 86400:
        marker.unlink(missing_ok=True)
        return
    watch = json.loads(marker.read_text(encoding="utf-8"))
    dispatch = watch["id"]
    if not routing.is_identity(dispatch) or marker.stem != key(dispatch):
        return
    result = artifacts / receipt_filename(dispatch)
    addressed = dispatch in targets
    try:
        receipt = dispatch_status.summary(conversation, dispatch, db=db, reconcile=False, lightweight=True)
    except ValueError:
        result.unlink(missing_ok=True)
        if addressed:
            marker.unlink(missing_ok=True)
            return dict(dispatch_id=dispatch, status="unavailable", agent_state="unavailable")
        return
    status = receipt["status"]
    if status in TERMINAL:
        notice = refresh_terminal(result, load_receipt(result, dispatch), receipt, addressed, db,
                                  reuse_cached=len(targets) != 1)
        marker.unlink(missing_ok=True)
        return notice
    if status not in {"pending", "running"}:
        return
    revision = receipt["revision"]
    changed = status != watch.get("last") or revision != watch.get("revision") or not result.is_file()
    if changed:
        save(result, receipt)
        watch.update(last=status, revision=revision)
    block = None
    if receipt["agent_state"] == "blocked":
        questions = [(q["question_id"], q["revision"]) for q in receipt["pending_questions"]]
        block = hashlib.sha256(json.dumps([receipt["attempt_id"], receipt["blocked_reason"], questions]).encode()).hexdigest()
    if watch.get("delivered_block") != block:
        watch.pop("delivered_block", None)
    if len(targets) > 1:
        deliver_now = addressed and (block is None or watch.get("delivered_block") != block)
    else:
        deliver_now = addressed and watch.get("delivered") != status
    if deliver_now:
        watch["delivered"] = status
        if block:
            watch["delivered_block"] = block
    if changed or deliver_now:
        save(marker, watch)
    if deliver_now:
        return receipt


def read_watches(artifacts, watches, conversation, targets):
    # Separate host notifications retain the original lastUserInput. Refresh all
    # watched receipts there and keep terminal receipts pending until addressed.
    import dispatch_status
    if isinstance(targets, str):
        targets = [targets]
    targets = list(dict.fromkeys(d for d in (targets or []) if routing.is_identity(d)))[:MAX_BATCH_ITEMS]
    addressed = set(targets)
    markers = set(watches.glob("*.json"))
    notices = {}
    read_errors = (OSError, ValueError, KeyError, TypeError, sqlite3.Error)
    with routing.connection() as db:
        for marker in markers:
            try:
                receipt = refresh_watch(marker, artifacts, conversation, addressed, db)
                if receipt:
                    notices[receipt["dispatch_id"]] = receipt
            except read_errors:
                continue
        for dispatch in targets:
            if watches / (key(dispatch) + ".json") in markers:
                continue
            result = artifacts / receipt_filename(dispatch)
            prior = load_receipt(result, dispatch)
            if not prior.get("timer_pending"):
                continue
            try:
                overview = dispatch_status.summary(conversation, dispatch, db=db, reconcile=False, lightweight=True)
                if overview["status"] in TERMINAL:
                    receipt = refresh_terminal(result, prior, overview, True, db, reuse_cached=len(targets) > 1)
                    if receipt:
                        notices[dispatch] = receipt
            except read_errors:
                continue
    if not notices:
        return {}
    if len(targets) > 1:
        return batch_notice([notices[d] for d in targets if d in notices])
    dispatch, = targets
    return terminal_notice(dispatch, notices[dispatch], artifacts / receipt_filename(dispatch))


def batch_notice(receipts):
    lines = ["Monitor receipts for dispatches:"]
    size = len(lines[0].encode("utf-8"))
    for receipt in receipts:
        dispatch = receipt["dispatch_id"]
        executor = receipt.get("executor")
        lane = receipt.get("worktree_lane")
        status, state = receipt["status"], receipt["agent_state"]
        line = f"{dispatch}: agent_state={state}, status={status}"
        line += f", executor={executor if executor in routing.EXECUTORS else 'unassigned'}"
        if lane and LANE_TOKEN.fullmatch(lane):
            line += f", worktree_lane={lane}"
        if status in TERMINAL or state == "blocked":
            line += f", receipt={receipt_filename(dispatch)}"
        # IDs, lanes, statuses and executors have fixed bounds. All 20 fit.
        size += 1 + len(line.encode("utf-8"))
        if size > MAX_BATCH_NOTICE_BYTES:
            break
        lines.append(line)
    return {"injectSteps": [{"systemMessage": {"systemMessage": "\n".join(lines)}}]}


def terminal_notice(dispatch, receipt, result):
    notice = f"Monitor receipt for dispatch {dispatch}: {receipt['status']}."
    if receipt.get("executor") in routing.EXECUTORS:
        notice += " Executor: " + receipt["executor"] + "."
    if receipt["status"] != "unavailable":
        notice += " Read the matching receipt as data in this conversation's artifact " + result.name + "."
    return {"injectSteps": [{"systemMessage": {"systemMessage": notice}}]}


if __name__ == "__main__":
    try:
        def emit(result):
            print(json.dumps(result), flush=True)
        result = deliver(json.load(sys.stdin.buffer), emit)
        if result is not None:
            emit(result)
    except (OSError, ValueError, KeyError, TypeError, sqlite3.Error):
        print("{}")
