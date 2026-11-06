<template>
  <AppLayout crumb-prefix="纳管" crumb-title="节点管理">
    <template #top-right>
      <button class="live-btn" @click="openLaunch()">▶ 启动模型</button>
      <button class="live-btn" @click="showAdd = !showAdd">{{ showAdd ? '收起' : '＋ 添加节点' }}</button>
    </template>

    <!-- 添加节点面板（P1 纳管链路：存凭证 → SSH 推送安装 → 心跳上线） -->
    <div v-if="showAdd" class="panel corner add-panel">
      <p class="p-title">SSH 纳管 · 推送安装 Agent</p>
      <div class="form-grid">
        <label>节点 ID<input v-model="form.node_id" placeholder="如 gpu-node-e（英文/数字/短横线）"></label>
        <label>主机地址<input v-model="form.hostname" placeholder="IP 或主机名"></label>
        <label>SSH 端口<input v-model.number="form.ssh_port" placeholder="22"></label>
        <label>SSH 用户<input v-model="form.username" placeholder="如 root / dgx"></label>
        <label>认证方式
          <select v-model="authType">
            <option value="private_key">私钥</option>
            <option value="password">密码</option>
          </select>
        </label>
        <label class="wide">{{ authType === 'password' ? '密码' : '私钥（PEM 全文）' }}
          <textarea v-model="credential" rows="4"
            :placeholder="authType === 'password' ? 'SSH 密码（提交后 AES-GCM 加密落库）' : '-----BEGIN OPENSSH PRIVATE KEY-----'"></textarea>
        </label>
      </div>
      <div class="add-actions">
        <button class="install-btn" :disabled="busy" @click="submit(true)">{{ busy ? '安装中…' : '存储凭证 + 推送安装' }}</button>
        <button class="store-btn" :disabled="busy" @click="submit(false)">仅存储凭证</button>
        <span class="hint">安装步骤实时写入集群事件流；完成后节点在 3 个心跳周期内自动上线</span>
      </div>
      <div v-if="installResult" class="install-result" :class="{ err: installResult.error }">
        <div v-for="(s, i) in installResult.steps || []" :key="i" class="step">
          <span class="mark" :class="s.includes('失败') || s.includes('ERROR') ? 'bad' : ''">{{ s.includes('失败') ? '✗' : '▸' }}</span>{{ s }}
        </div>
        <div v-if="installResult.error" class="err-line">✗ {{ installResult.error }}</div>
        <div v-else-if="installResult.docker" class="ok-line">✓ 已下发（目标机 Docker {{ installResult.docker }} / {{ installResult.arch }}），等待心跳上线</div>
      </div>
    </div>

    <!-- 节点列表 -->
    <div class="panel corner">
      <p class="p-title">已登记节点<span class="count">（{{ nodes.length }}）</span></p>
      <div class="tbl-wrap">
        <table>
          <thead>
            <tr>
              <th>节点 ID</th><th>主机</th><th>架构</th><th>GPU</th><th>状态</th>
              <th>实例</th><th>最近心跳</th><th>操作</th>
            </tr>
          </thead>
          <tbody>
            <template v-for="n in nodes" :key="n.node_id">
            <tr>
              <td class="id-cell">
                <button class="exp-btn" @click="toggleExpand(n.node_id)">{{ expanded.has(n.node_id) ? '▾' : '▸' }}</button>
                {{ n.node_id }}
              </td>
              <td>{{ n.hostname }} <span class="dim" v-if="n.hostname">:{{ n.ssh_port || 22 }}</span></td>
              <td class="mono">{{ n.arch || '—' }}</td>
              <td class="mono" :title="n.gpu_name">{{ n.gpu_count ? `${shortGpu(n.gpu_name)} ×${n.gpu_count}` : '—' }}</td>
              <td>
                <span class="st" :class="n.status === 'online' ? 'ok' : (n.status === 'pending' ? 'wait' : (n.status === 'stale' ? 'wait' : 'bad'))">
                  <i></i>{{ n.status === 'online' ? '在线' : (n.status === 'pending' ? '待上线' : (n.status === 'stale' ? '异常·老agent' : '离线')) }}
                </span>
              </td>
              <td class="mono link" @click="toggleExpand(n.node_id)">{{ n.instances ?? 0 }}</td>
              <td class="dim">{{ fmtAgo(n.last_seen) }}</td>
              <td>
                <button class="op" @click="reinstall(n)" :disabled="reinstalling === n.node_id">
                  {{ reinstalling === n.node_id ? '重装中…' : '重装' }}
                </button>
                <button v-if="n.status === 'online'" class="op warn" @click="stopAgent(n)">停止Agent</button>
                <button v-if="n.status === 'online'" class="op" @click="openNet(n)">网络设置</button>
                <button v-if="n.status === 'online'" class="op warn" @click="restartDocker(n)">重启Docker</button>
                <button class="op" @click="openConn(n)">改连接</button>
                <button class="op danger" @click="remove(n)">删除</button>
              </td>
            </tr>
            <!-- 展开：该节点的模型库 + 服务实例（监视 + 操作）；网卡清单移到「网络设置」对话框，不再铺满 -->
            <tr v-if="expanded.has(n.node_id)" class="svc-expand">
              <td colspan="7">
                <div class="nic-row" v-if="(modelInv[n.node_id] || []).length">
                  <span class="nic-chip" v-for="mdl in modelInv[n.node_id]" :key="mdl">{{ mdl }}</span>
                  <span class="dim" style="font-size:11px">本机模型库（/models）</span>
                </div>
                <table class="svc-sub" v-if="nodeServices(n.node_id).length">
                  <thead><tr><th>服务</th><th>框架</th><th>状态</th><th>GPU</th><th>TTFT</th><th>TOKENS/S</th><th>操作</th></tr></thead>
                  <tbody>
                    <template v-for="s in nodeServices(n.node_id)" :key="s.inst_id">
                    <tr>
                      <td><b>{{ s.model }}</b></td>
                      <td class="mono">{{ s.framework || '—' }}</td>
                      <td><span class="st" :class="s.status === 'running' ? 'ok' : (s.status === 'crashing' ? 'bad' : 'wait')">
                        <i></i>{{ s.status === 'running' ? '运行中' : (s.status === 'crashing' ? '崩溃循环' : '已停止') }}</span></td>
                      <td class="mono">{{ s.metrics?.m_gpu_util ?? '—' }}%</td>
                      <td class="mono">{{ s.metrics?.m_ttft ? Math.round(s.metrics.m_ttft) + 'ms' : '—' }}</td>
                      <td class="mono">{{ s.metrics?.m_tps ? Math.round(s.metrics.m_tps) : '—' }}</td>
                      <td>
                        <button class="op" @click="svcToggleLogs(s)">{{ svcLogs[s.inst_id] ? '收起日志' : '日志' }}</button>
                        <button v-if="s.status === 'running'" class="op warn" :disabled="svcBusy === s.inst_id" @click="svcStop(s)">停止</button>
                        <button v-else class="op go" :disabled="svcBusy === s.inst_id" @click="svcStart(s)">启动</button>
                        <button class="op danger" :disabled="svcBusy === s.inst_id" @click="svcDel(s)">删除</button>
                      </td>
                    </tr>
                    <tr v-if="svcLogs[s.inst_id]">
                      <td colspan="7"><pre class="svc-log">{{ svcLogs[s.inst_id].join('\n') }}</pre></td>
                    </tr>
                    </template>
                  </tbody>
                </table>
                <div v-else class="dim" style="padding:10px 4px">该节点暂无模型服务 — 点「启动服务」下发一个</div>
              </td>
            </tr>
            </template>
            <tr v-if="!nodes.length">
              <td colspan="7" class="empty">暂无节点 — 点击右上角「添加节点」开始纳管</td>
            </tr>
          </tbody>
        </table>
      </div>
      <p class="svc-dim">提示：删除仅清除登记与凭证；目标机上的 Agent 容器需 SSH 手动 docker rm -f hengshu-agent</p>
    </div>

    <!-- 多机网络 & NCCL 测试（RoCE） -->
    <div class="panel corner" style="margin-top:12px">
      <p class="p-title">多机网络 &amp; NCCL 测试<span class="count">（RoCE 链路 · 多机模型部署前置）</span></p>
      <div class="nccl-form">
        <label v-for="n in nodes.filter(x => x.status === 'online')" :key="n.node_id" class="nccl-node">
          <input type="checkbox" :checked="ncclSel.has(n.node_id)" @change="toggleNccl(n.node_id)" />
          {{ n.node_id }}<span class="dim"> {{ n.hostname }}</span>
          <select v-if="ncclSel.has(n.node_id)" v-model="ncclNics[n.node_id]" class="inp nccl-nic-sm">
            <option value="" disabled>选网卡</option>
            <option v-for="nc in (n.nics || []).filter((x: any) => x.up && x.ip)" :key="nc.name" :value="nc.name">
              {{ nc.name }} · {{ nc.ip }}</option>
          </select>
          <button v-if="ncclSel.has(n.node_id)" class="op" :disabled="ncclEnvBusy === n.node_id"
                  @click="deployNcclEnv(n.node_id)">
            {{ ncclEnvBusy === n.node_id ? '部署中…' : 'NCCL环境' }}</button>
        </label>
      </div>
      <div class="nccl-form">
        <button class="op" :disabled="!ncclReady || pingRunning" @click="runPing">
          {{ pingRunning ? 'Ping 测试中…' : '① 连通性测试（Ping）' }}</button>
        <button class="op" :disabled="ncclSel.size < 2 || meshRunning" @click="runMesh">
          {{ meshRunning ? '互通配置中…' : '② 节点免密互通' }}</button>
        <button class="op go" :disabled="ncclRunning || !ncclReady" @click="runNccl">
          {{ ncclRunning ? 'NCCL 测试执行中…' : '③ NCCL 测试' }}</button>
      </div>
      <div class="nccl-stack">
        <label class="nccl-lbl">附加环境变量
          <textarea v-model.trim="ncclEnvText" class="inp nccl-ta" rows="2" spellcheck="false"
                    placeholder="空格分隔：NCCL_IB_HCA=mlx5_0 NCCL_IB_GID_INDEX=3"></textarea>
        </label>
        <label class="nccl-lbl">运行命令<span class="dim">（留空 = 默认 torchrun all_reduce，每节点各起一个 rank；自定义命令只在 master 单点执行，mpirun 类跨机编排用它）</span>
          <textarea v-model.trim="ncclCmd" class="inp nccl-ta" rows="3" spellcheck="false"
                    placeholder="自定义测试指令（只在首个勾选节点执行）；可用 $RANK / $WORLD_SIZE / $MASTER_ADDR 环境变量"></textarea>
        </label>
      </div>
      <div v-if="pingResult" class="nccl-result" :class="{ bad: !pingResult.ok }">
        <div class="nccl-head">{{ pingResult.ok ? '✓ 链路互通' : '✗ 存在不通链路' }}</div>
        <div v-for="(p, i) in pingResult.pairs" :key="i" class="nccl-node-result">
          <span class="st" :class="p.ok && !p.loss_pct ? 'ok' : 'bad'"><i></i>{{ p.ok && !p.loss_pct ? '通' : '不通' }}</span>
          <b>{{ p.dir }}</b>
          <span class="dim">{{ p.ok ? `loss=${p.loss_pct}% rtt=${p.rtt_ms ?? '—'}ms` : (p.error || '') }}</span>
        </div>
      </div>
      <div v-if="meshResult" class="nccl-result" :class="{ bad: !meshResult.ok }">
        <div class="nccl-head">{{ meshResult.ok ? '✓ 免密互通完成：' + meshResult.meshed.join(' ↔ ') : '✗ 部分失败' }}</div>
        <div v-for="(err, nid) in meshResult.errors" :key="nid" class="dim">{{ nid }}: {{ err }}</div>
      </div>
      <div v-if="ncclResult" class="nccl-result" :class="{ bad: !ncclResult.ok }">
        <div class="nccl-head">
          {{ ncclResult.ok ? '✓' : '✗' }} master {{ ncclResult.master }}({{ ncclResult.master_ip }})
          <b v-if="ncclResult.bandwidth" style="color:var(--cyan)">{{ ncclResult.bandwidth }}</b>
        </div>
        <div v-for="r in ncclResult.results" :key="r.node" class="nccl-node-result">
          <span v-if="r.skipped" class="st"><i></i>由 master 编排</span>
          <span v-else class="st" :class="r.ok ? 'ok' : 'bad'"><i></i>{{ r.ok ? '通过' : '失败' }}</span>
          <b>{{ r.node }}</b> <span class="dim">{{ r.nic }} · {{ r.ip }}</span>
          <pre v-if="!r.ok || ncclResult.single_cmd" class="svc-log">{{ (r.tail || []).join('\n') }}</pre>
        </div>
      </div>
      <p class="svc-dim">流程：选节点选网卡 → ① ping 验证所选网卡互通 → ② 免密互通（节点间 ssh 免密）→ ③ NCCL all_reduce（数据面 RoCE，NCCL_IB_* 在环境变量框配）。NCCL环境按钮=镜像就位+torch/nccl 自检。</p>
    </div>

    <!-- 网络设置对话框（节点行触发） -->
    <div class="mask" :class="{ on: netOpen }" @click="netOpen = false"></div>
    <div class="launch-dialog panel wide" :class="{ open: netOpen }">
      <div class="p-title">网络设置 <span class="sub">{{ netNode?.node_id }} · 网卡配置（RoCE 链路）</span></div>
      <div class="launch-body">
        <table class="svc-sub" v-if="netNics.length">
          <thead><tr><th>网卡</th><th>IP</th><th>速率</th><th>状态</th><th>配置</th></tr></thead>
          <tbody>
            <tr v-for="nc in netNics" :key="nc.name">
              <td class="mono"><b>{{ nc.name }}</b></td>
              <td class="mono">{{ nc.ip || '—' }}</td>
              <td class="mono">{{ nc.speed ? nc.speed + 'Mb' : '—' }}</td>
              <td><span class="st" :class="nc.up ? 'ok' : 'bad'"><i></i>{{ nc.up ? 'UP' : 'DOWN' }}</span></td>
              <td>
                <input v-model.trim="nicIps[nc.name]" class="inp nic-ip-inp" placeholder="IP/前缀，如 10.0.0.5/24" />
                <button class="op go" :disabled="nicBusy" @click="applyNic(nc.name, true)">设IP并启用</button>
                <button class="op" :disabled="nicBusy" @click="applyNic(nc.name, false, true)">仅设IP</button>
                <button class="op" :disabled="nicBusy" @click="toggleNic(nc)">{{ nc.up ? '停用' : '启用' }}</button>
              </td>
            </tr>
          </tbody>
        </table>
        <div v-else class="dim">网卡信息加载中…</div>
        <p v-if="netMsg" class="err" :style="netMsg.startsWith('✓') ? 'color:var(--green)' : ''">{{ netMsg }}</p>
      </div>
      <div class="launch-foot">
        <button class="mini-btn" @click="refreshNet">刷新</button>
        <button class="mini-btn" @click="netOpen = false">关闭</button>
      </div>
    </div>

    <!-- 启动模型对话框（顶部按钮：tab 化——参数/节点/网络） -->
    <div class="mask" :class="{ on: launchOpen }" @click="launchOpen = false"></div>
    <div class="launch-dialog panel wide" :class="{ open: launchOpen }">
      <div class="p-title">启动模型服务
        <span class="sub">已勾选 {{ launchNodes.size }} 节点{{ launchNodes.size > 1 ? `（TP×${launchNodes.size} 跨机并行）` : '' }} · 先选节点与网卡，再填镜像/命令/环境/挂载</span>
      </div>
      <div class="launch-body">
        <!-- 节点与接口（行式部署卡） -->
        <p class="sec-label">节点与接口</p>
        <p class="dim" style="font-size:11px;margin:0 0 6px">
          勾选节点；为每节点选 <b>API 接口 IP</b>（对外服务的入口 IP，缺省=管理 IP）
          与 <b>互联接口</b>（TP / 模型分发链路网卡）。多选时自动按"API=管理 IP"的节点做 master。
        </p>
        <table class="deploy-tbl compact">
          <thead><tr>
            <th style="width:34px"><input type="checkbox"
              :checked="onlineNodes.length > 0 && onlineNodes.every(n => launchNodes.has(n.node_id))"
              :indeterminate.prop="onlineNodes.some(n => launchNodes.has(n.node_id)) && !onlineNodes.every(n => launchNodes.has(n.node_id))"
              @change="toggleAllNodes" /></th>
            <th>节点 ID</th><th style="width:60px">状态</th>
            <th style="width:180px">API 接口 IP</th>
            <th style="width:180px">互联接口</th>
            <th>主机 / 架构</th>
          </tr></thead>
          <tbody>
            <tr v-for="n in nodes" :key="n.node_id"
                :class="{ 'is-offline': n.status !== 'online', 'is-checked': launchNodes.has(n.node_id) }">
              <td><input type="checkbox" :disabled="n.status !== 'online'"
                     :checked="launchNodes.has(n.node_id)" @change="toggleLaunchNode(n)" /></td>
              <td><b>{{ n.node_id }}</b></td>
              <td><span class="st" :class="n.status === 'online' ? 'ok' : (n.status === 'pending' ? 'wait' : (n.status === 'stale' ? 'wait' : 'bad'))">
                <i></i>{{ n.status === 'online' ? '在线' : (n.status === 'pending' ? '待上线' : (n.status === 'stale' ? '异常·老agent' : '离线')) }}</span></td>
              <td>
                <select v-if="n.status === 'online' && (n.nics||[]).length"
                        v-model="apiIps[n.node_id]" class="inp row-inp">
                  <option v-for="nc in (n.nics || []).filter(x => x.up && x.ip)" :key="nc.name" :value="nc.ip">
                    {{ nc.name }} · {{ nc.ip }}
                  </option>
                </select>
                <span v-else class="dim" style="font-size:11px">无可用 IP</span>
              </td>
              <td>
                <select v-if="n.status === 'online' && (n.nics||[]).length"
                        v-model="linkNics[n.node_id]" class="inp row-inp">
                  <option v-for="nc in (n.nics || []).filter(x => x.up && x.ip)" :key="nc.name" :value="nc.name">
                    {{ nc.name }} · {{ nc.ip }}
                  </option>
                </select>
                <span v-else class="dim" style="font-size:11px">无可用网卡</span>
              </td>
              <td>
                {{ n.hostname }}<span class="dim" v-if="n.hostname">:{{ n.ssh_port || 22 }}</span>
                <span class="mono dim" v-if="n.arch"> · {{ n.arch }}</span>
              </td>
            </tr>
            <tr v-if="!nodes.length"><td colspan="6" class="empty">暂无节点 — 右上角「添加节点」先纳管</td></tr>
          </tbody>
        </table>

        <!-- 多机并行策略（≥2 节点时显示） -->
        <div v-if="launchNodes.size > 1" class="pp-panel">
          <p class="sec-label">多机并行策略（Ray 集群）</p>
          <label class="pp-opt">
            <input type="radio" value="pp" v-model="launch.strategy" />
            <span><b>流水线并行 PP×{{ launchNodes.size }}</b>（推荐）——层间切分，节点间仅传激活值；
              无 NVLink 的以太网/RoCE 互联场景通信量最小（vllm 官方推荐）</span>
          </label>
          <label class="pp-opt">
            <input type="radio" value="tp" v-model="launch.strategy" />
            <span><b>张量并行 TP×{{ launchNodes.size }}</b>——层内切分，节点间高频交换中间张量；
              仅在高速互联（RoCE/IB 实测达标）时选</span>
          </label>
          <label class="pp-opt">
            <input type="checkbox" v-model="launch.precheck" />
            <span>启动前 NCCL 互通自检（先跑 all_reduce 测试，不过则不进入启动流程）</span>
          </label>
          <p class="dim" style="font-size:11px;margin:4px 0 0">
            要求：各节点 GPU 卡数一致（心跳自动校验）；模型经分发链路确保各节点同名目录就绪；
            master（API 入口）= 勾选列表首个节点。</p>
        </div>

        <!-- 参数 -->
        <p class="sec-label" style="margin-top:14px">参数</p>
        <label>服务/模型名 <input v-model.trim="launch.name" class="inp" placeholder="如 Qwen3-8B" /></label>
        <label>镜像 <input v-model.trim="launch.image" class="inp" placeholder="docker.1ms.run/vllm/vllm-openai:latest（docker.io 不通就走镜像站前缀；arm64 节点填 GB10/Jetson 兼容镜像）" /></label>
        <label>启动命令 <input v-model.trim="launch.start_cmd" class="inp mono-inp"
          placeholder="vllm serve /models/qwen --port {port} --served-model-name Qwen3-8B" /></label>
        <label>服务端口 <input v-model.number="launch.port" class="inp" type="number" placeholder="8100" /></label>
        <label>服务类型 <select v-model="launch.kind" class="inp">
          <option value="chat">LLM 对话（OpenAI /v1/chat/completions）</option>
          <option value="embedding">Embedding（/v1/embeddings）</option>
          <option value="image">图像生成（OpenAI /v1/images/generations 兼容框架）</option>
          <option value="custom">自定义框架（只纳管监控，不进路由池）</option>
        </select></label>
        <label v-if="launch.kind === 'custom'">健康探测路径
          <input v-model.trim="launch.health_path" class="inp" placeholder="留空= / ；如 ComfyUI 用 /system_stats" /></label>
        <label v-if="launch.kind === 'chat'">路由档位（HSE）<select v-model="launch.tier" class="inp">
          <option value="">不分档</option>
          <option value="fast">fast（快/小模型）</option>
          <option value="medium">medium</option>
          <option value="strong">strong（强/大模型）</option>
        </select></label>
        <label>环境变量（每行 KEY=VALUE）<textarea v-model="launch.envText" class="inp env-inp" rows="3"
          placeholder="HF_ENDPOINT=https://hf-mirror.com"></textarea></label>
        <label>卷挂载（每行 宿主机路径:容器路径[:ro]，模型权重必配）<textarea v-model="launch.volText" class="inp env-inp" rows="2"
          placeholder="/data/models:/models:ro"></textarea></label>
        <p v-if="launchError" class="err">{{ launchError }}</p>
        <div v-for="(r, i) in launchResults" :key="i" class="dim" style="font-size:12px">{{ r }}</div>
      </div>
      <div class="launch-foot">
        <button class="mini-btn" @click="launchOpen = false">取消</button>
        <button class="mini-btn go" :disabled="launchBusy" @click="submitLaunch">{{ launchBusy ? '下发中…' : (launchNodes.size > 1 ? `启动（TP×${launchNodes.size}）` : '启动') }}</button>
      </div>
    </div>

    <!-- 改连接对话框 -->
    <div class="mask" :class="{ on: connOpen }" @click="connOpen = false"></div>
    <div class="launch-dialog panel" :class="{ open: connOpen }">
      <div class="p-title">修改连接 <span class="sub">{{ conn.node_id }} · SSH</span></div>
      <div class="launch-body">
        <label>主机地址（IP/主机名）<input v-model.trim="conn.hostname" class="inp" /></label>
        <label>SSH 端口 <input v-model.number="conn.ssh_port" class="inp" type="number" /></label>
        <label>SSH 用户 <input v-model.trim="conn.username" class="inp" /></label>
        <label>模型根挂载 <input v-model.trim="conn.models_mount" class="inp"
               placeholder="/home/models:/models:ro（留空=按 SSH 用户推导 /home/<user>/models）" /></label>
        <label>共享内存 --shm-size <input v-model.trim="conn.agent_shm_size" class="inp"
               placeholder="默认 8g（多卡 TP/大模型 NCCL 需要；格式 8g / 2048m）" /></label>
        <label>新密码 / 私钥（留空 = 不换凭证）
          <textarea v-model="conn.secret" class="inp env-inp" rows="2" placeholder="留空保持不变"></textarea></label>
        <p v-if="connError" class="err">{{ connError }}</p>
      </div>
      <div class="launch-foot">
        <button class="mini-btn" @click="connOpen = false">取消</button>
        <button class="mini-btn" style="color:var(--amber)" title="重装系统/换网卡后指纹变更时重置，下次连接重新记录"
                @click="resetFp">重置指纹</button>
        <button class="mini-btn go" :disabled="connBusy" @click="submitConn">{{ connBusy ? '保存中…' : '保存' }}</button>
      </div>
    </div>
  </AppLayout>
