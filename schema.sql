-- Схема базы нового сервиса «Справочник оборудования» (SQLite)
PRAGMA journal_mode = WAL;
PRAGMA foreign_keys = ON;

-- Устройства (коммутаторы, OLT, роутеры)
CREATE TABLE IF NOT EXISTS devices (
    id            INTEGER PRIMARY KEY,
    uuid          TEXT UNIQUE,             -- идентификатор из старой базы (switch_id)
    name          TEXT NOT NULL,           -- модель/имя, как в старой базе
    model         TEXT,                    -- модель в нормальном виде (D-Link DES-3550)
  vendor        TEXT,                    -- производитель (D-Link, HPE, C-Data…)
  sysdescr      TEXT,                    -- сырой sysDescr от устройства
  status        TEXT,                    -- состояние опроса: ok/timeout/auth/unreachable
    sysname       TEXT,                    -- имя из SNMP (sysName); devices.name берётся отсюда
    sysobjectid   TEXT,                    -- sysObjectID: по нему подбирается профиль
    ip            TEXT NOT NULL UNIQUE,
    profile_id    INTEGER REFERENCES profiles(id),   -- профиль OID
    community     TEXT,                    -- SNMP community (в базе, файл БД вне веб-корня)
    snmp_version  INTEGER DEFAULT 2,
    nasp          TEXT,                    -- населённый пункт
    street        TEXT,
    house         TEXT,
    place         TEXT,                    -- место установки (подвал, чердак...)
    base_mac      TEXT,                    -- MAC моста из SNMP (для определения соседей)
    pon_profile   TEXT,                    -- вендорский профиль PON (cdata_fd1xxx, zte_c320…) — по нему читаем ONU
    uplink        TEXT,                    -- порты аплинка (определяются по данным опроса)
    collect_mac   INTEGER DEFAULT 1,
    collect_port  INTEGER DEFAULT 1,
    collect_traff INTEGER DEFAULT 0,
    monitor       INTEGER DEFAULT 1,
    snmp_ok       INTEGER DEFAULT 0,       -- ответил ли на последнем опросе
    last_ok       TEXT,
    last_try      TEXT,
    last_error    TEXT,
    note          TEXT,
    uptime        INTEGER,
    sensor        TEXT,                    -- способ проверки живости: ping | snmp
    access_login  TEXT,                    -- доступ к CLI/telnet (пароль — в access_password)
    access_proto  TEXT,
    access_secret TEXT,
    access_ok     INTEGER,
    access_checked_at TEXT,
    access_note   TEXT,
    access_password TEXT,
    name_key      TEXT,                    -- нормализованное имя для поиска
    shaper        INTEGER NOT NULL DEFAULT 0, -- 1 — применять шейпер скорости на OLT
    onu_uplink    TEXT,                    -- терминалы-магистрали: «5:41,6:1»
    created_at    TEXT DEFAULT (datetime('now')),
    updated_at    TEXT DEFAULT (datetime('now'))
);

-- Профили OID: набор OID для типа устройства (+ переопределения на конкретном устройстве)
CREATE TABLE IF NOT EXISTS profiles (
    id            INTEGER PRIMARY KEY,
    code          TEXT UNIQUE,             -- напр. 'dlink_des1228', 'hp_v1910', 'cdata_fd1xxx'
    title         TEXT,
    oid            TEXT,                   -- JSON: {"sys_descr": "...", "fdb_vlan": "...", "fdb_mac": "...", "port_status": "...", ...}
    kind          TEXT NOT NULL DEFAULT 'snmp',  -- snmp — обычный профиль опроса, pon — OLT (плюс вендорские таблицы ONU)
    note          TEXT
);

-- Переопределение OID для конкретного устройства (когда профиль не совпал, а OID совпали)
CREATE TABLE IF NOT EXISTS device_oid (
    device_id     INTEGER NOT NULL REFERENCES devices(id) ON DELETE CASCADE,
    key           TEXT NOT NULL,           -- имя OID-слота
    oid           TEXT NOT NULL,
    PRIMARY KEY (device_id, key)
);

