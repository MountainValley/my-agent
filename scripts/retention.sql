-- psql 默认仅统计。显式传入 -v apply=true 才清理详情，保留调用摘要和写入去重键。
\set ON_ERROR_STOP on
\if :{?apply}
\else
  \set apply false
\endif
\set trace_age '90 days'
\set receipt_age '30 days'

BEGIN;
SET LOCAL lock_timeout = '3s';
\if :apply
  UPDATE core.debug_runs SET trace = NULL
  WHERE trace IS NOT NULL AND created_at < now() - :'trace_age'::interval;

  -- JSON null 表示详情过期。保留请求签名，防止重试时再次写入。
  UPDATE platform.receipts SET result = 'null'::jsonb
  WHERE result <> 'null'::jsonb AND created_at < now() - :'receipt_age'::interval;
\else
  SELECT count(*) AS traces_to_clear FROM core.debug_runs
  WHERE trace IS NOT NULL AND created_at < now() - :'trace_age'::interval;

  SELECT count(*) AS results_to_clear FROM platform.receipts
  WHERE result <> 'null'::jsonb AND created_at < now() - :'receipt_age'::interval;
\endif
COMMIT;
