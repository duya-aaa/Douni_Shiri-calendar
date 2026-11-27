"""独立采集与客户端恢复；状态存入已有 settings 表，不调用模型或推送。"""
import csv
from datetime import datetime, timedelta
import io
import json
import os
from pathlib import Path
import subprocess
from urllib.error import HTTPError, URLError
from recovery_windows import minimize_after_recovery
import qq_protocol


WECHAT_TRAY_HEALTHY = '后台联网 · 本地读取正常'


class QQOfflineError(RuntimeError):
    pass


class WeChatReadError(RuntimeError):
    """微信 CLI 的受控读库诊断。"""


def failure_reason(exc):
    """输出受控原因，避免原始异常中的地址、密钥进入报告。"""
    if isinstance(exc, QQOfflineError):
        return 'QQ账号离线，等待客户端恢复登录'
    if isinstance(exc, HTTPError):
        return f'接口HTTP错误（{exc.code}）'
    if isinstance(exc, (URLError, ConnectionError, TimeoutError)):
        return '接口连接失败或超时'
    if hasattr(exc, 'retcode'):
        return f'OneBot接口错误（{exc.retcode}）'
    return f'不可用（{type(exc).__name__}），等待客户端/登录恢复'


def read(db, key, default=None):
    row = db.execute('SELECT value FROM settings WHERE key=?', (key,)).fetchone()
    return json.loads(row[0]) if row else default


def write(db, key, value):
    db.execute('INSERT OR REPLACE INTO settings VALUES (?,?)', (key, json.dumps(value, ensure_ascii=False)))


def running(name):
    result = subprocess.run(['tasklist', '/FI', f'IMAGENAME eq {name}', '/FO', 'CSV', '/NH'],
                            capture_output=True, timeout=15, creationflags=subprocess.CREATE_NO_WINDOW)
    if result.returncode:
        raise RuntimeError('无法检查客户端进程')
    return any(row and row[0].lower() == name.lower()
               for row in csv.reader(io.StringIO(result.stdout.decode(errors='replace'))))


def launch(path):
    target = Path(path)
    if not target.is_file():
        raise FileNotFoundError('客户端启动路径不存在')
    command = ['cmd.exe', '/d', '/c', str(target)] if target.suffix.lower() == '.bat' else [str(target)]
    startup = subprocess.STARTUPINFO()
    startup.dwFlags |= subprocess.STARTF_USESHOWWINDOW
    startup.wShowWindow = subprocess.SW_HIDE
    subprocess.Popen(command, cwd=str(target.parent), startupinfo=startup,
                     creationflags=subprocess.CREATE_NO_WINDOW,
                     stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)


def recovery_due(config: dict, state: dict, channel: str, now: datetime) -> bool:
    """固定时段每个账号最多尝试一次；旧配置仍兼容间隔模式。"""
    recovery = config.get('collection', {}).get('clients', {}).get(channel, {})
    last = state.get('recovery_last_at') or state.get('launch_at')
    times = config.get('collection', {}).get('relogin_times')
    if times is not None:
        # 使用项目时区；只给调度延迟留15分钟，不在任意开机时间补登录。
        local = now.astimezone(config.get('_zone', now.tzinfo))
        for value in times:
            if value == 'before_report':
                value = sorted(config['schedule']['slots'])[-1]
            hour, minute = map(int, value.split(':'))
            start = local.replace(hour=hour, minute=minute, second=0, microsecond=0)
            if start <= local < start + timedelta(minutes=15):
                return not last or datetime.fromisoformat(last) < start
        return False
    if not last:
        return True
    interval = max(30, int(recovery.get('relogin_interval_seconds', 600)))
    return (now - datetime.fromisoformat(last)).total_seconds() >= interval


def begin_recovery(db, channel, state, now):
    # 在副作用前保存，脚本中断后也遵守冷却间隔。
    state['recovery_last_at'] = now.isoformat()
    state['recovery_attempts'] = state.get('recovery_attempts', 0) + 1
    write(db, f'collector:health:{channel}', state)
    db.commit()