</template>

<script setup lang="ts">
import { onMounted, onUnmounted, reactive, ref, watch, computed } from 'vue'
import { api } from '../api/client'
import AppLayout from '../components/AppLayout.vue'

const nodes = ref<any[]>([])
const services = ref<any[]>([])            // 全量服务实例（按节点分组展示在展开行）
const modelInv = ref<Record<string, string[]>>({})  // 节点 → 本机模型目录（/models）
const expanded = ref<Set<string>>(new Set())  // 展开的节点
const svcLogs = ref<Record<string, string[]>>({})  // inst_id → 日志行
const svcBusy = ref('')
const showAdd = ref(false)
const busy = ref(false)
const installResult = ref<any>(null)
const authType = ref<'private_key' | 'password'>('private_key')
const credential = ref('')
let timer = 0

const form = ref({ node_id: '', hostname: '', ssh_port: 22, username: 'root' })

function fmtAgo(ts?: number) {
  if (!ts) return '—'
  const s = Math.max(0, Math.floor(Date.now() / 1000) - ts)
  if (s < 5) return '刚刚'
  if (s < 60) return `${s}s 前`
  return `${Math.floor(s / 60)}m${s % 60}s 前`
}

async function refresh() {
  try {
    const d = await api.nodes()
    nodes.value = d.nodes || []
    const sd = await api.services()
    services.value = sd.services || []
    // 模型清单走 Agent 实扫较慢，不阻塞节点刷新
    api.modelsInventory().then((mi: any) => { modelInv.value = mi.inventory || {} }).catch(() => {})
  } catch (e) { console.error(e) }
}

