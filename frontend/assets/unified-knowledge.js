/* 统一知识库正式工作台。数据均来自 API；不注入预览样例。 */
(function (global) {
  'use strict';
  var root = '/feishu-knowledge';
  var sourceKeys = ['name','business_type','product_name','draft_url','draft_sheet','formal_url','formal_sheet','nonstandard_sheet','inactive_sheet',
    'active_status','inactive_status','pending_status','approval_status','enabled','publish_enabled','takeover_enabled'];
  function freshSource() {
    return {id:'new',name:'',business_type:'self_operated',product_name:'',draft_url:'',draft_sheet:'Sheet1',
      formal_url:'',formal_sheet:'知识库主表',nonstandard_sheet:'',inactive_sheet:'',active_status:'生效中',inactive_status:'已停用',
      pending_status:'待审核',approval_status:'已审核',enabled:true,publish_enabled:false,takeover_enabled:false};
  }
  function validLink(url) {
    try { var parsed = new URL(url); return parsed.protocol === 'https:' && parsed.hostname.endsWith('.feishu.cn') && !parsed.username && !parsed.password; }
    catch (_) { return false; }
  }
  var labels = {
    queued:'已排队',running:'执行中',retry:'等待重试',success:'执行成功',failed:'执行失败',
    pending_delivery:'待投递',delivery_failed:'投递失败',deliver_failed:'投递失败',awaiting_review:'待飞书审核',
    approved_pending_publish:'已审核待发布',published_pending_sync:'已发布待回流',
    published:'已发布待回流',synced:'同步完成',publish_failed:'发布失败',
    blocked_identity:'身份冲突',blocked_review:'审核状态待确认',blocked_after_review:'审核后内容变化',blocked_missing_draft:'飞书草稿缺失',rejected:'已退回',
    matching:'自动匹配中',matching_failed:'自动匹配失败',quality_hold:'自动质量检查未通过',scope_hold:'等待上游补齐品类',draft_queued:'草稿已登记',covered:'已有知识完整覆盖',
    complete:'初始化完成',waiting_index:'等待回填与索引',partial:'部分成功',completed:'已完成',
    pending:'待处理',processing:'处理中',superseded:'已被新版本替代',ready:'已就绪',not_applicable:'无需索引',
    active:'关联正常',missing_formal:'正式库记录缺失',blocked_missing_formal:'正式库记录缺失，等待对账'
  };
  var taskNames = {deliver:'草稿投递',poll:'审核状态读取',publish:'正式发布',pull:'正式库回流',
    backfill:'中台 ID 回填',finalize:'同步完成核验',match:'全库匹配',baseline:'存量初始化',baseline_finalize:'初始化核验'};
  var configComponent = {
    props:['state'],
    emits:['select-source','new-source','save-source','verify','discover','save-schedule','baseline','confirm-baseline','download-baseline','transfer-pending'],
    template: `<div class="uk-page">
      <div class="uk-notice"><b>飞书统一维护</b><span>普通电子表格保留多个工作表。人工在飞书维护正文和审核，答疑后台负责发布、回流、ID 回填与索引。</span></div>
      <div class="bar"><span class="tt">品类来源配置</span><button class="btn bp" @click="$emit('new-source')">＋ 添加品类</button><span class="tg tg-r" v-if="state.mock">本地模拟模式</span><span class="hint" v-else>{{state.ready?'应用凭据已配置；请继续验证读取':'尚未配置飞书应用凭据'}}</span></div>
      <div class="tw"><table class="review-table"><thead><tr><th>品类 / 业务</th><th>来源名称</th><th>读取验证</th><th>存量初始化</th><th>自动发布 / 接管</th><th>操作</th></tr></thead><tbody>
        <tr v-for="s in state.sources" :key="s.id"><td>{{s.product_name}} · {{s.business_type==='aggregated'?'聚合回收':'自营回收'}}</td><td>{{s.name}}</td><td>{{s.verified_at?'读取验证通过':'待验证'}}{{s.enabled?'':' · 已停用'}}</td><td>{{s.baseline_confirmed_at?'已完成':s.baseline_status==='queued'?'已排队':s.baseline_status==='waiting_index'?'等待回填与索引':'待初始化'}}</td><td>{{s.publish_enabled?'发布开启':'发布关闭'}} / {{s.takeover_enabled?'已接管':'未接管'}}</td><td><button class="btn bd bsm" @click="$emit('select-source',s)">{{state.config.id===s.id?'正在配置':'配置'}}</button></td></tr>
        <tr v-if="!state.sources.length"><td colspan="6" class="review-empty">尚未配置品类来源，请添加品类后填写实际表格与工作表。</td></tr>
      </tbody></table></div>
      <div class="uk-config-grid">
        <section class="uk-card"><h3>{{state.config.id==='new'?'添加品类':state.config.product_name+'接入配置'}}</h3>
          <label>来源名称<input class="inp" v-model="state.config.name" placeholder="例如：手机统一知识库"></label>
          <div class="uk-pair"><label>来源品类<input class="inp" v-model="state.config.product_name" :readonly="state.config.business_type==='aggregated'" placeholder="例如：手机；聚合共用：聚合回收"></label><label>业务类型<select class="inp" v-model="state.config.business_type" @change="state.config.product_name=state.config.business_type==='aggregated'?'聚合回收':''"><option value="self_operated">自营回收</option><option value="aggregated">聚合回收</option></select></label></div>
          <p class="hint" v-if="state.config.business_type==='aggregated'">所有聚合品类共用【聚合回收】草稿和【聚合回收】知识库。每条知识的“适用范围”填写实际品类，如“洗衣机、空调”；多个品类也可换行填写。</p>
          <label>草稿箱电子表格链接<input class="inp" v-model="state.config.draft_url" placeholder="飞书 Wiki 或 Sheets 链接"></label>
          <label>正式库电子表格链接<input class="inp" v-model="state.config.formal_url" placeholder="飞书 Wiki 或 Sheets 链接"></label>
          <div class="uk-pair"><label>草稿工作表<input class="inp" v-model="state.config.draft_sheet"></label><label>知识正文主表<input class="inp" v-model="state.config.formal_sheet" placeholder="知识库主表"></label><label>已禁用工作表（选填）<input class="inp" v-model="state.config.inactive_sheet" placeholder="留空则按正文生效状态管理"></label></div>
          <p class="hint">草稿箱不按正式 Sheet 拆分，统一审核后，总部标准和业务沉淀均写入“知识库主表”，通过“知识来源”字段区分。12 个自营品类分别使用各自的主表；聚合回收共用主表，适用范围填写实际品类。其他 Sheet 沿用百晓生对应品类的结构，个性化配置信息走专用同步，品牌ID、变更记录及专属辅助表保持原结构。</p>
          <p class="hint">已有来源改主表名称：先停用来源、关闭接管和自动发布并保存，处理完在途任务；在飞书将原物理 Sheet 改名为“知识库主表”，再修改这里的名称。保存时核对原 Sheet 身份，重新验证、启用来源并完成初始化后恢复接管。</p>
          <p class="hint" v-if="state.config.nonstandard_sheet">历史正文表：{{state.config.nonstandard_sheet}}（仅同步对账，新增和修订统一使用主表）。请在飞书保留关联键和知识 ID，将历史记录移入主表；历史表清空并停用来源后，可取消绑定。<button class="btn bd" @click="state.config.nonstandard_sheet=''">合并后取消历史表绑定</button></p>
          <details><summary>表格状态值</summary><div class="uk-pair"><label>待审核<input class="inp" v-model="state.config.pending_status"></label><label>已审核<input class="inp" v-model="state.config.approval_status"></label><label>生效<input class="inp" v-model="state.config.active_status"></label><label>停用<input class="inp" v-model="state.config.inactive_status"></label></div></details>
          <div class="uk-checks"><label><input type="checkbox" v-model="state.config.enabled">启用来源</label><label><input type="checkbox" v-model="state.config.publish_enabled">答疑后台自动发布</label><label><input type="checkbox" v-model="state.config.takeover_enabled">接管业务沉淀与维护入口</label></div>
          <p class="hint">接管前需完成存量初始化。自动发布开启时，此来源应只由答疑后台执行草稿转正式。</p>
          <div class="uk-actions"><button class="btn bp" @click="$emit('save-source')" :disabled="state.loading">保存配置</button><button class="btn bd" @click="$emit('verify')" :disabled="state.loading || state.config.id==='new'">验证读取</button><button class="btn bd" @click="$emit('discover')" :disabled="state.loading">发现表格 / 工作表</button></div>
          <p class="hint">保存配置不代表连接成功；写权限由实际投递、发布、回填后的回读确认。</p>
          <pre class="uk-content" v-if="state.discovery">{{JSON.stringify(state.discovery,null,2)}}</pre>
        </section>
        <section class="uk-card"><h3>自动同步计划 · 全部启用品类</h3>
          <label class="uk-inline"><input type="checkbox" v-model="state.schedule.enabled">启用定期同步</label>
          <div class="uk-pair"><label>同步频率<select class="inp" v-model="state.schedule.frequency"><option value="daily">每天</option><option value="weekly">每周</option><option value="monthly">每月</option></select></label><label>执行时间<input type="time" class="inp" v-model="state.schedule.time"></label></div>
          <label v-if="state.schedule.frequency==='weekly'">每周执行日<select class="inp" v-model.number="state.schedule.weekday"><option v-for="d in 7" :value="d">星期{{['一','二','三','四','五','六','日'][d-1]}}</option></select></label>
          <template v-if="state.schedule.frequency==='monthly'"><label class="uk-inline"><input type="checkbox" v-model="state.schedule.month_end">月末最后一天</label><label v-if="!state.schedule.month_end">每月执行日<select class="inp" v-model.number="state.schedule.monthday"><option v-for="d in 31" :value="d">{{d}} 日</option></select></label><p class="hint">选择 29～31 日时，不足该日期按月末执行。</p></template>
          <div class="uk-notice">北京时间 · Asia/Shanghai<br>下次执行：{{state.nextRun || '未安排'}}<br>{{state.workerEnabled?'定期调度已启用':'后台定期调度未启用，保存计划后需配置 FEISHU_SYNC_ENABLED'}}</div>
          <p class="hint">正式库按此计划回流。草稿投递和发布走独立任务；审核状态由后台定期读取。</p>
          <button class="btn bp" @click="$emit('save-schedule')" :disabled="state.loading">保存循环计划</button>
          <h3>字段约定</h3><p class="hint">自营 12 品类分别绑定草稿箱与正式库，品类由来源提供；其余品类共用聚合回收来源，实际品类写在“适用范围”。两表均无需新增“适用类目”列。正式库保留 15 个业务字段，草稿箱保留 18 个业务字段；两表均需“知识关联键”，草稿另需“基准版本”。按实际表头定位，支持调整列顺序；已有“适用类目”列须与范围一致。品牌、机型、场景限制可使用包含“品类、品牌、机型、场景”数组的 JSON 保留。</p>
          <details><summary>正式知识字段 · 15 列</summary><p class="uk-content">{{state.formalFields.filter(h=>h!=='适用类目').join('、')}}</p></details>
          <details><summary>草稿字段 · 18 列</summary><p class="uk-content">{{state.draftFields.filter(h=>h!=='适用类目').join('、')}}</p></details>
          <p class="hint">业务沉淀按品类进入对应草稿箱，人工在飞书复核后发布到该品类正式库，再同步中台并回填知识 ID。自动投递需有明确品类及已完成接管的来源；品类缺失时暂停投递。</p>
          <h3>技术字段 · 系统维护</h3>
          <dl class="uk-fields"><dt>正式库技术字段</dt><dd>{{state.formalTechFields.join('、')}}</dd><dt>草稿箱技术字段</dt><dd>{{state.draftTechFields.join('、')}}</dd></dl>
          <p class="hint">在飞书添加上述同名表头即可，中台按表头自动识别，无需另建字段映射。知识关联键用于定位同一知识，修订沿用原键；基准版本用于阻止旧草稿覆盖新内容，由系统生成，新增草稿可为空。</p>
          <p class="hint">新草稿编号如 D-00001，新知识关联键如 K-00001，由系统统一递增分配；修订沿用原知识关联键。已有编号和人工填写的有效编号继续保留，基准版本由系统维护。</p>
          <p class="hint">字段值可在“草稿跟踪 → 详情与差异”和正式知识详情查看；未同步的飞书记录不会立即出现在中台。</p>
          <h3>CDN 图片与视频</h3>
          <p class="hint">在“知识内容”中保留正文，并按下面格式插入 HTTPS 媒体链接；普通 URL 保留为文字。</p>
          <pre class="uk-content">[img:https://你的CDN域名/图片.png]
[video:https://你的CDN域名/视频.mp4]</pre>
          <p class="hint">已使用有效 CDN 外链的媒体无需配置 FEISHU_MEDIA_BASE_URL；该配置仅用于仍需导出本地上传文件的媒体。外链访问和播放需在实际同步后验证。</p>
        </section>
      </div>
      <section class="uk-card"><div class="bar"><span class="tt">存量初始化与待审核知识处理</span><button class="btn bd" @click="$emit('baseline')" :disabled="state.loading || state.config.id==='new'">预览完整清单</button><button class="btn bd" v-if="state.baseline" @click="$emit('download-baseline')">下载清单</button></div>
        <p class="hint">包含当前有效且未变更的知识。正式内容有差异、身份不明或本地媒体未迁移时先阻止；待审核记录单独列出，不直接当成正式知识。</p>
        <template v-if="state.baseline"><div class="uk-notice">有效知识 {{state.baseline.total}} 条 · 待审核 {{state.baseline.pending_total}} 条 · 阻塞 {{state.baseline.blockers.length}} 项</div>
          <p class="uk-error" v-for="error in state.baseline.blockers" :key="error">{{error}}</p>
          <div class="uk-manifest"><table class="review-table"><thead><tr><th>ID</th><th>标题</th><th>正式 Sheet</th><th>计划动作</th><th>待处理</th></tr></thead><tbody><tr v-for="r in state.baseline.records" :key="r.id"><td>{{r.id}}</td><td>{{r.title}}</td><td>{{r.sheet || '复用所属来源'}}</td><td>{{ ({append:'补齐正式库',existing:'核对现有绑定',shared:'复用已绑定来源'})[r.action] || r.action }}</td><td>{{(r.blockers || []).join('；') || '—'}}</td></tr></tbody></table></div>
          <button class="btn bp" @click="$emit('confirm-baseline')" :disabled="state.loading || !state.baseline.ready">确认此清单并排队初始化</button>
          <div class="uk-manifest" v-if="state.baseline.pending.length"><table class="review-table"><thead><tr><th>选择</th><th>原 ID</th><th>标题</th><th>原状态</th><th>处理说明</th></tr></thead><tbody><tr v-for="r in state.baseline.pending" :key="r.id"><td><input type="checkbox" :value="r.id" v-model="state.pendingIds"></td><td>{{r.id}}</td><td>{{r.title}}</td><td>{{r.status}}</td><td>{{r.disposition}}</td></tr></tbody></table><button class="btn bd" @click="$emit('transfer-pending')" :disabled="!state.pendingIds.length || state.loading">所选记录转飞书待审核草稿</button></div>
        </template>
      </section>
    </div>`
  };
  var detailComponent = {
    props:['detail','draftFields','formalFields'],
    emits:['close','maintain','retry'],
    methods:{
      text:function(v){return typeof v === 'object' ? JSON.stringify(v,null,2) : String(v || '—');},
      label:function(v){return labels[v] || v || '—';},
      lifecycle:function(v){return this.detail.type==='knowledge'?({published:'已生效',deprecated:'已停用',draft:'历史草稿',review:'历史待审核'}[v] || this.label(v)):this.label(v);},
      live:function(){var i=this.detail.item;return (i.feishu_draft_ref || {}).latest_fields || (i.approval_snapshot || {}).fields || i.fields || {};},
      content:function(){var c=this.detail.item.content;return typeof c === 'string' ? [{type:'text',value:c}] : ((c || {}).blocks || []);},
      mediaUrl:function(b){var u=b.external_url || (b.media_id?'/uploads/'+encodeURIComponent(b.media_id.replace('/uploads/','')):'');return u.startsWith('https://') || u.startsWith('http://') || u.startsWith('/uploads/')?u:'';}
    },
    template:`<div class="uk-detail-mask" @click.self="$emit('close')"><section class="uk-detail" role="dialog" aria-modal="true" aria-labelledby="uk-detail-title" tabindex="-1">
      <header><div><small>{{detail.type==='draft'?'草稿详情与差异':detail.type==='task'?'同步任务详情':'正式知识详情'}}</small><h3 id="uk-detail-title">{{detail.item.title || (detail.item.fields || {})['主标题'] || detail.item.id}}</h3></div><button class="btn bd bsm" @click="$emit('close')" aria-label="关闭详情">×</button></header>
      <div class="uk-detail-body"><div class="uk-meta"><span>{{detail.item.id}}</span><span class="tg tg-l">{{lifecycle(detail.item.status)}}</span></div>
        <template v-if="detail.type==='draft'">
          <div class="uk-notice">人工修改和审核统一在飞书。下方原始生成稿保留不变，当前稿来自最近一次成功读取。</div>
          <dl class="uk-fields"><dt>知识关联键</dt><dd>{{detail.item.correlation_key || '尚未登记'}}</dd><dt>基准版本</dt><dd>{{detail.item.base_version || '新增无基准'}}</dd><dt>目标知识</dt><dd>{{detail.item.target_knowledge_id || (detail.item.status==='synced'?'已回流，ID 见同步记录':'新增，回流后生成中台 ID')}}</dd></dl>
          <h4>匹配与处理依据</h4><p class="uk-content">{{live()['差异及处理说明'] || detail.item.note}}</p>
          <div class="uk-diff"><section><h4>原知识快照</h4><pre>{{live()['原文快照'] || '没有可复用的原知识'}}</pre></section><section><h4>当前飞书正文 / 待投递正文</h4><pre>{{live()['知识内容']}}</pre></section></div>
          <h4>审核意见与执行结果</h4><blockquote>{{live()['审核意见'] || '尚未读取到审核意见'}}</blockquote><p class="uk-content">{{detail.item.note}}</p>
          <details><summary>当前稿业务字段与品类</summary><dl class="uk-fields"><template v-for="h in draftFields" :key="h"><dt>{{h}}</dt><dd>{{text(live()[h])}}</dd></template></dl></details>
          <details><summary>查看原始生成稿</summary><dl class="uk-fields"><template v-for="h in draftFields" :key="h"><dt>{{h}}</dt><dd>{{text((detail.item.fields || {})[h])}}</dd></template></dl></details>
        </template>
        <template v-else-if="detail.type==='task'"><dl class="uk-fields"><dt>处理环节</dt><dd>{{detail.item.task_label}}</dd><dt>尝试次数</dt><dd>{{detail.item.attempt_count}}</dd><dt>目标关联键 / 草稿</dt><dd>{{detail.item.target_key}} / {{detail.item.draft_id || '—'}}</dd><dt>执行错误 / 等待原因</dt><dd>{{detail.item.last_error || '无'}}</dd><dt>下次尝试</dt><dd>{{detail.item.next_attempt_at || '—'}}</dd></dl></template>
        <template v-else><div class="uk-notice">正式内容在飞书维护，中台保存同步正文与检索索引。</div>
          <dl class="uk-fields"><dt>知识关联键</dt><dd>{{(detail.item.feishu || {}).record_key}}</dd><dt>所属正式 Sheet</dt><dd>{{(detail.item.feishu || {}).formal_sheet || '同步后显示'}}</dd><dt>当前内容版本</dt><dd>{{(detail.item.feishu || {}).version || '—'}}<div class="hint">修订草稿以此版本作为基准；正式表无需增加“基准版本”列。</div></dd><dt>来源 / 版本</dt><dd>{{(detail.item.feishu || {}).source_name}} / {{(detail.item.feishu || {}).source_version || '按内容变化同步'}}</dd><dt>ID 回填</dt><dd>{{label((detail.item.feishu || {}).backfill_status)}}</dd><dt>检索索引</dt><dd>{{label(detail.item.vector_status)}}</dd></dl>
          <h4>知识内容</h4><div v-for="(b,n) in content()" :key="n"><p v-if="b.type==='text'" class="uk-content">{{b.value || b.text}}</p><img v-else-if="b.type==='image' && mediaUrl(b)" :src="mediaUrl(b)" :alt="b.alt || ''" class="uk-media"><video v-else-if="b.type==='video' && mediaUrl(b)" :src="mediaUrl(b)" controls class="uk-media"></video></div>
          <h4>推荐回复</h4><blockquote>{{(detail.item.content || {}).recommended_reply || '—'}}</blockquote>
          <details><summary>正式业务字段与品类</summary><dl class="uk-fields"><template v-for="h in formalFields" :key="h"><dt>{{h}}</dt><dd>{{text(((detail.item.feishu || {}).fields || {})[h])}}</dd></template></dl></details>
        </template>
      </div><footer><button class="btn bd" @click="$emit('close')">关闭</button><button class="btn bp" v-if="detail.type!=='task'" @click="$emit('maintain')">在飞书{{detail.type==='draft'?'处理草稿':'维护'}} ↗</button><button class="btn bp" v-else-if="['failed','retry'].includes(detail.item.status)" @click="$emit('retry',detail.item)">重试此环节</button></footer>
    </section></div>`
  };
  global.KBUnifiedKnowledge = {
    configure:function(options) {
      var originalData=options.data, oldView=options.methods.openView, oldEdit=options.methods.canEditKnowledge;
      var oldFilter=options.methods.knowledgeFilterParams,oldOpenKnowledge=options.methods.openKnowledge,oldOpenNew=options.methods.openNew;
      var oldSelectable=options.methods.knowledgeReviewSelectable;
      options.components = Object.assign({},options.components,{'unified-source-settings':configComponent,'unified-knowledge-detail':detailComponent});
      options.data=function() {
        var data=originalData.call(this);
        Object.assign(data.feishu,{ready:false,config:freshSource(),schedule:{enabled:false,frequency:'daily',time:'22:00',weekday:1,monthday:1,month_end:false,timezone:'Asia/Shanghai'},
          nextRun:'',workerEnabled:false,formalFields:[],draftFields:[],formalTechFields:[],draftTechFields:[],detail:null,baseline:null,pendingIds:[],discovery:null,
          draftPage:1,draftTotal:0,draftQuery:'',draftStatus:'',candidates:[],candidatePage:1,candidateTotal:0,
          runPage:1,runTotal:0,taskPage:1,taskTotal:0,taskStatus:'',linkPage:1,linkTotal:0,
          showFlow:false,summary:null,draftSummary:null});
        return data;
      };
      Object.assign(options.methods,{
        ukApi:async function(path,method,body){
          var response=await fetch(API+root+path,{method:method || 'GET',headers:this.authHeaders(body===undefined?{}:{'Content-Type':'application/json'}),body:body===undefined?undefined:JSON.stringify(body)});
          var data=await response.json().catch(function(){return {};});
          if(!response.ok){var d=data.detail;throw new Error(typeof d==='string'?d:(d && d.message) || (Array.isArray(d)?d.map(function(e){return e.msg;}).join('；'):'请求失败（'+response.status+'）'));}
          return data;
        },
        ukWork:async function(action){
          if(this.feishu.loading)return;
          this.feishu.loading=true;this.feishu.error='';
          try{return await action();}catch(e){this.feishu.error=e.message;this.showCandidateReviewNotice(e.message,'error');}
          finally{this.feishu.loading=false;}
        },
        loadUnifiedSummary:async function(sourceId){
          try{var r=await this.ukApi('/summary'+(sourceId?'?source_id='+encodeURIComponent(sourceId):''));if(sourceId)this.feishu.draftSummary=r;else this.feishu.summary=r;}
          catch(e){this.feishu.error=e.message;}
        },
        unifiedSourceCoversCategory:function(source,category){
          if(source.business_type==='aggregated' && source.product_name==='聚合回收'){
            var selfOperated=['手机','平板电脑','平板','耳机/耳麦','耳机','耳麦','蓝牙耳机','笔记本','笔记本电脑','游戏机','游戏主机','掌机','游戏卡带','游戏卡','Switch卡带','实体游戏卡','单电/微单机身','单电机身','微单机身','单电','微单','单反机身','单反','相机镜头','镜头','手写笔','触控笔','学习机','学习平板','智能手表','手表'];
            return !!category && !['聚合回收','通用','全部','全品类'].includes(category) && !selfOperated.includes(category);
          }
          return source.product_name===category;
        },
        unifiedTakeoverSources:function(){
          var filter=this.f || {},self=this;
          var categories=(filter.applicableCategoryIds || []).map(function(id){return self.listFilterSelectedLabel('applicableCategories',id);});
          return ((this.feishu || {}).sources || []).filter(function(s){
            return s.enabled && s.takeover_enabled && (!filter.business_type || s.business_type===filter.business_type)
              && (!categories.length || categories.some(function(category){return self.unifiedSourceCoversCategory(s,category);}));
          });
        },
        unifiedHasTakeover:function(){return (this.f || {}).knowledge_origin!=='model_configuration' && this.unifiedTakeoverSources().length>0;},
        knowledgeFilterParams:function(){
          var p=oldFilter.call(this);
          if(this.view==='knowledge' && this.unifiedHasTakeover() && !['review','draft'].includes(this.f.status))p.set('formal_only','true');
          return p;
        },
        statusTabs:function(){return this.currentUser && this.currentUser.role==='visitor'?[{label:'生效中',value:'published'}]:[{label:'全部状态',value:''},{label:'中台待审核',value:'review'},{label:'中台草稿',value:'draft'},{label:'生效中',value:'published'},{label:'已失效',value:'deprecated'}];},
        openKnowledge:function(status){
          oldOpenKnowledge.call(this,status);this.loadUnifiedSummary();
        },
        openNew:function(){
          var enabled=this.unifiedTakeoverSources();
          if(this.f.knowledge_origin==='model_configuration' || !this.f.business_type || !(this.f.applicableCategoryIds || []).length || !enabled.length)return oldOpenNew.call(this);
          var self=this;
          if(!this.f.applicableCategoryIds.every(function(id){return enabled.some(function(s){return self.unifiedSourceCoversCategory(s,self.listFilterSelectedLabel('applicableCategories',id));});}))return oldOpenNew.call(this);
          if(enabled.length===1)return this.feishuMaintainItem({source_id:enabled[0].id},'draft');
          this.openFeishuDrafts();this.showCandidateReviewNotice('请先选择对应品类，再前往飞书草稿箱新建知识。');
        },
        unifiedSyncState:function(item){
          if(!item.feishu)return '未接管';
          if(item.feishu.backfill_status==='blocked_missing_formal')return '正式库记录缺失';
          if(item.feishu.backfill_status!=='success')return '等待 ID 回填';
          if(item.status==='deprecated' || item.feishu.audience==='baixiaosheng')return '已同步';
          return item.vector_status==='completed'?'已同步':item.vector_status==='failed'?'索引失败':'索引处理中';
        },
        unifiedScopeLabel:function(item){return [this.businessTypeLabel(item.business_type),(item.applicable_categories || []).map(v=>typeof v==='string'?v:(v.name || v.categoryName || v.label || '')).join('、') || '通用'].join(' · ');},
        feishuProduct:function(item){var s=this.feishu.sources.find(s=>s.id===item.source_id);return s?s.product_name:'—';},
        loadFeishuSources:async function(){
          try{
            var data=await this.ukApi('/sources');
            Object.assign(this.feishu,{sources:data.items || [],mock:!!data.mock_enabled,ready:!!data.credentials_ready,formalFields:data.formal_fields || [],draftFields:data.draft_fields || [],formalTechFields:data.formal_tech_fields || ['知识关联键'],draftTechFields:data.draft_tech_fields || ['知识关联键','基准版本']});
            if(!this.feishu.sources.some(s=>s.id===this.feishu.sourceId))this.feishu.sourceId=this.feishu.sources.length?this.feishu.sources[0].id:'';
          }catch(e){this.feishu.error=e.message;}
        },
        openFeishuAccess:async function(){this.view='feishuAccess';await this.loadFeishuSources();if(this.feishu.sources.length)this.selectFeishuSource(this.feishuSource());await this.loadFeishuSchedule();},
        selectFeishuSource:function(source){this.feishu.sourceId=source.id;this.feishu.config=Object.assign(freshSource(),{nonstandard_sheet:'',inactive_sheet:''},source);this.feishu.baseline=null;this.feishu.pendingIds=[];this.feishu.discovery=null;},
        newFeishuSource:function(){this.feishu.config=freshSource();this.feishu.baseline=null;this.feishu.discovery=null;},
        saveFeishuSource:async function(){
          await this.ukWork(async()=>{
            var body={};sourceKeys.forEach(k=>{body[k]=this.feishu.config[k];});
            var result=await this.ukApi('/sources/'+encodeURIComponent(this.feishu.config.id),'PUT',body);
            await this.loadFeishuSources();this.selectFeishuSource(result);this.showCandidateReviewNotice('来源配置已保存；读取验证和写入结果分别跟踪。');
          });
        },
        verifyFeishuSource:async function(){await this.ukWork(async()=>{var r=await this.ukApi('/sources/'+this.feishu.config.id+'/verify','POST');this.showCandidateReviewNotice(r.message);await this.loadFeishuSources();});},
        discoverFeishu:async function(){await this.ukWork(async()=>{var url=this.feishu.config.formal_url;this.feishu.discovery=await this.ukApi('/discover?url='+encodeURIComponent(url));});},
        loadFeishuSchedule:async function(){try{var data=await this.ukApi('/schedule');var copy=Object.assign({},data);delete copy.next_run_at;delete copy.worker_enabled;this.feishu.schedule=copy;this.feishu.nextRun=data.next_run_at?this.formatDate(data.next_run_at):'';this.feishu.workerEnabled=!!data.worker_enabled;}catch(e){this.feishu.error=e.message;}},
        saveFeishuSchedule:async function(){await this.ukWork(async()=>{await this.ukApi('/schedule','PUT',this.feishu.schedule);await this.loadFeishuSchedule();this.showCandidateReviewNotice('循环计划已保存。');});},
        previewFeishuBaseline:async function(){await this.ukWork(async()=>{this.feishu.baseline=await this.ukApi('/sources/'+this.feishu.config.id+'/baseline');this.feishu.pendingIds=[];});},
        confirmFeishuBaseline:async function(){await this.ukWork(async()=>{var r=await this.ukApi('/sources/'+this.feishu.config.id+'/baseline','POST',{digest:this.feishu.baseline.digest});this.showCandidateReviewNotice('已登记初始化任务，可在同步记录查看：'+r.task_id);await this.loadFeishuSources();});},
        downloadFeishuBaseline:function(){var blob=new Blob([JSON.stringify(this.feishu.baseline,null,2)],{type:'application/json;charset=utf-8'}),url=URL.createObjectURL(blob),a=document.createElement('a');a.href=url;a.download='统一知识库初始化清单.json';a.click();setTimeout(()=>URL.revokeObjectURL(url),1000);},
        transferFeishuPending:async function(){await this.ukWork(async()=>{await this.ukApi('/sources/'+this.feishu.config.id+'/pending:transfer','POST',{knowledge_ids:this.feishu.pendingIds});this.showCandidateReviewNotice('所选记录已登记为飞书待审核草稿，等待投递。');this.feishu.pendingIds=[];});},
        loadFeishuDrafts:async function(){
          this.loadUnifiedSummary(this.feishu.sourceId);
          try{var q=new URLSearchParams({page:this.feishu.draftPage,size:20});if(this.feishu.sourceId)q.set('source_id',this.feishu.sourceId);if(this.feishu.draftQuery)q.set('keyword',this.feishu.draftQuery);if(this.feishu.draftStatus)q.set('draft_status',this.feishu.draftStatus);
            var results=await Promise.all([this.ukApi('/drafts?'+q),this.ukApi('/candidates?source_id='+encodeURIComponent(this.feishu.sourceId)+'&page='+this.feishu.candidatePage+'&size=20')]);
            this.feishu.drafts=results[0].items || [];this.feishu.draftTotal=results[0].total || 0;this.feishu.candidates=results[1].items || [];this.feishu.candidateTotal=results[1].total || 0;this.feishu.error='';
          }catch(e){this.feishu.error=e.message;}
        },
        changeFeishuDraftPage:function(delta){this.feishu.draftPage+=delta;this.loadFeishuDrafts();},
        changeUnifiedPage:function(kind,delta){this.feishu[kind+'Page']+=delta;if(kind==='candidate')this.loadFeishuDrafts();else this.loadFeishuRuns();},
        selectUnifiedRunSource:function(){this.feishu.runPage=1;this.feishu.taskPage=1;this.feishu.linkPage=1;this.loadFeishuRuns();},
        loadFeishuRuns:async function(){
          var s=this.feishuSource();if(!s){this.feishu.runs=[];this.feishu.tasks=[];return;}
          try{var r=await Promise.all([this.ukApi('/sources/'+s.id+'/runs?page='+this.feishu.runPage+'&limit=20'),this.ukApi('/sources/'+s.id+'/tasks?page='+this.feishu.taskPage+'&limit=20&task_status='+this.feishu.taskStatus),this.ukApi('/links?source_id='+s.id+'&page='+this.feishu.linkPage+'&limit=20')]);
            this.feishu.runs=r[0].items || [];this.feishu.tasks=r[1].items || [];this.feishu.links=r[2].items || [];this.feishu.runTotal=r[0].total || 0;this.feishu.taskTotal=r[1].total || 0;this.feishu.linkTotal=r[2].total || 0;this.feishu.error='';
          }catch(e){this.feishu.error=e.message;}
        },
        syncFeishuNow:async function(dryRun){await this.ukWork(async()=>{var s=this.feishuSource();if(!s)throw new Error('请先配置来源。');var r=await this.ukApi('/sources/'+s.id+'/sync?dry_run='+!!dryRun,'POST');this.feishu.lastResult=r;this.showCandidateReviewNotice(dryRun?'只读预检查完成，请查看结果。':'同步任务已排队，可在同步记录查看执行进度。');await this.loadFeishuRuns();});},
        pollFeishuNow:async function(){await this.ukWork(async()=>{var s=this.feishuSource();if(!s)throw new Error('请先配置来源。');await this.ukApi('/sources/'+s.id+'/poll','POST');this.showCandidateReviewNotice('已登记审核状态读取任务。');});},
        retryFeishuTask:async function(task){await this.ukWork(async()=>{await this.ukApi('/tasks/'+task.id+'/retry','POST');this.showCandidateReviewNotice('已登记重试，沿用原知识身份。');await this.loadFeishuRuns();});},
        retryFeishuCandidate:async function(item){await this.ukWork(async()=>{await this.ukApi('/candidates/'+item.id+'/retry','POST');this.showCandidateReviewNotice('已重新登记自动检查与匹配任务。');await this.loadFeishuDrafts();});},
        deliverFeishuDraft:async function(id){await this.ukWork(async()=>{await this.ukApi('/drafts/'+id+'/deliver','POST');this.showCandidateReviewNotice('草稿投递任务已排队。');await this.loadFeishuDrafts();});},
        feishuStatusLabel:function(value){return labels[value] || value || '—';},
        feishuTaskLabel:function(value){return taskNames[value] || value;},
        feishuStatusTone:function(value){return /failed|blocked|hold/.test(value)?'tg-x':(/success|synced|complete|covered/.test(value)?'tg-p':'tg-d');},
        feishuDraftReviewNote:function(i){return ((i.feishu_draft_ref || {}).latest_fields || {})['审核意见'] || i.note || '—';},
        unifiedIsManaged:function(item){
          if(!item || item.knowledge_origin==='model_configuration')return false;
          if(item.feishu)return true;
          return this.feishu.sources.some(s=>s.enabled && s.takeover_enabled && s.business_type===item.business_type && (!(item.applicable_categories || []).length || (item.applicable_categories || []).some(c=>typeof c==='string'?c===s.product_name:(c.name || c.categoryName || c.label)===s.product_name)));
        },
        canEditKnowledge:function(item){return !this.unifiedIsManaged(item) && oldEdit.call(this,item);},
        knowledgeReviewSelectable:function(item){return !this.unifiedIsManaged(item) && oldSelectable.call(this,item);},
        openView:async function(item){
          if(!this.unifiedIsManaged(item))return oldView.call(this,item);
          try{var r=await fetch(API+'/knowledge/'+encodeURIComponent(item.id),{headers:this.authHeaders()});if(!r.ok)throw new Error('读取知识详情失败');this.feishu.detail={type:'knowledge',item:await r.json()};this.$nextTick(()=>{var el=document.querySelector('.uk-detail');if(el)el.focus();});}catch(e){this.showCandidateReviewNotice(e.message,'error');}
        },
        openFeishuDetail:function(type,item){this.feishu.detail={type:type,item:Object.assign({},item,{task_label:this.feishuTaskLabel(item.task_type)})};this.$nextTick(()=>{var el=document.querySelector('.uk-detail');if(el)el.focus();});},
        feishuMaintainItem:function(item,type){
          var s=this.feishu.sources.find(s=>s.id===(item.source_id || (item.feishu || {}).source_id)) || this.feishuSource();
          var url=(item.feishu || {})[type==='draft'?'draft_url':'formal_url'] || (s && s[type==='draft'?'draft_url':'formal_url']);
          if(validLink(url))window.open(url,'_blank','noopener,noreferrer');else this.showCandidateReviewNotice('此记录尚未绑定有效飞书链接，请先配置对应来源。','error');
        }
      });
      var mounted=options.mounted;
      options.mounted=function(){if(mounted)mounted.call(this);var self=this;this.loadUnifiedSummary();this._ukRefresh=setInterval(function(){if(['feishuDrafts','feishuRuns','knowledge'].includes(self.view) && !self.feishu.loading){if(self.view==='feishuDrafts')self.loadFeishuDrafts();else if(self.view==='feishuRuns')self.loadFeishuRuns();else self.loadUnifiedSummary();}},10000);this._ukEscape=function(e){if(e.key==='Escape')self.feishu.detail=null;};document.addEventListener('keydown',this._ukEscape);};
      var unmount=options.beforeUnmount;
      options.beforeUnmount=function(){clearInterval(this._ukRefresh);document.removeEventListener('keydown',this._ukEscape);if(unmount)unmount.call(this);};
      return options;
    }
  };
})(window);
