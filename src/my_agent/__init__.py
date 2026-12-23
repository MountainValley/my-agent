def main() -> None:
    import uvicorn

    from my_agent.config import settings

    uvicorn.run(
        "my_agent.server:app",
        host=settings.app_host,
        port=settings.app_port,
        reload=settings.app_reload,
    )