/* ---------- 节点展开：模型服务监视+操作 ---------- */
function nodeServices(nid: string) {
  return services.value.filter((s: any) => s.node === nid)
}
function toggleExpand(nid: string) {
  const s = new Set(expanded.value)
  if (s.has(nid)) s.delete(nid); else s.add(nid)
  expanded.value = s
}
async function svcStop(s: any) {
  svcBusy.value = s.inst_id
  try { await api.stopService(s.node, s.model) } finally { svcBusy.value = '' }
  refresh()
}
async function svcStart(s: any) {
  svcBusy.value = s.inst_id
  try { await api.startService(s.node, s.model) } finally { svcBusy.value = '' }
  setTimeout(refresh, 3000)  // 受理制：容器异步拉起
}
async function svcDel(s: any) {
  if (!confirm(`删除服务 ${s.model} @ ${s.node}？`)) return
  svcBusy.value = s.inst_id
  try { await api.deleteService(s.node, s.model) } finally { svcBusy.value = '' }
  refresh()
}
async function svcToggleLogs(s: any) {
  if (svcLogs.value[s.inst_id]) {
    const m = { ...svcLogs.value }; delete m[s.inst_id]; svcLogs.value = m
    return
  }
  const d = await api.serviceLogs(s.node, s.model, 60)
  svcLogs.value = { ...svcLogs.value, [s.inst_id]: d.lines || [] }
}

