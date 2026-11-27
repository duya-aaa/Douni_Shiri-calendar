"""QQ provider 的分页和存储边界；不访问网络、不修改表结构。"""
import json
import sqlite3
from datetime import datetime


def provider(config: dict) -> str:
    value = config.get('qq', {}).get('provider', 'napcat')
    if value not in ('napcat', 'snowluma'):
        raise ValueError('qq.provider 仅支持 snowluma 或 napcat')
    return value


def history_payload(config: dict, group_id: str, count: int, cursor: int | str = 0) -> dict:
    if provider(config) == 'snowluma':
        # 含锚点分页至少请求两条；上游实际最多返回200条。
        payload = {'group_id': int(group_id), 'count': max(2, min(count, 200)),
                   'reverse_order': True}
        if cursor:
            payload['message_id'] = int(cursor)
        return payload
    payload = {'group_id': int(group_id), 'count': count, 'reverseOrder': False}
    if cursor:
        payload['message_seq'] = cursor
    return payload


def storage_boundary(db: sqlite3.Connection, group_id: str, selected: str) -> dict:
    """provider 切换后拒收旧时间段，防止不同ID把已采历史再次入库。"""
    key = f'collector:qq-provider:{group_id}'
    row = db.execute('SELECT value FROM settings WHERE key=?', (key,)).fetchone()
    state = json.loads(row[0]) if row else {'provider': 'napcat', 'min_ts': 0}
    if state['provider'] != selected:
        latest = db.execute('SELECT max(ts) FROM messages WHERE channel=? AND group_id=?',
                            ('qq', group_id)).fetchone()[0]
        group_row = db.execute('SELECT value FROM settings WHERE key=?',
                               (f'collector:group:qq:{group_id}',)).fetchone()
        group_state = json.loads(group_row[0]) if group_row else {}
        confirmed = (datetime.fromisoformat(group_state['until']).timestamp()
                     if group_state.get('until') else 0)
        # 优先确认水位；若未完成分页已写入更晚消息，边界必须覆盖这些旧ID，避免重发。
        minimum = max(confirmed, int(latest) + 1 if latest is not None else 0)
        state = {'provider': selected, 'min_ts': minimum}
        if minimum:
            state['migration_note'] = (f'QQ采集服务已切换；迁移保护边界为Unix秒{minimum:g}，'
                                      '边界之前可能有缺口，不能自动回补。为避免跨服务ID不同造成重发，'
                                      '保留旧记录且不重复补录；原未完成分页及边界秒可能缺失')
    db.execute('INSERT OR REPLACE INTO settings VALUES (?,?)',
               (key, json.dumps(state, ensure_ascii=False)))
    return state


def storage_records(records: list[dict], boundary: dict) -> list[dict]:
    selected = boundary['provider']
    return [dict(record, msg_id=f"snowluma:{record['msg_id']}" if selected == 'snowluma'
                 else record['msg_id']) for record in records
            if record.get('msg_id') and record.get('ts') and record['ts'] >= boundary.get('min_ts', 0)]


def migration_boundaries(db: sqlite3.Connection, groups: list[dict]) -> list[dict]:
    """只读迁移提示，供独立采集和旧轮询模式共同写入报告。"""
    results = []
    for group in groups:
        row = db.execute('SELECT value FROM settings WHERE key=?',
                         (f"collector:qq-provider:{group['id']}",)).fetchone()
        if row:
            state = json.loads(row[0])
            if state.get('migration_note'):
                results.append(state)
    return results
