; 衡枢 HENGSHU 卸载钩子——客户既然卸载就清干净：
; 平台容器/镜像/安装目录/WebView 数据全清（cleanup.ps1 静默容错，无 docker 也能跑）
!macro NSIS_HOOK_PREUNINSTALL
  nsExec::ExecToLog 'powershell.exe -NoProfile -ExecutionPolicy Bypass -WindowStyle Hidden -File "$INSTDIR\resources\cleanup.ps1"'
!macroend
