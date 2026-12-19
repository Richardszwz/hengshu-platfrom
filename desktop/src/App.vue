<script setup lang="ts">
import { ref, onMounted, onUnmounted, nextTick } from 'vue'
import { invoke } from '@tauri-apps/api/core'
import { listen } from '@tauri-apps/api/event'

type DockerState = { installed: boolean; running: boolean; version: string }
type PlatformState = { running: boolean; version: string; services: Record<string, boolean> }

const mode = ref<'loading' | 'wizard' | 'launcher'>('loading')
const step = ref(0)           // 0 环境检测 1 安装配置 2 安装执行 3 完成
const docker = ref<DockerState>({ installed: false, running: false, version: '' })
const platform = ref<PlatformState>({ running: false, version: '', services: {} })

const installDir = ref('')
const source = ref('gitee')
const withImage = ref(false)
const logs = ref<string[]>([])
const installing = ref(false)
const installFailed = ref(false)
const dockerBusy = ref(false)
const isWindows = navigator.userAgent.includes('Windows')

async function dockerInstall() {
  dockerBusy.value = true
  logs.value = []
  await invoke('install_docker')
}
async function dockerStart() {
  dockerBusy.value = true
  logs.value = []
  await invoke('start_docker')
}

async function refreshDocker() {
  docker.value = await invoke('check_docker')
}
async function refreshPlatform() {
  platform.value = await invoke('check_platform')
}
async function boot() {
  await Promise.all([refreshDocker(), refreshPlatform()])
  installDir.value = await invoke('default_install_dir')
  if (platform.value.running) {
    // 已装平台：不显示向导，整窗直进主程序页面（控制台）
    await invoke('open_console')
    return
  }
  // 控制台没跑但有任一容器在 → 启动器（可一键拉起）；全无 → 安装向导
  const anySvc = Object.values(platform.value.services).some(Boolean)
  mode.value = anySvc ? 'launcher' : 'wizard'
  await invoke('show_main')
}

let unlisten: (() => void) | null = null
let unlistenDone: (() => void) | null = null

// docker/进度类日志折叠：同一对象的连续进度行（含 % 且首 token 相同）原地更新，
// 不追加刷屏（「镜像拉取日志铺满页面」的格式化）
function pushLog(line: string) {
  const L = logs.value
  const prev = L[L.length - 1]
  const tok = (s: string) => s.trim().split(/\s+/, 1)[0]
  if (prev !== undefined && line.includes('%') && prev.includes('%') && tok(line) === tok(prev)) {
    L[L.length - 1] = line
  } else {
    L.push(line)
  }
  if (L.length > 2000) L.splice(0, 500)
}
onMounted(async () => {
  unlisten = await listen<string>('install-log', async (e) => {
    pushLog(e.payload)
    await nextTick()
    const el = document.querySelector('.term')
    if (el) el.scrollTop = el.scrollHeight
  })
  await listen<number>('docker-install-done', async () => {
    dockerBusy.value = false
    await refreshDocker()
  })
  unlistenDone = await listen<number>('install-done', async (code) => {
    installing.value = false
    await refreshPlatform()
    if (code.payload === 0 && platform.value.running) {
      step.value = 3
    } else {
      installFailed.value = true
    }
  })
  boot()
})
onUnmounted(() => { unlisten?.(); unlistenDone?.() })

async function startInstall() {
  installing.value = true
  installFailed.value = false
  logs.value = []
  step.value = 2
  try {
    await invoke('run_install', {
      dir: installDir.value,
      source: source.value,
      withImage: withImage.value,
    })
  } catch (e) {
    logs.value.push(`\n[×] 安装启动失败: ${e}`)
    installing.value = false
    installFailed.value = true
  }
}

async function openConsole() {
  await invoke('open_console')
}
async function toggleServices(start: boolean) {
  await invoke('services_toggle', { start })
  await refreshPlatform()
}
function relog() { mode.value = 'wizard'; step.value = 0; refreshDocker() }
</script>

