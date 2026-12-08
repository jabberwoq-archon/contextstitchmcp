import tempfile
import shutil
import json
from pathlib import Path
from unittest.mock import patch
from contextstitch.mcp_server import Project, dispatch, decide


def exercise(root):
    p = Project(root)
    def tool(name, **kw):
        return dispatch(p, "tools/call", {"name": name, "arguments": kw})["content"][0]["text"]
    key = dict(subject="project", predicate="database engine")
    source = root / "architecture.py"
    original = source.read_text()
    recalled = tool("recall", focus="architecture")
    assert "Evidence no longer matches" in recalled and "Restore each" not in recalled
    assert "CACHE_POLICY" in recalled and "300" in recalled
    args = dict(key, value="postgresql", file="architecture.py", quote='DATABASE_ENGINE = "postgresql"')
    assert "pending" in tool("revise", **args)
    assert "Already pending" in tool("remember", **args)
    assert not json.loads(p.db._conn.execute("SELECT payload FROM session_events ORDER BY id DESC LIMIT 1").fetchone()[0])["ok"]
    p.close()
    p = Project(root)
    pid = json.loads(tool("review"))[0]["id"]
    source.write_text(original.replace("postgresql", "mysql"))
    with patch("builtins.input", return_value=f"approve {pid}"):
        try:
            decide(p, pid, True)
        except ValueError:
            pass
        else:
            raise AssertionError("Accepted stale evidence")
        assert len(json.loads(tool("review"))) == 1
        source.write_text(original)
        decide(p, pid, True)
    p.close()
    p = Project(root)
    a,b = json.loads(tool("history", **key))
    assert a["value"] == "sqlite" and a["superseded_by"] == b["id"]
    assert b["value"] == "postgresql" and b["superseded_by"] is None
    assert json.loads(tool("review")) == []
    result = tool("recall", focus="architecture")
    assert "postgresql" in result and "300" in result and "write-through" in result
    assert "Evidence no longer matches" not in result
    p.close()


def test_revision():
    with tempfile.TemporaryDirectory() as d:
        root = Path(d).resolve()
        p = Project.create(root)
        source = root / "architecture.py"
        source.write_text('DATABASE_ENGINE = "sqlite"\nCACHE_POLICY = "write-through"\n')
        for predicate, value, quote in zip(["database engine","cache policy"], ["sqlite","write-through"], source.read_text().splitlines()):
            dispatch(p,"tools/call",dict(name="remember", arguments=dict(subject="project",predicate=predicate,value=value,file="architecture.py",quote=quote)))
        dispatch(p,"tools/call",dict(name="handoff", arguments=dict(summary="TTL 300")))
        p.close()
        source.write_text(source.read_text().replace("sqlite","postgresql"))
        exercise(root)


if __name__ == "__main__":
    test_revision()
    if Path("phase4-baseline").is_dir():
        with tempfile.TemporaryDirectory() as d:
            exercise(shutil.copytree("phase4-baseline", Path(d)/"demo"))
    print("PASS")
