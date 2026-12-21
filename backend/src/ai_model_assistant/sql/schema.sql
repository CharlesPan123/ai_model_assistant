/* AI Model Assistant 数据库表结构（MySQL 8.0+，utf8mb4）
 * 所有时间字段均保存为 UTC 时间。
 */

CREATE TABLE IF NOT EXISTS users (
    id BIGINT UNSIGNED NOT NULL AUTO_INCREMENT COMMENT '用户ID',
    username VARCHAR(32) NOT NULL COMMENT '用户名（唯一，不区分大小写）',
    password_hash VARCHAR(255) NOT NULL COMMENT '密码哈希（PBKDF2-HMAC-SHA256）',
    is_admin TINYINT(1) NOT NULL DEFAULT 0 COMMENT '是否管理员：1是 0否（首个注册用户自动成为管理员）',
    disabled TINYINT(1) NOT NULL DEFAULT 0 COMMENT '是否禁用登录：1禁用 0正常（管理员可在用户管理页禁用账号登录）',
    created_at DATETIME NOT NULL DEFAULT CURRENT_TIMESTAMP COMMENT '创建时间（UTC）',
    PRIMARY KEY (id),
    UNIQUE KEY uk_users_username (username)
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_unicode_ci COMMENT='用户表';

CREATE TABLE IF NOT EXISTS sessions (
    token_hash CHAR(64) NOT NULL COMMENT '登录会话令牌的 SHA-256 哈希',
    user_id BIGINT UNSIGNED NOT NULL COMMENT '所属用户ID',
    created_at DATETIME NOT NULL DEFAULT CURRENT_TIMESTAMP COMMENT '创建时间（UTC）',
    expires_at DATETIME NOT NULL COMMENT '过期时间（UTC）',
    PRIMARY KEY (token_hash),
    KEY idx_sessions_user_id (user_id),
    KEY idx_sessions_expires_at (expires_at),
    CONSTRAINT fk_sessions_user FOREIGN KEY (user_id) REFERENCES users (id) ON DELETE CASCADE
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_unicode_ci COMMENT='用户登录会话表';

CREATE TABLE IF NOT EXISTS api_keys (
    id VARCHAR(32) NOT NULL COMMENT 'API Key ID（key_ 前缀加 16 位十六进制随机串）',
    user_id BIGINT UNSIGNED NOT NULL COMMENT '所属用户ID',
    name VARCHAR(50) NOT NULL COMMENT 'API Key 名称',
    key_hash CHAR(64) NOT NULL COMMENT 'API Key 明文的 SHA-256 哈希',
    key_prefix VARCHAR(20) NOT NULL COMMENT 'API Key 前缀（用于脱敏展示）',
    key_last4 CHAR(4) NOT NULL COMMENT 'API Key 末四位（用于脱敏展示）',
    created_at DATETIME NOT NULL DEFAULT CURRENT_TIMESTAMP COMMENT '创建时间（UTC）',
    last_used_at DATETIME NULL DEFAULT NULL COMMENT '上次使用时间（UTC）',
    revoked TINYINT(1) NOT NULL DEFAULT 0 COMMENT '是否已吊销：1是 0否',
    revoked_at DATETIME NULL DEFAULT NULL COMMENT '吊销时间（UTC）',
    PRIMARY KEY (id),
    UNIQUE KEY uk_api_keys_key_hash (key_hash),
    KEY idx_api_keys_user_id (user_id),
    KEY idx_api_keys_revoked (revoked),
    CONSTRAINT fk_api_keys_user FOREIGN KEY (user_id) REFERENCES users (id) ON DELETE CASCADE
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_unicode_ci COMMENT='项目 API Key 表';

CREATE TABLE IF NOT EXISTS usage_logs (
    id BIGINT UNSIGNED NOT NULL AUTO_INCREMENT COMMENT '用量记录ID',
    user_id BIGINT UNSIGNED NOT NULL COMMENT '调用用户ID',
    api_key_id VARCHAR(32) NOT NULL COMMENT '使用的项目 API Key ID',
    provider VARCHAR(32) NOT NULL DEFAULT '' COMMENT '最终命中的模型厂商标识（zhipu/deepseek/siliconflow/dashscope/groq/openrouter/gemini）',
    provider_name VARCHAR(64) NOT NULL DEFAULT '' COMMENT '最终命中的模型厂商名称',
    model VARCHAR(128) NOT NULL DEFAULT '' COMMENT '最终命中的模型名称',
    status VARCHAR(16) NOT NULL COMMENT '调用结果：success成功 failed失败',
    duration_ms INT UNSIGNED NOT NULL DEFAULT 0 COMMENT '本次请求总耗时（毫秒）',
    failover_count INT UNSIGNED NOT NULL DEFAULT 0 COMMENT '自动切换模型的次数',
    attempts_json TEXT NULL COMMENT '各模型尝试明细（JSON 数组）',
    prompt_tokens INT UNSIGNED NOT NULL DEFAULT 0 COMMENT '输入 Token 数',
    completion_tokens INT UNSIGNED NOT NULL DEFAULT 0 COMMENT '输出 Token 数',
    total_tokens INT UNSIGNED NOT NULL DEFAULT 0 COMMENT '总 Token 数',
    error VARCHAR(500) NOT NULL DEFAULT '' COMMENT '失败原因（成功时为空）',
    created_at DATETIME NOT NULL DEFAULT CURRENT_TIMESTAMP COMMENT '调用时间（UTC）',
    PRIMARY KEY (id),
    KEY idx_usage_user_time (user_id, created_at),
    KEY idx_usage_key_time (api_key_id, created_at),
    KEY idx_usage_provider_model (provider, model),
    CONSTRAINT fk_usage_user FOREIGN KEY (user_id) REFERENCES users (id) ON DELETE CASCADE,
    CONSTRAINT fk_usage_api_key FOREIGN KEY (api_key_id) REFERENCES api_keys (id) ON DELETE CASCADE
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_unicode_ci COMMENT='API 调用用量日志表';

CREATE TABLE IF NOT EXISTS usage_attempts (
    id BIGINT UNSIGNED NOT NULL AUTO_INCREMENT COMMENT '厂商调用明细ID',
    request_id BIGINT UNSIGNED NOT NULL COMMENT '所属请求日志ID（usage_logs.id）',
    provider VARCHAR(32) NOT NULL DEFAULT '' COMMENT '厂商标识',
    provider_name VARCHAR(64) NOT NULL DEFAULT '' COMMENT '厂商名称',
    model VARCHAR(128) NOT NULL DEFAULT '' COMMENT '模型名称',
    cache_hit TINYINT(1) NOT NULL DEFAULT 0 COMMENT '是否命中历史成功缓存：1是 0否',
    status VARCHAR(16) NOT NULL DEFAULT 'calling' COMMENT '状态：calling调用中 success成功 error失败 skipped跳过',
    error_kind VARCHAR(32) NOT NULL DEFAULT '' COMMENT '错误类型（quota/auth/rate_limit/server/cooldown/free_expired等）',
    error VARCHAR(500) NOT NULL DEFAULT '' COMMENT '错误信息',
    duration_ms INT UNSIGNED NOT NULL DEFAULT 0 COMMENT '本厂商调用耗时（毫秒）',
    prompt_tokens INT UNSIGNED NOT NULL DEFAULT 0 COMMENT '输入 Token 数',
    completion_tokens INT UNSIGNED NOT NULL DEFAULT 0 COMMENT '输出 Token 数',
    total_tokens INT UNSIGNED NOT NULL DEFAULT 0 COMMENT '总 Token 数',
    created_at DATETIME NOT NULL DEFAULT CURRENT_TIMESTAMP COMMENT '开始时间（UTC）',
    finished_at DATETIME NULL DEFAULT NULL COMMENT '结束时间（UTC）',
    PRIMARY KEY (id),
    KEY idx_attempts_request (request_id),
    KEY idx_attempts_provider_time (provider, created_at),
    CONSTRAINT fk_attempts_request FOREIGN KEY (request_id) REFERENCES usage_logs (id) ON DELETE CASCADE
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_unicode_ci COMMENT='厂商模型调用明细表（每次实际调用或跳过厂商模型占一行）';

CREATE TABLE IF NOT EXISTS provider_configs (
    user_id BIGINT UNSIGNED NOT NULL COMMENT '所属用户ID（每个用户独立配置自己的厂商）',
    provider VARCHAR(32) NOT NULL COMMENT '模型厂商标识（zhipu/deepseek/siliconflow/dashscope/groq/openrouter/gemini）',
    api_key_cipher TEXT NULL COMMENT '厂商 API Key 密文（Fernet 对称加密，NULL 表示未配置）',
    api_key_last4 VARCHAR(8) NOT NULL DEFAULT '' COMMENT '厂商 API Key 末四位（用于页面脱敏展示）',
    base_url VARCHAR(255) NOT NULL DEFAULT '' COMMENT '自定义接口地址（为空时使用该厂商默认地址）',
    models VARCHAR(1000) NOT NULL DEFAULT '' COMMENT '模型配置（逗号分隔，支持 模型名@免费截止时间#计费类型；为空时使用默认模型）',
    billing_type VARCHAR(16) NOT NULL DEFAULT 'free' COMMENT '计费类型：free免费模型 credit积分模型 paid付费模型（路由严格按 免费→积分→付费 顺序）',
    free_until VARCHAR(64) NOT NULL DEFAULT '' COMMENT '厂商级免费截止时间（ISO 8601，为空表示不限）',
    enabled TINYINT(1) NOT NULL DEFAULT 1 COMMENT '是否启用该厂商：1启用 0停用',
    priority INT NOT NULL DEFAULT 100 COMMENT '路由优先级（数字越小越靠前）',
    updated_by BIGINT UNSIGNED NULL DEFAULT NULL COMMENT '最后修改人用户ID',
    created_at DATETIME NOT NULL DEFAULT CURRENT_TIMESTAMP COMMENT '创建时间（UTC）',
    updated_at DATETIME NOT NULL DEFAULT CURRENT_TIMESTAMP COMMENT '最后修改时间（UTC）',
    PRIMARY KEY (user_id, provider),
    KEY idx_provider_configs_user_priority (user_id, priority),
    CONSTRAINT fk_provider_configs_owner FOREIGN KEY (user_id) REFERENCES users (id) ON DELETE CASCADE,
    CONSTRAINT fk_provider_configs_user FOREIGN KEY (updated_by) REFERENCES users (id) ON DELETE SET NULL
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_unicode_ci COMMENT='模型厂商配置表（每个用户独立配置自己的各厂商 API Key 等信息，用户之间相互隔离）';

CREATE TABLE IF NOT EXISTS claim_tasks (
    user_id BIGINT UNSIGNED NOT NULL COMMENT '所属用户ID（每个用户独立记录领取状态）',
    task_id VARCHAR(64) NOT NULL COMMENT '领取任务标识（modelscope_daily/siliconflow_voucher/spark_tokens/sealion_key）',
    last_claimed_at DATETIME NOT NULL COMMENT '上次标记已领取的时间（UTC，由用户手动打勾时写入）',
    PRIMARY KEY (user_id, task_id),
    CONSTRAINT fk_claim_tasks_user FOREIGN KEY (user_id) REFERENCES users (id) ON DELETE CASCADE
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_unicode_ci COMMENT='免费额度领取任务清单（半自动提醒，每个用户独立记录上次领取时间）';

CREATE TABLE IF NOT EXISTS router_state (
    user_id BIGINT UNSIGNED NOT NULL COMMENT '所属用户ID（每个用户独立记录成功缓存）',
    preferred_key VARCHAR(128) NOT NULL DEFAULT '' COMMENT '最近一次成功返回的候选 key（厂商:模型），下次请求优先复用',
    cooldowns_json TEXT NULL COMMENT '候选冷却状态 JSON：{key:{cooldown_until,last_error_kind}}，跨进程/重启保留失败熔断',
    updated_at DATETIME NOT NULL DEFAULT CURRENT_TIMESTAMP ON UPDATE CURRENT_TIMESTAMP COMMENT '最后更新时间（UTC）',
    PRIMARY KEY (user_id),
    CONSTRAINT fk_router_state_user FOREIGN KEY (user_id) REFERENCES users (id) ON DELETE CASCADE
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_unicode_ci COMMENT='路由器成功缓存表（跨进程/重启保留上次成功的厂商模型，避免每次从旧模型重试）';