function payload() {
  return {
    node_id: form.value.node_id,
    hostname: form.value.hostname,
    ssh_port: form.value.ssh_port || 22,
    username: form.value.username,
    password: authType.value === 'password' ? credential.value : undefined,
    private_key: authType.value === 'private_key' ? credential.value : undefined
  }
}

async function submit(install: boolean) {
  if (!form.value.node_id || !form.value.hostname || !credential.value) {
    installResult.value = { error: '节点 ID / 主机 / 凭证均为必填', steps: [] }
    return
  }
  busy.value = true
  installResult.value = null
  try {
    await api.addNode(payload())
    if (install) {
      installResult.value = await api.installNode(form.value.node_id, payload())
    } else {
      installResult.value = { steps: ['凭证已加密存储'], ok: true }
    }
    refresh()
  } catch (e: any) {
    installResult.value = { error: e?.response?.data?.detail || String(e), steps: [] }
  } finally {
    busy.value = false
  }
}

async function remove(n: any) {
  if (!confirm(`删除节点 ${n.node_id}？\n将 SSH 到真机清理所有 hengshu 相关容器（hs-*/hengshu-*）与数据卷，还原真机状态；离线节点清理会失败并在事件流提示，需人工检查。`)) return
  try {
    const d = await api.removeNode(n.node_id)
    const cleaned = d.cleanup?.cleaned?.length ? `已清理容器：${d.cleanup.cleaned.join('、')}` : ''
    const errs = d.cleanup?.errors?.length ? `\n⚠ 清理异常：${d.cleanup.errors.join('；')}` : ''
    alert(`${d.msg}${cleaned ? '\n' + cleaned : ''}${errs}`)
  } catch (e: any) {
    const msg = e?.response?.data?.detail || e?.message || '删除失败'
    alert(msg)
  }
  refresh()
}

async function restartDocker(n: any) {
  if (!confirm(`重启 ${n.node_id} 的 Docker 守护进程？\n该节点上所有容器（含模型服务与 Agent）将短暂中断，带重启策略的容器会自动回场。`)) return
  try {
    await api.restartDocker(n.node_id)
  } catch (e: any) {
    alert(e?.response?.data?.detail || e?.message || '重启指令下发失败')
  }
  refresh()
}

