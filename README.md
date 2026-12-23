# my-agent

## 启动

```bash
cp .env.example .env     # 填入 OPENAI_API_KEY
docker start qdrant      # Qdrant 需在 http://localhost:6333
uv run my-agent
```

`my_agent:main` 通过 uvicorn 启动 FastAPI，默认监听 `127.0.0.1:8000` 并开启 reload，可用环境变量 `APP_HOST`、`APP_PORT`、`APP_RELOAD` 覆盖。

- 页面：<http://127.0.0.1:8000/>
- API 文档：<http://127.0.0.1:8000/docs>
