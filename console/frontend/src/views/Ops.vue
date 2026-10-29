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
            <th>最近 Xid</th><th>磁盘写满预测</th><th>24h 异常</th><th>磁盘用量</th>
          </tr>
        </thead>
        <tbody>
          <tr v-for="n in nodes" :key="n.node_id">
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
            <td :class="{ warn: n.restarts_24h > 0 }">{{ n.restarts_24h || '-' }}</td>
            <td>
              <div v-for="d in n.disks.slice(0, 2)" :key="d.mount" class="disk-line">
                <span class="dim">{{ d.mount }}</span>
                <span class="bar"><i :style="{ width: d.used_pct + '%' }"
                   :class="{ hot: d.used_pct > 85 }"></i></span>
                <span>{{ d.used_pct }}%</span>
              </div>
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
let timer: any = null

function scoreCls(s: number) {
  return s >= 90 ? 'good' : s >= 70 ? 'mid' : 'bad'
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
</style>
