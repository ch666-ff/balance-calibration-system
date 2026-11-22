const app = document.querySelector('#app');
const toast = document.querySelector('#notice');
const roles = {admin:'管理员', inspector:'检验人员', reviewer:'复核人员'};
const states = {draft:'草稿', submitted:'待复核', reviewed:'已复核', queued:'排队中', running:'分析中',
  ready:'识别完成', failed:'分析失败', interrupted:'运行中断', incomplete:'读数待补齐', pass:'通过', fail:'不通过'};
let person, tab, routeVersion = 0, filter = {};

function esc(value) {
  return String(value ?? '').replace(/[&<>"']/g, c => ({'&':'&amp;','<':'&lt;','>':'&gt;','"':'&quot;',"'":'&#39;'}[c]));
}
function notice(message, error = false) {
  toast.textContent = message;
  toast.className = error ? 'error' : '';
  clearTimeout(notice.timer);
  notice.timer = setTimeout(() => { toast.textContent = ''; }, 5000);
}
async function api(path, data, raw) {
  const options = data === undefined ? {} : {method:'POST', headers:{'X-Balance-Request':'1',
    'Content-Type':raw ? 'application/octet-stream' : 'application/json'}, body:raw ? data : JSON.stringify(data)};
  const response = await fetch(path, options);
  if (!response.ok) {
    const error = await response.json().catch(() => ({}));
    throw Error(error.error || '请求失败');
  }
  return response.json();
}
const post = (url, data) => api(url, data || {});
const query = data => new URLSearchParams(Object.entries(data).filter(([,v]) => v !== '')).toString();
const entry = (name, label, value='', type='text', extra='') =>
  '<label>'+esc(label)+'<input name="'+name+'" type="'+type+'" value="'+esc(value)+'" '+extra+'></label>';
const select = (name,label,options,selected='',extra='') =>
  '<label>'+esc(label)+'<select name="'+name+'" '+extra+'>'+options.map(([value,caption]) =>
    '<option value="'+esc(value)+'" '+(value===selected?'selected':'')+'>'+esc(caption)+'</option>').join('')+'</select></label>';
const option = values => values.map(v=>[v,v]);
const action = (id, label, primary=false) => '<button id="'+id+'" type="button" '+(primary?'class="primary"':'')+'>'+label+'</button>';
const status = value => '<span class="tag '+({pass:'good',fail:'bad',failed:'bad',reviewed:'good'}[value] || 'neutral')+'">'+esc(states[value] || value)+'</span>';
const datetime = value => String(value || '').replace('T',' ').slice(0,16);
async function movieTime(file) {
  // ISO BMFF/QuickTime movie creation time can be rewritten by editing tools.
  // The operator confirms this suggestion against the original capture.
  async function atom(start, end, type) {
    for (let offset=start, count=0; offset+8<=end && count<10000; count++) {
      const bytes=await file.slice(offset,offset+16).arrayBuffer();
      const header=new DataView(bytes);
      const name=String.fromCharCode(...new Uint8Array(bytes,4,4));
      let size=header.getUint32(0), overhead=8;
      if(size===1){if(bytes.byteLength<16)return null;size=Number(header.getBigUint64(8));overhead=16;}
      if(size===0)size=end-offset;
      if(size<overhead||offset+size>end||!Number.isSafeInteger(size))return null;
      if(name===type)return [offset+overhead,offset+size];
      offset+=size;
    }
    return null;
  }
  const movie=await atom(0,file.size,'moov');
  if(!movie)return '';
  const header=await atom(...movie,'mvhd');
  if(!header || header[1]-header[0]<12)return '';
  const view=new DataView(await file.slice(header[0],header[0]+12).arrayBuffer());
  const version=view.getUint8(0);
  if(version!==0 && version!==1)return '';
  const seconds=version===0?view.getUint32(4):Number(view.getBigUint64(4));
  const date=new Date((seconds-2082844800)*1000);
  if(!Number.isFinite(date.getTime()) || date.getFullYear()<2000 || date.getFullYear()>2100)return '';
  const z=n=>String(n).padStart(2,'0');
  return date.getFullYear()+'-'+z(date.getMonth()+1)+'-'+z(date.getDate())+'T'+z(date.getHours())+':'+z(date.getMinutes())+':'+z(date.getSeconds());
}
function readingTime(started, seconds) {
  if (seconds === null) return '—';
  const value = new Date(new Date(started).getTime() + seconds * 1000);
  return value.toLocaleTimeString('zh-CN',{hour:'2-digit',minute:'2-digit',hour12:false});
}
const headings = (title,detail='') => '<div class="heading"><div><h1>'+title+'</h1><p class="muted">'+detail+'</p></div></div>';
function table(columns, rows, style='') {
  return '<div class="table-scroll"><table class="'+style+'"><thead><tr>'+columns.map(c=>'<th>'+esc(c)+'</th>').join('')+
    '</tr></thead><tbody>'+rows.map(r=>'<tr>'+r.map(c=>'<td>'+c+'</td>').join('')+'</tr>').join('')+'</tbody></table></div>';
}
function bind(id, kind, callback) {
  document.getElementById(id)?.addEventListener(kind, async event => {
    event.preventDefault();
    const button = event.submitter || (event.currentTarget instanceof HTMLButtonElement ? event.currentTarget : null);
    if (button) button.disabled = true;
    try { await callback(event.currentTarget); }
    catch (error) { notice(error.message,true); }
    finally { if (button) button.disabled = false; }
  });
}
const values = form => Object.fromEntries(new FormData(form));

async function boot() {
  const state = await api('/api/status');
  person = state.user;
  if (person) return navigate(person.role==='admin'?'users':person.role==='inspector'?'jobs':'records');
  app.className = 'login';
  app.innerHTML = '<section class="panel"><h1>电子天平校验</h1><p class="muted">'+
    (state.setup?'首次使用，请创建本机管理员。':'登录本机工作台')+'</p><form id="login">'+
    entry('id','账号','','text','required maxlength="24" autocomplete="username"')+
    (state.setup?entry('name','姓名','','text','required maxlength="40"'):'')+
    entry('password','密码','','password','required maxlength="120" autocomplete="'+(state.setup?'new-password':'current-password')+'"')+
    (state.setup?'<small class="hint">请设置至少10个字符的密码。</small>':'')+
    '<button class="primary">'+(state.setup?'创建管理员':'登录')+'</button></form></section>';
  bind('login','submit',async form=>{
    const data=values(form);
    if(state.setup) await post('/api/setup',data);
    await post('/api/login',{id:data.id,password:data.password});
    await boot();
  });
}

const menu = {admin:[['users','账号管理'],['audit','操作日志'],['account','修改密码']],
  inspector:[['jobs','视频导入'],['records','记录查询'],['stats','每周统计'],['cards','识别卡'],['account','修改密码']],
  reviewer:[['records','记录与复核'],['stats','每周统计'],['devices','基础档案'],['cards','识别卡'],['account','修改密码']]};
function shell(active,html) {
  app.className = 'shell';
  app.innerHTML = '<aside class="nav"><div class="brand">天平校验<small>视频分析工作台</small></div>'+
    menu[person.role].map(([key,label])=>'<button data-tab="'+key+'" class="'+(active===key?'active':'')+'">'+label+'</button>').join('')+
    '<footer>本机离线工作空间<br>记录与证据关联保存</footer></aside><main><div class="topbar"><strong>电子天平校验系统</strong><span>'+
    esc(person.name)+' · '+roles[person.role]+action('exit','退出')+'</span></div><div class="content">'+html+'</div></main>';
  document.querySelectorAll('[data-tab]').forEach(button=>button.onclick=()=>navigate(button.dataset.tab).catch(e=>notice(e.message,true)));
  bind('exit','click',async()=>{++routeVersion;await post('/api/logout');await boot();});
}
async function navigate(name,arg) {
  tab=name;
  const version=++routeVersion;
  await pages[name](arg,version);
}
const pages = {};

pages.jobs = async (_,version) => {
  shell('jobs',headings('视频导入','在片头 20 秒内依次展示本人识别卡和天平识别卡。保持镜头固定，拍清数字、小数点和单位。')+
    '<section class="panel"><h2>新建分析任务</h2><form class="fields" id="upload">'+
    '<label class="wide">校验录像 <input name="video" type="file" accept=".mp4,.mov" required></label>'+
    entry('started','确认视频开始拍摄时间','','datetime-local','required step="1"')+
    '<button class="primary">导入并分析</button></form><p class="hint" id="time-hint">MP4 / MOV，单文件不超过 2 GB。请按原始拍摄信息确认时间。</p></section>'+
    '<section class="panel"><h2>分析任务</h2><div id="job-list"></div></section>');
  bind('upload','submit',async form=>{
    const file=form.elements.video.files[0];
    if(!file || file.size>2147483648) throw Error('请选择2GB以内的录像');
    await api('/api/upload?'+query({name:file.name,started:form.elements.started.value}),file,true);
    form.reset();notice('视频已登记，正在分析');await refresh();
  });
  const uploadForm=document.querySelector('#upload');
  uploadForm.elements.video.onchange=async ()=>{
    const file=uploadForm.elements.video.files[0];
    const hint=document.querySelector('#time-hint');
    uploadForm.elements.started.value='';
    if(!file)return;
    const suggestion=await movieTime(file).catch(()=>'');
    if(uploadForm.elements.video.files[0]!==file)return;
    if(suggestion){
      uploadForm.elements.started.value=suggestion;
      hint.textContent='已读取视频容器创建时间。剪辑或转码可能改写该时间，请和拍摄信息核对后提交。';
    }else{
      hint.textContent='视频无可用创建时间，请根据原始拍摄信息手工填写。';
    }
  };
  async function refresh(){
    if(version!==routeVersion) return;
    const jobs=await api('/api/jobs');
    const element=document.querySelector('#job-list');
    if(version!==routeVersion || !element) return;
    element.innerHTML=jobs.length ? table(['视频文件','拍摄时间','进度','操作'],jobs.map(j=>[
      esc(j.filename),datetime(j.started),status(j.state)+(j.state==='running'?' '+j.progress+'%':'')+
      (j.error?'<div class="inline-error">'+esc(j.error)+'</div>':''),
      j.state==='ready'?'<button data-record="'+j.id+'">核对记录</button>':
        ['failed','interrupted'].includes(j.state)?'<button data-retry="'+j.id+'">重新分析</button>':''
    ])):'<p class="empty">还没有导入视频。</p>';
    element.querySelectorAll('[data-record]').forEach(b=>b.onclick=()=>navigate('record',b.dataset.record).catch(e=>notice(e.message,true)));
    element.querySelectorAll('[data-retry]').forEach(b=>b.onclick=async()=>{try{await post('/api/retry',{id:b.dataset.retry});await refresh();}catch(e){notice(e.message,true);}});
  }
  await refresh();
  async function poll(){
    if(version!==routeVersion)return;
    try{await refresh();}catch(e){notice(e.message,true);}
    setTimeout(poll,2300);
  }
  setTimeout(poll,2300);
};

pages.records = async () => {
  const devices = await api('/api/devices');
  const result = await api('/api/records?'+query(filter));
  const exportQuery=query({device:filter.device||'',from:filter.from||'',to:filter.to||''});
  shell('records',headings('校验记录','按天平、日期和状态查询。')+
    '<section class="panel"><form id="filters" class="fields">'+select('device','天平',[['','全部'],...devices.map(d=>[d.id,d.id])],filter.device)+
    entry('from','开始日期',filter.from,'date')+entry('to','结束日期',filter.to,'date')+
    select('status','状态',[['','全部'],...['draft','submitted','reviewed'].map(s=>[s,states[s]])],filter.status)+
    '<button class="primary">查询</button>'+(person.role==='reviewer'?
      '<a class="button" href="/api/export?layout=daily&'+esc(exportQuery)+'">导出单日记录 PDF</a>'+
      '<a class="button" href="/api/export?layout=weekly&'+esc(exportQuery)+'">导出周统计 PDF</a>':'')+
    '</form></section><section class="panel">'+(result.records.length?table(['天平','拍摄时间','检验账号','状态','判定','查看'],
      result.records.map(r=>[esc(r.device.id),datetime(r.started),esc(r.owner),status(r.status),status(r.decision),
        '<button data-record="'+r.id+'">打开</button>'])):'<p class="empty">暂无记录。</p>')+
    '<p class="hint">共 '+result.count+' 条 · 第 '+result.page+' 页</p><div class="actions">'+
    (result.page>1?action('prev','上一页'):'')+(result.page*50<result.count?action('next','下一页'):'')+'</div></section>');
  bind('filters','submit',form=>{filter=values(form);return navigate('records');});
  bind('prev','click',()=>{filter.page=result.page-1;return navigate('records');});
  bind('next','click',()=>{filter.page=result.page+1;return navigate('records');});
  document.querySelectorAll('[data-record]').forEach(b=>b.onclick=()=>navigate('record',b.dataset.record).catch(e=>notice(e.message,true)));
};

pages.record = async id => {
  const r=await api('/api/record/'+id);
  const editable=person.role==='inspector' && r.owner===person.id && r.status!=='reviewed';
  const readOnly=editable?'':'readonly';
  const disabled=editable?'':'disabled';
  const missing=r.readings.some(v=>!v.value||!v.unit);
  const secs=number=>number===null?'':Number(number).toFixed(3).replace(/0+$/,'').replace(/\.$/,'');
  const rows=r.readings.map((v,i)=>{
    const result=r.results[i];
    return [esc(r.device.weights[Math.floor(i/3)].g)+' g / '+(i%3+1),
      '<input aria-label="第'+(i+1)+'项读数" name="value'+i+'" value="'+esc(v.value)+'" '+readOnly+'>',
      '<select aria-label="第'+(i+1)+'项原单位" name="unit'+i+'" '+disabled+'>'+
        [['','待确认'],...option(['g','mg'])].map(([key,label])=>'<option value="'+key+'" '+(v.unit===key?'selected':'')+'>'+label+'</option>').join('')+'</select>',
      '<select aria-label="第'+(i+1)+'项量程" name="range'+i+'" '+disabled+'>'+r.device.ranges.map(u=>'<option '+(v.range===u.max?'selected':'')+'>'+esc(u.max)+'</option>').join('')+'</select>',
      '<input aria-label="第'+(i+1)+'项视频秒数" name="at'+i+'" type="number" min="0" step="0.001" value="'+secs(v.seconds)+'" '+readOnly+'>',
      '<span data-reading-time="'+i+'">'+(v.seconds===null?'—':esc(readingTime(r.started,v.seconds)))+'</span>',
      esc(result.lo+'～'+result.hi),result.ok===null?status('incomplete'):status(result.ok?'pass':'fail'),
      '<button type="button" data-frame="'+i+'">查看</button>'];
  });
  const checkRows=[['clean','清洁完成'],['level','水平调节'],['internal','内部校正通过']];
  shell('records',headings('记录核对','每条示值关联一个视频时间点，已复核记录锁定。')+
    '<section class="panel context"><b>'+esc(r.device.id)+'</b><span>'+esc(r.device.serial)+'</span><span>'+datetime(r.started)+'</span>'+
    status(r.status)+status(r.decision)+action('back','返回记录列表')+'</section>'+
    '<div class="split"><section class="panel"><h2>九次称量</h2>'+
    (missing?'<p class="hint">存在漏读或单位待确认。请按原视频称量顺序核对全部九次，再补齐读数、原单位和证据时间。</p>':'')+
    '<form id="measure">'+
    table(['砝码 / 次','原始值','原单位','量程 g','视频秒数','测量时间','限度 g','判定','证据'],rows,'readings')+
    '<div class="checks">'+checkRows.map(([k,label])=>select(k,label,[['','请选择'],['yes','是'],['no','否'],
      ...(k==='internal'?[['na','不适用']]:[])],r.checks[k]===null?'':r.checks[k]==='na'?'na':r.checks[k]?'yes':'no',disabled)).join('')+
    '</div><div class="stack"><label>备注<textarea name="remark" maxlength="240" '+readOnly+'>'+esc(r.remark)+'</textarea></label>'+
    (editable?entry('reason','修改原因（修改读数、量程、证据或待复核记录时填写）','','text','maxlength="240"'):'')+'</div>'+
    '<div class="actions record-actions">'+(editable?action('save','保存')+action('submit','提交复核',true):'')+
    (person.role==='reviewer'&&r.status==='submitted'?action('review','确认并锁定',true):'')+
    (person.role==='reviewer'&&r.status==='reviewed'?'<a class="button primary" href="/api/export?id='+r.id+'">导出本条 PDF</a>':'')+
    '</div></form></section><aside class="panel evidence"><h2>视频证据</h2><p id="capture-info" class="hint">从表格选择读数查看截图；补录时拖动视频进度定位画面。</p>'+
    '<video id="video" controls preload="metadata" src="/api/media/'+r.id+'/video"></video><img id="frame" hidden alt="读数证据帧">'+
    (editable?action('use-time','填入所选行的视频时间'):'')+
    '<p class="hint">'+(r.submitter?'检验确认 '+esc(r.submitter.name)+' · '+datetime(r.submitter.time)+'<br>':'')+
    (r.reviewer?'复核确认 '+esc(r.reviewer.name)+' · '+datetime(r.reviewer.time):'')+'</p></aside></div>');
  let selected=0;
  const video=document.querySelector('#video');
  const frame=document.querySelector('#frame');
  const form=document.querySelector('#measure');
  function updateTime(i) {
    const input=form.elements['at'+i];
    document.querySelector('[data-reading-time="'+i+'"]').textContent =
      input.value===''?'—':readingTime(r.started,Number(input.value));
  }
  if(editable) r.readings.forEach((_,i)=>form.elements['at'+i].oninput=()=>updateTime(i));
  document.querySelectorAll('[data-frame]').forEach(button=>button.onclick=()=>{
    selected=Number(button.dataset.frame);
    const reading=r.readings[selected];
    document.querySelector('#capture-info').textContent='第 '+(selected+1)+' 项 · '+reading.source+
      (reading.seconds===null?'':' · 读数时间 '+readingTime(r.started,reading.seconds)+' · 视频 '+reading.seconds+' 秒');
    frame.hidden=!reading.frame;
    if(reading.frame) frame.src='/api/media/'+r.id+'/'+reading.frame;
    if(reading.seconds!==null && video.readyState>0)video.currentTime=reading.seconds;
  });
  video.onerror=()=>{document.querySelector('#capture-info').textContent='浏览器无法播放此编码，可使用系统播放器确认秒数，已保存的证据帧仍可查看。';};
  bind('use-time','click',()=>{
    form.elements['at'+selected].value=video.currentTime.toFixed(3);
    updateTime(selected);
    notice('已填写第 '+(selected+1)+' 项视频秒数');
  });
  bind('back','click',()=>navigate('records'));
  for(const operation of ['save','submit','review'])bind(operation,'click',async()=>{
    if(operation==='review'&&!confirm('确认复核并锁定这条记录？'))return;
    const d=values(form);
    const payload={revision:r.revision};
    if(operation!=='review'){
      payload.readings=Array.from({length:9},(_,i)=>({value:d['value'+i],unit:d['unit'+i],range:d['range'+i],
        seconds:d['at'+i]===''?null:Number(d['at'+i])}));
      payload.checks=Object.fromEntries(checkRows.map(([key])=>[key,{yes:true,no:false,na:'na'}[d[key]]??null]));
      payload.remark=d.remark;payload.reason=d.reason;
    }
    await post('/api/record/'+r.id+'/'+operation,payload);
    notice({save:'修改已保存',submit:'已提交复核',review:'已复核并锁定'}[operation]);await navigate('record',r.id);
  });
};

pages.users = async () => {
  const users=await api('/api/users');
  shell('users',headings('账号管理','为检验、复核人员分别创建实名账号。')+
    '<section class="panel"><form id="add-user" class="fields">'+entry('id','账号','','text','required')+
    entry('name','姓名','','text','required')+select('role','角色',[['inspector','检验人员'],['reviewer','复核人员']])+
    entry('card','人员卡编号（仅检验人员）','','text','placeholder="JY01"')+
    entry('password','初始密码','','password','required minlength="10" autocomplete="new-password"')+'<button class="primary">创建账号</button></form></section>'+
    '<section class="panel">'+table(['账号','姓名','角色','人员卡','状态','操作'],users.map(u=>[
      esc(u.id),esc(u.name),roles[u.role],esc(u.card||'—'),u.active?'启用':'停用',
      u.role==='admin'?'—':'<button data-user="'+esc(u.id)+'" data-active="'+Boolean(u.active)+'">'+(u.active?'停用':'启用')+'</button>'
    ]))+'</section>');
  bind('add-user','submit',async form=>{await post('/api/users',values(form));notice('账号已创建');await navigate('users');});
  document.querySelectorAll('[data-user]').forEach(b=>b.onclick=async()=>{try{await post('/api/user-state',{id:b.dataset.user,active:b.dataset.active!=='true'});await navigate('users');}catch(e){notice(e.message,true);}});
};

pages.audit = async () => {
  const rows=await api('/api/audit');
  shell('audit',headings('操作日志','最近500条关键操作及变更明细。')+'<section class="panel"><div class="actions">'+
    action('backup','立即备份数据库')+'</div><p class="hint">录像和证据与数据库分开保存。迁移或归档时请一并保留。</p></section><section class="panel">'+table(['时间','人员','操作','对象','明细'],
    rows.map(r=>[datetime(r.time),esc(r.actor),esc(r.action),esc(r.subject),
      '<details><summary>展开</summary><pre>'+esc(JSON.stringify(JSON.parse(r.detail),null,2))+'</pre></details>']))+'</section>');
  bind('backup','click',async()=>{const saved=await post('/api/backup');notice('备份已保存：'+saved.file);await navigate('audit');});
};
pages.account = async () => {
  shell('account',headings('修改密码')+'<section class="panel"><form id="password" class="fields">'+
    entry('old','原密码','','password','required autocomplete="current-password"')+
    entry('new','新密码','','password','required minlength="10" autocomplete="new-password"')+
    '<button class="primary">更新密码</button></form></section>');
  bind('password','submit',async form=>{await post('/api/password',values(form));form.reset();notice('密码已更新');});
};
pages.cards = async () => {
  const devices=await api('/api/devices');
  const cards=[...(person.card?[['人员 '+person.name,'P:'+person.card]]:[]),
    ...devices.filter(d=>d.active).map(d=>['天平 '+d.id+' '+d.name,'T:'+d.id])];
  shell('cards',headings('人员与天平识别卡','片头 20 秒内依次展示本人卡和本次使用的天平卡，每张建议停留至少 3 秒。')+
    (cards.length?'<div class="actions screen-only">'+action('print-cards','打印识别卡',true)+'</div>':'')+
    '<div class="qr-group">'+cards.map(([label,code])=>'<section class="panel"><h3>'+esc(label)+'</h3><p>'+esc(code)+
    '</p><img class="qr" src="/api/card?code='+encodeURIComponent(code)+'" alt="'+esc(label)+'识别卡"></section>').join('')+'</div>');
  bind('print-cards','click',async()=>{
    await Promise.all(Array.from(document.querySelectorAll('.qr'),img=>img.decode()));
    document.body.classList.add('printing-cards');
    try { window.print(); } finally { document.body.classList.remove('printing-cards'); }
  });
};
pages.devices = async existing => {
  const devices=await api('/api/devices');
  const template=await api('/api/template');
  const d=existing||devices[0];
  const rangeFields=[0,1].map(i=>entry('max'+i,'量程'+(i+1)+'上限 g',d.ranges[i]?.max)+
    entry('precision'+i,'量程'+(i+1)+'精度 mg',d.ranges[i]?.resolution_mg)).join('');
  const weights=d.weights.map((w,i)=>entry('weight'+i,'砝码'+(i+1)+' g',w.g)+entry('weightRange'+i,'砝码'+(i+1)+'对应量程',w.range)).join('');
  shell('devices',headings('天平档案与模板','档案和模板随校验记录保存快照。')+
    '<section class="panel"><div class="actions">'+devices.map(x=>'<button data-device="'+esc(x.id)+'">'+esc(x.id)+(x.active?'':'（停用）')+'</button>').join('')+action('new-device','新增档案')+'</div>'+
    '<form class="stack" id="device"><h2>设备档案</h2><div class="fields">'+entry('id','天平编号',d.id,'text',d.id?'readonly':'required')+entry('name','名称',d.name)+
    entry('serial','设备唯一号',d.serial)+entry('location','科室',d.location)+entry('weight_box','砝码盒编号',d.weight_box)+
    entry('internal_mode','内部校正方式',d.internal_mode||'手动触发')+
    entry('tolerance','允许误差 %',d.tolerance)+select('unit','屏幕常用单位',option(['g','mg']),d.unit)+
    entry('stable_seconds','稳定时长（秒）',d.stable_seconds,'number','required min="2" max="3" step="0.1"')+
    '</div><div class="fields">'+rangeFields+'</div><div class="fields">'+weights+'</div><div class="fields">'+
    ['左边','上边','宽度','高度'].map((label,i)=>entry('roi'+i,'通用取景 '+label+'（比例）',d.roi[i])).join('')+
    '</div><div class="fields">'+['左边','上边','宽度','高度'].map((label,i)=>entry('portrait'+i,'竖屏取景 '+label+'（比例）',d.portrait_roi?.[i])).join('')+
    '</div><p class="hint">比例从视频左上角起算。竖屏取景四项留空时使用通用取景。第二量程为空时按单量程保存。</p>'+
    '<div class="actions"><button class="primary">保存天平档案</button>'+
    (d.id?action('change-device-state',d.active?'停用这台天平':'恢复这台天平'):'')+'</div></form></section>'+
    '<section class="panel"><h2>报告模板</h2><form id="template" class="fields">'+entry('title','报告标题',template.title,'text','required maxlength="40"')+
    entry('footer','页尾说明',template.footer,'text','maxlength="160"')+'<button class="primary">保存模板</button></form></section>');
  document.querySelectorAll('[data-device]').forEach(b=>b.onclick=()=>navigate('devices',devices.find(x=>x.id===b.dataset.device)).catch(e=>notice(e.message,true)));
  bind('new-device','click',()=>navigate('devices',{...d,id:'',serial:'',name:'',weight_box:'',portrait_roi:null,stable_seconds:2}));
  bind('change-device-state','click',async()=>{
    if(d.active&&!confirm('停用 '+d.id+'？停用后不能用该设备新建校验记录，历史记录仍可查看。'))return;
    await post('/api/device-state',{id:d.id,active:!d.active});
    await navigate('devices',{...d,active:!d.active});
  });
  bind('device','submit',async form=>{
    const data=values(form);
    data.ranges=[0,1].filter(i=>i===0||data['max'+i]).map(i=>({max:data['max'+i],resolution_mg:data['precision'+i]}));
    data.weights=[0,1,2].map(i=>({g:data['weight'+i],range:data['weightRange'+i]}));
    data.roi=[0,1,2,3].map(i=>Number(data['roi'+i]));
    const portrait=[0,1,2,3].map(i=>data['portrait'+i].trim());
    if(portrait.some(Boolean)&&!portrait.every(Boolean))throw Error('请填写全部四项竖屏取景比例，或全部留空');
    data.portrait_roi=portrait.every(Boolean)?portrait.map(Number):null;
    await post('/api/devices',data);notice('档案已保存');await navigate('devices');
  });
  bind('template','submit',async form=>{await post('/api/template',values(form));notice('模板已保存');});
};
function trendChart(history, weightIndex) {
  const nominal=Number(history[0].weights[weightIndex].g);
  const points=history.flatMap(row=>[0,1,2].map(repeat=>{
    const index=weightIndex*3+repeat;
    return {row,repeat,result:row.results[index],shown:row.shown[index],time:new Date(row.started).getTime()};
  }));
  let low=nominal*0.998, high=nominal*1.002;
  for(const point of points) {
    const value=Number(point.result.grams);
    low=Math.min(low,value);
    high=Math.max(high,value);
  }
  const first=points.at(-1).time, last=points[0].time;
  const axisText=(value)=>value.toLocaleString('zh-CN',{maximumFractionDigits:8,useGrouping:false});
  const scale=[0,1,2,3,4].map(i=>'<div class="trend-line" data-y="'+i*25+'"><span>'+
    esc(axisText(low+(high-low)*i/4))+'</span></div>').join('');
  const axisDate=(value)=>new Date(value).toLocaleDateString('zh-CN',{year:'numeric',month:'2-digit',day:'2-digit'});
  const axisDates=first===last?'<span>'+axisDate(first)+'</span>':'<span>'+axisDate(first)+'</span><span>'+axisDate(last)+'</span>';
  const plotted=points.map(p=>{
    const x=(first===last?50:5+90*(p.time-first)/(last-first))+(p.repeat-1)*1.1;
    const y=100*(Number(p.result.grams)-low)/(high-low);
    const label=datetime(p.row.started)+' · 第 '+(p.repeat+1)+' 次 · '+p.shown.value+' '+p.shown.unit+
      ' · '+(p.result.ok?'通过':'超限');
    return '<span class="trend-dot '+(p.result.ok?'trend-ok':'trend-bad')+'" data-x="'+x+'" data-y="'+y+
      '" title="'+esc(label)+'" aria-hidden="true"></span>';
  }).join('');
  return '<section class="panel"><h2>'+esc(history[0].weights[weightIndex].g)+' g 砝码</h2>'+
    '<div class="trend-unit">测量示值（g）</div><div class="trend-plot" aria-hidden="true">'+scale+plotted+'</div>'+
    '<div class="trend-dates '+(first===last?'single':'')+'">'+axisDates+'</div>'+
    '<details><summary>查看原始读数、换算值及判定</summary>'+
    table(['校验时间','次数','原始示值','换算值 g','限度 g','判定'],points.map(p=>[
      datetime(p.row.started),p.repeat+1,esc(p.shown.value+' '+p.shown.unit),esc(p.result.grams),
      esc(p.result.lo+'～'+p.result.hi),status(p.result.ok?'pass':'fail')]))+'</details></section>';
}
pages.stats = async params => {
  const devices=await api('/api/devices');
  const filter={device:devices[0]?.id||'',...params};
  const report=await api('/api/stats?'+query({device:filter.device,from:filter.from||'',to:filter.to||''}));
  const configurations=new Map();
  for(const row of report.history) {
    const key=row.weights.map(w=>w.g).join(' / ');
    if(!configurations.has(key))configurations.set(key,[]);
    configurations.get(key).push(row);
  }
  const choices=Array.from(configurations.keys());
  const weightSet=choices.includes(filter.weightSet)?filter.weightSet:choices[0];
  const history=configurations.get(weightSet);
  shell('stats',headings('每周统计与读数趋势','按天平查看已复核记录。每次校验在三张图中各显示三次测量，红点表示超限。')+
    '<section class="panel"><form id="stats-filter" class="fields">'+
    select('device','天平',devices.map(d=>[d.id,d.id+(d.active?'':'（停用）')]),filter.device)+
    entry('from','开始日期',filter.from,'date')+entry('to','结束日期',filter.to,'date')+'<button class="primary">查询</button></form></section>'+
    '<section class="panel"><h2>每周汇总</h2>'+(report.weeks.length?table(['周','记录数','通过','不通过'],
      report.weeks.map(w=>[esc(w.week),w.total,w.pass,w.fail])):'<p class="empty">暂无已复核记录</p>')+'</section>'+
    (choices.length>1?'<section class="panel">'+select('weightSet','砝码组合 g',option(choices),weightSet)+'</section>':'')+
    (history?[0,1,2].map(i=>trendChart(history,i)).join(''):''));
  bind('stats-filter','submit',form=>navigate('stats',values(form)));
  document.querySelectorAll('.trend-line,.trend-dot').forEach(point=>{
    point.style.bottom=point.dataset.y+'%';
    if (point.dataset.x) point.style.left=point.dataset.x+'%';
  });
  const selector=document.querySelector('[name="weightSet"]');
  if(selector) selector.onchange=()=>navigate('stats',{...filter,weightSet:selector.value}).catch(e=>notice(e.message,true));
};
boot().catch(error=>{app.textContent=error.message;});
