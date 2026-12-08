#!/usr/bin/env bash
# 本地模拟 Alertmanager 告警，触发一条完整排障流程。
#
# 用法：
#   ./scripts/simulate_alert.sh                     # 渠道自动禁用（默认）
#   ./scripts/simulate_alert.sh stream              # 流式异常
#   ./scripts/simulate_alert.sh disk                # 磁盘打满
#   ./scripts/simulate_alert.sh gateway             # 网关 502/504
#   ./scripts/simulate_alert.sh resolved            # 发送 resolved
#
# 环境变量：
#   AIOPS_URL    默认 http://127.0.0.1:18000
#   AIOPS_TOKEN  默认从 ../.env 的 AIOPS_API_TOKEN 读取

set -euo pipefail

AIOPS_URL="${AIOPS_URL:-http://127.0.0.1:18000}"
SCENARIO="${1:-channel}"

if [[ -z "${AIOPS_TOKEN:-}" ]]; then
  ENV_FILE="$(dirname "$0")/../.env"
  if [[ -f "$ENV_FILE" ]]; then
    AIOPS_TOKEN="$(grep -E '^AIOPS_API_TOKEN=' "$ENV_FILE" | cut -d= -f2- | tr -d '"'"'"'')"
  fi
fi

if [[ -z "${AIOPS_TOKEN:-}" ]]; then
  echo "错误：未设置 AIOPS_TOKEN，且未能从 .env 读取" >&2
  exit 1
fi

now="$(date -u +%Y-%m-%dT%H:%M:%SZ)"

case "$SCENARIO" in
  channel)
    ALERTNAME="NewAPIChannelAutoDisabled"
    SEVERITY="critical"
    LAYER="business"
    EXTRA='"channel_id":"7","channel_name":"openai-main","model":"gpt-4o",'
    SUMMARY="渠道 7 (openai-main) 被自动禁用"
    DESC="渠道状态在最近 5 分钟内出现 3=自动禁用"
    ;;
  stream)
    ALERTNAME="NewAPIStreamTimeoutSpike"
    SEVERITY="critical"
    LAYER="business"
    EXTRA='"channel_id":"7",'
    SUMMARY="渠道 7 流式异常率 23%"
    DESC="长耗时(>20s)但输出 Token <50 的请求占比超过 15%"
    ;;
  disk)
    ALERTNAME="HostDiskCritical"
    SEVERITY="critical"
    LAYER="infra"
    EXTRA='"mountpoint":"/",'
    SUMMARY="磁盘 / 使用率 91%"
    DESC="日志打满，可能影响服务写入"
    ;;
  gateway)
    ALERTNAME="NewAPIGateway5xxSpike"
    SEVERITY="critical"
    LAYER="gateway"
    EXTRA=''
    SUMMARY="网关 502/504 占比 8%"
    DESC="上游不可达或超时"
    ;;
  resolved)
    ALERTNAME="NewAPIChannelAutoDisabled"
    SEVERITY="critical"
    LAYER="business"
    EXTRA='"channel_id":"7","channel_name":"openai-main","model":"gpt-4o",'
    SUMMARY="渠道 7 (openai-main) 被自动禁用"
    DESC="已恢复"
    ;;
  *)
    echo "未知场景: $SCENARIO" >&2
    exit 1
    ;;
esac

if [[ "$SCENARIO" == "resolved" ]]; then
  STATUS="resolved"
else
  STATUS="firing"
fi

payload=$(cat <<JSON
{
  "version": "4",
  "groupKey": "{}:{alertname=\"${ALERTNAME}\"}",
  "status": "${STATUS}",
  "receiver": "aiops-webhook",
  "groupLabels": {"alertname": "${ALERTNAME}"},
  "commonLabels": {"alertname": "${ALERTNAME}", "severity": "${SEVERITY}"},
  "commonAnnotations": {"summary": "${SUMMARY}"},
  "externalURL": "http://localhost:19093",
  "alerts": [
    {
      "status": "${STATUS}",
      "labels": {
        "alertname": "${ALERTNAME}",
        "severity": "${SEVERITY}",
        "layer": "${LAYER}",
        ${EXTRA}
        "fingerprint": "sim-${SCENARIO}-001"
      },
      "annotations": {"summary": "${SUMMARY}", "description": "${DESC}"},
      "startsAt": "${now}",
      "generatorURL": "http://localhost:19090/graph"
    }
  ]
}
JSON
)
# 清理多余的逗号（EXTRA 为空时）
payload=$(echo "$payload" | sed 's/,\s*"/"/g')

echo "→ 发送 $STATUS 告警：$ALERTNAME"

resp=$(curl -sS -X POST "${AIOPS_URL}/api/v1/webhook/alertmanager" \
  -H "Content-Type: application/json" \
  -H "Authorization: Bearer ${AIOPS_TOKEN}" \
  -d "$payload")

echo "$resp" | python -m json.tool 2>/dev/null || echo "$resp"

incident_id=$(echo "$resp" | python -c "import sys,json; d=json.load(sys.stdin); print((d.get('incident_ids') or [''])[0])" 2>/dev/null || true)

if [[ -n "$incident_id" ]]; then
  echo ""
  echo "工单已创建：$incident_id"
  echo "查看详情： ${AIOPS_URL/18000/18080}/incidents/$incident_id"
  echo "轮询状态： curl -H 'Authorization: Bearer $AIOPS_TOKEN' ${AIOPS_URL}/api/v1/incidents/$incident_id"
fi