async function stopAgent(n: any) {
  if (!confirm(`远程停止 ${n.node_id} 的 Agent？\n容器将被删除（防自动重启），节点转离线后才能删除登记。`)) return
  try {
    const d = await api.stopAgent(n.node_id)
    alert(`已下发停止指令：${d.note || d.container || 'OK'}\n约 15 秒后节点转离线。`)
  } catch (e: any) {
    alert(e?.response?.data?.detail || e?.message || '停止失败')
  }
  refresh()
}

/* ---------- 改连接对话框 ---------- */
const connOpen = ref(false)
const connBusy = ref(false)
const connError = ref('')
const conn = reactive({ node_id: '', hostname: '', ssh_port: 22, username: '', secret: '', models_mount: '', agent_shm_size: '' })

function openConn(n: any) {
  conn.node_id = n.node_id
  conn.hostname = n.ssh_host || n.hostname || ''
  conn.ssh_port = n.ssh_port || 22
  conn.username = n.ssh_user || ''
  conn.models_mount = n.models_mount || ''
  conn.agent_shm_size = n.agent_shm_size || ''
  conn.secret = ''
  connError.value = ''
  connOpen.value = true
}

async function submitConn() {
  connError.value = ''
  if (!conn.hostname || !conn.username) { connError.value = '主机地址/SSH 用户必填'; return }
  connBusy.value = true
  try {
    const payload: any = { hostname: conn.hostname, ssh_port: conn.ssh_port, username: conn.username,
                           models_mount: conn.models_mount, agent_shm_size: conn.agent_shm_size }
    const sec = conn.secret.trim()
    if (sec) {
      if (sec.includes('PRIVATE KEY')) payload.private_key = sec
      else payload.password = sec
    }
    await api.updateConn(conn.node_id, payload)
    connOpen.value = false
    refresh()
  } catch (e: any) {
    connError.value = e?.response?.data?.detail || '保存失败'
  } finally { connBusy.value = false }
}

/* ---------- 重装（复用已存连接信息+凭证，后端回退） ---------- */
const reinstalling = ref('')

async function reinstall(n: any) {
  if (!confirm(`重装 ${n.node_id}？将停掉旧 Agent 容器并用 dist/ 最新镜像重建（复用已存凭证，无需重填密码）`)) return
  reinstalling.value = n.node_id
  try {
    const d = await api.installNode(n.node_id, { node_id: n.node_id })
    if (d.status === 'ERR' || d.error) {
      alert(`重装失败：${d.msg || d.error}`)
    } else {
      alert('重装已下发，等待节点心跳回来（约 30 秒）')
    }
  } catch (e: any) {
    alert(e?.response?.data?.detail || e?.message || '重装失败')
  } finally {
    reinstalling.value = ''
  }
  refresh()
}

/* ---------- 启动服务对话框（入口在节点行） ---------- */
const launchOpen = ref(false)
const launchBusy = ref(false)
const launchError = ref('')
const launch = reactive({ node: '', name: '', image: 'docker.1ms.run/vllm/vllm-openai:latest', start_cmd: '', port: 8100, tier: '', kind: 'chat', health_path: '', envText: '', volText: '', strategy: 'pp', precheck: false })
const launchNodes = ref<Set<string>>(new Set())      // 勾选的多机部署节点
const launchNics = ref<Record<string, string>>({})   // 节点 → NCCL/TP 链路网卡名
const launchResults = ref<string[]>([])              // 启动下发结果行
const apiIps = ref<Record<string, string>>({})    // 节点 → 选中的服务入口 IP
const linkNics = ref<Record<string, string>>({})  // 节点 → 互联用网卡名
const nodeSpecs = ref<any[]>([])  // 当前节点历史启动模板

// GPU 型号缩短显示（表格列宽有限，全称放 title 悬浮）
const shortGpu = (name: string) => (name || '')
  .replace(/^NVIDIA\s+(GeForce\s+)?/i, '').replace(/\s+V2$/, '').trim() || 'GPU'

/* ---------- 网络设置对话框（节点行触发） ---------- */
const netOpen = ref(false)
const netNode = ref<any>(null)
const netNics = ref<any[]>([])
const nicIps = ref<Record<string, string>>({})
const nicBusy = ref(false)
const netMsg = ref('')

function openNet(n: any) {
  netNode.value = n
  netNics.value = n.nics || []
  nicIps.value = Object.fromEntries((n.nics || []).map((x: any) => [x.name, x.ip ? x.ip + '/24' : '']))
  netMsg.value = ''
  netOpen.value = true
}

async function refreshNet() {
  await refresh()
  const n = nodes.value.find((x: any) => x.node_id === netNode.value?.node_id)
  if (n) netNics.value = n.nics || []
}

async function applyNic(name: string, bringUp: boolean, ipOnly = false) {
  const ip = nicIps.value[name]
  if (!ip) { netMsg.value = `✗ ${name} 请先填 IP/前缀`; return }
  nicBusy.value = true
  netMsg.value = ''
  try {
    const d = await api.setNic(netNode.value.node_id,
      { name, ip_cidr: ip, up: ipOnly ? null : (bringUp || null) })
    if (d.ok) {
      netNics.value = d.nics
      netMsg.value = `✓ ${name} 已配置 ${ip}`
      refresh()  // 心跳里的网卡清单下一轮刷新
    } else {
      netMsg.value = `✗ ${name} 配置失败：${d.error}`
    }
  } catch (e: any) {
    netMsg.value = `✗ ${e?.response?.data?.detail || e}`
  } finally {
    nicBusy.value = false
  }
}

async function toggleNic(nc: any) {
  nicBusy.value = true
  netMsg.value = ''
  try {
    const d = await api.setNic(netNode.value.node_id, { name: nc.name, up: !nc.up })
    if (d.ok) { netNics.value = d.nics; netMsg.value = `✓ ${nc.name} 已${nc.up ? '停用' : '启用'}`; refresh() }
    else netMsg.value = `✗ ${d.error}`
  } catch (e: any) {
    netMsg.value = `✗ ${e?.response?.data?.detail || e}`
  } finally {
    nicBusy.value = false
  }
}

/* ---------- NCCL 多机网络测试 ---------- */
const ncclSel = ref<Set<string>>(new Set())
const ncclNics = ref<Record<string, string>>({})  // 节点 → 网卡名（异名双网口各自选）
const ncclRunning = ref(false)
const ncclResult = ref<any>(null)

const ncclReady = computed(() =>
  ncclSel.value.size >= 2 && [...ncclSel.value].every(nid => ncclNics.value[nid]))

const pingRunning = ref(false)
const pingResult = ref<any>(null)
const meshRunning = ref(false)
const meshResult = ref<any>(null)
const ncclCmd = ref('')
const ncclEnvText = ref('')
const ncclEnvBusy = ref('')

async function runPing() {
  pingRunning.value = true
  pingResult.value = null
  try {
    pingResult.value = await api.netTest({ nodes: [...ncclSel.value], nics: ncclNics.value })
  } catch (e: any) {
    pingResult.value = { ok: false, pairs: [], error: e?.response?.data?.detail || String(e) }
  } finally {
    pingRunning.value = false
  }
}

async function runMesh() {
  meshRunning.value = true
  meshResult.value = null
  try {
    meshResult.value = await api.sshMesh({ nodes: [...ncclSel.value] })
  } catch (e: any) {
    meshResult.value = { ok: false, errors: { '': e?.response?.data?.detail || String(e) } }
  } finally {
    meshRunning.value = false
  }
}