def prepare(config, db, channel, now):
    """检查进程；缺失时启动，启动失败也按冷却时间再次尝试。"""
    key = f'collector:health:{channel}'
    state = read(db, key, {})
    recovery = config.get('collection', {}).get('clients', {}).get(channel, {})
    present = running(recovery.get('process', 'QQ.exe' if channel == 'qq' else 'Weixin.exe'))
    state['process_running'] = present
    if not present:
        state.setdefault('fault_since', now.isoformat())
        state['login_status'] = 'offline'
        state['login_detail'] = '客户端未运行，无法登录或接收新消息'
        state['status'] = state['login_detail']
        retry = recovery.get('auto_relogin', False) and recovery_due(config, state, channel, now)
        scheduled = config.get('collection', {}).get('relogin_times') is not None
        start_allowed = recovery_due(config, state, channel, now) if scheduled else (not state.get('launch_attempted') or retry)
        # SnowLuma 服务是否缺失由 get_status 的 connection refused 判定。
        # QQ进程缺失本身不足以授权重复启动服务。
        if recovery.get('auto_start', False) and start_allowed and not (
                channel == 'qq' and qq_protocol.provider(config) == 'snowluma'):
            state['launch_attempted'] = True
            state['launch_at'] = now.isoformat()
            begin_recovery(db, channel, state, now)
            try:
                with minimize_after_recovery(recovery.get('process', 'QQ.exe' if channel == 'qq' else 'Weixin.exe'), state):
                    launch(recovery['path'])
                state['recovery_status'] = 'started'
                state['status'] = '已启动客户端，等待登录检查；尚未确认登录成功'
                state.pop('startup_error', None)
            except Exception as exc:
                state['startup_error'] = type(exc).__name__
                state['recovery_status'] = 'start_failed'
                state['status'] = f'客户端启动失败（{type(exc).__name__}），冷却后重试'
        write(db, key, state)
        db.commit()
    return present, state


def wechat_login(config, attempt=False):
    """通过单独的短时 UIA 探针检查，旧库、进程和文件时间均不能证明登录。"""
    if os.name != 'nt':
        return {'status': 'unknown', 'detail': '当前系统不支持微信登录检测',
                'reason_code': 'login_probe_failed',
                'recovery_status': 'probe_unavailable', 'requires_user_action': False}
    command = ['powershell.exe', '-NoProfile', '-NonInteractive', '-ExecutionPolicy', 'Bypass',
               '-File', str(Path(__file__).resolve().parent.parent / 'wechat_login.ps1')]
    if attempt:
        command.append('-AttemptLogin')
    try:
        result = subprocess.run(command, capture_output=True, text=True, encoding='utf-8',
                                errors='replace', timeout=15, creationflags=subprocess.CREATE_NO_WINDOW)
        if result.returncode:
            raise RuntimeError('登录探针未完成')
        answer = json.loads(result.stdout.lstrip('\ufeff').strip())
        if not isinstance(answer, dict) or answer.get('status') not in ('online', 'offline', 'unknown'):
            raise ValueError('无效登录检测结果')
        return answer
    except (OSError, subprocess.SubprocessError, ValueError, RuntimeError):
        return {'status': 'unknown', 'detail': '微信登录检测接口失败或超时，检测能力暂不可用，无法确认登录状态',
                'reason_code': 'login_probe_failed',
                'recovery_status': 'probe_unavailable', 'requires_user_action': False}


def _store_wechat_tray_signal(state: dict, answer: dict) -> None:
    state['tray_network_status'] = None
    if answer.get('reason_code') == 'process_missing':
        state['process_running'] = False
    if answer.get('reason_code') == 'window_unavailable' and answer.get('process_running') is True:
        network = answer.get('tray_network_status')
        if network in ('established', 'disconnected', 'unknown'):
            state['tray_network_status'] = network


