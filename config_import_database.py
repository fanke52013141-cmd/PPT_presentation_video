"""One SQLite transaction for accounts and settings in a portable import."""

from __future__ import annotations

from contextlib import contextmanager

from account_service import stage_imported_account
from config_import_transaction import ImportDatabaseBindings
from database import SessionLocal, Setting


@contextmanager
def config_import_database_transaction():
    with SessionLocal() as db, db.begin():
        def read_settings():
            return {item.key: item.value for item in db.query(Setting).all()}

        def stage_settings(values):
            for key, value in values.items():
                item = db.get(Setting, key)
                if item is None:
                    db.add(Setting(key=key, value=str(value)))
                else:
                    item.value = str(value)

        def stage_account(**kwargs):
            stage_imported_account(db, **kwargs)

        yield ImportDatabaseBindings(read_settings, stage_settings, stage_account)
        db.flush()
        from database import Account
        if not db.query(Account.id).filter(Account.status == "active").first():
            raise ValueError("配置导入后必须保留至少一个可用创作账号")
