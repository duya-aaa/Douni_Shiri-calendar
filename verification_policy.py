"""验证码与账号验证邮件不得成为任务；不把普通安全告警等同验证码。"""
import re
from typing import Any

_PATTERN = r'验证码|校验码|动态口令|登录验证|登陆验证|邮箱验证|验证邮箱|verification\s+code|security\s+code|one[- ]time\s+(?:password|code|passcode)|\botp\b|verify\s+your\s+(?:email|account)|confirm\s+your\s+email'

def is_verification_notice(value: dict[str, Any]) -> bool:
    title = str(value.get('subject') or value.get('title') or '')
    detail = str(value.get('body') or value.get('detail') or value.get('summary') or '')
    # 教程、研发任务等提及验证码不代表邮件本身是验证邮件。
    if re.search(r'课程|作业|开发|实现|设计|教程|漏洞|异常|被盗|tutorial|implement|assignment|suspicious', title, re.I):
        return False
    return bool(re.search(_PATTERN, title, re.I) or
                (re.search(_PATTERN, detail, re.I) and re.search(r'\b[0-9]{4,8}\b|有效期|分钟内|expires|verify\s+your\s+email', detail, re.I)))