def check_login(api, config, db, channel, state, present, now):
    """每次运行都检查登录；消息分页节流不会跳过这里。"""
    if channel == 'wechat':
        state.update(tray_confirmed=False, tray_network_status=None)
    if channel == 'qq':
        try:
            local = dict(config, qq=dict(config['qq'], timeout_seconds=10))
            online = (api.onebot_call(local, 'get_status', {}).get('data') or {}).get('online')
            status = 'online' if online is True else 'offline' if online is False else 'unknown'
            reason = 'onebot_status'
            detail = 'QQ账号在线' if online is True else 'QQ账号未登录或已离线' if online is False else 'QQ接口未确认登录状态'
        except Exception as exc:
            status, detail = ('unknown' if present else 'offline'), failure_reason(exc)
            reason = 'client_api_unavailable'
    elif present:
        answer = wechat_login(config)
        _store_wechat_tray_signal(state, answer)
        status, detail = answer['status'], answer.get('detail', '微信登录状态无法确认')
        reason = answer.get('reason_code', 'login_probe_failed')
    else:
        status, detail = 'offline', '微信客户端未运行，无法登录或接收新消息'
        reason = 'client_not_running'
    state.update(login_status=status, login_detail=detail, login_reason_code=reason, login_checked_at=now.isoformat())
    if status == 'online':
        if state.get('fault_since'):
            state['gap'] = f"{state['fault_since']} 至 {now.isoformat()} 曾不可用，离线消息可能不完整"
        for name in ('fault_since', 'login_unknown_since', 'launch_attempted', 'startup_error'):
            state.pop(name, None)
        if state.get('recovery_status') not in (None, 'not_attempted'):
            state['recovery_status'] = 'recovered'
            state['recovery_detail'] = '已重新确认账号在线'
        state['requires_user_action'] = False
        return
    since = 'fault_since' if status == 'offline' else 'login_unknown_since'
    state.setdefault(since, now.isoformat())
    if channel == 'wechat' and status == 'unknown':
        # 不可识别的 Qt 控件和锁屏只能说明探针不可用，不能据此重复发起登录恢复。
        state.update(recovery_status='probe_unavailable', recovery_detail=detail,
                     requires_user_action=False)
        return
    if state.get('recovery_status') == 'recovered':
        state.update(recovery_status='not_attempted', requires_user_action=False)
        state.pop('recovery_detail', None)
    recovery = config.get('collection', {}).get('clients', {}).get(channel, {})
    snow_recovery = channel == 'qq' and qq_protocol.provider(config) == 'snowluma'
    attempt_allowed = (recovery.get('auto_relogin', False) or
                       (snow_recovery and recovery.get('auto_start', False)))
    if (present or snow_recovery) and attempt_allowed and recovery_due(config, state, channel, now):
        begin_recovery(db, channel, state, now)
        try:
            with minimize_after_recovery(recovery.get('process', 'QQ.exe' if channel == 'qq' else 'Weixin.exe'), state):
                if channel == 'qq':
                    import qq_login
                    answer = qq_login.recover(config)
                else:
                    answer = wechat_login(config, attempt=True)
                    _store_wechat_tray_signal(state, answer)
            state['recovery_status'] = answer.get('recovery_status', 'waiting_login')
            state['recovery_detail'] = answer.get('detail', '')
            state['requires_user_action'] = bool(answer.get('requires_user_action'))
            # 只接受探针明确确认，不把启动/提交登录请求当作登录成功。
            if answer.get('status') == 'online' or answer.get('recovery_status') == 'recovered':
                state['login_status'] = 'online'
                state['login_detail'] = '已确认账号登录'
                state['recovery_status'] = 'recovered'
                state['recovery_detail'] = '已重新确认账号在线'
                state['requires_user_action'] = False
                if state.get('fault_since'):
                    state['gap'] = f"{state['fault_since']} 至 {now.isoformat()} 曾不可用，离线消息可能不完整"
                for name in ('fault_since', 'login_unknown_since', 'launch_attempted', 'startup_error'):
                    state.pop(name, None)
            elif channel == 'wechat' and answer.get('status') == 'unknown' and answer.get('recovery_status') == 'probe_unavailable':
                # 明确登录页上尝试后，若后续控件不可读，当前状态应变为未确认。
                state.update(login_status='unknown', login_detail=answer.get('detail', '微信登录检测不可用'),
                             login_reason_code=answer.get('reason_code', 'login_controls_unavailable'),
                             requires_user_action=False)
                state.setdefault('login_unknown_since', now.isoformat())
        except Exception as exc:
            state['recovery_status'] = 'recovery_failed'
            state['recovery_detail'] = f'恢复登录失败（{type(exc).__name__}）'
            state['requires_user_action'] = True
    elif state.get('recovery_status') not in ('started', 'waiting_login', 'start_failed', 'manual_login_required', 'recovery_failed'):
        state['recovery_status'] = 'not_attempted'
        state.pop('recovery_detail', None)


