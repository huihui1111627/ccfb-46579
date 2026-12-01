# -*- coding: utf-8 -*-
"""生成自包含 HTML 报告: 指标对比表, 参数扫描, 楼层连接树与开门路径可视化。"""
import json

HTML = u"""<!DOCTYPE html>
<html lang="zh">
<head>
<meta charset="utf-8">
<title>长租公寓低功耗无线组网仿真报告</title>
<style>
body{font-family:-apple-system,"PingFang SC",sans-serif;margin:24px;color:#222;max-width:1280px}
h1{font-size:22px}h2{font-size:17px;margin-top:32px;border-left:4px solid #4a7ddb;padding-left:8px}
table{border-collapse:collapse;margin:8px 0;font-size:13px}
th,td{border:1px solid #ccc;padding:4px 10px;text-align:right}
th{background:#f0f3f9}td.l,th.l{text-align:left}
.good{color:#0a7a2f;font-weight:600}.bad{color:#c22;font-weight:600}
.note{color:#666;font-size:12px}
#svgbox{border:1px solid #ddd;background:#fafafa;margin-top:8px}
select,button{font-size:13px;margin:4px 4px 4px 0;padding:3px 8px}
.legend span{display:inline-block;margin-right:14px;font-size:12px}
.dot{display:inline-block;width:10px;height:10px;border-radius:5px;margin-right:4px;vertical-align:-1px}
#pathinfo{font-size:13px;margin:6px 0;color:#333;min-height:20px}
</style>
</head>
<body>
<h1>长租公寓低功耗无线组网仿真与规划报告</h1>
<div class="note" id="meta"></div>

<h2>1. 总体指标: 随手装 vs 规划后</h2>
<div id="summary"></div>
<div class="note">口径: 全部楼栋楼层 7 天仿真合计。掉线时长=门锁首次入网后又掉线的累计设备·小时。
开门时延=指令到网关 → 沿树下行到父节点 → 等门锁下次醒来 poll 取走。</div>

<h2>2. 开门指令时延分布</h2>
<div id="hist"></div>

<h2>3. 参数扫描: 醒来间隔 × 暂存时间 × 子设备上限</h2>
<div class="note">在规划后拓扑上做单层全因子扫描(4 天)。加粗行是当前基线参数。</div>
<div id="sweep"></div>

<h2>4. 各楼层明细</h2>
<div id="floors"></div>

<h2>5. 楼层连接树与开门指令路径</h2>
<div>
楼层 <select id="selfloor"></select>
方案 <select id="selscen"><option value="naive">随手装</option><option value="planned">规划后</option></select>
<button id="btnpath">随机看一条开门指令</button>
<span class="note">点击门锁(橙点)可看它到网关的上行链路</span>
</div>
<div id="pathinfo"></div>
<div class="legend">
<span><span class="dot" style="background:#e33"></span>网关</span>
<span><span class="dot" style="background:#4a7ddb;border-radius:2px"></span>原有插座中转</span>
<span><span class="dot" style="background:#0a7a2f;border-radius:2px"></span>规划新增中继</span>
<span><span class="dot" style="background:#e8890c"></span>门锁</span>
<span><span class="dot" style="background:#999"></span>传感器/水电表</span>
<span><span class="dot" style="background:#fff;border:2px solid #c22"></span>仿真结束时掉线</span>
</div>
<div id="svgbox"></div>

<script>
const DATA = __DATA__;
function f(x,d){ if(x===null||x===undefined) return '-'; d=(d===undefined?1:d);
  return Number(x).toFixed(d); }
function pct(x,d){ return x===null?'-':f(x,d===undefined?1:d)+'%'; }

// ---------- 1. 总体 ----------
(function(){
  const S=DATA.summary, rows=[
    ['入网失败设备数(1h内没入上网)','initial_fail',''],
    ['到期末仍未入网的设备','never_joined',''],
    ['开门指令总数','cmd_total',''],
    ['开门指令丢失数','cmd_dropped',''],
    ['开门指令丢失率','drop_pct','%'],
    ['时延 p50 (s)','lat_p50',''],
    ['时延 p95 (s)','lat_p95',''],
    ['时延 p99 (s)','lat_p99',''],
    ['门锁掉线时长 (设备·小时)','offline_lock_hours',''],
    ['期末掉线设备数','offline_end',''],
    ['重入网次数','rejoins',''],
    ['子表项老化清除次数','aged_out',''],
    ['门锁电池寿命最短 (月)','batt_min',''],
    ['门锁电池寿命中位 (月)','batt_median',''],
    ['传感器上报丢失率','sensor_lost_pct','%'],
  ];
  let h='<table><tr><th class="l">指标</th><th>随手装</th><th>规划后</th></tr>';
  for(const [label,k,suf] of rows){
    const a=S.naive[k], b=S.planned[k];
    let ca='', cb='';
    if(typeof a==='number'&&typeof b==='number'&&a!==b){
      const better = (k==='batt_min'||k==='batt_median') ? (b>a) : (b<a);
      cb = better?'good':'bad'; ca = better?'':'good';
    }
    h+='<tr><td class="l">'+label+'</td><td class="'+ca+'">'+f(a,(k.startsWith('lat')||k==='offline_lock_hours')?2:0)+suf
      +'</td><td class="'+cb+'">'+f(b,(k.startsWith('lat')||k==='offline_lock_hours')?2:0)+suf+'</td></tr>';
  }
  h+='</table>';
  // 丢失原因
  const causes={};
  for(const s of ['naive','planned']) for(const c in S[s].drops){
    causes[c]=(causes[c]||{}); causes[c][s]=S[s].drops[c];
  }
  const CN={lock_offline:'门锁不在网(没入上/掉线中)',uplink_broken:'到网关的上行链路断',
    buffer_full:'父节点暂存队列满',expired:'等不到门锁醒来, 暂存过期',parent_offline:'父节点被拔, 暂存消息丢失',
    parent_lost:'投递时父节点已失联'};
  h+='<table><tr><th class="l">开门指令丢失原因</th><th>随手装</th><th>规划后</th></tr>';
  for(const c in causes){
    h+='<tr><td class="l">'+(CN[c]||c)+'</td><td>'+(causes[c].naive||0)+'</td><td>'+(causes[c].planned||0)+'</td></tr>';
  }
  h+='</table>';
  document.getElementById('summary').innerHTML=h;
})();

// ---------- 2. 直方图 ----------
(function(){
  function hist(lats){
    const B=[]; for(let i=0;i<20;i++) B.push(0);
    for(const x of lats){ const i=Math.min(19,Math.floor(x/0.25)); B[i]++; }
    return B;
  }
  const W=560,H=180,P=30;
  function draw(B,color,dx){
    const mx=Math.max(...B,1); let s='';
    B.forEach((v,i)=>{ const h=(H-2*P)*v/mx;
      s+='<rect x="'+(P+i*(W-2*P)/20+dx)+'" y="'+(H-P-h)+'" width="'+((W-2*P)/20-3)+'" height="'+h+'" fill="'+color+'" opacity="0.75"/>';});
    return s;
  }
  let svg='<svg width="'+W+'" height="'+H+'">';
  svg+='<line x1="'+P+'" y1="'+(H-P)+'" x2="'+(W-P)+'" y2="'+(H-P)+'" stroke="#888"/>';
  for(let i=0;i<=20;i+=4){ const x=P+i*(W-2*P)/20;
    svg+='<text x="'+x+'" y="'+(H-P+14)+'" font-size="10" fill="#666">'+f(i*0.25,2)+'s</text>'; }
  svg+=draw(hist(DATA.summary.naive.latencies),'#c22',0);
  svg+=draw(hist(DATA.summary.planned.latencies),'#0a7a2f',3);
  svg+='<text x="'+(W-150)+'" y="16" font-size="11" fill="#c22">■ 随手装</text>';
  svg+='<text x="'+(W-150)+'" y="30" font-size="11" fill="#0a7a2f">■ 规划后</text>';
  svg+='</svg>';
  document.getElementById('hist').innerHTML=svg;
})();

// ---------- 3. 扫描 ----------
(function(){
  let h='<table><tr><th>楼层</th><th>醒来间隔s</th><th>暂存s</th><th>子设备上限</th>'
    +'<th>入网成功率</th><th>开门丢失率</th><th>p95时延s</th><th>最短电池寿命(月)</th><th>掉线设备·时</th></tr>';
  for(const r of DATA.sweep){
    const base = r.wake===1 && r.bt===8 && r.cap===8;
    const st = base?' style="font-weight:700;background:#fff8e0"':'';
    h+='<tr'+st+'><td>'+r.floor+'</td><td>'+r.wake+'</td><td>'+r.bt+'</td><td>'+r.cap+'</td>'
      +'<td>'+pct(r.join_rate)+'</td><td>'+pct(r.drop_rate)+'</td><td>'+f(r.p95,2)+'</td>'
      +'<td>'+f(r.batt_min,0)+'</td><td>'+f(r.offline_h,1)+'</td></tr>';
  }
  h+='</table>';
  document.getElementById('sweep').innerHTML=h;
})();

// ---------- 4. 楼层明细 ----------
(function(){
  let h='<table><tr><th class="l">楼层</th><th>房间</th><th>设备</th><th>新增中继</th>'
    +'<th>入网失败(随/规)</th><th>开门丢失(随/规)</th><th>p95时延s(随/规)</th>'
    +'<th>掉线设备·时(随/规)</th><th>最短电池月(随/规)</th></tr>';
  for(const r of DATA.floors){
    h+='<tr><td class="l">'+r.fid+'</td><td>'+r.rooms+'</td><td>'+r.n_dev+'</td><td>'+r.relays+'</td>'
      +'<td>'+r.naive.initial_fail+' / '+r.planned.initial_fail+'</td>'
      +'<td>'+r.naive.cmd_dropped+' / '+r.planned.cmd_dropped+'</td>'
      +'<td>'+f(r.naive.lat_p95,2)+' / '+f(r.planned.lat_p95,2)+'</td>'
      +'<td>'+f(r.naive.offline_lock_hours,1)+' / '+f(r.planned.offline_lock_hours,1)+'</td>'
      +'<td>'+f(r.naive.batt_min,0)+' / '+f(r.planned.batt_min,0)+'</td></tr>';
  }
  h+='</table>';
  document.getElementById('floors').innerHTML=h;
})();

// ---------- 5. 楼层图 ----------
const KIND_STYLE={
  gateway:{fill:'#e33',r:7}, router:{fill:'#4a7ddb',r:4.5},
  relay:{fill:'#0a7a2f',r:4.5}, lock:{fill:'#e8890c',r:4},
  sensor:{fill:'#999',r:2.5}};
let curPath=null, curLockChain=null;
const selF=document.getElementById('selfloor'), selS=document.getElementById('selscen');
for(const fid in DATA.viz){ const o=document.createElement('option'); o.value=fid; o.text=fid; selF.add(o); }
selF.onchange=draw; selS.onchange=draw;
document.getElementById('btnpath').onclick=function(){
  const sc=DATA.viz[selF.value].scenarios[selS.value];
  if(sc.paths.length){ curPath=sc.paths[Math.floor(Math.random()*sc.paths.length)]; curLockChain=null; draw(); }
};
function draw(){
  curPath=null; curLockChain=null;
  render(); document.getElementById('pathinfo').textContent='';
}
function render(){
  const F=DATA.viz[selF.value], sc=F.scenarios[selS.value];
  const s=1150/(F.L+6);
  const Y0=F.room_d+F.cw2+2;
  const X=x=>(x+3)*s, Y=y=>(Y0-y)*s;
  const H=(2*F.room_d+2*F.cw2+4)*s;
  let g='';
  // 走廊和房间
  g+='<rect x="'+X(0)+'" y="'+Y(F.cw2)+'" width="'+F.L*s+'" height="'+(2*F.cw2*s)+'" fill="#f0f0e8" stroke="#bbb"/>';
  for(const r of F.rooms){
    g+='<rect x="'+X(r[0])+'" y="'+Y(r[3])+'" width="'+((r[2]-r[0])*s)+'" height="'+((r[3]-r[1])*s)
      +'" fill="#fff" stroke="#ddd"/>';
  }
  // 树边
  const pos={};
  for(const d of sc.devices) pos[d[0]]=d;
  const pathEdges=new Set();
  function markChain(dids){ for(let i=0;i+1<dids.length;i++) pathEdges.add(dids[i]+'|'+dids[i+1]); }
  if(curPath) markChain(curPath.path);
  if(curLockChain) markChain(curLockChain);
  for(const e of sc.edges){
    const a=pos[e[0]], b=pos[e[1]];
    if(!a||!b) continue;
    const hot=pathEdges.has(e[0]+'|'+e[1]);
    g+='<line x1="'+X(a[2])+'" y1="'+Y(a[3])+'" x2="'+X(b[2])+'" y2="'+Y(b[3])
      +'" stroke="'+(hot?'#c22':'#c8d0dc')+'" stroke-width="'+(hot?2.5:1)+'"/>';
  }
  // 设备
  for(const d of sc.devices){
    const st=KIND_STYLE[d[1]];
    const off=!d[4];
    let shape;
    if(d[1]==='router'||d[1]==='relay'||d[1]==='gateway'){
      const r=st.r;
      shape='<rect x="'+(X(d[2])-r)+'" y="'+(Y(d[3])-r)+'" width="'+(2*r)+'" height="'+(2*r)
        +'" fill="'+(off?'#fff':st.fill)+'" stroke="'+(off?'#c22':st.fill)+'" stroke-width="'+(off?2:1)+'"/>';
    }else{
      shape='<circle cx="'+X(d[2])+'" cy="'+Y(d[3])+'" r="'+st.r
        +'" fill="'+(off?'#fff':st.fill)+'" stroke="'+(off?'#c22':st.fill)+'" stroke-width="'+(off?2:1)+'"/>';
    }
    if(d[1]==='lock') shape=shape.replace('/>',' data-did="'+d[0]+'" style="cursor:pointer"/>');
    g+=shape;
  }
  const svg='<svg width="1160" height="'+H+'">'+g+'</svg>';
  document.getElementById('svgbox').innerHTML=svg;
  document.querySelectorAll('#svgbox [data-did]').forEach(el=>{
    el.onclick=function(){
      const did=el.getAttribute('data-did');
      const parent={}; for(const e of sc.edges) parent[e[1]]=e[0];
      const chain=[]; let c=did;
      while(c){ chain.unshift(c); c=parent[c]; }
      curLockChain=chain; curPath=null; render();
      document.getElementById('pathinfo').textContent=
        did+' 到网关的上行链路 ('+(chain.length-1)+' 跳): '+chain.join(' → ');
    };
  });
  if(curPath){
    document.getElementById('pathinfo').textContent =
      '开门指令 → '+curPath.lock+': '+(curPath.ok?('送达, 时延 '+curPath.lat+'s'):('丢失 ('+curPath.cause+')'))
      +'  路径: '+curPath.path.join(' → ');
  }
}
draw();
document.getElementById('meta').textContent =
  '仿真参数: 醒来间隔 '+DATA.params.wake_interval+'s, 暂存 '+DATA.params.buffer_timeout+'s, 子设备上限 '
  +DATA.params.child_cap+', 表项老化 '+DATA.params.child_timeout+'s, 仿真 '+DATA.params.sim_days+' 天 · 生成于 '+DATA.generated;
</script>
</body>
</html>
"""


def build_html(data):
    payload = json.dumps(data, ensure_ascii=False).replace('</', '<\\/')
    return HTML.replace('__DATA__', payload)