-- Порты устройств: внутренний индекс -> физический порт
CREATE TABLE IF NOT EXISTS ports (
    id            INTEGER PRIMARY KEY,
    device_id     INTEGER NOT NULL REFERENCES devices(id) ON DELETE CASCADE,
    if_index      INTEGER NOT NULL,        -- ifIndex / bridge-port index
    if_name       TEXT,                    -- ifName (eth0/1/2 ...)
    if_descr      TEXT,                    -- ifDescr (как называет сам вендор)
    if_alias      TEXT,                    -- подпись порта (заполняется вручную: «Иванов, кв. 12»)
    oper_status   INTEGER,                 -- 1 up / 2 down (IF-MIB)
    admin_status  INTEGER,
    speed_mbps    INTEGER,
    media         TEXT,                    -- оптика/медь: тип порта по факту (модуль в порту)
    tx_dbm        REAL,                    -- уровень передачи модуля, дБм
    rx_dbm        REAL,                    -- уровень приёма модуля, дБм
    optic         TEXT,                    -- что за модуль, если вендор отдаёт модель
    optic_at      TEXT,                    -- когда оптику порта читали в последний раз
    if_type INTEGER,       -- ifType: физический порт или служебный интерфейс (bridge/vlan/loopback)
    in_errors     INTEGER,                 -- ifInErrors по последнему опросу
    out_errors    INTEGER,                 -- ifOutErrors по последнему опросу
    last_change   INTEGER,                 -- ifLastChange (сырой тик SNMP)
    fdb_macs      INTEGER,                 -- сколько MAC видно на порту по последнему опросу (на аплинках адреса не храним, только число)
    usage         TEXT DEFAULT 'unknown',  -- abonent | uplink | service | pon | pruned | broken | unknown
    note          TEXT,
    updated_at    TEXT,
    UNIQUE (device_id, if_index)
);

-- Кто на каком порту виделся (MAC-таблица FDB), с историей
CREATE TABLE IF NOT EXISTS mac_seen (
    id            INTEGER PRIMARY KEY,
    device_id     INTEGER NOT NULL REFERENCES devices(id) ON DELETE CASCADE,
    if_index      INTEGER NOT NULL,
    mac           TEXT NOT NULL,           -- AA:BB:CC:DD:EE:FF
    vlan          INTEGER DEFAULT 0,
    first_seen    TEXT NOT NULL,
    last_seen     TEXT NOT NULL,
    seen_count    INTEGER DEFAULT 1,
    behind_trunk  INTEGER DEFAULT 0,   -- адрес виден только через магистраль
                                       -- (сохраняем лишь MAC-и абонентов из биллинга)
    UNIQUE (device_id, mac, vlan)
);
CREATE INDEX IF NOT EXISTS idx_mac_seen_mac ON mac_seen(mac);
CREATE INDEX IF NOT EXISTS idx_mac_seen_dev_port ON mac_seen(device_id, if_index);
CREATE INDEX IF NOT EXISTS idx_mac_seen_mac_u ON mac_seen(UPPER(mac));

-- Журнал событий: MAC переехал, пропал, устройство не ответило, порт упал
CREATE TABLE IF NOT EXISTS events (
    id            INTEGER PRIMARY KEY,
    ts            TEXT NOT NULL DEFAULT (datetime('now','localtime')),
    kind          TEXT NOT NULL,           -- mac_moved | mac_new | mac_gone | device_down | device_up | port_down
    device_id     INTEGER,
    if_index      INTEGER,
    mac           TEXT,
    detail        TEXT
);

-- Абоненты — кэш из нового биллинга (единственный источник правды — Felix)
CREATE TABLE IF NOT EXISTS clients (
    id            INTEGER PRIMARY KEY,
    customer_id   INTEGER UNIQUE,          -- id абонента в Felix
    account_id    INTEGER,                 -- id услуги/ЛС
    params_id     INTEGER UNIQUE,          -- account_params_id (по нему открывается диагностика)
    ls            TEXT,                    -- лицевой счёт
    name          TEXT,
    address       TEXT,
    phone         TEXT,
    tariff        TEXT,
    status        TEXT,
    mac           TEXT,
    ip            TEXT,
    raw           TEXT,                    -- исходный JSON по услуге
    synced_at     TEXT
);
CREATE INDEX IF NOT EXISTS idx_clients_mac ON clients(mac);
CREATE INDEX IF NOT EXISTS idx_clients_mac_u ON clients(UPPER(mac));
CREATE INDEX IF NOT EXISTS idx_clients_ls ON clients(ls);

-- Справочник абонентов из нового биллинга: ФИО, лицевой счёт, адрес, контакты.
-- Нужен потому, что выгрузка услуг отдаёт только MAC/IP — по этим полям нельзя
-- искать «по лицевому счёту» и непонятно, чей это MAC.
CREATE TABLE IF NOT EXISTS subscribers (
    customer_id   INTEGER PRIMARY KEY,     -- id абонента в Felix (= id услуги в выгрузке услуг)
    ls            TEXT,                    -- лицевой счёт
    name          TEXT,
    address       TEXT,
    phone         TEXT,
    emails        TEXT,
    status        TEXT,
    tariff        TEXT,
    synced_at     TEXT,
    phone_digits  TEXT,                    -- цифры телефона для поиска
    name_key      TEXT,                    -- нормализованное ФИО
    address_key   TEXT                     -- нормализованный адрес
);
CREATE INDEX IF NOT EXISTS idx_subscribers_ls ON subscribers(ls);
CREATE INDEX IF NOT EXISTS idx_subscribers_name ON subscribers(name);
CREATE INDEX IF NOT EXISTS idx_subscribers_phone ON subscribers(phone);
CREATE INDEX IF NOT EXISTS idx_sub_phone_digits ON subscribers(phone_digits);
CREATE INDEX IF NOT EXISTS idx_sub_name_key ON subscribers(name_key);
CREATE INDEX IF NOT EXISTS idx_sub_address_key ON subscribers(address_key);

