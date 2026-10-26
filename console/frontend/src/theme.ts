// 主题系统：dark（默认 HUD 深色）/ light（白底黑字）。
// 存 localStorage('hs_theme')；各页共用；系统设置 → 显示偏好切换。
export type ThemeName = 'dark' | 'light'

export const THEMES: { value: ThemeName; label: string }[] = [
  { value: 'dark', label: '默认（深色 HUD 科技风）' },
  { value: 'light', label: '浅色（白底黑字）' },
]

export function currentTheme(): ThemeName {
  return (localStorage.getItem('hs_theme') as ThemeName) || 'dark'
}

export function applyTheme(name: ThemeName): void {
  localStorage.setItem('hs_theme', name)
  document.documentElement.dataset.theme = name
}

// 应用启动即应用（防闪烁：在挂载前执行）
applyTheme(currentTheme())
