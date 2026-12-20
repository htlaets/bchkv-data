# SQL-компоненты PostgreSQL 16+

Установка из `app`: `python setup_postgresql.py --install --check`. Порядок: 01_schema_postgresql.sql, 02_logic_postgresql.sql, 03_extensions_postgresql_v4.sql, 05_integration_postgresql.sql, 06_roles_postgresql.sql. Сценарий 04_acceptance_postgresql.sql запускается через `--acceptance` под ограниченной ролью `bchkv_pg_admin`. Установка ролей требует административных полномочий PostgreSQL. Подробности в [руководстве по PostgreSQL](../../docs/postgresql.md).
