-- Existing installations only. Fresh installations use 01_schema.sql.
ALTER TABLE user ADD COLUMN graduation_date DATE NULL AFTER reader_category;