-- Слой живости (alive.py): «в сети объект или нет», отдельно от сбора данных.
-- Заполняется проходом alive.py по крону; сборщики берут ответ отсюда, а не пингуют сами.
CREATE TABLE IF NOT EXISTS liveness (
    kind        TEXT NOT NULL,               -- device — оборудование, asset — устройства справочника
    object_id   INTEGER NOT NULL,            -- id в своей таблице (devices.id или assets.id)
    alive       INTEGER NOT NULL,            -- 1 — в сети, 0 — нет
    src         TEXT,                        -- чем проверяли: ping | snmp
    checked_at  TEXT,                        -- время проверки
    error       TEXT,
    PRIMARY KEY(kind, object_id)
);

-- Журнал опросов оборудования
CREATE TABLE IF NOT EXISTS runs (
    id            INTEGER PRIMARY KEY,
    started_at    TEXT NOT NULL,
    finished_at   TEXT,
    kind          TEXT,                    -- mac | ports | traffic | olt | clients | full
    devices_total INTEGER,
    devices_ok    INTEGER,
    macs_seen     INTEGER,
    events        INTEGER,
    duration_s    REAL,
    note          TEXT
);

-- ONU на OLT (PON): индекс ONU, её MAC и состояние — из вендорского дерева
CREATE TABLE IF NOT EXISTS onus (
    device_id     INTEGER NOT NULL REFERENCES devices(id) ON DELETE CASCADE,
    onu_index     INTEGER NOT NULL,        -- индекс ONU в дереве OLT (он же «порт» для MAC)
    onu_mac       TEXT,                    -- MAC самой ONU (EPON) 
    serial        TEXT,                    -- серийник ONU (GPON: HWTC…)
    status        INTEGER,                 -- состояние по вендору (1/2/3… — расшифровка ниже)
    pon_port      TEXT,                    -- имя PON-порта OLT, на котором сидит ONU (pon0/0/1, gpon 0/0/3)
    onu_no        INTEGER,
    last_down     TEXT,                      -- причина последнего отвала терминала
    last_down_at  TEXT,                      -- когда OLT записал эту причину                 -- номер терминала на этом PON-порту (реальный, из таблицы портов)
    -- состояние ONU из вендорского дерева: заполняется olt.py, если модель отдаёт эти поля
    distance_m    INTEGER,                 -- оптическое расстояние до ONU, м
    uptime_s      INTEGER,                 -- сколько ONU работает, с (косвенно — когда её ребутнули)
    copper_status INTEGER,                 -- медный порт ONU: 1 = линк есть, 2 = нет
    copper_speed  TEXT,                    -- скорость медного порта (10/100/1000/duplex)
    rx_power      REAL,                    -- оптическая мощность приёма, дБм
    tx_power      REAL,                    -- оптическая мощность передачи, дБм
    firmware      TEXT,                     -- версия прошивки ONU (из SNMP)
    onu_note      TEXT,                    -- свободный комментарий (имя ONU, прошивка)
    serial_key    TEXT,                    -- нормализованный серийник для поиска
    onu_mac_key   TEXT,                    -- нормализованный MAC ONU для поиска
    first_seen    TEXT,
    last_seen     TEXT,
    PRIMARY KEY (device_id, onu_index)
);
CREATE INDEX IF NOT EXISTS idx_onus_mac ON onus(onu_mac);
CREATE INDEX IF NOT EXISTS idx_onus_mac_u ON onus(UPPER(onu_mac));
CREATE INDEX IF NOT EXISTS idx_onus_serial_key ON onus(serial_key);

-- Справочник адресов — из нового биллинга (единственный источник правды по адресам).
-- Запись = адрес с учётом квартиры/помещения; дом — это building_id.
CREATE TABLE IF NOT EXISTS addr_address (
    id            INTEGER PRIMARY KEY,     -- id адреса в новом биллинге
    address_type  INTEGER,                 -- тип объекта в биллинге (1 — квартира, 6 — дом, 102 — узел/монтажная точка…)
    building_id   INTEGER,                 -- дом (группировка адресов)
    name          TEXT NOT NULL,           -- полное название, как в биллинге: «д. Гостилицы, Центральная, д. 5, кв. 12»
    nasp          TEXT,                    -- разобранные части: населённый пункт
    street        TEXT,
    house         TEXT,
    flat          TEXT,
    mountpoint    INTEGER DEFAULT 0,       -- 1 — монтажная точка/узел
    synced_at     TEXT
);
CREATE INDEX IF NOT EXISTS idx_addr_name ON addr_address(name);
CREATE INDEX IF NOT EXISTS idx_addr_building ON addr_address(building_id);
CREATE INDEX IF NOT EXISTS idx_addr_parts ON addr_address(nasp, street, house);

