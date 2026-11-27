"""通知候选：来源快照与人工确认；不调用模型、不发送消息。"""
from datetime import datetime
import hashlib
import json
import re
import sqlite3
from typing import Any
from candidate_policy import eligible_new_candidate
from verification_policy import is_verification_notice


def init_db(db: sqlite3.Connection) -> None:
    db.executescript('''
    CREATE TABLE IF NOT EXISTS candidate_settings(key TEXT PRIMARY KEY, value TEXT);
    CREATE TABLE IF NOT EXISTS task_candidates(
      id INTEGER PRIMARY KEY AUTOINCREMENT, fingerprint TEXT UNIQUE NOT NULL,
      source_key TEXT NOT NULL, title TEXT NOT NULL, detail TEXT NOT NULL,
      sources TEXT NOT NULL, snapshot TEXT NOT NULL, new_deadline INTEGER,
      old_deadline INTEGER, target_task INTEGER, task_version INTEGER,
      needs_review INTEGER NOT NULL DEFAULT 0, status TEXT NOT NULL DEFAULT 'pending',
      version INTEGER NOT NULL DEFAULT 0, result_task INTEGER, created INTEGER NOT NULL);
    CREATE TABLE IF NOT EXISTS task_candidate_events(
      event_id TEXT PRIMARY KEY, candidate_id INTEGER NOT NULL, actor TEXT NOT NULL,
      operation TEXT NOT NULL, created INTEGER NOT NULL);
    ''')


def _hash(value: Any) -> str:
    return hashlib.sha256(json.dumps(value, ensure_ascii=False, sort_keys=True).encode()).hexdigest()


def _title(value: str) -> str:
    return re.sub(r'\s+', '', value)


def _sources(value: Any) -> list[str]:
    if isinstance(value, str):
        try:
            value = json.loads(value)
        except (ValueError, TypeError):
            value = [value]
    if not isinstance(value, list):
        value = [str(value)]
    return sorted({part.strip() for item in value for part in str(item).split('、') if part.strip()})


def _read(db: sqlite3.Connection, key: str, default: Any = None) -> Any:
    row = db.execute('SELECT value FROM candidate_settings WHERE key=?', (key,)).fetchone()
    return json.loads(row[0]) if row else default


def _write(db: sqlite3.Connection, key: str, value: Any) -> None:
    db.execute('INSERT INTO candidate_settings VALUES (?,?) ON CONFLICT(key) DO UPDATE SET value=excluded.value',
               (key, json.dumps(value, ensure_ascii=False)))


def _items(report: dict, zone: Any) -> list[dict]:
    import chat_agent as agent
    base = datetime.fromisoformat(report['window_end'])
    if base.tzinfo is None:
        base = base.replace(tzinfo=zone)
    result = []
    notices = [(n, '群聊·', 'detail') for n in (report.get('digest') or {}).get('notices') or []]
    notices += [(n, '邮件·', 'summary') for n in report.get('email_items') or []]
    for item, prefix, detail_key in notices:
        if is_verification_notice(item):
            continue
        title = str(item.get('title') or '未命名通知')
        sources = _sources([prefix + str(s) for s in _sources(item.get('sources') or [])]) or [prefix.rstrip('·')]
        raw = str(item.get('deadline') or '')
        item_base = base
        if prefix == '邮件·' and item.get('received'):
            try:
                item_base = datetime.fromisoformat(item['received'])
                if item_base.tzinfo is None:
                    item_base = item_base.replace(tzinfo=zone)
            except (ValueError, TypeError):
                pass
        relative = bool(re.search(r'今天|明天|后天|周[一二三四五六日天]|星期[一二三四五六日天]', raw))
        # 历史补采的相对日期不按本期日期推测。
        uncertain = bool(prefix == '群聊·' and report.get('recovered_groups') and
                         re.search(r'今天|明天|后天|周[一二三四五六日天]|星期[一二三四五六日天]', raw))
        deadline = None if uncertain else agent.parse_deadline_text(raw, item_base, zone)
        detail = '\n'.join(str(item.get(k) or '') for k in (detail_key, 'action')).strip()
        snapshot = {'slot': report['slot'], 'notice': item, 'source_previous_deadline': None}
        evidence = {'slot': report['slot'], 'notice': {k: item.get(k) for k in
                    ('title', detail_key, 'action', 'deadline', 'sources', 'received')}}
        result.append(dict(title=title, sources=sources, detail=detail,
                           deadline=int(deadline.timestamp()) if deadline else None,
                           needs_review=uncertain or bool(raw and not deadline) or (relative and prefix == '群聊·'),
                           relative=relative, observation=_hash([item.get(k) for k in ('title', detail_key, 'action', 'deadline', 'received')]),
                           evidence=evidence, snapshot=snapshot))
    return result


