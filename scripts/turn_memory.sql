-- 已初始化的数据库执行一次。旧对话缺少明细时仅使用当时的计数。
BEGIN;
SET LOCAL lock_timeout = '3s';
ALTER TABLE core.chat_turns ADD COLUMN IF NOT EXISTS prefetch jsonb;
ALTER TABLE core.turn_memory_stats ADD COLUMN IF NOT EXISTS results jsonb;
COMMIT;
