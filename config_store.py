from local_configuration_lock import synchronized_configuration
from database import SessionLocal, Setting

def get_setting(key: str, default: str = "") -> str:
    db = SessionLocal()
    try:
        item = db.query(Setting).filter(Setting.key == key).first()
        return item.value if item else default
    finally:
        db.close()

def get_all_settings() -> dict:
    db = SessionLocal()
    try:
        items = db.query(Setting).all()
        return {item.key: item.value for item in items}
    finally:
        db.close()

@synchronized_configuration
def update_settings(settings_dict: dict):
    db = SessionLocal()
    try:
        for k, v in settings_dict.items():
            item = db.query(Setting).filter(Setting.key == k).first()
            if item:
                item.value = str(v)
            else:
                db.add(Setting(key=k, value=str(v)))
        db.commit()
    finally:
        db.close()

def get_bounded_int_setting(
    key: str,
    default: int,
    min_value: int,
    max_value: int,
) -> int:
    """读取设置表整数并钳位到 [min_value, max_value]；缺失或非法回退 default。"""
    try:
        parsed = int(float(str(get_setting(key)).strip()))
    except Exception:
        return default
    return max(min_value, min(max_value, parsed))