-- Привязка устройства к адресу установки (через справочник, а не текстом)
CREATE TABLE IF NOT EXISTS device_address (
    device_id     INTEGER NOT NULL REFERENCES devices(id) ON DELETE CASCADE,
    address_id    INTEGER NOT NULL,        -- addr_address.id
    source        TEXT,                    -- auto_by_name | manual
    confidence    TEXT,                    -- high | medium | low
    matched_at    TEXT,
    PRIMARY KEY (device_id, address_id)
);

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

-- История мест: где MAC видели последний раз. В отличие от mac_seen строка не удаляется,
-- когда адрес пропадает с порта (порт погас, клиент выключился) — нужна, чтобы по «пропавшему»
-- абоненту был виден последний известный порт, а не «не найден». С магистральных портов
-- историю не ведём: там транзит (тот же фильтр, что у mac_seen).
CREATE TABLE IF NOT EXISTS mac_history (
    id            INTEGER PRIMARY KEY,
    mac           TEXT NOT NULL,             -- AA:BB:CC:DD:EE:FF
    device_id     INTEGER NOT NULL,          -- без внешнего ключа: запись должна пережить удаление устройства
    device_ip     TEXT,
    if_index      INTEGER,
    vlan          INTEGER DEFAULT 0,
    first_seen    TEXT NOT NULL,
    last_seen     TEXT NOT NULL,
    seen_count    INTEGER DEFAULT 1,
    UNIQUE (mac, device_id, if_index, vlan)
);
CREATE INDEX IF NOT EXISTS mac_history_mac ON mac_history(mac);
CREATE INDEX IF NOT EXISTS idx_mac_history_mac_u ON mac_history(UPPER(mac));
CREATE INDEX IF NOT EXISTS mac_history_dev ON mac_history(device_id, if_index);
CREATE INDEX IF NOT EXISTS mac_history_last ON mac_history(last_seen);

-- Настройки сервиса: runtime-значения, которые правятся в панели.
CREATE TABLE IF NOT EXISTS settings (
    key   TEXT PRIMARY KEY,
    value TEXT
);

-- Справочник наших устройств (камеры, регистраторы, коммутаторы и прочее).
CREATE TABLE IF NOT EXISTS assets (
    id         INTEGER PRIMARY KEY AUTOINCREMENT,
    ip         TEXT,
    mac        TEXT,
    kind       TEXT NOT NULL DEFAULT 'камера',
    model      TEXT,
    name       TEXT,
    comment    TEXT,
    source     TEXT,
    nasp       TEXT,
    street     TEXT,
    house      TEXT,
    place      TEXT,
    addr_source TEXT,
    sensor     TEXT,
    ping_ok    INTEGER,
    ping_at    TEXT,
    name_key   TEXT,
    mac_key    TEXT,
    created_at TEXT,
    updated_at TEXT
);
CREATE INDEX IF NOT EXISTS idx_assets_ip  ON assets(ip);
CREATE INDEX IF NOT EXISTS idx_assets_mac ON assets(UPPER(mac));
CREATE INDEX IF NOT EXISTS idx_assets_addr ON assets(nasp, street, house);
CREATE INDEX IF NOT EXISTS idx_assets_mac_key ON assets(mac_key);

-- Аренды DHCP с option82 и привязка к ONU (заполняет dhcp82.py).
CREATE TABLE IF NOT EXISTS lease82 (
    mac        TEXT PRIMARY KEY,
    ip         TEXT,
    device_id  INTEGER,
    onu_index  INTEGER,
    serial     TEXT,
    onuid      INTEGER,
    vlan       INTEGER,
    cid        TEXT,
    hostname   TEXT,
    seen_at    TEXT
);
CREATE INDEX IF NOT EXISTS lease82_dev ON lease82(device_id, onu_index);

CREATE TABLE IF NOT EXISTS opt82_heads (
    rid       TEXT PRIMARY KEY,
    device_id INTEGER,
    seen_at   TEXT
);

-- Что уже применено шейпером на головах (olt_shaper.py).
CREATE TABLE IF NOT EXISTS shaper_state (
    device_id  INTEGER NOT NULL,
    onu_index  INTEGER NOT NULL,
    profile_id INTEGER NOT NULL,
    applied_at TEXT,
    PRIMARY KEY (device_id, onu_index)
);
