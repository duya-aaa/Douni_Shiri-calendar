"""将本地助手状态转换为仅含受控字段的运行监控记录。"""
from __future__ import annotations

import re
from dataclasses import dataclass
from datetime import datetime

from work_content import Data, date_text, instant, mapping, records

CHANNELS = ("QQ 群聊", "微信群聊", "电子邮件")
MODEL_SOURCE = "AI 模型"
SOURCE_NAMES = {"qq": CHANNELS[0], "wechat": CHANNELS[1], "email": CHANNELS[2], "mail": CHANNELS[2],
                "batch": "采集批次", "generation_queue": MODEL_SOURCE, "model": MODEL_SOURCE}
MODEL_NAMES = {"model:chat": "聊天模型", "model:email": "邮件模型"}
REASONS = {
    "wechat_offline": "微信未登录或客户端已退出。",
    "wechat_disconnected": "微信后台未发现有效的远端 TCP 连接。",
    "wechat_network_unavailable": "暂时无法确认微信后台的远端连接。",
    "wechat_probe_unavailable": "暂时无法确认微信桌面或后台连接状态。",
    "wechat_read_failed": "本轮微信消息库读取失败。",
    "wechat_read_timeout": "本轮微信消息库读取超时。",
    "wechat_read_unconfirmed": "缺少本轮新鲜的微信读库证据。",
    "wechat_login_unconfirmed": "本轮尚未确认微信登录状态。",
    "history_incomplete": "历史分页尚未补齐。",
    "collection_incomplete": "本轮采集未完整完成。",
    "email_collection_failed": "本轮邮箱采集失败。",
    "batch_failed": "本轮采集失败。",
    "generation_failed": "本轮任务建议生成失败。",
    "generation_batch_failed": "本轮模型队列处理或结果保存异常。",
    "interrupted_results_recovered": "已恢复中断批次的部分结果。",
    "source_failed": "来源处理失败，等待后续批次。",
    "pending_analysis": "已有待处理记录，留待批次分析或补采。",
    "model_failed": "生成任务建议失败，等待下一批。",
    "model_timeout": "模型响应超时，等待下一批。",
    "model_network": "模型网络暂不可用，等待下一批。",
    "network_error": "模型网络暂不可用，等待下一批。",
    "model_invalid": "模型返回结果无法用于生成任务建议。",
    "model_not_configured": "本轮未取得可用的模型配置。",
    "source_changed": "原通知已有变化，请核对最新来源。",
    "item_changed": "原事项已有更新，请核对最新来源。",
    "report_incomplete": "日报标记为部分完成，请查看对应日报。",
    "report_maintenance": "日报包含来源核对或维护提示，请查看对应日报。",
    "delivery_unconfirmed": "推送请求未确认送达。",
    "redirect_not_followed": "推送服务返回了重定向。",
    "invalid_response": "推送服务未返回有效确认。",
    "serverchan_not_confirmed": "Server酱未确认投递成功。",
    "claim_expired_result_unknown": "推送等待超时，投递结果未确认。",
    "quota_or_rate_limit": "上游返回额度或频率限制。",
    "credential_rejected": "推送凭据验证失败。",
    "parameter_rejected": "上游拒绝了请求参数。",
    "channel_or_receiver": "推送渠道或接收方未就绪。",
    "notification_failed": "推送投递失败，请查看近期投递结果。",
}
PUSH_CODES = {"delivery_unconfirmed", "redirect_not_followed", "invalid_response", "serverchan_not_confirmed",
              "claim_expired_result_unknown", "quota_or_rate_limit", "credential_rejected",
              "parameter_rejected", "channel_or_receiver", "notification_failed"}
SLOT = re.compile(r"\d{4}-\d{2}-\d{2}-(?:daily|am|pm|email)\Z")
BATCH = re.compile(r"\d{4}-\d{2}-\d{2}-\d{4}\Z")


def code_from(value: object, default: str) -> str:
    return value if isinstance(value, str) and value in REASONS else default


def count_of(value: object) -> int:
    return max(0, value) if type(value) is int else 0


def source_name(row: Data) -> str | None:
    return SOURCE_NAMES.get(str(row.get("name") or "").lower().split(":", 1)[0])


def push_code(row: Data) -> str | None:
    if row.get("status") in {"sent", "cancelled"}:
        return None
    error = mapping(row.get("last_error"))
    for reason in (row.get("error_code"), error.get("server_reason"), error.get("reason"), row.get("last_error")):
        if isinstance(reason, str) and reason in PUSH_CODES:
            return reason
    return "notification_failed" if row.get("status") == "failed" or row.get("last_error") else None


def push_time(row: Data) -> datetime | None:
    return (instant(row.get("occurred_at")) or instant(row.get("sent_at")) or
            instant(row.get("updated_at")) or instant(row.get("created")))


