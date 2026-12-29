# src/my_agent/config.py
from pydantic import PositiveInt, SecretStr
from pydantic_settings import BaseSettings, SettingsConfigDict


class Settings(BaseSettings):
    model_config = SettingsConfigDict(env_file=".env", extra="ignore")

    # LLM
    # 必须通过 .env 或环境变量提供，不再在代码里放默认值
    openai_api_key: str
    openai_base_url: str = "https://api.deepseek.com"
    llm_model: str = "deepseek-flash"

    # Embedding
    embed_model: str = "BAAI/bge-small-zh-v1.5"
    embed_dim: int = 512

    # Qdrant（长期记忆）
    qdrant_url: str = "http://localhost:6333"
    collection_name: str = "memories"

    # 核心与工作区共用 PostgreSQL。
    database_dsn: SecretStr
    short_term_limit: int = 6

    # 检索与 Agent
    top_k: int = 5
    agent_max_iterations: PositiveInt = 6  # 每次对话的模型调用上限，包含最终回答
    dedup_threshold: float = 0.90  # 近重复判定阈值

    # 助手设定（注入系统提示词，可版本化维护）
    assistant_profile_max_chars: int = 200

    # 时间上下文（注入系统提示词）
    timezone: str = "Asia/Shanghai"

    # 普通自主唤醒共用额度。小时或每日预算为 0 时关闭这类唤醒。
    autonomous_interval: PositiveInt = 900
    autonomous_chat_cooldown: PositiveInt = 300
    autonomous_hourly: int = 3
    autonomous_daily: int = 12
    autonomous_merge_seconds: PositiveInt = 60
    autonomous_return_seconds: PositiveInt = 1800

    # 用户委托的定时决策单独按账号计次，固定提醒不消耗额度。
    scheduled_daily: int = 24

    # 服务（my_agent:main / uvicorn）
    app_host: str = "127.0.0.1"
    app_port: int = 8000
    app_reload: bool = True


settings = Settings()
