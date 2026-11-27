"""本地任务快照、状态和操作记录。"""
import json
import sqlite3
from datetime import datetime

STATUS = {'pending': '待处理', 'doing': '进行中', 'done': '已完成', 'cancelled': '已取消'}


def init_db(db: sqlite3.Connection) -> None:
    db.executescript('''
    CREATE TABLE IF NOT EXISTS tasks(
      id INTEGER PRIMARY KEY AUTOINCREMENT, origin TEXT UNIQUE, title TEXT NOT NULL,
      detail TEXT NOT NULL DEFAULT '', deadline INTEGER, sources TEXT NOT NULL DEFAULT '',
      status TEXT NOT NULL DEFAULT 'pending', snooze_until INTEGER NOT NULL DEFAULT 0,
      version INTEGER NOT NULL DEFAULT 0);
    CREATE TABLE IF NOT EXISTS task_events(
      event_id TEXT PRIMARY KEY, task_id INTEGER, actor TEXT, operation TEXT, created INTEGER);
    ''')
    import task_candidates
    task_candidates.init_db(db)
    db.commit()


def import_deadlines(db: sqlite3.Connection) -> None:
    # 独立保留任务快照，原始报告清理不删除未完成任务。
    db.execute('''INSERT OR IGNORE INTO tasks(origin,title,detail,deadline,sources)
      SELECT id,title,detail || char(10) || action,deadline_ts,sources FROM deadlines''')
    refresh_task_details(db)


def refresh_task_details(db: sqlite3.Connection) -> None:
    # 只同步源通知的补充信息，保留用户设置的期限、状态和暂停时间。
    db.execute('''UPDATE tasks SET
      title=(SELECT title FROM deadlines WHERE id=tasks.origin),
      detail=(SELECT detail || char(10) || action FROM deadlines WHERE id=tasks.origin),
      sources=(SELECT sources FROM deadlines WHERE id=tasks.origin),version=version+1
      WHERE EXISTS(SELECT 1 FROM deadlines d WHERE d.id=tasks.origin AND
        (tasks.title IS NOT d.title OR tasks.detail IS NOT (d.detail || char(10) || d.action)
         OR tasks.sources IS NOT d.sources))''')


def list_tasks(db: sqlite3.Connection, now: datetime, mode: str = 'pending', page: int = 1) -> dict:
    """查询进行中的、逾期的或全部任务。"""
    timestamp = int(now.timestamp())
    filters = {
        'pending': ("status NOT IN ('done','cancelled') AND snooze_until<=? "
                    "AND (deadline IS NULL OR deadline>=?)", (timestamp, timestamp)),
        'overdue': ("status NOT IN ('done','cancelled') AND deadline<?", (timestamp,)),
        'all': ('1=1', ()),
    }
    if mode not in filters:
        raise ValueError('未知任务列表')
    where, params = filters[mode]
    count = db.execute(f'SELECT count(*) FROM tasks WHERE {where}', params).fetchone()[0]
    pages = max(1, (count + 4) // 5)
    page = min(pages, max(1, int(page)))
    order = 'deadline DESC,id DESC' if mode == 'overdue' else 'deadline IS NULL,deadline,id'
    rows = db.execute(f'SELECT id,title,deadline,status,snooze_until FROM tasks WHERE {where} '
                      f'ORDER BY {order} LIMIT 5 OFFSET ?', (*params, (page-1)*5)).fetchall()
    keys = ('id', 'title', 'deadline', 'status', 'snooze_until')
    return {'count': count, 'pages': pages, 'page': page, 'tasks': [dict(zip(keys, row)) for row in rows]}


def change_task(db: sqlite3.Connection, task_id: int, op: str, version: int,
                actor: str, event_id: str, now: int) -> None:
    if op not in STATUS and op != 'snooze':
        raise ValueError('不支持的操作')
    with db:
        db.execute('BEGIN IMMEDIATE')
        if db.execute('SELECT 1 FROM task_events WHERE event_id=?', (event_id,)).fetchone():
            return
        row = db.execute('SELECT status,version FROM tasks WHERE id=?', (task_id,)).fetchone()
        if not row or row[1] != version:
            raise ValueError('任务已变化，请重新打开核对')
        if op == 'snooze' and row[0] in ('done', 'cancelled'):
            raise ValueError('请先恢复任务')
        db.execute('UPDATE tasks SET status=?,snooze_until=?,version=version+1 WHERE id=?',
                   (row[0] if op == 'snooze' else op, now + 86400 if op == 'snooze' else 0, task_id))
        db.execute('INSERT INTO task_events VALUES (?,?,?,?,?)', (event_id, task_id, actor, op, now))


def add_task(db: sqlite3.Connection, title: str, event_id: str) -> int:
    title = title.strip()
    if not title or len(title) > 1000:
        raise ValueError('任务内容需为1到1000字')
    origin = 'manual:' + event_id
    with db:
        db.execute('INSERT OR IGNORE INTO tasks(origin,title,sources) VALUES (?,?,?)',
                   (origin, title, json.dumps(['本地手动记录'], ensure_ascii=False)))
    return db.execute('SELECT id FROM tasks WHERE origin=?', (origin,)).fetchone()[0]