def batch_records(meta: Data) -> list[Data]:
    latest = mapping(meta.get("latest_batch"))
    recent = records(meta.get("recent_batches"))
    if not latest:
        return recent
    batch_id = latest.get("batch_id")
    for index, row in enumerate(recent):
        if batch_id and row.get("batch_id") == batch_id:
            return [row, *recent[:index], *recent[index + 1:]]
    return [latest, *recent]


def latest_sources(meta: Data, name: str) -> list[Data]:
    local = [row for row in records(meta.get("local_sources")) if source_name(row) == name]
    if local:
        return local
    # 聊天与邮件助手可以分开运行，各渠道取最近一次有记录的批次。
    for batch in batch_records(meta):
        matches = [row for row in records(batch.get("sources")) if source_name(row) == name]
        if matches:
            return matches
    return []


def report_issue(row: Data) -> Data:
    slot = row.get("slot")
    if not isinstance(slot, str) or not SLOT.fullmatch(slot):
        return {}
    code = row.get("error_code")
    if code not in ("report_incomplete", "report_maintenance"):
        if row.get("complete") is False or row.get("partial_reasons"):
            code = "report_incomplete"
        elif row.get("maintenance_lines"):
            code = "report_maintenance"
        else:
            return {}
    when = instant(row.get("occurred_at")) or instant(row.get("window_end")) or instant(row.get("window_start"))
    return {"slot": slot, "error_code": code, "occurred_at": when.isoformat() if when else None}


@dataclass(frozen=True)
class Incident:
    source: str
    code: str
    when: datetime | None
    batch: str = ""
    slot: str = ""
    candidate_id: int | None = None
    queue: bool = False
    pending: bool = False

    @property
    def search_text(self) -> str:
        return f"{self.source} {self.code} {REASONS[self.code]} {self.batch} {self.slot} {date_text(self.when.isoformat() if self.when else None, '')}".casefold()


def incident_records(meta: Data, queue: list[Data], reports: list[Data], notifications: list[Data]) -> list[Incident]:
    result: dict[tuple[object, ...], Incident] = {}
    detailed_batches = set()
    for row in queue:
        status = row.get("status")
        if status not in ("failed", "stale"):
            continue
        when = instant(row.get("updated_at")) or instant(row.get("created_at"))
        code = code_from(row.get("error_code") or row.get("last_error"), "source_changed" if status == "stale" else "model_failed")
        candidate = row.get("candidate_id")
        last_batch = row.get("last_batch")
        batch_key = last_batch if isinstance(last_batch, str) and BATCH.fullmatch(last_batch) else ""
        if status == "failed" and batch_key:
            detailed_batches.add(batch_key)
        key = ("queue", row.get("id") or (code, when, candidate))
        result[key] = Incident(MODEL_SOURCE, code, when, batch_key,
                               candidate_id=candidate if type(candidate) is int else None, queue=True)

    for batch in batch_records(meta):
        batch_id = str(batch.get("batch_id") or "")
        batch_key = batch_id if BATCH.fullmatch(batch_id) else ""
        when = instant(batch.get("scheduled_at")) or instant(batch.get("created_at"))
        for row in records(batch.get("sources")):
            source = source_name(row)
            status = row.get("status")
            if source is None or status in (None, "ok", "disabled", "skipped"):
                continue
            fallback = ("pending_analysis" if status == "pending" else
                        "generation_batch_failed" if source == MODEL_SOURCE else "collection_incomplete")
            code = code_from(row.get("error"), fallback)
            if source == MODEL_SOURCE and code == "generation_failed" and batch_key in detailed_batches:
                continue
            result.setdefault((source, batch_key or when, code), Incident(
                source, code, when, batch_key, queue=source == MODEL_SOURCE,
                pending=status == "pending" and code == "pending_analysis",
            ))
    batch_source_codes = {(row.source, row.code) for row in result.values()}
    for row in records(meta.get("local_sources")):
        source = source_name(row)
        if source is None or row.get("status") != "failed":
            continue
        code = code_from(row.get("error"), "model_failed" if source == MODEL_SOURCE else "collection_incomplete")
        if (source, code) in batch_source_codes:
            continue
        name = MODEL_NAMES.get(str(row.get("name")), source)
        when = instant(row.get("checked_at")) or instant(row.get("collected_at"))
        result.setdefault((name, code), Incident(name, code, when))
    for row in reports:
        if issue := report_issue(row):
            slot = issue["slot"]
            key = ("report", slot)
            if key not in result or issue["error_code"] == "report_incomplete":
                result[key] = Incident("日报", issue["error_code"], instant(issue["occurred_at"]), slot=slot)
    for row in notifications:
        code = push_code(row)
        if code is None:
            continue
        when = push_time(row)
        key = ("push", row.get("id") or (row.get("kind"), when, code))
        result[key] = Incident("推送", code, when)
    return sorted(result.values(), key=lambda incident: incident.when.timestamp() if incident.when else float("-inf"),
                  reverse=True)
