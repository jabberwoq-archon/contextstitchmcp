import tempfile
from pathlib import Path
from contextstitch.mcp_server import Project, dispatch


def test_structured():
    with tempfile.TemporaryDirectory() as tmp:
        root = Path(tmp).resolve()
        p = Project.create(root)
        good = 'DATABASE_ENGINE = "postgresql"'
        bad = 'DATABASE_ENGINE = "mysql"'
        def submit(src, quote, value="mysql", file="architecture.py", tool="remember"):
            (root/file).write_text(src)
            args = dict(subject="project", predicate="database engine", value=value,
                        file=file, quote=quote)
            return dispatch(p, "tools/call", dict(name=tool, arguments=args))
        for src in [good+"  # mysql is unsupported", good+'\nOTHER = "mysql"',
                    "# "+bad, bad+"\n"+good, 'DATABASE_ENGINE = "mysql2"',
                    bad+"\nimport os as DATABASE_ENGINE", bad+"\nclass DATABASE_ENGINE: pass",
                    'DATABASE_ENGINE = get("mysql")', "if False:\n    "+bad,
                    '"""'+bad+'"""', 'DATABASE_ENGINE = "mysql" + ""', bad+"\n("]:
            assert submit(src, src)["isError"], src
        for file, quote in [("a.json", '"database_engine": "mysql"'), ("a.toml", 'database_engine = "mysql"')]:
            src = "{"+quote+"}" if file.endswith("json") else quote
            assert submit(src, quote, "postgresql", file)["isError"]
            from contextstitch.structured import verify
            verify(root/file, dict(subject="project", predicate="database engine", value="mysql", quote=quote))
        assert not submit(good, good, "postgresql").get("isError")
        assert submit(good+" # mysql", good+" # mysql", tool="revise")["isError"]
        assert not p.db.pending_proposals(p.pid)
        (root/"architecture.py").write_text("# "+good+"\n"+bad)
        response = dispatch(p,"tools/call",dict(name="recall",arguments={"focus":"database"}))
        assert "Evidence no longer matches" in response["content"][0]["text"]
        p.close()


if __name__ == "__main__":
    test_structured()
    print("PASS")
