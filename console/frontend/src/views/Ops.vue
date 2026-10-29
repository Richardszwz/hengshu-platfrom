<template>
  <div>
    <div class="page-header">
      <div class="page-title">设备画像</div>
      <div class="page-sub">GPU 硬件健康 · ECC/Xid · 磁盘容量预测 · 容器异常 · 健康分</div>
    </div>

    <div class="panel">
      <div class="panel-title">
        <span>节点健康档案</span>
        <button class="refresh" @click="load">刷新</button>
      </div>
      <div v-if="nodes.length === 0" class="empty">暂无节点健康数据（节点心跳后约 1 分钟出现）</div>
      <table v-else class="tbl">
        <thead>
          <tr>
            <th>节点</th><th>健康分</th><th>GPU</th><th>ECC 累计</th>
            <th>最近 Xid</th><th>磁盘写满预测</th><th>命中规则</th><th>磁盘用量</th>
          </tr>
        </thead>
        <tbody>
          <tr v-for="n in nodes" :key="n.node_id" @click="toggle(n.node_id)" class="nrow">
            <td>
              <b>{{ n.hostname }}</b>
              <span class="dim"> · {{ n.node_id }}</span>
              <span v-if="!n.online" class="badge off">离线</span>
            </td>
            <td>
              <span class="score" :class="scoreCls(n.score)">{{ n.score }}</span>
            </td>
            <td class="dim">{{ n.gpu_name || '-' }}<template v-if="n.gpu_count > 1"> ×{{ n.gpu_count }}</template></td>
            <td :class="{ warn: n.ecc_total > 0 }">{{ n.ecc_total || '-' }}</td>
            <td>
              <span v-if="n.last_xid" class="err">{{ n.last_xid.detail }}</span>
              <span v-else class="dim">-</span>
            </td>
            <td>
              <template v-if="Object.keys(n.disk_eta).length">
                <div v-for="(h, m) in n.disk_eta" :key="m" :class="{ warn: h < 168 }">
                  {{ m }}：<b>{{ h < 72 ? h + ' 小时' : Math.round(h / 24) + ' 天' }}</b>
                </div>
              </template>
              <span v-else class="dim">-</span>
            </td>
            <td>
              <span v-if="n.hits?.length" class="hits-badge" :class="'sev-' + topSev(n.hits)">
                {{ n.hits.length }} 条命中
              </span>
              <span v-else-if="n.restarts_24h > 0" class="warn">{{ n.restarts_24h }} 次重启</span>
              <span v-else class="dim">-</span>
            </td>
            <td>
              <div v-for="d in n.disks.slice(0, 2)" :key="d.mount" class="disk-line">
                <span class="dim">{{ d.mount }}</span>
                <span class="bar"><i :style="{ width: d.used_pct + '%' }"
                   :class="{ hot: d.used_pct > 85 }"></i></span>
                <span>{{ d.used_pct }}%</span>
              </div>
            </td>
          </tr>
          <tr v-if="expanded[n.node_id]" :key="n.node_id + '-exp'" class="exp-row">
            <td colspan="8">
              <div v-if="n.hits?.length" class="hit-list">
                <div v-for="h in n.hits" :key="h.rule_id" class="hit-card" :class="'sev-' + h.severity">
                  <div class="hit-head">
                    <span class="sev-tag">{{ sevLabel(h.severity) }}</span>
                    <b>{{ h.name }}</b>
                    <span class="dim mono">{{ h.rule_id }}</span>
                    <span v-if="h.auto_fix" class="dim">· 可受控修复: {{ h.auto_fix }}</span>
                  </div>
                  <div class="hit-diag">{{ h.diagnosis }}</div>
                  <div class="hit-ev dim">证据：{{ h.evidence }}</div>
                  <div v-if="h.suggest_commands.length" class="hit-cmds">
                    <div v-for="(c, i) in h.suggest_commands" :key="i" class="cmd-line">
                      <code>{{ c }}</code>
                      <button class="copy-btn" @click.stop="copyCmd(c)">复制</button>
                    </div>
                  </div>
                </div>
              </div>
              <div v-if="hasForecast(n)" class="fc-block">
                <div class="fc-title dim">趋势预测</div>
                <div v-if="n.forecast.hardware_risk" class="fc-line" :class="'fc-' + n.forecast.hardware_risk.level">
                  硬件故障风险 <b>{{ ({ low:'低', medium:'中', high:'高' } as any)[n.forecast.hardware_risk.level] }}</b>
                  <span v-for="(r, i) in n.forecast.hardware_risk.reasons" :key="i" class="dim"> · {{ r }}</span>
                  <div v-if="n.forecast.hardware_risk.advice" class="dim fc-advice">{{ n.forecast.hardware_risk.advice }}</div>
                </div>
                <div v-if="n.forecast.disk_fill" class="fc-line">
                  <template v-for="(d, m) in n.forecast.disk_fill" :key="m">
                    磁盘 {{ m }} 预计 <b :class="{ warn: d.hours < 168 }">{{ fmtHours(d.hours) }}</b>后写满
                    <span class="dim">（+{{ d.slope_pct_day }}%/天 · {{ d.samples }} 样本）</span>
                  </template>
                </div>
                <div v-if="n.forecast.capacity" class="fc-line" :class="{ warn: n.forecast.capacity.urgent }">
                  容量：KV {{ n.forecast.capacity.kv_now }}%，按当前增速约 <b>{{ n.forecast.capacity.days }} 天</b>后触顶
                  <span v-if="n.forecast.capacity.urgent" class="err">（队列已积压 {{ n.forecast.capacity.queue_avg }}，建议提前加实例）</span>
                  <span v-else class="dim">（+{{ n.forecast.capacity.kv_slope_day }}%/天）</span>
                </div>
              </div>
              <div v-if="!n.hits?.length && !hasForecast(n)" class="dim">该节点当前无命中规则、无趋势预警</div>
            </td>
          </tr>
        </tbody>
      </table>
      <div class="foot-note dim">
        健康分扣分制：ECC 不可纠正 -40 / Retired Pages -10~-30 / 每个 Xid -15 / 崩溃循环 -25 / 磁盘将满 -5~-15。
        <template v-if="fts5 === false">当前环境 SQLite 无 FTS5，日志检索将降级为模糊匹配。</template>
      </div>
    </div>
  </div>