def save_messages(api, db, channel, group_id, records):
    """写入原时间戳；已出报时间内的新补采消息进入下一期补充队列。"""
    cutoff = read(db, 'collector:reported_until', 0)
    late = read(db, 'collector:late', [])
    added = 0
    for record in records:
        if not record['msg_id'] or not record['ts']:
            continue
        inserted = db.execute('INSERT OR IGNORE INTO messages VALUES (?,?,?,?,?,?)',
                              (channel, group_id, record['msg_id'], record['ts'],
                               record['sender'], record['text'])).rowcount
        added += inserted
        if inserted and record['ts'] < cutoff:
            late.append([channel, group_id, record['msg_id']])
    write(db, 'collector:late', late)
    return added


def collect_group(api, config, db, channel, group, now):
    cfg = config['collection']
    group_id = str(group['id']) if channel == 'qq' else group.get('talker') or group['name']
    key = f'collector:group:{channel}:{group_id}'
    state = read(db, key, {})
    floor = now - timedelta(days=config.get('retention_days', 30))
    prior = datetime.fromisoformat(state['until']) if state.get('until') else now - timedelta(hours=24)
    start = max(floor, prior - timedelta(minutes=cfg.get('overlap_minutes', 10)))
    deep_scan = False
    if channel == 'wechat':
        if '_wechat_read_probe' not in config:
            config = dict(config, _wechat_read_probe={})
        # 微信可离线读旧库，不能把“查询成功”当作同步水位。
        # 常规重扫24小时；每天审计整个保留期，捞取延迟同步进来的旧消息。
        deep_scan = not state.get('deep_at') or now - datetime.fromisoformat(state['deep_at']) >= timedelta(days=1)
        start = floor if deep_scan else max(floor, min(start, now - timedelta(hours=24)))
    pending = state.get('pending') or {'start': start.isoformat(), 'end': now.replace(second=0, microsecond=0).isoformat(), 'cursor': 0, 'deep': deep_scan}
    boundary = None
    if channel == 'qq':
        selected = qq_protocol.provider(config)
        boundary = qq_protocol.storage_boundary(db, group_id, selected)
        # 未带provider的旧游标只属于NapCat，不能交给SnowLuma。
        if pending.get('provider', 'napcat') != selected:
            pending['cursor'] = 0
            pending.pop('seen_cursors', None)
        pending['provider'] = selected
        state['provider'] = selected
        if boundary.get('migration_note'):
            state['migration_note'] = boundary['migration_note']
            state['migration_min_ts'] = boundary['min_ts']
    start, end = datetime.fromisoformat(pending['start']), datetime.fromisoformat(pending['end'])
    # 暂停超过保留期后放弃不可恢复的旧分页位置，但明确记录缺口。
    if end < floor:
        state.pop('pending', None)
        state['until'] = floor.isoformat()
        state['error'] = '离线超过保留期，较早消息无法补采'
        write(db, key, state)
        return 0, state['error']
    added, complete = 0, False
    page_size = int(cfg.get('page_size', 100))
    try:
        for _ in range(int(cfg.get('max_pages_per_tick', 10))):
            next_seen = None
            if channel == 'qq':
                payload = qq_protocol.history_payload(config, group_id, page_size, pending['cursor'])
                answer = api.onebot_call(config, 'get_group_msg_history', payload)
                entries = (answer.get('data') or {}).get('messages') or []
                if selected == 'snowluma' and not entries and not pending['cursor']:
                    # 新运行包没有群锚点时会回退到空缓存，不能把空首屏当作已追平。
                    state['checked_at'] = now.isoformat()
                    state['pending'] = pending
                    state['error'] = ('历史分页尚未完成，SnowLuma暂未返回该群可读历史；'
                                      '可能尚无消息锚点，等待新消息或历史同步，不能判定无消息')
                    write(db, key, state)
                    db.commit()
                    return added, state['error']
                records = [api.normalize_qq(entry) for entry in entries]
                raw_count = len(entries)
                valid = [r for r in records if r['ts'] and r['msg_id']]
                if selected == 'snowluma':
                    # 上游按sequence升序返回；首条才是最旧消息，同秒不能按时间重排。
                    if raw_count and len(valid) != raw_count:
                        raise RuntimeError('历史消息缺少有效ID或时间')
                    next_cursor = int(valid[0]['msg_id']) if valid else 0
                    anchor_only = (len(valid) == 1 and pending['cursor'] and
                                   next_cursor == int(pending['cursor']))
                    # 边界秒仍须继续翻页，直到严格早于start，避免漏掉同秒消息。
                    # 上游内部回溯有请求预算，短页不等于历史耗尽。
                    complete = (not entries or bool(anchor_only) or
                                bool(valid and min(r['ts'] for r in valid) < start.timestamp()))
                    seen = pending.get('seen_cursors', [])
                    if valid and not anchor_only and (next_cursor == int(pending['cursor'] or 0) or next_cursor in seen):
                        raise RuntimeError('分页无进展')
                    if not complete:
                        next_seen = seen + [next_cursor]
                else:
                    next_cursor = min(valid, key=lambda r: r['ts'])['msg_id'] if valid else 0
                    complete = raw_count < page_size or bool(valid and min(r['ts'] for r in valid) <= start.timestamp())
                    if not complete and next_cursor == pending['cursor']:
                        raise RuntimeError('分页无进展')
                records = [r for r in records if start.timestamp() <= r['ts'] < end.timestamp()]
                records = qq_protocol.storage_records(records, boundary)
            else:
                local = dict(config, wechat=dict(config['wechat'], groups=[group],
                                                 history_limit=page_size, history_offset=pending['cursor']))
                records = api.wechat_fetch(local, start, end)
                raw_count = local.get('_fetch_count', len(records))
                next_cursor = pending['cursor'] + raw_count
                complete = raw_count < page_size
            added += save_messages(api, db, channel, group_id, records)
            if next_seen is not None:
                pending['seen_cursors'] = next_seen
            pending['cursor'] = next_cursor
            if complete:
                break
        state['checked_at'] = now.isoformat()
        if complete:
            state['until'] = end.isoformat()
            if pending.get('deep'):
                state['deep_at'] = now.isoformat()
            state.pop('pending', None)
            if end < now.replace(second=0, microsecond=0):
                # 完成旧分页不等于追上当前时段；下次从旧水位继续补到现在。
                state['error'] = '历史分页尚未完成，将继续补采至当前时段；本时段可能缺失'
            else:
                state.pop('error', None)
                state['last_success'] = now.isoformat()
        else:
            state['pending'] = pending
            state['error'] = '历史分页尚未完成，将继续补采；本时段可能缺失'
    except Exception as exc:
        state['pending'] = pending
        cause = str(exc) if isinstance(exc, WeChatReadError) else type(exc).__name__
        state['error'] = f'查询失败（{cause}），进度保留待重试'
    write(db, key, state)
    db.commit()
    return added, state.get('error')