<template>
  <div class="main">
    <!-- 加载 -->
    <div v-if="mode === 'loading'" class="card" style="text-align:center;color:var(--muted)">
      检测环境中…
    </div>

    <!-- 启动器：平台已运行 -->
    <template v-if="mode === 'launcher'">
      <div class="hero">
        <img src="./assets/logo.png" class="hero-logo" alt="博菡衡枢" />
        <h1>衡枢 <em>HENGSHU</em></h1>
        <div class="ver">推理负载均衡平台 v{{ platform.version || '1.3.0' }} · 博菡信息科技</div>
      </div>
      <div class="card">
        <h3>服务状态（docker 容器）</h3>
        <div class="status-grid">
          <div class="status-cell" v-for="(up, name) in platform.services" :key="name">
            <div class="k">{{ name }}</div>
            <div class="v" :class="up ? 'ok' : 'err'">{{ up ? '运行中' : '停止' }}</div>
          </div>
        </div>
        <button class="btn big-open" @click="openConsole">打开控制台</button>
        <div class="actions" style="justify-content:center;margin-top:14px">
          <button class="btn ghost" @click="toggleServices(false)" v-if="platform.running">停止服务</button>
          <button class="btn ghost" @click="toggleServices(true)" v-else>启动服务</button>
          <button class="btn ghost" @click="relog">重新安装/修复</button>
        </div>
      </div>
    </template>

    <!-- 安装向导 -->
    <template v-if="mode === 'wizard'">
      <div class="steps">
        <div class="step" :class="{active: step===0, done: step>0}">① 环境检测</div>
        <div class="step" :class="{active: step===1, done: step>1}">② 安装配置</div>
        <div class="step" :class="{active: step===2, done: step>2}">③ 安装执行</div>
        <div class="step" :class="{active: step===3}">④ 完成</div>
      </div>

      <!-- ① 环境检测 -->
      <div class="card" v-if="step === 0">
        <h3>环境检测</h3>
        <div class="check-row">
          <span class="badge" :class="docker.installed ? 'ok' : 'err'">{{ docker.installed ? 'OK' : '缺失' }}</span>
          <span>Docker{{ docker.installed ? `（${docker.version || '已安装'}）` : ' 未安装' }}</span>
        </div>
        <div class="check-row" v-if="docker.installed">
          <span class="badge" :class="docker.running ? 'ok' : 'err'">{{ docker.running ? 'OK' : '未运行' }}</span>
          <span>Docker 守护进程{{ isWindows ? '（Docker Desktop）' : '' }}</span>
        </div>
        <div v-if="!docker.installed && !dockerBusy" style="margin-top:14px;color:var(--muted);font-size:13px;line-height:1.8">
          {{ isWindows
            ? '点击下方按钮自动下载 Docker Desktop 安装器（安装过程会弹 UAC 授权框，请允许）。'
            : '点击下方按钮一键安装 Docker（会弹出系统授权框，请输入密码允许）。' }}
        </div>
        <div v-if="docker.installed && !docker.running && !dockerBusy" style="margin-top:14px;color:var(--muted);font-size:13px;line-height:1.8">
          {{ isWindows ? 'Docker Desktop 未运行，点击下方按钮启动（首次初始化需 1-3 分钟）。' : 'docker 服务未运行，点击下方按钮启动（可能弹授权框）。' }}
        </div>
        <div class="term" v-if="logs.length && step === 0" style="height:180px;margin-top:12px">
          <div v-for="(l, i) in logs" :key="i" :class="{err: l.includes('[×]'), ok: l.includes('✓')}">{{ l }}</div>
        </div>
        <div class="actions">
          <button class="btn ghost" @click="refreshDocker" :disabled="dockerBusy">重新检测</button>
          <button class="btn ghost" v-if="!docker.installed" @click="dockerInstall" :disabled="dockerBusy">
            {{ dockerBusy ? '安装中…' : '安装 Docker' }}
          </button>
          <button class="btn ghost" v-else-if="!docker.running" @click="dockerStart" :disabled="dockerBusy">
            {{ dockerBusy ? '启动中…' : '启动 Docker' }}
          </button>
          <button class="btn" :disabled="!docker.running" @click="step = 1">下一步</button>
        </div>
      </div>

      <!-- ② 安装配置 -->
      <div class="card" v-if="step === 1">
        <h3>安装配置</h3>
        <label class="field">安装目录
          <input type="text" v-model="installDir" spellcheck="false" />
        </label>
        <label class="field">下载源
          <div class="radio-row">
            <label><input type="radio" value="gitee" v-model="source" /> Gitee（国内推荐，约 2MB/s）</label>
            <label><input type="radio" value="github" v-model="source" /> GitHub（海外）</label>
          </div>
        </label>
        <label class="check-line">
          <input type="checkbox" v-model="withImage" />
          同时安装图像服务镜像（约 13GB，跑文生图才需要，可装后再补）
        </label>
        <div class="actions">
          <button class="btn ghost" @click="step = 0">上一步</button>
          <button class="btn" @click="startInstall">开始安装</button>
        </div>
      </div>

      <!-- ③ 安装执行 -->
      <div class="card fill" v-if="step === 2">
        <h3>{{ installing ? '安装进行中…' : (installFailed ? '安装未成功' : '安装执行') }}</h3>
        <div class="term"><div v-for="(l, i) in logs" :key="i" :class="{err: l.includes('[×]'), ok: l.includes('安装完成')}">{{ l }}</div></div>
        <div class="actions" v-if="!installing">
          <button class="btn ghost" @click="step = 1">重新配置</button>
          <button class="btn" @click="startInstall">重试安装</button>
        </div>
      </div>

      <!-- ④ 完成 -->
      <div class="card" v-if="step === 3" style="text-align:center">
        <h1 style="font-size:22px;letter-spacing:3px;margin:12px 0">
          <span style="color:var(--ok)">✓</span> 安装完成
        </h1>
        <p style="color:var(--muted);font-size:13px;margin-bottom:16px">
          控制台已就绪。首次打开请用安装日志末尾打印的 admin 密码登录（也写入了 {{ installDir }}/.env）。<br/>
          License 页可查看机器指纹，发给供应商签发授权。
        </p>
        <button class="btn big-open" @click="openConsole">打开控制台</button>
      </div>
    </template>
  </div>

  <div class="brand-foot">苏州市博菡信息科技有限公司 · 博菡衡枢</div>
</template>