def _collect(db: sqlite3.Connection, report: dict, zone: Any, legacy: bool) -> None:
    for item in _items(report, zone):
        source_key = _hash([_title(item['title']), item['sources']])
        key = 'candidate:source:' + source_key
        previous = _read(db, key)
        slot = report['slot']
        if previous and slot < previous['slot']:
            continue
        # 同一相对日期通知重现时，不能因报告日期前进而漂移已见来源期限。
        if previous and item['relative'] and previous.get('observation') == item['observation']:
            item['deadline'] = previous['deadline']
        same_deadline = previous is not None and previous['deadline'] == item['deadline']
        changed_content = previous is not None and previous.get('observation') not in (None, item['observation'])
        if same_deadline and not changed_content:
            _write(db, key, dict(previous, slot=slot, observation=item['observation'], evidence=item['evidence']))
            continue
        seq = previous['seq'] + 1 if previous else 0
        _write(db, key, dict(deadline=item['deadline'], slot=slot, seq=seq, observation=item['observation'], evidence=item['evidence']))
        if legacy:
            continue
        matches = [row for row in db.execute('SELECT id,title,sources,deadline,version,origin,status FROM tasks')
                   if _title(row[1]) == _title(item['title']) and
                   set(item['sources']).issubset(_sources(row[2])) and item['sources'] not in (['群聊'], ['邮件'])]
        target = matches[0] if len(matches) == 1 else None
        # 过滤仅发生在基线更新之后；已有未决候选不能因资讯变化被作废。
        source_due_changed = (previous is None or not same_deadline) and target is not None and target[3] != item['deadline']
        deadline_review = bool(source_due_changed and item['deadline'] is not None and target[6] in ('pending', 'doing'))
        if not eligible_new_candidate(item['evidence']['notice']) and not deadline_review:
            continue
        if target and target[6] in ('done', 'cancelled'):
            continue
        ambiguous = any(_title(row[0]) == _title(item['title']) for row in db.execute('SELECT title FROM tasks')) and target is None
        # 已有 origin 的原通知只补充说明，不把用户手动延期误判为来源变更。
        if target and previous is None:
            origin = db.execute('SELECT deadline_ts FROM deadlines WHERE id=?', (target[5],)).fetchone()
            if origin and origin[0] == item['deadline']:
                continue
            if target[3] == item['deadline']:
                continue
        snapshot = item['snapshot']
        snapshot['review_reason'] = ('来源摘要内容变化，需核对是否为新的独立事项' if same_deadline and changed_content
                                     else '同名任务来源无法唯一关联，作为独立候选待核查' if ambiguous
                                     else '日期需核对原始通知' if item['needs_review'] else '')
        snapshot['previous_evidence'] = previous.get('evidence') if previous else None
        snapshot['source_previous_deadline'] = previous['deadline'] if previous else None
        # 无期限或同期限的内容变化不能自动合并到已有任务。
        if same_deadline and changed_content:
            target = None
            item['needs_review'] = True
        db.execute('''INSERT OR IGNORE INTO task_candidates
          (fingerprint,source_key,title,detail,sources,snapshot,new_deadline,old_deadline,
           target_task,task_version,needs_review,created) VALUES (?,?,?,?,?,?,?,?,?,?,?,?)''',
          (_hash([source_key, seq, item['deadline']]), source_key, item['title'], item['detail'],
           json.dumps(item['sources'], ensure_ascii=False), json.dumps(snapshot, ensure_ascii=False),
           item['deadline'], target[3] if target else None, target[0] if target else None,
           target[4] if target else None, int(item['needs_review'] or ambiguous or not item['sources'] or (target is not None and item['deadline'] is None)),
           int(datetime.fromisoformat(report['window_end']).timestamp())))
        # 新来源版本取代旧的未决建议，已替代的建议不能再转正。
        db.execute("UPDATE task_candidates SET status='superseded',version=version+1 "
                   "WHERE source_key=? AND fingerprint!=? AND status IN ('pending','deferred')",
                   (source_key, _hash([source_key, seq, item['deadline']])))


