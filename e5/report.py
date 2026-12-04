from __future__ import annotations

import logging
import os
import re
import smtplib
from email.message import EmailMessage

import requests

log = logging.getLogger("e5")
SECRETS = []


def redact(text):
    text = str(text)
    for value in sorted(SECRETS, key=len, reverse=True):
        if value:
            text = text.replace(value, "***")
    text = re.sub(r"[\w.+-]+@[\w.-]+\.\w+", "[邮箱已隐藏]", text)
    text = re.sub(r"[0-9a-fA-F]{8}(?:-[0-9a-fA-F]{4}){3}-[0-9a-fA-F]{12}", "[ID已隐藏]", text)
    return text


class RedactFilter(logging.Filter):
    def filter(self, record):
        record.msg = redact(record.getMessage())
        record.args = ()
        return True


def setup_logging():
    SECRETS[:] = [value for key, value in os.environ.items() if value and any(part in key for part in ("TOKEN", "SECRET", "PASS", "SERVERCHAN_KEY", "HEARTBEAT_URL"))]
    logging.basicConfig(level=logging.INFO, format="%(asctime)s [%(levelname)s] %(message)s")
    for handler in logging.getLogger().handlers:
        handler.addFilter(RedactFilter())


def cell(text):
    return str(text).replace("|", "\\|").replace("\n", " ").replace("\r", " ")


def report(results, notes, pending, day):
    lines = [f"日期：{day}（北京时间）", "", "| 账户 | 用户 | 计划额度已使用 | 活动 HTTP 尝试 | 活动成功/失败/跳过/不确定 | 健康检查 HTTP | 清理 HTTP | 波次 | 到期线索 |",
             "|---|---:|---:|---:|---|---:|---:|---|---|"]
    for result in results:
        entry = result["entry"]
        activity = entry["stats"]["activity"]
        waves = " / ".join(f"{key}:{wave['used']}/{wave['budget']} {wave['status']}" for key, wave in entry["waves"].items())
        row = [result["name"], result["users"], f"{entry['used']}/{entry['target']}", activity["attempts"],
               f"{activity['ok']}/{activity['fail']}/{activity['skip']}/{activity['uncertain']}",
               entry["stats"]["health"]["attempts"], entry["stats"]["cleanup"]["attempts"], waves or "未开始", result["expiry"] or "未知"]
        lines.append("| " + " | ".join(cell(v) for v in row) + " |")
        if result["error"]:
            notes.append(f"{result['name']}：{result['error']}")
        if result["sub"]:
            notes.append(f"{result['name']} 订阅状态：{result['sub']}")
        cleanup = entry["stats"]["cleanup"]
        health = entry["stats"]["health"]
        notes.append(f"{result['name']}：健康检查失败 {health['fail']}；清理失败 {cleanup['fail']}；中断动作 {entry.get('unknown_jobs', 0)}")
    lines += ["", f"待清理记录：{pending}。", "计划额度是逻辑操作预算；实际 HTTP 尝试包含重试，健康检查和清理单独统计。进程中断时未确认的动作不重复执行，也不宣称精确请求总数。"]
    if notes:
        lines += [""] + ["- " + str(note).replace("\n", " ") for note in dict.fromkeys(notes)]
    return redact("\n".join(lines))


def write_summary(title, body):
    path = os.getenv("GITHUB_STEP_SUMMARY")
    if path:
        try:
            with open(path, "a", encoding="utf-8") as stream:
                stream.write(f"## {title}\n\n{body}\n")
        except OSError:
            return False
    return True


def notification_body(results, alerts, pending, day):
    """A brief user-facing notification; diagnostics stay in Step Summary."""
    lines = [day]
    for result in results:
        entry = result["entry"]
        complete = all(entry["waves"].get(key, {}).get("status") == "completed" for key in ("w1", "w2", "w3"))
        status = "需处理" if result["error"] else ("已完成" if complete else "进行中")
        name = str(result["name"]).replace("\n", " ").replace("\r", " ")
        lines.append(f"{name}：{status} {entry['used']}/{entry['target']}")
        expiry = result.get("expiry", "")
        if re.match(r"^\d{4}-\d{2}-\d{2}", expiry):
            label = "到期线索" if "邮件" in expiry else "配置到期日"
            lines.append(f"  {label}：{expiry[:10]}")
        if result["error"]:
            error = str(result["error"]).replace("\n", " ")
            lines.append("  " + error[:100])
    for alert in list(dict.fromkeys(alerts))[:3]:
        lines.append(str(alert).replace("\n", " ")[:100])
    if pending:
        lines.append(f"待清理：{pending} 项，请查看详情。")
    repo, run_id = os.getenv("GITHUB_REPOSITORY", ""), os.getenv("GITHUB_RUN_ID", "")
    # Add the public run URL after redaction: GUID redaction must not break URLs.
    body = redact("\n\n".join(lines))
    if re.fullmatch(r"[\w.-]+/[\w.-]+", repo) and run_id.isdigit():
        body += f"\n\n详情：https://github.com/{repo}/actions/runs/{run_id}"
    return body


def notify(title, body):
    """Return channel errors; no configured channel is a valid choice."""
    errors = []
    key = os.getenv("NOTIFY_SERVERCHAN_KEY", "").strip()
    if key:
        try:
            resp = requests.post(f"https://sctapi.ftqq.com/{key}.send", data={"title": title, "desp": body}, timeout=30)
            payload = resp.json() if resp.ok else {}
            if not resp.ok or payload.get("code") != 0:
                errors.append("Server酱推送失败")
        except (requests.RequestException, ValueError, TypeError, AttributeError):
            errors.append("Server酱推送异常")
    token = os.getenv("NOTIFY_TELEGRAM_BOT_TOKEN", "").strip()
    chat = os.getenv("NOTIFY_TELEGRAM_CHAT_ID", "").strip()
    if token or chat:
        if not token or not chat:
            errors.append("Telegram 配置不完整")
        else:
            try:
                text = f"{title}\n\n{body}"
                # Telegram sendMessage has a 4096-character text limit.
                for start in range(0, len(text), 3500):
                    resp = requests.post(f"https://api.telegram.org/bot{token}/sendMessage", data={"chat_id": chat, "text": text[start:start + 3500]}, timeout=30)
                    if not resp.ok or resp.json().get("ok") is not True:
                        errors.append("Telegram 推送失败")
                        break
            except (requests.RequestException, ValueError, TypeError, AttributeError):
                errors.append("Telegram 推送异常")
    host = os.getenv("NOTIFY_SMTP_HOST", "").strip()
    if host:
        try:
            port = int(os.getenv("NOTIFY_SMTP_PORT", "").strip() or "465")
            user = os.getenv("NOTIFY_SMTP_USER", "")
            password = os.getenv("NOTIFY_SMTP_PASS", "")
            recipient = os.getenv("NOTIFY_SMTP_TO", "").strip() or user
            sender = os.getenv("NOTIFY_SMTP_FROM", "").strip() or user
            message = EmailMessage()
            message["Subject"], message["From"], message["To"] = title, sender, recipient
            message.set_content(body)
            transport = smtplib.SMTP_SSL if port == 465 else smtplib.SMTP
            with transport(host, port, timeout=30) as smtp:
                if port != 465:
                    import ssl
                    smtp.starttls(context=ssl.create_default_context())
                smtp.login(user, password)
                smtp.send_message(message)
        except (OSError, ValueError, smtplib.SMTPException):
            errors.append("SMTP 邮件推送失败")
    return errors
