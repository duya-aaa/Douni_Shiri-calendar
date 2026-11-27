"""候选新建的保守护栏；用户关联与义务语义由摘要提示词判断。"""
import re
from verification_policy import is_verification_notice
from typing import Any


_OPTIONAL = r'按需|如有需要|如有兴趣|感兴趣可|有兴趣可|自愿|可选|可自行|欢迎报名|自由参加|if (?:you are )?interested|if needed|as needed|optional|voluntary|feel free'
_OBLIGATION = r'必须|务必|须|需要|需提交|需回复|需办理|已报名|已确认参加|must|required|already registered'
_READ = r'^(?:请|建议|可以|可|及时|持续|随时|密切|仅供|供|please\s+|just\s+|keep\s+)*(?:查看|阅读|浏览|关注|了解|留意|参考|看看|查阅|read\b|review\b|check out\b|browse\b|follow\b|watch\b|take a look\b|keep an eye\b)'
_NO_ACTION = r'^(?:无(?:需|须)?|不需要|不必|暂无|没有|已完成|已经完成|已提交|已经提交|已回复|已办理|none\b|n/?a$|no action\b|nothing\b|already (?:done|submitted|completed|replied)\b)'
_TEACHER_ACTION = r'^(?:请|需|应|由|让)?(?:老师|教师|导师|辅导员|班主任|助教|管理员).{0,6}(?:审核|审批|批准|批假|查阅|处理|核准)'
_INDIVIDUAL_LEAVE = r'请假(?:申请|条)|请(?:病|事|一次)假'
_LEAVE_ANNOUNCEMENT = r'全体|各位同学|所有同学|同学们|通知大家|请假流程|请假规定|请假须知|请假制度|模板'
_PERSONAL_SECURITY = r'账号异常|被盗|异地登录|密码|new ssh key|two-factor|\b2fa\b|personal access token|oauth application|suspicious sign-?in|unauthorized'
_REPO_REF = r'\[[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+\]|\bPR\s*#\d+|github\.com/[^/\s]+/[^/\s]+/(?:pull|issues)/\d+'
_REPO_THREAD = r'GitHub|PR\s*#\d+|评论|审查|codex|\[bot\]|pullrequestreview|issuecomment|left a comment|review'


def _is_excluded_non_personal_notice(title: str, detail: str, action: str) -> bool:
    """拦截同学请假条、教师审批动作及开源仓库 PR/Bot 自动通知。"""
    if re.search(_TEACHER_ACTION, action, re.I):
        return True
    text = f'{title}\n{detail}'
    if (re.search(_INDIVIDUAL_LEAVE, text, re.I)
            and (re.search(r'学号|请假申请表|请一次(?:病|事)?假', text, re.I)
                 or re.search(r'^学生.{1,12}请假', title, re.I)
                 or re.search(r'请老师', f'{action}\n{detail}', re.I))
            and not re.search(_LEAVE_ANNOUNCEMENT, text, re.I)):
        return True
    combined = f'{text}\n{action}'
    if (re.search(_REPO_REF, combined, re.I)
            and re.search(_REPO_THREAD, combined, re.I)
            and not re.search(_PERSONAL_SECURITY, combined, re.I)):
        return True
    return False


def eligible_new_candidate(notice: dict[str, Any]) -> bool:
    """不要求期限；挡住空行动、纯阅读、明确可选及非本人/开源Bot通知，不替代模型语义判断。"""
    if is_verification_notice(notice):
        return False
    title = str(notice.get('title') or notice.get('subject') or '').strip()
    action = str(notice.get('action') or '').strip()
    detail = str(notice.get('detail') or notice.get('summary') or '').strip()
    if _is_excluded_non_personal_notice(title, detail, action):
        return False
    if not action or re.search(_NO_ACTION, action, re.I):
        return False
    if re.search(_OPTIONAL, action, re.I):
        return False
    # 附带的可选阅读不改变另一项提交/回复义务；只检查非阅读的可选条件。
    conditions = [part for part in re.split(r'[，,。；;\n]', detail) if not re.search(r'阅读|参考|浏览|read\b|reference\b|browse\b', part, re.I)]
    if any(re.search(_OPTIONAL, part, re.I) for part in conditions) and not re.search(_OBLIGATION, action + '\n' + detail, re.I):
        return False
    # “查看附件并提交”保留；只有阅读/关注的所有分句才过滤。
    parts = [part.strip() for part in re.split(r'[，,。；;\n]|并且|并|然后|之后|\b(?:and|then)\b', action, flags=re.I) if part.strip()]
    return any(not re.search(_READ, part, re.I) for part in parts)
