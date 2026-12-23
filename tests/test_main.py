import uvicorn

from my_agent import main


def test_main_starts_uvicorn(monkeypatch):
    captured = {}

    def fake_run(app: str, **kwargs):
        captured["app"] = app
        captured.update(kwargs)

    monkeypatch.setattr(uvicorn, "run", fake_run)

    main()

    assert captured == {
        "app": "my_agent.server:app",
        "host": "127.0.0.1",
        "port": 8000,
        "reload": True,
    }
