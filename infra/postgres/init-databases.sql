\getenv litellm_postgres_password LITELLM_POSTGRES_PASSWORD
\getenv core_postgres_password CORE_POSTGRES_PASSWORD
\getenv mcp_postgres_password MCP_POSTGRES_PASSWORD
\getenv grafana_postgres_password GRAFANA_POSTGRES_PASSWORD

CREATE ROLE litellm LOGIN PASSWORD :'litellm_postgres_password';
CREATE ROLE agent_core LOGIN PASSWORD :'core_postgres_password';
CREATE ROLE mcp_server LOGIN PASSWORD :'mcp_postgres_password';
CREATE ROLE grafana_reader LOGIN PASSWORD :'grafana_postgres_password';

CREATE DATABASE litellm OWNER litellm;
CREATE DATABASE agent_core OWNER agent_core;
CREATE DATABASE mcp_server OWNER mcp_server;

REVOKE CONNECT ON DATABASE litellm FROM PUBLIC;
REVOKE CONNECT ON DATABASE agent_core FROM PUBLIC;
REVOKE CONNECT ON DATABASE mcp_server FROM PUBLIC;

GRANT CONNECT ON DATABASE litellm TO grafana_reader;

\connect agent_core
CREATE EXTENSION IF NOT EXISTS vector;

\connect litellm
GRANT USAGE ON SCHEMA public TO grafana_reader;
GRANT SELECT ON ALL TABLES IN SCHEMA public TO grafana_reader;
ALTER DEFAULT PRIVILEGES FOR ROLE litellm IN SCHEMA public GRANT SELECT ON TABLES TO grafana_reader;