def update_from_reports(db: sqlite3.Connection, zone: Any) -> None:
    """首次将现存来源登记为基线；之后只处理新增或修复过的报告快照。"""
    legacy = not _read(db, 'candidate:initialized', False)
    rows = db.execute('SELECT slot,payload FROM reports ORDER BY slot').fetchall()
    for slot, payload in rows:
        key = 'candidate:report:' + slot
        fingerprint = hashlib.sha256(payload.encode()).hexdigest()
        if _read(db, key) == fingerprint:
            continue
        try:
            report = json.loads(payload)
            if report.get('window_end') and not report.get('items_managed'):
                _collect(db, report, zone, legacy)
        except (ValueError, TypeError, KeyError):
            # 非法旧报告不能阻塞其他已确认消息或现有任务；留待原报告检查处理。
            continue
        _write(db, key, fingerprint)
    if legacy:
        # 旧 deadline 表未导入的事项也只记基线，不能自动成为任务或候选。
        historical = {}
        for title, deadline, sources, detail, action, slot in db.execute('SELECT title,deadline_ts,sources,detail,action,first_slot FROM deadlines ORDER BY first_seen_ts,deadline_ts'):
            key = 'candidate:source:' + _hash([_title(title), _sources(sources)])
            historical[key] = dict(deadline=deadline, slot='', seq=0,
                                   evidence={'slot': slot, 'notice': {'title': title, 'detail': detail,
                                             'action': action, 'deadline': deadline, 'sources': _sources(sources)}})
        for key, value in historical.items():
            if _read(db, key) is None:
                _write(db, key, value)
        _write(db, 'candidate:initialized', True)


def get_candidate(db: sqlite3.Connection, candidate_id: int) -> dict:
    cursor = db.execute('SELECT * FROM task_candidates WHERE id=?', (candidate_id,))
    row = cursor.fetchone()
    if row is None:
        raise ValueError('待确认事项不存在')
    return dict(zip([column[0] for column in cursor.description], row))


def change_candidate(db: sqlite3.Connection, candidate_id: int, op: str, version: int,
                     actor: str, event_id: str, now: int) -> None:
    if op not in ('accept', 'ignore', 'later') or not event_id:
        raise ValueError('无效候选操作')
    with db:
        db.execute('BEGIN IMMEDIATE')
        prior = db.execute('SELECT candidate_id,actor,operation FROM task_candidate_events WHERE event_id=?',
                           (event_id,)).fetchone()
        if prior:
            if prior != (candidate_id, actor, op):
                raise ValueError('事件已用于其他操作')
            return
        row = get_candidate(db, candidate_id)
        if row['version'] != version or row['status'] not in ('pending', 'deferred'):
            raise ValueError('事项已变化，请重新打开待确认列表')
        tid = row['target_task']
        if op == 'accept':
            if tid is not None:
                task = db.execute('SELECT version,deadline,status FROM tasks WHERE id=?', (tid,)).fetchone()
                if not task or task[:2] != (row['task_version'], row['old_deadline']):
                    raise ValueError('任务已变化，请重新打开待确认列表并核对当前任务')
                if task[2] in ('done', 'cancelled'):
                    raise ValueError('任务已完成或取消，无法通过建议修改')
                db.execute('UPDATE tasks SET deadline=?,version=version+1 WHERE id=?', (row['new_deadline'], tid))
            else:
                cursor = db.execute('INSERT INTO tasks(origin,title,detail,deadline,sources) VALUES (?,?,?,?,?)',
                                    ('candidate:' + str(candidate_id), row['title'], row['detail'],
                                     row['new_deadline'], row['sources']))
                tid = cursor.lastrowid
            db.execute('INSERT INTO task_events VALUES (?,?,?,?,?)',
                       ('candidate:' + event_id, tid, actor, 'confirm_candidate', now))
        status = {'accept': 'accepted', 'ignore': 'ignored', 'later': 'deferred'}[op]
        db.execute('UPDATE task_candidates SET status=?,version=version+1,result_task=? WHERE id=?',
                   (status, tid if op == 'accept' else None, candidate_id))
        db.execute('INSERT INTO task_candidate_events VALUES (?,?,?,?,?)', (event_id, candidate_id, actor, op, now))


def list_candidates(db: sqlite3.Connection, page: int = 1) -> dict:
    """查询待确认或稍后处理的候选。"""
    count = db.execute("SELECT count(*) FROM task_candidates WHERE status IN ('pending','deferred')").fetchone()[0]
    pages = max(1, (count + 4) // 5)
    page = max(1, min(page, pages))
    rows = db.execute("SELECT id,title,status FROM task_candidates WHERE status IN ('pending','deferred') "
                      "ORDER BY id DESC LIMIT 5 OFFSET ?", ((page - 1) * 5,))
    keys = ('id', 'title', 'status')
    return {'count': count, 'pages': pages, 'page': page, 'candidates': [dict(zip(keys, row)) for row in rows]}
