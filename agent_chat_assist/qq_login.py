"""按provider核验QQ；SnowLuma只检查OneBot状态，NapCat兼容原WebUI恢复。"""
import errno
import hashlib
import json
import os
from pathlib import Path
import re
import subprocess
from urllib.error import HTTPError, URLError
from urllib.request import build_opener, HTTPRedirectHandler, ProxyHandler, Request
import qq_protocol


class _RecoveryError(RuntimeError):
    def __init__(self, status):
        self.status = status
        super().__init__(status)


class _NoRedirect(HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        # 凭证只交给明确的本机服务，不跟随重定向。
        return None


def _result(status, detail, requires_user_action=False):
    return {'recovery_status': status, 'detail': detail,
            'requires_user_action': requires_user_action}


def _post(base, path, payload, credential=None, timeout=8):
    headers = {'Content-Type': 'application/json'}
    if credential:
        headers['Authorization'] = 'Bearer ' + credential
    request = Request(base + path, data=json.dumps(payload).encode('utf-8'), headers=headers)
    try:
        # 不使用环境中的网络代理，避免把本机登录凭证交给代理服务。
        with build_opener(ProxyHandler({}), _NoRedirect()).open(request, timeout=timeout) as response:
            answer = json.load(response)
    except HTTPError as exc:
        if exc.code == 429:
            raise _RecoveryError('throttled') from None
        raise _RecoveryError('recovery_failed') from None
    if not isinstance(answer, dict):
        raise _RecoveryError('recovery_failed')
    if answer.get('code') != 0:
        # 只识别受控原因，原始响应可能含账号或凭证，绝不返回给日志。
        message = str(answer.get('message', '')).lower()
        if 'rate' in message and 'limit' in message:
            raise _RecoveryError('throttled')
        if path in ('/auth/login', '/QQLogin/SetQuickLogin'):
            raise _RecoveryError('manual_login_required')
        raise _RecoveryError('recovery_failed')
    return answer.get('data')


def _check_state(state):
    if not isinstance(state, dict):
        raise _RecoveryError('recovery_failed')
    if state.get('loginPhase') in ('reconnecting', 'initializing', 'qrcode_scanned') or state.get('qrLoginAccepted'):
        return _result('waiting_login', 'QQ正在重连或初始化，等待下次采集确认在线')
    if state.get('isOffline') is True:
        # 该状态下 QQLoginStatus 仍为 true，SetQuickLogin 会拒绝重复登录。
        return _result('manual_login_required', 'QQ会话仍存在但显示离线，快速登录接口不接受重复登录，请手动确认客户端', True)
    if state.get('coreReady') is True or state.get('isLogin') is True:
        return _result('recovered', 'QQ已在线，无需执行登录操作')
    if state.get('isLogin') is not False:
        raise _RecoveryError('recovery_failed')
    return None


def _snow_status(config: dict) -> bool | None:
    from chat_agent import onebot_call
    local = dict(config, qq=dict(config['qq'], timeout_seconds=10))
    return (onebot_call(local, 'get_status', {}).get('data') or {}).get('online')


def _connection_refused(exc: Exception) -> bool:
    reason = exc.reason if isinstance(exc, URLError) else exc
    return isinstance(reason, ConnectionRefusedError) or (
        isinstance(reason, OSError) and (reason.errno == errno.ECONNREFUSED or
                                        getattr(reason, 'winerror', None) == 10061))


def _snow_launcher(client: dict, *, status_only: bool) -> str:
    """同步读取本目录启动器的受控结果；进程存在不代表 OneBot 或 QQ 在线。"""
    if not client.get('path'):
        raise RuntimeError('SnowLuma launcher unavailable')
    launcher = Path(client['path']).resolve().parent / 'start-snowluma.ps1'
    if os.name != 'nt' or not launcher.is_file():
        raise RuntimeError('SnowLuma launcher unavailable')
    command = ['powershell.exe', '-NoProfile', '-NonInteractive', '-ExecutionPolicy', 'Bypass',
               '-File', str(launcher), '-StatusOnly' if status_only else '-Json']
    completed = subprocess.run(command, cwd=str(launcher.parent), capture_output=True,
                               text=True, encoding='utf-8-sig', timeout=25,
                               creationflags=getattr(subprocess, 'CREATE_NO_WINDOW', 0))
    if completed.returncode:
        raise RuntimeError('SnowLuma launcher failed')
    answer = json.loads(completed.stdout)
    field = 'runtime_status' if status_only else 'launch_status'
    allowed = ('running', 'running_without_qq', 'stopped', 'unknown') if status_only else ('started', 'already_running')
    if not isinstance(answer, dict) or answer.get(field) not in allowed:
        raise RuntimeError('SnowLuma launcher returned invalid status')
    return answer[field]


def recover_snowluma(config: dict) -> dict:
    """调用方负责恢复时段限流；只有明确拒绝连接才允许启动服务。"""
    try:
        online = _snow_status(config)
        if online is True:
            return dict(_result('recovered', 'SnowLuma已确认QQ在线'), status='online')
        if online is False:
            return dict(_result('manual_login_required',
                                'QQ账号离线，请在QQ客户端人工扫码或确认登录', True), status='offline')
        return dict(_result('probe_unavailable', 'SnowLuma未确认QQ登录状态'), status='unknown')
    except Exception as exc:
        client = config.get('collection', {}).get('clients', {}).get('qq', {})
        if _connection_refused(exc):
            try:
                runtime = _snow_launcher(client, status_only=True)
            except Exception:
                runtime = 'unknown'
            if runtime == 'running':
                return dict(_result('manual_login_required',
                                    'SnowLuma进程已运行但OneBot尚未就绪，请在QQ客户端检查并确认登录；QQ在线状态尚未确认',
                                    True), status='unknown')
            if runtime == 'unknown':
                return dict(_result('probe_unavailable',
                                    'OneBot未就绪且无法确认SnowLuma进程状态，请检查本机服务和QQ登录', True),
                            status='unknown')
            if client.get('auto_start') and client.get('path'):
                try:
                    launched = _snow_launcher(client, status_only=False)
                except Exception:
                    return dict(_result('start_failed', 'SnowLuma启动未确认成功，请检查本机启动脚本和QQ登录', True),
                                status='unknown')
                if launched == 'already_running':
                    if runtime == 'running_without_qq':
                        return dict(_result('started',
                                            'SnowLuma服务仍在运行，已请求打开缺失的QQ客户端；请确认登录', True),
                                    status='unknown')
                    return dict(_result('manual_login_required',
                                        'SnowLuma进程已运行但OneBot尚未就绪，请在QQ客户端检查并确认登录；QQ在线状态尚未确认',
                                        True), status='unknown')
                return dict(_result('started', 'SnowLuma进程已启动，OneBot和QQ在线状态尚未确认，请在QQ检查登录', True),
                            status='unknown')
            return dict(_result('manual_login_required',
                                'SnowLuma本机服务未启动，请运行项目start-qq.bat并在QQ确认登录', True),
                        status='unknown')
        # 认证、限流、超时及其他错误均不能证明服务缺失。
        return dict(_result('recovery_failed', 'SnowLuma状态接口不可用或未授权，请检查服务和访问令牌'),
                    status='unknown')


def recover(config: dict) -> dict:
    if qq_protocol.provider(config) == 'snowluma':
        return recover_snowluma(config)
    return recover_napcat(config)


def recover_napcat(config: dict) -> dict:
    """返回受控恢复状态；快速登录提交成功仅表示 waiting_login，不代表已经在线。"""
    client = config.get('collection', {}).get('clients', {}).get('qq', {})
    configured_path = client.get('webui_config')
    if configured_path:
        path = Path(configured_path)
    elif client.get('path'):
        path = Path(client['path']).parent / 'NapCat.Framework' / 'config' / 'webui.json'
    else:
        return _result('not_attempted', '未配置NapCat WebUI配置路径，未尝试自动登录', True)
    try:
        local = json.loads(path.read_text(encoding='utf-8-sig'))
        if not isinstance(local, dict):
            raise ValueError('invalid configuration')
        port = local.get('port', 6099)
        if isinstance(port, bool) or not isinstance(port, int) or not 1 <= port <= 65535:
            raise ValueError('invalid port')
        host = local.get('host', '127.0.0.1')
        if host not in ('127.0.0.1', 'localhost', '::1', '::', '0.0.0.0'):
            raise ValueError('nonlocal host')
        token = local.get('token')
        if not isinstance(token, str) or not token.strip():
            raise ValueError('missing token')
        timeout = client.get('login_timeout_seconds', 8)
        if isinstance(timeout, bool) or not isinstance(timeout, (int, float)) or timeout <= 0:
            raise ValueError('invalid timeout')
        timeout = min(timeout, 10)
    except (OSError, ValueError, TypeError):
        return _result('manual_login_required', '无法读取有效的本机NapCat WebUI配置，请检查启动路径和配置', True)

    base = f'http://127.0.0.1:{port}/api'
    try:
        digest = hashlib.sha256((token + '.napcat').encode('utf-8')).hexdigest()
        auth = _post(base, '/auth/login', {'hash': digest}, timeout=timeout)
        if not isinstance(auth, dict):
            raise _RecoveryError('recovery_failed')
        if auth.get('require2FA'):
            return _result('manual_login_required', 'NapCat WebUI要求人工完成双重验证，未执行快速登录', True)
        credential = auth.get('Credential')
        if not isinstance(credential, str) or not credential:
            raise _RecoveryError('recovery_failed')
        state = _post(base, '/QQLogin/CheckLoginStatus', {}, credential, timeout)
        result = _check_state(state)
        if result:
            return result

        account = local.get('autoLoginAccount')
        if not isinstance(account, str) or not re.fullmatch(r'[1-9]\d{4,11}', account):
            return _result('manual_login_required', '未配置可用的QQ已保存账号，需要人工完成登录', True)
        saved = _post(base, '/QQLogin/GetQuickLoginList', {}, credential, timeout)
        if not isinstance(saved, list) or account not in [str(item) for item in saved]:
            return _result('manual_login_required', '配置账号没有可用的快速登录会话，需要人工扫码或验证', True)

        # 查询保存会话期间用户可能已完成登录；再次确认后才提交，避免重复登录在线客户端。
        state = _post(base, '/QQLogin/CheckLoginStatus', {}, credential, timeout)
        result = _check_state(state)
        if result:
            return result
        _post(base, '/QQLogin/SetQuickLogin', {'uin': account}, credential, timeout)
        return _result('waiting_login', '已提交保存账号的快速登录请求，等待下次采集确认在线')
    except _RecoveryError as exc:
        if exc.status == 'throttled':
            return _result('throttled', 'NapCat登录接口正在限流，稍后再尝试恢复')
        if exc.status == 'manual_login_required':
            return _result('manual_login_required', '快速登录或WebUI认证未确认成功，需要人工检查登录或验证', True)
        return _result('recovery_failed', '本机NapCat登录接口不可用或响应异常，等待下次恢复检查')
    except URLError as exc:
        if isinstance(exc.reason, ConnectionRefusedError):
            return _result('manual_login_required',
                           'NapCat本机服务未启动；请退出QQ后通过项目start-qq.bat启动，普通QQ进程存在不代表采集接口已加载', True)
        return _result('recovery_failed', '本机NapCat登录接口连接失败或超时，等待下次恢复检查')
    except Exception:
        # 不输出异常原文：HTTP异常和服务响应可能携带令牌、账号或二维码。
        return _result('recovery_failed', '本机NapCat登录接口连接失败或超时，等待下次恢复检查')