</template>

<script setup lang="ts">
import { onMounted, onUnmounted, ref } from 'vue'
import { api } from '../api/client'

const nodes = ref<any[]>([])
const fts5 = ref<boolean | null>(null)
const expanded = ref<Record<string, boolean>>({})
let timer: any = null

function scoreCls(s: number) {
  return s >= 90 ? 'good' : s >= 70 ? 'mid' : 'bad'
}
function toggle(id: string) { expanded.value[id] = !expanded.value[id] }
function topSev(hits: any[]) {
  const order = ['critical', 'high', 'medium', 'low']
  for (const s of order) if (hits.some(h => h.severity === s)) return s
  return 'low'
}
function sevLabel(s: string) {
  return ({ critical: '严重', high: '高', medium: '中', low: '低' } as any)[s] || s
}
function copyCmd(c: string) {
  navigator.clipboard?.writeText(c).catch(() => {})
}
function hasForecast(n: any) {
  return n.forecast && Object.keys(n.forecast).length > 0
}
function fmtHours(h: number) {
  return h < 72 ? Math.round(h) + ' 小时' : Math.round(h / 24) + ' 天'
}

async function load() {
  try {
    const d = await api('/api/ops/profile')
    nodes.value = d.nodes || []
    fts5.value = d.fts5
  } catch { /* 静默 */ }
}

