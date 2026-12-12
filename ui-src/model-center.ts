interface Profile {
  id:string; label:string; protocol:string; model:string; base:string; scope:string; hasKey:boolean;
}
interface Host {
  room():string;
  call(args:Record<string, unknown>):Promise<Record<string, unknown>>;
  hint(message:string, ms:number):void;
  refresh():Promise<void>;
  syncProfiles():void;
}
export const profileOptions:{id:string;label:string}[]=[];
export function setupModels(host:Host) {
  const openers=["modelCenterBtn","modelCenterSettings"].map(id=>document.getElementById(id)!);
  const local=!!(window as Window & {__HUB_STANDALONE__?:unknown}).__HUB_STANDALONE__ && ["localhost","127.0.0.1"].includes(location.hostname);
  if(!local){for(const el of openers)el.hidden=true;return;}
  const panel=document.createElement("dialog");
  panel.className="model-center";
  panel.setAttribute("aria-label","模型中心");
  panel.innerHTML='<header><strong>模型中心</strong><span>本机</span><button data-close type="button">关闭</button></header>'+
   '<div class="mc-layout"><aside><h4>模型配置</h4><div data-list></div><button data-new>＋ 添加模型</button><h4>当前频道的蜂群审批</h4>'+
   '<select aria-label="审批策略" data-policy><option value="auto">自动批准</option><option value="critical">派单前确认</option><option value="step">逐轮确认</option></select><button data-policy-save>应用到本频道</button>'+
   '<small>自动批准仅用于新派单、补位和重试。已有待批卡需单独处理。逐轮确认还包括规划、执行与复核，不含主动私聊及辅助成员。推送、合入、文件还原另行确认。</small></aside>'+
   '<section><nav><button data-tab="settings">接入设置</button><button data-tab="chat">频道对话</button></nav>'+
   '<form autocomplete="off"><label>配置名称<input name="label" required maxlength="56" placeholder="例如 本机助手"></label>'+
   '<label>接口类型<select name="protocol"><option value="local">本机 Ollama · OpenAI 兼容</option><option value="chat">OpenAI 兼容 · Chat Completions</option><option value="responses">OpenAI · Responses</option><option value="anthropic">Anthropic · Messages</option></select></label>'+
   '<label>API 基础地址<input required type="url" name="base" spellcheck="false"></label><label>模型 ID<input required name="model" spellcheck="false" maxlength="180" placeholder="服务端提供的模型名称"></label>'+
   '<label>API Key<input type="password" name="key" autocomplete="new-password" placeholder="本机服务可留空"></label>'+
   '<label class="mc-check"><input type="checkbox" name="clear">清除已保存的密钥</label>'+
   '<label>作为蜂群成员时的文件权限<select name="scope"><option value="none">仅接收任务文本</option><option value="read">允许读取项目文件</option><option value="write">可读项目，仅可写入独立工作树</option></select></label>'+
   '<small>密钥仅在当前 Windows 用户下加密保存。开放文件访问后，所选模型服务会收到请求的项目内容。保存后可在蜂群蓝图或添加成员时选择 API / 本地模型。</small>'+
   '<footer><button class="mc-primary">保存</button><button type="button" data-test>测试已保存的连接</button><button type="button" data-team>用于本频道蜂群</button><button type="button" data-delete>移除</button></footer></form>'+
   '<section data-chat hidden><small data-target></small><div class="mc-history"></div><textarea aria-label="发送给当前模型" rows="4" placeholder="输入消息，Ctrl + Enter 发送"></textarea>'+
   '<label class="mc-check"><input type="checkbox" data-context checked>带上当前频道此模型最近的对话</label><footer><button class="mc-primary" data-send>发送</button></footer></section></section></div>'+
   '<div role="status" class="mc-notice"></div>';
  document.body.appendChild(panel);
  function get<T extends HTMLElement=HTMLButtonElement>(q:string){return panel.querySelector<T>(q)!;}
  const form=get<HTMLFormElement>("form"), status=get(".mc-notice"), chat=get("[data-chat]"), list=get("[data-list]");
  const field=(n:string)=>get<HTMLInputElement>('[name="'+n+'"]');
  const prompt=get<HTMLTextAreaElement>("textarea"),history=get(".mc-history"),policy=get<HTMLSelectElement>("[data-policy]");
  let profiles:Profile[]=[],active="",room="",epoch=0,busy=false,confirmedPolicy="critical";
  function current(n:number){return n===epoch && room===host.room() && panel.open;}
  function note(s:string,fail=false){status.textContent=s;status.classList.toggle("error",fail);}
  function listProfiles(rows:Profile[]){
    profiles=rows;
    profileOptions.splice(0,profileOptions.length,...rows.map(p=>({id:p.id,label:p.label+" · "+p.model})));
    host.syncProfiles();
  }
  async function rpc(operation:string,extra:Record<string,unknown>={}){
    const result=await host.call({action:"model_center",roomId:room,operation,id:active,...extra});
    if(!result.ok)throw Error(String(result.error||"操作未完成"));
    return result;
  }
  function tab(which:string){
    form.hidden=which!=="settings";chat.hidden=!form.hidden;
    panel.querySelectorAll<HTMLButtonElement>("[data-tab]").forEach(b=>b.classList.toggle("active",b.dataset.tab===which));
  }
  function show(id:string){
    const p=profiles.find(i=>i.id===id);
    active=p?.id||""; list.replaceChildren();tab("settings");form.reset();prompt.value="";history.replaceChildren();
    for(const item of profiles){
      const button=document.createElement("button");
      button.textContent=item.label;button.title=item.model;button.classList.toggle("active",item.id===active);
      button.onclick=()=>{if(!busy){show(item.id); note("");}};
      list.append(button);
    }
    field("label").value=p?.label||"";
    field("protocol").value=p?.protocol||"local";field("model").value=p?.model||"";
    field("base").value=p?.base||"http://127.0.0.1:11434/v1";field("scope").value=p?.scope||"none";
    field("key").value="";field("key").placeholder=p?.hasKey?"已保存 · 留空不变":"无密钥可留空";
    for(const q of ["[data-test]","[data-delete]","[data-team]",'[data-tab="chat"]'])get(q).disabled=!p;
    get("[data-target]").textContent=p ? p.label+" · "+p.model+" · 消息会写入本频道，不会自动读取文件。":"";
  }
  async function run(fn:(n:number)=>Promise<void>){
    if(busy)return;
    if(room!==host.room()){panel.close();return;}
    const n=epoch;busy=true;note("正在处理…");
    panel.querySelector(".mc-layout")!.setAttribute("inert","");
    try{await fn(n);}catch(e){if(current(n))note(String(e),true);}
    finally{if(n===epoch){busy=false;panel.querySelector(".mc-layout")!.removeAttribute("inert");}}
  }
  const drafts=new Map<string,string>();
  const draftKey=()=>room+"|"+active;
  prompt.oninput=()=>{drafts.set(draftKey(),prompt.value);};
  function renderMessage(role:string,text:string){
    const box=document.createElement("p");box.dataset.role=role;box.textContent=text;history.append(box);history.scrollTop=history.scrollHeight;
  }
  async function open(){
    if(panel.open)return;
    epoch++;busy=false;room=host.room();panel.showModal();show("");
    policy.value="";policy.disabled=true;get("[data-policy-save]").disabled=true;
    await run(async n=>{
      const r=await rpc("list");if(!current(n))return;
      listProfiles(r.profiles as Profile[]);confirmedPolicy=String(r.policy);policy.value=confirmedPolicy;
      policy.disabled=false;get("[data-policy-save]").disabled=false;
      show(profiles[0]?.id||"");note(profiles.length?"":"可添加本机或在线模型。");
    });
  }
  openers.forEach(el=>el.onclick=open);
  get("[data-close]").onclick=()=>panel.close();
  panel.onclose=()=>{epoch++;busy=false;field("key").value="";history.replaceChildren();};
  setInterval(()=>{if(panel.open&&room!==host.room())panel.close();},500);
  get("[data-new]").onclick=()=>{show("");note("");};
  field("protocol").onchange=()=>{
    const type=field("protocol").value;
    field("base").value=type==="local"?"http://127.0.0.1:11434/v1":type==="anthropic"?"https://api.anthropic.com/v1":type==="responses"?"https://api.openai.com/v1":"";
    field("key").value="";
  };
  form.onsubmit=e=>{
    e.preventDefault();
    void run(async n=>{
      const r=await rpc("save",{label:field("label").value,model:field("model").value,base:field("base").value,scope:field("scope").value,key:field("key").value,clear:field("clear").checked,protocol:field("protocol").value==="local"?"chat":field("protocol").value});
      if(!current(n))return;
      listProfiles(r.profiles as Profile[]);show(String(r.id));note("已保存。可在频道对话中发送消息。");
    });
  };
  get("[data-delete]").onclick=()=>{if(confirm("移除此模型配置及密钥？使用它的成员需要重新选模型。"))void run(async n=>{
    const r=await rpc("delete");if(!current(n))return;listProfiles(r.profiles as Profile[]);show("");note("已移除配置。");
  });};
  get("[data-test]").onclick=()=>{if(confirm("向保存的模型发送一次简短测试，可能消耗额度。继续？"))void run(async n=>{
    const r=await rpc("test");if(current(n))note("连接成功 · "+String(r.text)+" · "+String(r.tokens||"用量未返回"));
  });};
  get("[data-policy-save]").onclick=()=>{
    if(policy.value===confirmedPolicy)return;
    if(policy.value==="auto"&&!confirm("后续新派单、补位和重试将自动启动并消耗模型用量。已有待批卡不会自动通过。启用自动批准？")){policy.value=confirmedPolicy;return;}
    void run(async n=>{
      try{
        const next=policy.value;
        const r=await rpc("policy",{policy:next});
        if(!current(n))return;
        confirmedPolicy=String(r.policy||next);policy.value=confirmedPolicy;
        await host.refresh();
        if(current(n))note("已应用到本频道，已有待批卡保持不变。");
      }catch(e){if(current(n))policy.value=confirmedPolicy;throw e;}
    });
  };
  get("[data-team]").onclick=()=>{if(confirm("将本频道规划、执行、验收和辅助角色改用这个模型？保持当前审批方式，已存在的成员不改变。"))void run(async n=>{
    const r=await rpc("team");if(current(n)){await host.refresh();if(current(n))note(String(r.note));}
  });};
  get('[data-tab="settings"]').onclick=()=>{tab("settings");note("");};
  get('[data-tab="chat"]').onclick=()=>void run(async n=>{
    const r=await rpc("history");if(!current(n))return;
    tab("chat");history.replaceChildren();prompt.value=drafts.get(draftKey())||"";
    for(const m of r.messages as {role:string;content:string}[])renderMessage(m.role,m.content);
    note("对话仅发送给所选模型。");
  });
  get("[data-send]").onclick=()=>void run(async n=>{
    const text=prompt.value.trim();if(!text)throw Error("请先填写消息。");
    const r=await rpc("chat",{text,history:get<HTMLInputElement>("[data-context]").checked});if(!current(n))return;
    renderMessage("user",text);renderMessage("assistant",String(r.text));prompt.value="";drafts.delete(draftKey());
    note(r.tokens?String(r.tokens)+" Tok":"接口未提供用量。");void host.refresh().catch(()=>{});
  });
  prompt.onkeydown=e=>{if(e.ctrlKey&&e.key==="Enter"){e.preventDefault();get("[data-send]").click();}};
  void host.call({action:"model_center",roomId:host.room()||"default",operation:"list"}).then(r=>{
    if(!panel.open && Array.isArray(r.profiles))listProfiles(r.profiles as Profile[]);
  }).catch(()=>{});
}