async function deployNcclEnv(nid: string) {
  ncclEnvBusy.value = nid
  try {
    const d = await api.ncclEnv(nid)
    alert(d.ok ? `✓ ${nid} NCCL 环境就绪：${d.detail}` : `✗ ${nid} 部署失败：${d.error}`)
  } catch (e: any) {
    alert(`✗ ${nid} 部署失败：${e?.response?.data?.detail || e}`)
  } finally {
    ncclEnvBusy.value = ''
  }
}

function toggleNccl(nid: string) {
  const s = new Set(ncclSel.value)
  if (s.has(nid)) {
    s.delete(nid)
    const m = { ...ncclNics.value }; delete m[nid]; ncclNics.value = m
  } else {
    s.add(nid)
    // 默认选该节点第一张 up 网卡
    const n = nodes.value.find((x: any) => x.node_id === nid)
    const firstUp = (n?.nics || []).find((x: any) => x.up)
    if (firstUp && !ncclNics.value[nid]) ncclNics.value = { ...ncclNics.value, [nid]: firstUp.name }
  }
  ncclSel.value = s
}

async function runNccl() {
  ncclRunning.value = true
  ncclResult.value = null
  const env: Record<string, string> = {}
  for (const kv of ncclEnvText.value.split(/\s+/).filter(Boolean)) {
    const i = kv.indexOf('=')
    if (i > 0) env[kv.slice(0, i)] = kv.slice(i + 1)
  }
  try {
    ncclResult.value = await api.ncclTest({
      nodes: [...ncclSel.value], nics: ncclNics.value, cmd: ncclCmd.value, env })
  } catch (e: any) {
    ncclResult.value = { ok: false, results: [],
                         bandwidth: '', error: e?.response?.data?.detail || String(e) }
  } finally {
    ncclRunning.value = false
  }
}

function openLaunch(n?: any) {
  launchNodes.value = n ? new Set([n.node_id]) : new Set()
  if (n?.models_mount) launch.volText = n.models_mount
  launchError.value = ''
  launchResults.value = []
  launchOpen.value = true
  // 拉取全部在线节点历史启动模板（同名模型自动回填）
  const online = nodes.value.filter((x: any) => x.status === 'online')
  Promise.all(online.map((x: any) => api.serviceSpecs(x.node_id).catch(() => ({ specs: [] }))))
    .then((rs: any[]) => { nodeSpecs.value = rs.flatMap((d: any) => d.specs || []) })
  // 用行内已选：API IP/互联网卡已在表头下拉预设；此处只需把每行可用首项作为初值
  const apis: Record<string, string> = {}
  const links: Record<string, string> = {}
  for (const n of online) {
    const first = (n.nics || []).find((x: any) => x.up && x.ip)
    if (first) {
      apis[n.node_id] = n.ssh_host || first.ip   // 默认 API = 管理 IP（与旧行为兼容）
      links[n.node_id] = first.name              // 互联 = 第一张可用网卡
    }
  }
  apiIps.value = apis
  linkNics.value = links
}

// 选中节点中：API IP 是管理 IP 那个 = master（= TP 入口/推理服务所在）
const masterNode = () => {
  for (const nid of launchNodes.value) {
    const n = nodes.value.find((x: any) => x.node_id === nid)
    if (n && apiIps.value[nid] === n.ssh_host) return nid
  }
  return [...launchNodes.value][0]  // 没匹配就取首个勾选
}
const otherSelected = () => [...launchNodes.value].filter(nid => nid !== masterNode())

function toggleAllNodes() {
  const online = nodes.value.filter((x: any) => x.status === 'online')
  const allSel = online.every((n: any) => launchNodes.value.has(n.node_id))
  const s = new Set(launchNodes.value)
  online.forEach((n: any) => allSel ? s.delete(n.node_id) : s.add(n.node_id))
  launchNodes.value = s
}

const onlineNodes = computed(() => nodes.value.filter((x: any) => x.status === 'online'))

async function publishApi(n: any) {
  // 把当前 apiIps 选择落盘为节点 conn.host（= 平台统一 agent_addr 也跟着改）
  const ip = apiIps.value[n.node_id]
  if (!ip) return
  try {
    await api.updateConn(n.node_id, { hostname: n.hostname,
                                     ssh_port: n.ssh_port || 22,
                                     username: n.ssh_user || n.username,
                                     password: '' })
    await model_dist_emit('info', `发布 API 入口已切到 ${n.node_id} ${ip}（Agent 重装后生效）`)
    refresh()
  } catch (e: any) {
    alert(`发布失败：${e?.response?.data?.detail || e}`)
  }
}

// 后端服务事件触发已经在 app._push_event 里实现（节点系统日志+集群事件流双写）
// 这里只是 UI 侧的快捷入口：写一条 INFO 提示；如需深度耦合可改为调专用 API
async function model_dist_emit(_lvl: string, _msg: string) { /* 占位：事件已走 Agent 端点 */ }

function toggleLaunchNode(n: any) {
  const s = new Set(launchNodes.value)
  if (s.has(n.node_id)) {
    s.delete(n.node_id)
    const m = { ...launchNics.value }; delete m[n.node_id]; launchNics.value = m
    const lk = { ...linkNics.value }; delete lk[n.node_id]; linkNics.value = lk
    const ap = { ...apiIps.value }; delete ap[n.node_id]; apiIps.value = ap
  } else {
    s.add(n.node_id)
    if (!launch.volText && n.models_mount) launch.volText = n.models_mount
    const firstUp = (n.nics || []).find((x: any) => x.up && x.ip)
    if (firstUp) {
      if (!launchNics.value[n.node_id])
        launchNics.value = { ...launchNics.value, [n.node_id]: firstUp.name }
      if (!linkNics.value[n.node_id])
        linkNics.value = { ...linkNics.value, [n.node_id]: firstUp.name }
      if (!apiIps.value[n.node_id])
        apiIps.value = { ...apiIps.value, [n.node_id]: n.ssh_host || firstUp.ip }
    }
  }
  launchNodes.value = s
}

watch(() => launch.name, (name: string) => {
  const sp = nodeSpecs.value.find((s: any) => s.name === name)
  if (!sp) return
  launch.image = sp.image || launch.image
  launch.start_cmd = sp.start_cmd || ''
  launch.port = sp.port || 8100
  launch.envText = Object.entries(sp.env || {}).map(([k, v]) => `${k}=${v}`).join('\n')
  launch.volText = (sp.volumes || []).join('\n')
})

