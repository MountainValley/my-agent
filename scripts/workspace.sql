-- 由数据库管理员在项目专用库执行。服务账号无建库、建角色或直接创建 Schema 的权限。
CREATE ROLE ma_service LOGIN NOINHERIT;
CREATE SCHEMA platform;
REVOKE ALL ON SCHEMA platform FROM PUBLIC;
GRANT USAGE ON SCHEMA platform TO ma_service;

CREATE TABLE platform.workspaces (
    id uuid PRIMARY KEY DEFAULT gen_random_uuid(),
    name text NOT NULL,
    personal_for text UNIQUE,
    created_by text NOT NULL,
    created_at timestamptz NOT NULL DEFAULT now(),
    database_id text NOT NULL DEFAULT 'local',
    schema_name text GENERATED ALWAYS AS ('ws_' || replace(id::text,'-','')) STORED UNIQUE
);

CREATE TABLE platform.workspace_members (
    workspace_id uuid REFERENCES platform.workspaces,
    user_id text NOT NULL,
    role text NOT NULL CHECK (role IN ('owner','admin','member','viewer')),
    PRIMARY KEY(workspace_id,user_id)
);
CREATE INDEX ON platform.workspace_members(user_id);

CREATE TABLE platform.applications (
    workspace_id uuid REFERENCES platform.workspaces,
    app text NOT NULL,
    version int NOT NULL,
    PRIMARY KEY(workspace_id,app)
);

CREATE TABLE platform.schema_versions (
    workspace_id uuid NOT NULL,
    app text NOT NULL,
    version int NOT NULL,
    definition jsonb NOT NULL,
    created_by text NOT NULL,
    created_at timestamptz DEFAULT now(),
    PRIMARY KEY(workspace_id,app,version),
    FOREIGN KEY (workspace_id,app) REFERENCES platform.applications
);

CREATE TABLE platform.operations (
    workspace_id uuid NOT NULL,
    app text NOT NULL,
    name text NOT NULL,
    spec jsonb NOT NULL,
    kind text NOT NULL CHECK (kind IN ('read','write')),
    PRIMARY KEY (workspace_id,app,name),
    FOREIGN KEY (workspace_id,app) REFERENCES platform.applications
);
CREATE TABLE platform.receipts (
    workspace_id uuid REFERENCES platform.workspaces,
    user_id text NOT NULL,
    request_id uuid NOT NULL,
    signature text NOT NULL,
    result jsonb NOT NULL,
    created_at timestamptz DEFAULT now(),
    PRIMARY KEY (workspace_id,user_id,request_id)
);
GRANT SELECT, INSERT ON ALL TABLES IN SCHEMA platform TO ma_service;
GRANT UPDATE ON platform.applications, platform.operations, platform.workspace_members TO ma_service;
GRANT DELETE ON platform.workspace_members TO ma_service;

-- 唯一特权入口。角色名和路径仅从已登记的 UUID 派生，禁止传 SQL、用户名或对象名。
CREATE FUNCTION platform.provision(wid uuid) RETURNS void
LANGUAGE plpgsql SECURITY DEFINER SET search_path = pg_catalog, pg_temp AS $$
DECLARE
    ns text;
    builder text;
    runner text;
BEGIN
    SELECT schema_name INTO STRICT ns FROM platform.workspaces WHERE id=wid;
    builder := ns || '_ddl';
    runner := ns || '_run';
    EXECUTE format('CREATE ROLE %I NOLOGIN NOINHERIT',builder);
    EXECUTE format('CREATE ROLE %I NOLOGIN NOINHERIT',runner);
    EXECUTE format('GRANT %I, %I TO ma_service WITH INHERIT FALSE, SET TRUE',builder,runner);
    EXECUTE format('CREATE SCHEMA %I AUTHORIZATION %I',ns,builder);
    EXECUTE format('GRANT USAGE ON SCHEMA %I TO %I',ns,runner);
    EXECUTE format('ALTER DEFAULT PRIVILEGES FOR ROLE %I IN SCHEMA %I
        GRANT SELECT, INSERT, UPDATE, DELETE ON TABLES TO %I',builder,ns,runner);
    EXECUTE format('ALTER DEFAULT PRIVILEGES FOR ROLE %I IN SCHEMA %I
        GRANT USAGE ON SEQUENCES TO %I',builder,ns,runner);
END $$;
REVOKE ALL ON FUNCTION platform.provision(uuid) FROM PUBLIC;
GRANT EXECUTE ON FUNCTION platform.provision(uuid) TO ma_service;