def collect(api, config, db, now):
    """每次核验登录；后台历史抓取按2/5分钟节流，出报前立即抓取。"""
    if read(db, 'collector:reported_until') is None:
        cutoff = 0
        for payload, in db.execute('SELECT payload FROM reports'):
            report = json.loads(payload)
            if report.get('window_end'):
                cutoff = max(cutoff, datetime.fromisoformat(report['window_end']).timestamp())
        write(db, 'collector:reported_until', cutoff)
        db.commit()
    results = {}
    for channel in ('qq', 'wechat'):
        if not config.get(channel, {}).get('enabled'):
            continue
        key = f'collector:health:{channel}'
        state = read(db, key, {})
        previous_login = state.get('login_status')
        added, query_errors = 0, []
        try:
            present, state = prepare(config, db, channel, now)
            check_login(api, config, db, channel, state, present, now)
            interval = config['collection'].get(f'{channel}_interval_seconds', 120 if channel == 'qq' else 300)
            last = state.get('checked_at')
            # 离线转在线立即补采，不能把刚才跳过历史查询的检查时间当作成功水位。
            recovered = state.get('login_status') == 'online' and previous_login != 'online'
            due = (config.get('_force_collection', False) or not last
                   or (now - datetime.fromisoformat(last)).total_seconds() >= interval
                   or recovered or (state.get('login_status') == 'online' and not state.get('last_success')))
            if due:
                # 微信离线仍可补本地历史，但结果必须带登录检测失败。
                if channel == 'wechat' or state.get('login_status') == 'online':
                    channel_config = config
                    if channel == 'wechat':
                        state.update(read_status='unknown', read_checked_at=now.isoformat())
                        channel_config = dict(config, _wechat_read_probe={})
                    for group in config[channel]['groups']:
                        count, error = collect_group(api, channel_config, db, channel, group, now)
                        added += count
                        if error:
                            query_errors.append(f"{group.get('name', group.get('id'))}：{error}")
                        group_state = read(db, f"collector:group:{channel}:{group.get('id')}", {})
                        if channel == 'qq' and group_state.get('migration_note'):
                            state['migration_note'] = group_state['migration_note']
                            state['migration_min_ts'] = max(state.get('migration_min_ts', 0),
                                                            group_state['migration_min_ts'])
                    if not query_errors and (channel != 'wechat' or config[channel]['groups']):
                        # 本地记录读取成功与账号在线是两项独立证据。
                        state['last_read_success'] = now.isoformat()
                    if channel == 'wechat' and config[channel]['groups']:
                        state['read_status'] = ('success' if not query_errors else 'partial'
                                                if all('历史分页尚未完成' in e for e in query_errors)
                                                else 'failed')
                state['checked_at'] = now.isoformat()
                state['query_errors'] = query_errors
                state['added'] = added
                if channel == 'wechat' and state.get('login_status') == 'unknown' and _wechat_tray_read_confirmed(state, now):
                    state.update(tray_confirmed=True, login_status='online', login_detail=WECHAT_TRAY_HEALTHY,
                                 recovery_status='not_attempted', requires_user_action=False)
                    if state.get('fault_since'):
                        state['gap'] = f"{state['fault_since']} 至 {now.isoformat()} 曾不可用，离线消息可能不完整"
                    for name in ('fault_since', 'login_unknown_since', 'launch_attempted', 'startup_error', 'recovery_detail'):
                        state.pop(name, None)
                if not query_errors and state.get('login_status') == 'online':
                    state['last_success'] = now.isoformat()
            else:
                query_errors = state.get('query_errors', [])
                state['added'] = 0
            login = state.get('login_status', 'unknown')
            errors = list(query_errors)
            if login != 'online':
                errors.insert(0, state.get('login_detail', '账号登录状态未确认'))
                if channel == 'wechat' and state.get('tray_network_status') == 'disconnected':
                    errors[0] = '微信未检测到非回环 TCP 活跃连接'
                prefix = '登录检测不可用：' if channel == 'wechat' and login == 'unknown' else '采集失败：'
                state['status'] = prefix + errors[0]
                if channel == 'wechat':
                    if state.get('last_read_success'):
                        state['status'] += '；本地数据曾读取成功，但不证明账号当前在线'
                    state['status'] += '；本地旧记录可读不代表在线，0条不代表没有新消息'
            elif query_errors:
                state['status'] = '历史采集未完成：' + '；'.join(query_errors)
            elif state.get('tray_confirmed') is True:
                state['status'] = WECHAT_TRAY_HEALTHY + '；仅保证本机可访问记录'
            else:
                state['status'] = '账号登录已确认，历史查询成功；仅保证本机可访问记录'
            state['errors'] = errors
        except Exception as exc:
            state.update(status='采集失败：' + failure_reason(exc), errors=[failure_reason(exc)],
                         login_status='unknown', login_detail=failure_reason(exc), added=0,
                         login_checked_at=now.isoformat())
            state.setdefault('login_unknown_since', now.isoformat())
            if channel == 'wechat':
                # 本轮未完成查询时，旧成功时间不能替代本轮的读取结果。
                state.update(read_status='unknown', read_checked_at=now.isoformat(), tray_confirmed=False,
                             tray_network_status=None, login_reason_code='login_probe_failed')
        write(db, key, state)
        db.commit()
        results[channel] = state
    return results


