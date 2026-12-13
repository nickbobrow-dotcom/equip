-- Справочник серверов доступа (BRAS). Пароли здесь не хранятся: только логин и путь
-- к файлу с паролем, чтобы сама база не была носителем доступа.
CREATE TABLE IF NOT EXISTS bras (
    id           INTEGER PRIMARY KEY,
    title        TEXT NOT NULL,          -- «BRAS Гостилицы»
    kind         TEXT NOT NULL DEFAULT 'mikrotik_ros',
    host         TEXT NOT NULL,          -- адрес, по которому к нему ходим
    api_port     INTEGER NOT NULL DEFAULT 443,
    transport    TEXT NOT NULL DEFAULT 'rest',   -- rest | api | ssh
    login        TEXT,                   -- логин для API (только чтение)
    secret_file  TEXT,                   -- файл с паролем, права 600
    note         TEXT,
    enabled      INTEGER NOT NULL DEFAULT 1,
    last_check   TEXT,                   -- когда проверяли связь
    last_ok      INTEGER,                -- 1 — отвечает, 0 — нет
    last_error   TEXT,
    created_at   TEXT NOT NULL DEFAULT (datetime('now')),
    updated_at   TEXT
);
