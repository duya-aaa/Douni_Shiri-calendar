"""只读验证 SnowLuma 连接；不启动客户端、不写消息库、不调用模型或推送。"""
import argparse
import json
from pathlib import Path
from urllib.parse import urlsplit

import chat_agent
from network_routing import configure_direct_hosts
from project_config import chat_config, load_config, load_credentials
import qq_protocol


def probe(config: dict) -> dict:
    """只输出状态和计数，避免将群号、消息正文与凭证带入日志。"""
    if qq_protocol.provider(config) != 'snowluma':
        raise ValueError('QQ provider 不是 SnowLuma')
    url = urlsplit(config['qq']['http_url'])
    if url.scheme != 'http' or url.hostname not in ('127.0.0.1', 'localhost', '::1') or url.username or url.password:
        raise ValueError('验证只允许本机 OneBot 地址')
    version = chat_agent.onebot_call(config, 'get_version_info', {}).get('data') or {}
    if str(version.get('app_name', '')).lower() != 'snowluma':
        return {'ok': False, 'reason': '该端口不是 SnowLuma，请先完成旧协议端切换'}
    online = (chat_agent.onebot_call(config, 'get_status', {}).get('data') or {}).get('online')
    result = {'ok': False, 'provider': 'SnowLuma', 'online': online is True}
    if online is not True:
        result['reason'] = '接口未确认 QQ 在线，请在 QQ 客户端完成登录'
        return result
    groups = config['qq'].get('groups', [])
    if not groups:
        result['reason'] = '未配置采集群，尚未验证历史接口'
        return result
    result.update(ok=True, sampled_groups=0, history_count=0, paging_checked=False)
    # 最多抽查三个已配置群，每群仅请求两条，避免验收变成长时间补采。
    for group in groups[:3]:
        group_id = str(group['id'])
        payload = qq_protocol.history_payload(config, group_id, 2)
        answer = chat_agent.onebot_call(config, 'get_group_msg_history', payload)
        entries = (answer.get('data') or {}).get('messages')
        if not isinstance(entries, list):
            raise ValueError('历史接口没有返回消息数组')
        records = [chat_agent.normalize_qq(entry) for entry in entries]
        if any(not record['msg_id'] or not record['ts'] for record in records):
            raise ValueError('历史消息缺少有效标识或时间')
        result['sampled_groups'] += 1
        result['history_count'] += len(records)
        if records and not result['paging_checked']:
            payload = qq_protocol.history_payload(config, group_id, 2, records[0]['msg_id'])
            page = chat_agent.onebot_call(config, 'get_group_msg_history', payload)
            older = (page.get('data') or {}).get('messages')
            if not isinstance(older, list):
                raise ValueError('分页接口没有返回消息数组')
            result.update(paging_checked=True, anchored_history_count=len(older))
    result['note'] = '仅验证少量历史接口响应，不证明消息完整；未写入业务数据库'
    if not result['history_count']:
        result['note'] += '；目标群暂未返回可读历史，新运行包可能尚无这些群的消息锚点'
    return result


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--config', type=Path, help='统一配置文件，默认使用项目根目录的 config.json')
    args = parser.parse_args()
    try:
        project = load_config(args.config)
        config = chat_config(project)
        load_credentials(args.config)
        configure_direct_hosts(project.get('network', {}).get('direct_hosts', []))
        config['qq']['timeout_seconds'] = 5
        result = probe(config)
    except Exception as exc:
        result = {'ok': False, 'error_type': type(exc).__name__,
                  'reason': '只读连接验证未通过，请检查 SnowLuma 启动、登录及 Token；原始异常不输出'}
    print(json.dumps(result, ensure_ascii=False, indent=2))
    return 0 if result['ok'] else 2


if __name__ == '__main__':
    raise SystemExit(main())