def wechat_read_state(health: dict, now: datetime) -> dict:
    """独立判断读取证据的新鲜度；沿用登录检查已有的15分钟有效期。"""
    checked = health.get('read_checked_at') or health.get('checked_at')
    read_status = health.get('read_status', 'unknown')
    try:
        checked_time = datetime.fromisoformat(checked) if checked else None
        fresh = checked_time is not None and 0 <= (now - checked_time).total_seconds() <= 900
        if checked_time is not None and (now - checked_time).total_seconds() > 900:
            read_status = 'stale'
        elif not fresh:
            read_status = 'unknown'
        elif health.get('query_errors') and ('read_status' not in health or read_status != 'unknown'):
            read_status = ('partial' if all('历史分页尚未完成' in e for e in health['query_errors'])
                           else 'failed')
        elif 'read_status' not in health and health.get('last_read_success'):
            # 兼容旧状态，但必须确认最近这次查询本身成功，不能只看曾经成功。
            read_status = ('success' if datetime.fromisoformat(health['last_read_success']) == checked_time
                           else 'unknown')
    except (TypeError, ValueError):
        read_status = 'unknown'
    if read_status not in ('success', 'partial', 'failed', 'stale', 'unknown'):
        read_status = 'unknown'
    return {'read_status': read_status, 'read_checked_at': checked,
            'coverage_status': 'partial' if read_status == 'partial' else 'unconfirmed'}


