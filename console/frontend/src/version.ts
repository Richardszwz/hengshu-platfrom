// 前端统一版本信息：单一事实源 = 后端 config.platform_version（经 /api/settings）。
// 本文件的 FALLBACK 只在 API 未达时用（构建期常量，发版时与后端同步）。
// 运行时各组件一律 import { uiVersion } 并挂载时调 loadUiVersion() 一次。
import { ref } from 'vue'
import { api } from './api/client'

export const UI_VERSION_FALLBACK = '1.2.0'

const uiVersion = ref(UI_VERSION_FALLBACK)
let loaded = false

async function loadUiVersion(): Promise<void> {
  if (loaded) return
  loaded = true
  try {
    const d = await api.settingsGet()
    if (d?.platform_version) uiVersion.value = d.platform_version
  } catch { /* API 未达时用 FALLBACK */ }
}

export { uiVersion, loadUiVersion }
