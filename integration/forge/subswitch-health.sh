#!/bin/bash
# subswitch-health — un chequeo. Cuenta todo, registra todo, y solo avisa a owner
# cuando hace falta SU mano. Nunca avisa por algo que el sistema puede resolver solo.
CFG=$HOME/.config/subswitch
LOG=$CFG/logs/health.log
CNT=$CFG/health-counters.json
DLOG=$CFG/logs/subswitchd.log
now=$(date -u +%Y-%m-%dT%H:%M:%SZ)
note(){ echo "$now $1" >> "$LOG"; }
bump(){ python3 - "$1" <<'PY'
import json,os,sys
p=os.path.expanduser("~/.config/subswitch/health-counters.json")
try: d=json.load(open(p))
except Exception: d={}
d[sys.argv[1]]=int(d.get(sys.argv[1],0))+1
json.dump(d,open(p,"w"),indent=1,sort_keys=True)
PY
}
# aviso a owner como maximo 1 por hora y por motivo
alert(){ # motivo mensaje
  local stamp="$CFG/.alerted-$1"
  local last=0; [ -f "$stamp" ] && last=$(cat "$stamp" 2>/dev/null || echo 0)
  local age=$(( $(date +%s) - last ))
  [ "$age" -lt 3600 ] && return 0
  # Only a confirmed send counts: forge-alert exits 0 only with a confirmed message id.
  # On failure the stamp is not written, so the next tick retries.
  local rc=0
  if command -v forge-alert >/dev/null; then forge-alert "$2" >/dev/null 2>&1 || rc=$?; else rc=127; fi
  if [ "$rc" -eq 0 ]; then
    date +%s > "$stamp"
    note "ALERTA ENVIADA [$1] $2"; bump "alerts_sent"
  else
    note "ALERTA FALLIDA [$1] rc=$rc $2"; bump "alerts_failed"
  fi
}

# 1. ceguera: uso desconocido de forma sostenida
blind=$(tail -n 400 "$DLOG" 2>/dev/null | grep -c "usage unknown")
if [ "${blind:-0}" -ge 30 ]; then
  note "CEGUERA: $blind lineas 'usage unknown' en las ultimas 400"; bump "blind_detected"
fi
# 2. paneles walleados sin rescatar
w=0
for p in $(tmux list-panes -a -F "#{pane_id}" 2>/dev/null); do
  tmux capture-pane -p -t "$p" 2>/dev/null | tail -12 | grep -qiE "Usage limit reached|hit your (session|usage|weekly|Fable([[:space:]]+[0-9.]+)?) limit|reached your Fable limit|/usage-credits to (continue|finish)" && w=$((w+1))
done
if [ "$w" -ge 1 ]; then
  note "PANELES WALLEADOS: $w"; bump "walled_seen"
  prev=$(cat "$CFG/.walled-since" 2>/dev/null || echo 0)
  [ "$prev" -eq 0 ] && date +%s > "$CFG/.walled-since"
  since=$(cat "$CFG/.walled-since"); stuck=$(( $(date +%s) - since ))
  if [ "$stuck" -ge 600 ]; then
    bump "walled_unrescued_10min"
    alert walled "$w agentes llevan $((stuck/60)) min parados por limite y nadie los ha rescatado."
  fi
else
  echo 0 > "$CFG/.walled-since"
fi
# 3. fallos de tick
tf=$(tail -n 200 "$DLOG" 2>/dev/null | grep -c "tick failed")
[ "${tf:-0}" -ge 5 ] && { note "TICK FAILURES: $tf en las ultimas 200 lineas"; bump "tick_failures_seen"; }
# 4. switches que no aterrizan
un=$(tail -n 300 "$DLOG" 2>/dev/null | grep -c "unlanded switch")
[ "${un:-0}" -ge 10 ] && { note "SWITCHES SIN ATERRIZAR: $un"; bump "unlanded_seen"; }
# 5. cuenta que necesita re-login (solo owner puede)
dead=$(python3 - <<'PY' 2>/dev/null
import json,os,urllib.request,urllib.error
H=os.path.expanduser
bad=[]
st=json.load(open(H("~/.config/subswitch/state.json")))
acc=st.get("claudeLaneAccounts") or {}
sd=H("~/.config/subswitch/claude-store")
paths=[("laneA",H("~/.claude-4/.credentials.json"),None),("laneB",H("~/.claude-3/.credentials.json"),None)]
if os.path.isdir(sd):
    for fn in sorted(os.listdir(sd)):
        if fn.endswith(".json"): paths.append(("store",os.path.join(sd,fn),acc.get(fn[:-5],{}).get("email")))
for _l,p,em in paths:
    try: t=json.load(open(p))["claudeAiOauth"]["accessToken"]
    except Exception: continue
    r=urllib.request.Request("https://api.anthropic.com/api/oauth/usage",headers={"Authorization":"Bearer "+t,"anthropic-beta":"oauth-2025-04-20"})
    try: urllib.request.urlopen(r,timeout=15)
    except urllib.error.HTTPError as e:
        if e.code==401: bad.append(em or os.path.dirname(p))
    except Exception: pass
print(",".join(bad))
PY
)
if [ -n "$dead" ]; then
  note "CUENTAS CON TOKEN MUERTO (401): $dead"; bump "dead_token_seen"
  relogin=$(printf '~/Code/subswitch/bin/claude-relogin.sh %s; ' ${dead//,/ })
  alert relogin "Cuenta(s) con sesion expirada que necesitan tu login: $dead — corre en forge: ${relogin%; }"
fi
exit 0
