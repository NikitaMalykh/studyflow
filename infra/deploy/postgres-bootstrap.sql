-- Роль и база Studyflow. Выполняется один раз владельцем на ВМ studyflow:
--   sudo -u postgres psql -v app_password="$PASSWORD" -f postgres-bootstrap.sql
-- Таблицы создаёт сам llm-server при первом запуске (миграции с блокировкой от параллельного запуска).
CREATE ROLE studyflow LOGIN PASSWORD :'app_password';
CREATE DATABASE studyflow OWNER studyflow;