async function submitLaunch() {
  launchError.value = ''
  launchResults.value = []
  const missing: string[] = []
  if (!launchNodes.value.size) missing.push('节点（至少勾一个）')
  if (!launch.name) missing.push('服务/模型名')
  if (!launch.start_cmd) missing.push('启动命令')
  if (!launch.port) missing.push('服务端口')
  if (missing.length) {
    launchError.value = '请填写：' + missing.join('、')
    return
  }
  // 环境变量文本（每行 KEY=VALUE）→ 对象，多机/单机路径共用
  const env = Object.fromEntries(
    launch.envText.split('\n').map(s => s.trim()).filter(s => /^[A-Za-z_][A-Za-z0-9_]*=.*/.test(s))
      .map(s => { const i = s.indexOf('='); return [s.slice(0, i), s.slice(i + 1)] })
  )
  // 多机（≥2 节点）走 TP 跨机并行
  if (launchNodes.value.size > 1) {
    const noNic = [...launchNodes.value].filter(nid => !linkNics.value[nid])
    if (noNic.length) {
      launchError.value = `多机模式需为节点选互联网卡：${noNic.join('、')}`
      return
    }
    const md = launch.start_cmd.match(/\/models\/([^\s/:'"]+)/)
    if (!md) {
      launchError.value = '启动命令须包含 /models/<模型目录> 路径（多机部署靠它分发模型）'
      return
    }
    launchBusy.value = true
    try {
      const d = await api.multiStart({
        name: launch.name,
        // 首个勾选为 master（= 选中的 API IP 所在节点）
        nodes: [masterNode()].concat(otherSelected()),
        nics: linkNics.value,
        model_dir: md[1], image: launch.image, port: launch.port, env,
        tier: launch.kind === 'chat' ? launch.tier : '',
        kind: launch.kind, health_path: launch.health_path,
        strategy: launch.strategy, precheck: launch.precheck })
      launchResults.value = [`✓ 已受理（${d.note}）`]
      launchOpen.value = false
    } catch (e: any) {
      launchResults.value = [`✗ ${e?.response?.data?.detail || e?.message || '下发失败'}`]
    }
    launchBusy.value = false
    refresh()
    return
  }
  const volumes = launch.volText.split('\n').map(s => s.trim()).filter(s => /^\/[^:]+:\/[^:]+(:ro|:rw)?$/.test(s))
  launchBusy.value = true
  // 单节点下发：卷挂载宿主侧自动换成该节点记住的 models_mount（防跨节点路径错配）
  const results: string[] = []
  for (const nid of launchNodes.value) {
    const node = nodes.value.find((x: any) => x.node_id === nid)
    let vols = volumes
    const mm = node?.models_mount
    if (mm && vols.length) {
      const host = mm.split(':')[0]
      vols = vols.map(v => { const p = v.split(':'); p[0] = host; return p.join(':') })
    }
    try {
      const d = await api.launchService(nid, {
        name: launch.name, image: launch.image,
        start_cmd: launch.start_cmd.replaceAll('{port}', String(launch.port)),
        port: launch.port, workdir: '/workspace', env, volumes: vols,
        tier: launch.kind === 'chat' ? launch.tier : '',
        kind: launch.kind, health_path: launch.health_path
      })
      results.push(`✓ ${nid} 已受理（${d.note || '模型检查/分发→自动启动'}）`)
    } catch (e: any) {
      results.push(`✗ ${nid} ${e?.response?.data?.detail || e?.message || '下发失败'}`)
    }
  }
  launchResults.value = results
  launchBusy.value = false
  if (results.every(r => r.startsWith('✓'))) {
    launchOpen.value = false  // 全成功直接关窗：进度走驾驶舱「集群事件流」
  }
  refresh()
}

onMounted(() => {
  refresh()
  timer = window.setInterval(refresh, 4000)
})
onUnmounted(() => clearInterval(timer))
</script>

<style scoped>
/* 节点展开：服务子表 */
.exp-btn { background: none; border: 1px solid var(--line); color: var(--cyan); width: 18px; height: 18px;
  line-height: 1; cursor: pointer; margin-right: 6px; font-size: 10px; padding: 0; }
.link { cursor: pointer; color: var(--cyan); }
.svc-expand > td { background: rgba(0, 229, 255, .03); padding: 10px 14px; }
.svc-sub { width: 100%; border-collapse: collapse; }
.svc-sub th { text-align: left; font-size: 10px; letter-spacing: 1px; color: var(--txt-dim);
  border-bottom: 1px solid var(--line); padding: 4px 8px; }
.svc-sub td { padding: 6px 8px; border-bottom: 1px dashed rgba(0, 229, 255, .08); font-size: 12px; }
.svc-log { margin: 4px 0; max-height: 220px; overflow: auto; white-space: pre-wrap; word-break: break-all;
  background: rgba(0, 0, 0, .3); border: 1px solid var(--line); padding: 8px 10px;
  font-size: 11px; line-height: 1.5; color: var(--txt-dim); }
/* 网卡 chips + NCCL 测试 */
.nic-row { display: flex; flex-wrap: wrap; gap: 6px; align-items: center; margin-bottom: 10px; }
.nic-chip { border: 1px solid rgba(0,229,255,.35); color: var(--cyan); font-size: 11px;
  padding: 2px 8px; font-family: var(--mono); }
.nic-chip.down { border-color: rgba(255,77,106,.4); color: var(--red); opacity: .7; }
.nic-chip.virt { opacity: .45; }
.nccl-form { display: flex; flex-wrap: wrap; gap: 12px; align-items: center; margin: 8px 0; }
.nccl-stack { display: flex; flex-direction: column; gap: 10px; margin: 10px 0; }
.nccl-lbl { display: flex; flex-direction: column; gap: 5px; font-size: 12px; color: var(--txt-dim); }
.nccl-ta { width: 100%; box-sizing: border-box; font-family: var(--mono); font-size: 12.5px;
  padding: 10px 12px; line-height: 1.6; resize: vertical; min-height: 52px; }
.nccl-node { display: flex; gap: 6px; align-items: center; font-size: 12px; cursor: pointer; }
.nccl-nic { width: 260px; }
.nccl-nic-sm { width: 190px; margin-left: 6px; }
/* 启动对话框：tab */
.tabs { display: flex; gap: 4px; padding: 0 16px 8px; border-bottom: 1px solid var(--border); }
.tabs .tab { background: none; border: 1px solid transparent; color: var(--muted-foreground, #5f7f95);
  padding: 5px 12px; cursor: pointer; font-size: 12px; }
.tabs .tab.on { color: var(--cyan); border-color: var(--cyan-dim); background: rgba(0,229,255,.08); }
.tab-pane { display: flex; flex-direction: column; gap: 10px; }
.sec-label { font-size: 11px; letter-spacing: 3px; color: var(--cyan); margin: 0 0 8px; border-left: 2px solid var(--cyan); padding-left: 8px; }
.pp-panel { margin: 10px 0 2px; padding: 10px 12px; border: 1px solid var(--border); border-radius: 6px; background: rgba(0,30,50,.35); }
.pp-opt { display: flex; gap: 8px; align-items: flex-start; margin: 6px 0; font-size: 12px; line-height: 1.5; cursor: pointer; }
.pp-opt input { margin-top: 3px; }
.pp-opt span b { color: var(--cyan); }
.launch-dialog.wide { width: 860px; max-width: 92vw; }
/* 节点行表（tab 内） */
.deploy-tbl.compact { width: 100%; border-collapse: collapse; font-size: 12px; }
.deploy-tbl.compact th, .deploy-tbl.compact td { padding: 6px 8px; text-align: left; }
.deploy-tbl.compact thead th { color: var(--muted-foreground, #5f7f95); font-size: 11px; font-weight: 500;
  border-bottom: 1px solid var(--border); }
.deploy-tbl.compact tbody tr td { border-bottom: 1px dashed rgba(0,229,255,.08); }
.deploy-tbl.compact tr.is-offline td { opacity: .45; }
.deploy-tbl.compact tr.is-checked td { background: rgba(0, 229, 255, .05); }
.deploy-tbl.compact tr.is-checked td b { color: var(--cyan); }
.deploy-tbl.compact input[type="checkbox"] { width: 14px; height: 14px; cursor: pointer; accent-color: var(--cyan); }
.deploy-tbl.compact .row-inp { padding: 3px 6px !important; font-size: 11px !important; }
.deploy-tbl.compact .empty { text-align: center; color: var(--muted-foreground, #5f7f95); padding: 16px; }
.nic-ip-inp { width: 150px; margin-right: 6px; }
.nccl-result { margin-top: 8px; border: 1px solid rgba(45,255,168,.3); padding: 10px 12px; font-size: 12px; }
.nccl-result.bad { border-color: rgba(255,77,106,.4); }
.nccl-head { margin-bottom: 6px; }
.nccl-node-result { margin: 6px 0; display: flex; gap: 8px; align-items: baseline; flex-wrap: wrap; }
.nccl-node-result .svc-log { width: 100%; }
.add-panel { margin-bottom: 12px; }
.form-grid {
  display: grid; grid-template-columns: repeat(3, 1fr); gap: 10px 14px;
  font-size: 12px; color: var(--txt-dim);
}
.form-grid label { display: flex; flex-direction: column; gap: 4px; }
.form-grid .wide { grid-column: 1 / -1; }
.form-grid input, .form-grid select, .form-grid textarea {
  background: #08131e; border: 1px solid var(--line); color: var(--txt);
  padding: 7px 9px; font-size: 12px; outline: none; font-family: inherit;
}
.form-grid input:focus, .form-grid textarea:focus, .form-grid select:focus { border-color: var(--cyan); }
.form-grid textarea { resize: vertical; font-family: var(--mono); font-size: 11px; }
.add-actions { display: flex; align-items: center; gap: 10px; margin-top: 12px; }
.install-btn {
  background: linear-gradient(90deg, var(--cyan), #2a86b8); color: #04121e; border: 0;
  padding: 8px 18px; font-weight: 700; cursor: pointer; font-size: 12px;
  clip-path: polygon(6px 0, 100% 0, 100% calc(100% - 6px), calc(100% - 6px) 100%, 0 100%, 0 6px);
}
.install-btn:disabled { opacity: .5; cursor: wait; }
.store-btn {
  background: transparent; color: var(--txt-dim); border: 1px solid var(--line);
  padding: 7px 14px; cursor: pointer; font-size: 12px;
}
.store-btn:hover { color: var(--cyan); border-color: var(--cyan-dim); }
.hint { color: var(--txt-faint); font-size: 11px; }
.install-result { margin-top: 12px; border: 1px solid var(--line); background: #060f18; padding: 10px; max-height: 220px; overflow: auto; }
.install-result .step { font-size: 11px; padding: 2px 0; font-family: var(--mono); color: var(--txt-dim); }
.install-result .step .mark { color: var(--cyan); margin-right: 6px; }
.install-result .step .mark.bad { color: var(--red); }
.err-line { color: var(--red); font-size: 12px; margin-top: 6px; }
.ok-line { color: var(--green); font-size: 12px; margin-top: 6px; }
.count { color: var(--txt-dim); font-weight: 400; margin-left: 6px; }
.tbl-wrap { overflow-x: auto; }
table { width: 100%; border-collapse: collapse; font-size: 12px; }
th {
  text-align: left; color: var(--txt-dim); font-weight: 600; font-size: 11px;
  padding: 7px 10px; border-bottom: 1px solid var(--line); white-space: nowrap;
}
td { padding: 8px 10px; border-bottom: 1px solid rgba(20, 40, 60, .4); white-space: nowrap; }
tr:hover td { background: rgba(0, 200, 255, .04); }
.id-cell { color: var(--cyan); font-family: var(--mono); }
.mono { font-family: var(--mono); }
.dim { color: var(--txt-faint); }
.empty { text-align: center; color: var(--txt-faint); padding: 26px !important; }
.st { display: inline-flex; align-items: center; gap: 6px; font-size: 12px; }
.st i { width: 6px; height: 6px; border-radius: 50%; display: inline-block; }
.st.ok { color: var(--green); } .st.ok i { background: var(--green); box-shadow: 0 0 6px var(--green); }
.st.bad { color: var(--red); } .st.bad i { background: var(--red); }
.st.wait { color: var(--yellow); } .st.wait i { background: var(--yellow); animation: blink 1.6s infinite; }
.op {
  background: transparent; border: 1px solid var(--line); color: var(--txt-dim);
  font-size: 11px; padding: 3px 10px; cursor: pointer; margin-right: 6px;
}
.op:hover { color: var(--red); border-color: rgba(255, 77, 90, .4); }
.op.go { color: var(--cyan, #37b6ff); border-color: rgba(55, 182, 255, .4); }
.op.go:hover { color: #fff; border-color: var(--cyan, #37b6ff); }
.op.warn { color: var(--yellow, #ffc857); border-color: rgba(255, 200, 87, .4); }
.op.warn:hover { color: #fff; border-color: var(--yellow, #ffc857); }
.svc-dim { color: var(--txt-faint); font-size: 11px; margin-top: 8px; }

/* ---------- 启动服务对话框 ---------- */
.mask {
  position: fixed; inset: 0; background: rgba(2, 6, 12, .6); z-index: 90;
  opacity: 0; pointer-events: none; transition: opacity .2s;
}
.mask.on { opacity: 1; pointer-events: auto; }
.launch-dialog {
  position: fixed; top: 50%; left: 50%; transform: translate(-50%, -50%) scale(.96);
  width: 520px; z-index: 100; opacity: 0; pointer-events: none;
  background: var(--card); border: 1px solid var(--border); border-radius: 8px;
  transition: opacity .2s, transform .2s;
  display: flex; flex-direction: column;
  max-height: calc(100vh - 60px);  /* 高度自适应视口，超出内部滚动 */
}
.launch-dialog.wide { width: 860px; max-width: 92vw; }
.launch-dialog.open { opacity: 1; pointer-events: auto; transform: translate(-50%, -50%) scale(1); }
.launch-dialog .p-title { padding: 12px 16px; border-bottom: 1px solid var(--border); font-weight: 600; font-size: 13px; flex: 0 0 auto; }
.launch-dialog .p-title .sub { color: var(--muted-foreground, #8b98b8); font-size: 11px; margin-left: 8px; font-weight: 400; }
.launch-body { padding: 14px 16px; display: flex; flex-direction: column; gap: 10px; flex: 1 1 auto; min-height: 0; overflow-y: auto; }
.launch-body label { display: flex; flex-direction: column; gap: 4px; font-size: 11px; color: var(--muted-foreground, #8b98b8); }
.launch-body .inp {
  background: rgba(0, 30, 50, .6); border: 1px solid var(--border); color: inherit;
  padding: 7px 10px; font-size: 12px; outline: none; font-family: inherit; border-radius: 4px;
}
.launch-body .inp:focus { border-color: var(--accent, #37b6ff); }
.mono-inp { font-family: var(--font-mono, monospace) !important; }
.env-inp { resize: vertical; }
.launch-body .err { color: #ff5f6b; font-size: 12px; margin: 0; }
.launch-foot {
  display: flex; justify-content: flex-end; gap: 10px; padding: 12px 16px;
  border-top: 1px solid var(--border); flex: 0 0 auto;
}
.mini-btn {
  background: transparent; border: 1px solid var(--border); color: inherit;
  font-size: 12px; padding: 6px 16px; cursor: pointer; border-radius: 4px;
}
.mini-btn.go { border-color: var(--accent, #37b6ff); color: var(--accent, #37b6ff); }
.mini-btn.go:disabled { opacity: .5; cursor: not-allowed; }
</style>