def _wechat_tray_read_confirmed(health: dict, now: datetime) -> bool:
    # 登录探针与新鲜的全群读取必须来自同一轮，不能把前一轮的成功补到本轮。
    read_checked_at = health.get('read_checked_at')
    return bool(health.get('process_running') is True and health.get('login_reason_code') == 'window_unavailable'
                and health.get('tray_network_status') == 'established' and read_checked_at
                and read_checked_at == health.get('login_checked_at') == health.get('last_read_success')
                and health.get('read_status') == 'success' and not health.get('query_errors')
                and wechat_read_state(health, now)['read_status'] == 'success')


def wechat_source_error(health: dict, now: datetime) -> str:
    """来源摘要使用稳定的错误分类，保留实际采集证据的边界。"""
    if not health:
        return 'wechat_probe_unavailable'
    if health.get('login_status') == 'offline' or health.get('process_running') is False:
        return 'wechat_offline'
    if health.get('login_reason_code') == 'window_unavailable' and health.get('tray_network_status') == 'disconnected':
        return 'wechat_disconnected'
    read = wechat_read_state(health, now)['read_status']
    if read == 'partial' or health.get('coverage_status') == 'partial':
        return 'history_incomplete'
    if read != 'success' or health.get('query_errors'):
        if read == 'failed' and any('timeout' in str(error).lower() or '超时' in str(error)
                                    for error in health.get('query_errors') or []):
            return 'wechat_read_timeout'
        return 'wechat_read_failed'
    if health.get('status') != 'healthy' or health.get('login_status') != 'online':
        return 'wechat_probe_unavailable'
    if health.get('login_reason_code') == 'window_unavailable' and (
            health.get('tray_confirmed') is not True or not _wechat_tray_read_confirmed(health, now)):
        return 'wechat_probe_unavailable'
    return ''


