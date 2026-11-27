"""晚报天气：正常报明日天气，跨日补发报当日天气；查询失败仍保留正文。"""
from datetime import datetime, timedelta, timezone
import json
import math
from urllib.parse import urlencode
from urllib.error import HTTPError, URLError
from urllib.request import Request, urlopen


WEATHER_LABELS = {
    0: '晴', 1: '晴间多云', 2: '多云', 3: '阴', 45: '雾', 48: '雾凇',
    51: '小毛毛雨', 53: '毛毛雨', 55: '强毛毛雨', 56: '轻微冻毛毛雨', 57: '强冻毛毛雨',
    61: '小雨', 63: '中雨', 65: '大雨', 66: '轻微冻雨', 67: '强冻雨',
    71: '小雪', 73: '中雪', 75: '大雪', 77: '米雪',
    80: '小阵雨', 81: '中阵雨', 82: '强阵雨', 85: '小阵雪', 86: '强阵雪',
    95: '雷暴', 96: '雷暴伴轻微冰雹', 97: '强雷暴', 99: '雷暴伴强冰雹',
}
BEIJING_ZONE = timezone(timedelta(hours=8))


def fetch_forecast(config: dict, target_date: str) -> dict:
    """请求北京时间指定日期的区域预报，严格校验日期、单位与数值。"""
    params = {
        'latitude': config['latitude'], 'longitude': config['longitude'],
        'daily': 'weather_code,temperature_2m_min,temperature_2m_max',
        'timezone': 'Asia/Shanghai', 'temperature_unit': 'celsius',
        'start_date': target_date, 'end_date': target_date,
    }
    request = Request('https://api.open-meteo.com/v1/forecast?' + urlencode(params),
                      headers={'User-Agent': 'ChatDigestAgent/1.0'})
    # 仅对连接类故障补试一次；HTTP拒绝和数据校验失败不靠重试掩盖。
    for attempt in range(2):
        try:
            with urlopen(request, timeout=config.get('timeout_seconds', 8)) as response:
                result = json.load(response)
            break
        except HTTPError:
            raise
        except (URLError, TimeoutError, ConnectionError):
            if attempt:
                raise
    daily = result['daily']
    index = daily['time'].index(target_date)
    units = result['daily_units']
    if any(units[key] != '°C' for key in ('temperature_2m_min', 'temperature_2m_max')):
        raise ValueError('天气接口气温单位不符')
    low, high = daily['temperature_2m_min'][index], daily['temperature_2m_max'][index]
    if any(isinstance(value, bool) or not isinstance(value, (int, float))
           or not math.isfinite(value) for value in (low, high)) or low > high:
        raise ValueError('天气接口气温无效')
    code = daily['weather_code'][index]
    if isinstance(code, bool) or not isinstance(code, int) or code not in WEATHER_LABELS:
        raise ValueError('天气接口天气代码无效')
    return {'status': '成功', 'date': target_date, 'condition': WEATHER_LABELS[code],
            'low': low, 'high': high, 'source': 'Open-Meteo'}


def with_weather_forecast(config: dict, report: dict, now: datetime) -> dict:
    """晚报/日报加天气；正常报明日，跨日补发报北京时间当日。"""
    view = dict(report)
    view.pop('weather', None)
    cfg = config.get('weather') or {}
    if not cfg.get('enabled') or report['slot'].rsplit('-', 1)[1] not in ('daily', 'pm'):
        return view
    today = now.astimezone(BEIJING_ZONE).date()
    catch_up = report['slot'][:10] < today.isoformat()
    target_date = (today if catch_up else today + timedelta(days=1)).isoformat()
    # 缓存只存在本轮进程内，生成和推送共用一次查询；下次执行会获取新预报。
    cache = cfg.setdefault('_forecast_cache', {})
    key = (target_date, cfg.get('latitude'), cfg.get('longitude'))
    if key not in cache:
        try:
            cache[key] = fetch_forecast(cfg, target_date)
        except Exception as exc:
            # 天气为附加信息，不抛给正文生成/推送；只记录类型，避免暴露异常内容。
            cache[key] = {'status': '失败', 'date': target_date, 'error_type': type(exc).__name__}
            reason = getattr(exc, 'reason', None)
            detail = type(exc).__name__
            if reason is not None:
                detail += '/' + type(reason).__name__
            if isinstance(exc, HTTPError):
                detail += f' HTTP {exc.code}'
            print(f'天气查询失败（{detail}），晚报继续生成。', flush=True)
    view['weather'] = dict(cache[key], location=cfg.get('location', '北京海淀'),
                           period='今日' if catch_up else '明日')
    return view


def weather_line(weather: dict) -> str:
    """只渲染已取得的预报；不发起请求。"""
    if not weather:
        return ''
    # 配置文字也要防止换行或 Markdown 改变报告结构。
    location = str(weather.get('location', '北京海淀')).replace('\r', ' ').replace('\n', ' ')
    for char in '\\`*_{}[]<>#!|':
        location = location.replace(char, '\\' + char)
    period = '今日' if weather.get('period') == '今日' else '明日'
    prefix = f"**{period}天气（{weather['date']}）｜{location}：** "
    if weather.get('status') != '成功':
        return prefix + '暂时无法获取。'
    return (prefix + f"{weather['condition']}，{weather['low']:g}～{weather['high']:g} ℃"
            '（最低～最高；来源：Open-Meteo）。')
