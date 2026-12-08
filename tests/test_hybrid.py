from pathlib import Path
import tempfile
from contextstitch.hybrid import handle, Project
from contextstitch.mcp_server import dispatch


def test_bridge():
    with tempfile.TemporaryDirectory() as tmp:
        repo = Path(tmp).resolve()
        p = Project.create(repo)
        quote = 'DATABASE_ENGINE = "postgresql"'
        (repo/"architecture.py").write_text(quote)
        result = dispatch(p,"tools/call",dict(name="remember",arguments=dict(
            subject="project", predicate="database engine", value="postgresql",
            file="architecture.py", quote=quote)))
        assert not result.get("isError")
        p.close()
        native = repo/"native"
        native.mkdir()
        note = native/"MEMORY.md"
        note.write_text("database engine: sqlite\n")
        def hook(sid, kind, **kw):
            return handle(repo,native,dict(session_id=sid,hook_event_name=kind,**kw))
        hook("a","UserPromptSubmit",prompt="private-only <retain>deploy-45</retain>")
        hook("a","Stop",last_assistant_message="omit-me <handoff>next-job</handoff>")
        # Simulate a crash before SessionEnd.
        text = hook("b","SessionStart")["hookSpecificOutput"]["additionalContext"]
        assert "deploy-45" in text and "next-job" in text
        assert "private-only" not in text and "omit-me" not in text
        assert 'verify before use: ["database engine"]' in text and "postgresql" in text
        assert note.read_text() == "database engine: sqlite\n"
        assert "verify before use: []" in hook_settings_off(repo)


def hook_settings_off(repo):
    return handle(repo,None,dict(session_id="c",hook_event_name="SessionStart"))["hookSpecificOutput"]["additionalContext"]


if __name__ == "__main__":
    test_bridge()
    print("PASS")