def apply_status(config, db):
    config['_collection_status'] = {}
    config['_collection_state'] = {}
    now = datetime.now(config['_zone'])
    for channel in ('qq', 'wechat'):
        if not config.get(channel, {}).get('enabled'):
            continue
        health = read(db, f'collector:health:{channel}', {})
        login = health.get('login_status', 'unknown')
        errors = list(health.get('errors', []))
        checked = health.get('login_checked_at') or health.get('checked_at')
        tray_confirmed = channel == 'wechat' and health.get('tray_confirmed') is True and _wechat_tray_read_confirmed(health, now)
        expired_tray = channel == 'wechat' and health.get('tray_confirmed') is True and not tray_confirmed
        if not checked or (now - datetime.fromisoformat(checked)).total_seconds() > 900:
            errors.insert(0, '登录检查缺失或超过15分钟未刷新')
            login = 'unknown'
        if expired_tray:
            login = 'unknown'
        if login != 'online' and not errors:
            errors.append('账号未登录' if login == 'offline' else '登录状态无法确认')
        detail = health.get('status', '尚未执行登录和采集检查')
        if expired_tray:
            detail = '微信后台联网及本地读取证据未能重新核验'
        detail += '；最后确认采集：' + health.get('last_success', '无')
        if health.get('last_read_success'):
            detail += '；最后本地读取成功：' + health['last_read_success']
        if health.get('recovery_detail'):
            detail += '；恢复结果：' + health['recovery_detail']
        if health.get('gap'):
            detail += '；' + health['gap']
        if health.get('migration_note'):
            detail += '；' + health['migration_note']
        config['_collection_status'][channel] = detail
        if login == 'offline' or (channel == 'wechat' and health.get('tray_network_status') == 'disconnected'):
            kind = 'failed'
        elif login == 'unknown':
            kind = 'login_unknown'
        elif errors:
            kind = 'history_partial' if all('历史分页尚未完成' in e for e in errors) else 'failed'
        else:
            kind = 'healthy'
        since = health.get('fault_since') if login == 'offline' else health.get('login_unknown_since') if login == 'unknown' else None
        duration = max(0, int((now - datetime.fromisoformat(since)).total_seconds())) if since else 0
        config['_collection_state'][channel] = {
            'status': kind, 'login_status': login, 'login_reason_code': health.get('login_reason_code'), 'checked_at': checked,
            'last_success': health.get('last_success'), 'last_read_success': health.get('last_read_success'), 'fault_since': since,
            'fault_duration_seconds': duration, 'recovery_status': health.get('recovery_status', 'not_attempted'),
            'recovery_attempts': health.get('recovery_attempts', 0), 'requires_user_action': health.get('requires_user_action', False),
            'gap': health.get('gap'), 'detail': detail}
        if channel == 'wechat':
            config['_collection_state'][channel].update(wechat_read_state(health, now),
                process_running=health.get('process_running'), tray_network_status=health.get('tray_network_status'),
                tray_confirmed=tray_confirmed, login_checked_at=health.get('login_checked_at'))
            # 查询错误保留在本机快照，用于区分界面探测限制和真实读取故障。
            config['_collection_state'][channel]['query_errors'] = list(health.get('query_errors') or [])
        if health.get('migration_note'):
            config['_collection_state'][channel].update(
                migration_note=health['migration_note'], migration_min_ts=health.get('migration_min_ts', 0))
        config[f'_{channel}_poll_errors' if channel == 'qq' else '_wechat_errors'] = errors


def add_recovered(config, db, groups, start, end):
    if not config.get('_include_recovered'):
        return 0
    count = 0
    config['_recovered_consumed'] = []
    for channel, group_id, msg_id in read(db, 'collector:late', []):
        row = db.execute('SELECT sender,ts,text FROM messages WHERE channel=? AND group_id=? AND msg_id=?',
                         (channel, group_id, msg_id)).fetchone()
        if row is None or row[1] >= end.timestamp():
            continue
        for group in groups:
            if group['channel'] == channel and group['group_id'] == group_id:
                config['_recovered_consumed'].append([channel, group_id, msg_id])
                if row[1] < start.timestamp():
                    group.setdefault('recovered_rows', []).append(row)
                    group['recovered_rows'].sort(key=lambda r: r[1])
                    group['recovered'] = group.get('recovered', 0) + 1
                    count += 1
    return count
