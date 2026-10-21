import sqlite3

import routes


def test_sql_backup_dump_includes_latest_wal_transaction(tmp_path):
    db_path = tmp_path / "catalogo.db"

    conn = sqlite3.connect(db_path)
    try:
        conn.execute("PRAGMA journal_mode=WAL;")
        conn.execute("CREATE TABLE produto (id INTEGER PRIMARY KEY, nome TEXT)")
        conn.commit()

        conn.execute("INSERT INTO produto(nome) VALUES (?)", ("novo-produto",))
        conn.commit()

        dump = routes._gerar_sql_dump_banco(str(db_path))

        assert "novo-produto" in dump
    finally:
        conn.close()
