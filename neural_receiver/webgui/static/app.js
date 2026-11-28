'use strict';
const $ = id => document.getElementById(id);
let data = null, paused = false, selected = '', userSelected = false, windowSeconds = 300, timer, toastTimer;
const format = (v, digits = 1) => v === null || v === undefined || !Number.isFinite(Number(v)) ? '—' : Number(v).toLocaleString('zh-CN', {minimumFractionDigits:digits, maximumFractionDigits:digits});
const clock = t => new Date(t * 1000).toLocaleTimeString('zh-CN', {hour12:false});
const text = (id, value) => { $(id).textContent = value; };
const stateNames = {active:'神经网络接收中', fallback:'传统路径 · 等待 16-QAM', waiting:'等待推理数据', no_ue:'无活跃 UE · 等待数据连接', offline:'基站离线', disabled:'NRX 插件未加载', error:'接收机异常'};
const ns = 'http://www.w3.org/2000/svg';
function svgNode(tag, attrs, value) { const e=document.createElementNS(ns,tag); Object.entries(attrs).forEach(([k,v])=>e.setAttribute(k,v)); if(value!==undefined)e.textContent=value; return e; }
function toast(message) { text('toast', message); $('toast').classList.add('visible'); clearTimeout(toastTimer); toastTimer=setTimeout(()=>$('toast').classList.remove('visible'),3500); }
function currentUE(point) { return point.ues.find(ue=>ue.rnti===selected); }
function chart(id, field, color, unit, emptyText) {
  const host=$(id), points=data.history.filter(p=>p.at>=data.at-windowSeconds), end=data.at, start=end-windowSeconds;
  const values=points.map(p=>({at:p.at,v:field(p)})), valid=values.filter(p=>p.v!==null&&p.v!==undefined&&Number.isFinite(p.v));
  const width=Math.max(320,host.clientWidth), height=host.clientHeight, left=52, right=14, top=16, bottom=32;
  const svg=svgNode('svg',{viewBox:`0 0 ${width} ${height}`,role:'img','aria-label':`${unit} 时间趋势`});
  let min=valid.length?Math.min(0,...valid.map(p=>p.v)):0, max=valid.length?Math.max(...valid.map(p=>p.v)):1;
  if(max<=min)max=min+1; else max=min+(max-min)*1.15;
  const x=t=>left+(t-start)/windowSeconds*(width-left-right), y=v=>height-bottom-(v-min)/(max-min)*(height-top-bottom);
  for(let i=0;i<4;i++) { const v=min+(max-min)*i/3, yy=y(v); svg.append(svgNode('line',{x1:left,x2:width-right,y1:yy,y2:yy,stroke:'#26323e','stroke-dasharray':'3 5'}),svgNode('text',{x:left-9,y:yy+4,fill:'#94a6b7','font-size':11,'text-anchor':'end'},format(v,max<1?3:1))); }
  for(let i=0;i<3;i++){const t=start+windowSeconds*i/2;svg.append(svgNode('text',{x:x(t),y:height-9,fill:'#94a6b7','font-size':11,'text-anchor':i===0?'start':i===2?'end':'middle'},clock(t)));}
  let segment=[]; const segments=[];
  values.forEach((p,i)=>{if(p.v===null||p.v===undefined||!Number.isFinite(p.v)||(i>0&&p.at-values[i-1].at>10)){if(segment.length)segments.push(segment);segment=[];}if(p.v!==null&&p.v!==undefined&&Number.isFinite(p.v))segment.push(p);});if(segment.length)segments.push(segment);
  segments.forEach(s=>{const path=s.map((p,i)=>`${i?'L':'M'}${x(p.at).toFixed(2)},${y(p.v).toFixed(2)}`).join(' '); if(s.length>1){svg.append(svgNode('path',{d:`${path} L${x(s.at(-1).at)},${height-bottom} L${x(s[0].at)},${height-bottom} Z`,fill:color,'fill-opacity':.055}),svgNode('path',{d:path,fill:'none',stroke:color,'stroke-width':2,'stroke-linejoin':'round'}));} s.forEach(p=>{const dot=svgNode('circle',{cx:x(p.at),cy:y(p.v),r:s.length===1?3:2,fill:color});dot.append(svgNode('title',{},`${clock(p.at)} · ${format(p.v,3)} ${unit}`));svg.append(dot);});});
  host.replaceChildren(svg);
  if(!valid.length){const empty=document.createElement('div');empty.className='chart-empty'; const title=document.createElement('span');title.textContent=emptyText;const hint=document.createElement('small');hint.textContent='有实际样本后自动绘制';empty.append(title,hint);host.append(empty);}
}
function params(id, rows) { const target=$(id);target.replaceChildren();rows.forEach(([name,value])=>{const row=document.createElement('div'),dt=document.createElement('dt'),dd=document.createElement('dd');dt.textContent=name;dd.textContent=value??'—';row.append(dt,dd);target.append(row);}); }
function renderLogs(){if(!data)return;const query=$('log-filter').value.toLowerCase(), logs=data.logs.filter(l=>l.text.toLowerCase().includes(query)),host=$('logs');const bottom=host.scrollHeight-host.clientHeight-host.scrollTop<45;host.replaceChildren();logs.forEach(l=>{const row=document.createElement('div');row.className=`log-line ${l.level}`;const t=document.createElement('time'),value=document.createElement('span');t.textContent=clock(l.at);value.textContent=l.text;row.append(t,value);host.append(row);});if(!logs.length){const e=document.createElement('p');e.className='log-empty';e.textContent=query?'没有匹配的日志':'等待接收机或上行统计日志';host.append(e);}if(bottom)host.scrollTop=host.scrollHeight;}
function render(){
  if(!data)return;
  const c=data.config,r=data.runtime, n=data.nrx, gpu=data.gpus[0];
  const available=data.ues.map(u=>u.rnti);
  const preferred=data.ues.find(u=>u.fresh)?.rnti||available[0]||'';
  if(!available.includes(selected)){selected=preferred;userSelected=false;}
  else if(!userSelected&&!currentUE(data)?.fresh)selected=preferred;
  $('ue-select').replaceChildren();(available.length?available:['']).forEach(rnti=>{const o=document.createElement('option');o.value=rnti;const u=data.ues.find(item=>item.rnti===rnti);o.textContent=rnti?`0x${rnti}${u?.fresh?'':u?.rrc_state==='released'?' · 已释放':' · 无近期统计'}`:'等待 UE';$('ue-select').append(o);});$('ue-select').value=selected;
  const ue=currentUE(data);
  text('container-name',r.container||'oai-gnb');text('updated',`采集于 ${clock(data.at)}`);
  text('receiver-state',stateNames[data.state]||data.state);text('receiver-reason',data.reason);$('status-banner').className=`status-banner ${data.state}`;
  text('library-status',r.loaded===true?'libreceiver_trt.so 已加载':r.loaded===false?'未检测到动态库':'动态库待确认');text('configured-mode',c.receiver||'未配置');
  const alerts=[];if(r.error)alerts.push(`容器采集：${r.error}`);if(data.collector_error)alerts.push(`日志采集：${data.collector_error}`);if(c.error)alerts.push(`配置读取：${c.error}`);
  if(r.receiver!==undefined&&(r.receiver!==c.receiver||r.ul_max_mcs!==c.ul_max_mcs))alerts.push('磁盘配置与进程参数不一致。运行状态以进程参数为准。');
  if(data.last_log&&data.at-data.last_log>data.fresh_seconds)alerts.push(`日志已 ${Math.floor(data.at-data.last_log)} 秒未更新，过期实时指标显示为空。`);
  if(data.gpu_error)alerts.push('GPU 遥测暂不可用：'+data.gpu_error);
  text('alerts',alerts.join('  ·  '));
  text('latency',format(n.latency_us));text('inference-rate',format(n.rate,0));text('prb-rate',`PRB 处理速率 ${format(n.prb_rate,0)} PRB/s`);
  text('throughput',format(ue?.ul_mbps,3));text('bler',format(ue?.bler==null?null:ue.bler*100,2));text('snr',format(ue?.snr_db));text('modulation',`MCS ${format(ue?.mcs,0)} / ${ue?.qm===4?'16-QAM':ue?.qm===2?'QPSK':'—'}`);
  text('gpu-util',format(gpu?.util_pct,0));text('gpu-name',gpu?.name||'GPU 遥测不可用');
  chart('latency-chart',p=>p.nrx.latency_us,'#67dfc1','μs','尚无 NRX 推理样本');
  chart('throughput-chart',p=>currentUE(p)?.ul_mbps,'#75b7ff','Mbps','等待 UE 上行统计');
  chart('bler-chart',p=>currentUE(p)?.bler==null?null:currentUE(p).bler*100,'#edbc73','%','等待 UL BLER 样本');
  chart('snr-chart',p=>currentUE(p)?.snr_db,'#bbabfa','dB','等待 PUSCH SNR 样本');
  params('receiver-params',[
    ['运行中插件参数',r.receiver||'未确认'],['运行中 UL MCS 上限',format(r.ul_max_mcs,0)],['磁盘 UL MCS 上限',format(c.ul_max_mcs,0)],
    ['模型路径（磁盘配置）',c.model],['模型文件（宿主机）',c.model_bytes?`${format(c.model_bytes/1024,1)} KiB`:'未发现 / 容器路径'],
    ['源码模型接口','24 PRB / 288 子载波 / 13 OFDM 符号'],['源码调制约束','16-QAM · Qm = 4'],['源码输入 / 输出','FP16 TensorRT 接口 / INT16 LLR']]);
  params('radio-params',[
    ['频段 / 小区 ID（磁盘）',`n${format(c.ul_frequencyBand,0)} / PCI ${format(c.physCellId,0)}`],['带宽 / 子载波间隔（磁盘）',`${format(c.ul_carrierBandwidth,0)} PRB / ${format(c.scs_khz,0)} kHz`],
    ['时隙长度（磁盘配置）',`${format(c.slot_us,0)} μs`],['工作线程（进程）',r.thread_pool||'未确认'],['GPU 温度 / 功率',`${format(gpu?.temp_c,0)} °C / ${format(gpu?.power_w)} W`],
    ['GPU 显存占用',gpu?.memory_total_mb?`${format(gpu.memory_used_mb,0)} / ${format(gpu.memory_total_mb,0)} MiB`:'设备未提供此指标'],['NRX 单 PRB 耗时',`${format(n.us_per_prb,2)} μs`],['基站启动时间',r.started_at?new Date(r.started_at).toLocaleString('zh-CN',{hour12:false}):'—']]);
  text('extra-options',c.extra_options||'未读取到 GNB_EXTRA_OPTIONS');text('health',r.health||'未知');
  text('gpu-details','GPU 指标为整卡统计，可能包含其他任务。NRX 时延为接收机处理函数耗时，包含预处理、TensorRT 调用与输出转换，不等同于纯 GPU 内核耗时。');
  text('ue-count',`${data.ue_count} 个活跃 / ${data.ues.length} 条近期记录`);
  const body=$('ue-table');body.replaceChildren();data.ues.forEach(u=>{const row=document.createElement('tr');const path=u.rrc_state==='released'?'RRC 已释放':!u.fresh?'无近期统计':u.qm===4?'16-QAM · NRX 候选':u.qm===2?'QPSK · 传统路径':'未知';
    [`0x${u.rnti}`,path,`${format(u.mcs,0)} / ${format(u.qm,0)}`,format(u.prbs,0),u.bler==null?'—':`${format(u.bler*100,2)}%`,format(u.snr_db),format(u.ul_mbps,3),u.rounds?.join(' / ')||'—',`${format(u.errors,0)} / ${format(u.dtx,0)}`,u.last_seen?new Date(u.last_seen*1000).toLocaleString('zh-CN',{hour12:false}):'—'].forEach(value=>{const td=document.createElement('td');td.textContent=value;row.append(td);});body.append(row);});
  if(!data.ues.length){const row=document.createElement('tr'),td=document.createElement('td');td.colSpan=10;td.textContent='暂无可见的 UE 接入记录；已注册但空闲的 UE 不一定有实时 MAC 统计';row.append(td);body.append(row);}
  text('log-age',data.last_log?`${Math.max(0,Math.floor(data.at-data.last_log))} 秒前收到日志`:'尚未收到日志');renderLogs();
}
async function poll(){clearTimeout(timer);if(paused)return;try{const response=await fetch('/api/state',{cache:'no-store',signal:AbortSignal.timeout(8000)});if(!response.ok)throw Error(`HTTP ${response.status}`);const next=await response.json();if(paused)return;data=next;text('connection','实时连接');$('connection').className='pill';render();}catch(error){text('connection','采集连接中断');$('connection').className='pill offline';text('updated','保留最后快照 · '+error.message);}finally{if(!paused)timer=setTimeout(poll,2000);}}
function download(content,type,name){const a=document.createElement('a'),url=URL.createObjectURL(new Blob([content],{type}));a.href=url;a.download=name;a.click();setTimeout(()=>URL.revokeObjectURL(url),1000);}
$('pause').addEventListener('click',()=>{paused=!paused;text('pause',paused?'继续刷新':'暂停刷新');if(paused){clearTimeout(timer);text('connection','快照已暂停');}else poll();});
$('ue-select').addEventListener('change',e=>{selected=e.target.value;userSelected=true;render();});$('window').addEventListener('change',e=>{windowSeconds=Number(e.target.value);render();});
$('log-filter').addEventListener('input',renderLogs);
$('export').addEventListener('click',()=>{if(!data)return toast('等待首次采集完成');download(JSON.stringify(data,null,2),'application/json','nrx-telemetry.json');toast('已导出当前快照与历史数据');});
$('csv').addEventListener('click',()=>{if(!data)return toast('等待首次采集完成');const rows=[['timestamp_utc','rnti','state','nrx_latency_us','nrx_inferences_s','nrx_prbs_s','ul_mbps','ul_bler_ratio','mcs','qm','snr_db','gpu_util_pct']];data.history.filter(p=>p.at>=data.at-windowSeconds).forEach(p=>{const u=currentUE(p);rows.push([new Date(p.at*1000).toISOString(),selected,p.state,p.nrx.latency_us,p.nrx.rate,p.nrx.prb_rate,u?.ul_mbps,u?.bler,u?.mcs,u?.qm,u?.snr_db,p.gpu_util]);});const csv=rows.map(row=>row.map(value=>'"'+String(value??'').replaceAll('"','""')+'"').join(',')).join('\r\n');download('\ufeff'+csv,'text/csv;charset=utf-8','nrx-metrics.csv');toast('已导出所选 UE 与时间范围的 CSV');});
$('copy').addEventListener('click',async()=>{if(!data)return;try{await navigator.clipboard.writeText(data.config.extra_options);toast('已复制启动参数');}catch{toast('浏览器不支持复制，请选中参数文本复制');}});
document.querySelectorAll('nav a').forEach(a=>a.addEventListener('click',()=>{document.querySelectorAll('nav a').forEach(n=>n.classList.remove('nav-active'));a.classList.add('nav-active');}));
let resizeTimer;window.addEventListener('resize',()=>{clearTimeout(resizeTimer);resizeTimer=setTimeout(render,150);});poll();
