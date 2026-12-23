import os

# 单元测试不需要真实密钥；Settings 在 import 时会校验该字段。
os.environ.setdefault("OPENAI_API_KEY", "test-key")