onMounted(() => { load(); timer = setInterval(load, 15000) })
onUnmounted(() => clearInterval(timer))
</script>

<style scoped>
.tbl { width: 100%; border-collapse: collapse; font-size: 13px; }
.tbl th { text-align: left; color: var(--muted-foreground); font-weight: 500; font-size: 12px;
  padding: 8px 10px; border-bottom: 1px solid var(--border); }
.tbl td { padding: 10px; border-bottom: 1px solid var(--border); vertical-align: top; }
.dim { color: var(--muted-foreground); }
.score { font-size: 18px; font-weight: 700; font-variant-numeric: tabular-nums; }
.score.good { color: var(--green); } .score.mid { color: var(--amber); } .score.bad { color: var(--red); }
.warn { color: var(--amber); } .err { color: var(--red); }
.badge.off { color: var(--red); font-size: 11px; margin-left: 6px; }
.disk-line { display: flex; align-items: center; gap: 6px; }
.bar { width: 90px; height: 6px; background: var(--border); border-radius: 3px; display: inline-block; }
.bar i { display: block; height: 100%; background: var(--cyan); border-radius: 3px; }
.bar i.hot { background: var(--amber); }
.foot-note { margin-top: 12px; font-size: 12px; }
.nrow { cursor: pointer; }
.nrow:hover { background: color-mix(in srgb, var(--cyan) 6%, transparent); }
.hits-badge { font-size: 12px; padding: 2px 8px; border-radius: 8px; }
.hits-badge.sev-critical, .hit-card.sev-critical .sev-tag { background: rgba(255,77,106,.18); color: var(--red); }
.hits-badge.sev-high, .hit-card.sev-high .sev-tag { background: rgba(255,170,60,.15); color: var(--amber); }
.hits-badge.sev-medium, .hit-card.sev-medium .sev-tag { background: rgba(0,229,255,.12); color: var(--cyan); }
.hits-badge.sev-low, .hit-card.sev-low .sev-tag { background: var(--border); color: var(--muted-foreground); }
.exp-row td { background: color-mix(in srgb, var(--card) 60%, transparent); }
.hit-card { border: 1px solid var(--border); border-left-width: 3px; border-radius: 6px;
  padding: 10px 14px; margin: 8px 0; }
.hit-card.sev-critical { border-left-color: var(--red); }
.hit-card.sev-high { border-left-color: var(--amber); }
.hit-card.sev-medium { border-left-color: var(--cyan); }
.hit-card.sev-low { border-left-color: var(--border); }
.hit-head { display: flex; gap: 10px; align-items: baseline; flex-wrap: wrap; }
.sev-tag { font-size: 11px; padding: 1px 7px; border-radius: 6px; }
.hit-diag { margin: 8px 0 4px; line-height: 1.6; white-space: pre-wrap; }
.hit-ev { font-size: 12px; margin-bottom: 6px; }
.cmd-line { display: flex; align-items: center; gap: 8px; margin: 4px 0; }
.cmd-line code { background: var(--border); padding: 3px 8px; border-radius: 4px;
  font-size: 12px; flex: 1; overflow-x: auto; }
.copy-btn { font-size: 11px; padding: 2px 10px; border-radius: 4px; border: 1px solid var(--border);
  background: transparent; color: var(--muted-foreground); cursor: pointer; }
.copy-btn:hover { color: var(--cyan); border-color: var(--cyan); }
.mono { font-family: ui-monospace, monospace; font-size: 11px; }
.fc-block { border-top: 1px dashed var(--border); margin-top: 10px; padding-top: 8px; }
.fc-title { font-size: 12px; margin-bottom: 4px; }
.fc-line { font-size: 13px; margin: 4px 0; line-height: 1.6; }
.fc-line.fc-high b { color: var(--red); }
.fc-line.fc-medium b { color: var(--amber); }
.fc-advice { font-size: 12px; margin-top: 2px; }
</style>
